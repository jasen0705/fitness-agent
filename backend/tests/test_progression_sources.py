"""下一次安排的来源边界：截断外同日歧义、事务内原值与读写并发。"""
import sqlite3

from test_training_progression import app as progression_app
from test_training_progression import candidate, setup_progression
from test_training_progression import client as progression_client

from fitness_agent.training_adjustments import proposal_status
from fitness_agent.training_analytics import shanghai_today
from fitness_agent.training_progression import assess_next_training, current_readiness

app = progression_app
client = progression_client


def policy_three(client, sheet, report):
    """仅通过用户设置接口改为连续三次达标，不让Agent代填规则。"""
    fields = ("revision", "origin", "rep_min", "rep_max", "increment_kg", "minimum_rir", "qualifying_sessions", "max_age_days")
    policy = {key: report["items"][0]["policy"][key] for key in fields}
    result = client.put(f"/api/sheets/{sheet['id']}/progression/squat", json={**policy, "qualifying_sessions": 3})
    assert result.status_code == 200, result.text


def add_peer(db, identity="aaa-peer"):
    """复制第三次来源为同日另一分组，ID排在截断之外，不改原三个来源内容。"""
    previous = db.get("sessions", "history-2")
    with db.transaction() as conn:
        db.write(conn, "sessions", identity, {**previous, "id": identity})
        plan = db.read(conn, "session_plans", "history-2")
        db.write(conn, "session_plans", identity, {**plan, "id": identity})
        for index in (1, 2):
            source = db.read(conn, "sets", f"history-2:squat:{index}")
            db.write(conn, "sets", f"{identity}:squat:{index}", {**source, "id": f"{identity}:squat:{index}", "session_id": identity})


def test_peer_outside_three_source_limit_prevents_increase_and_expires_candidate(client, app):
    """第四个同日分组不能因未展示而消失；它必须改变已采用前的进阶依据。"""
    db = app.state.db
    sheet, report = setup_progression(client, db, count=3)
    policy_three(client, sheet, report)
    initial = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert initial["items"][0]["decision"] == "increase_weight"
    proposal = candidate(client, sheet, initial).json()
    old_ids = [source["session_id"] for source in initial["items"][0]["sources"]]
    add_peer(db)
    updated = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    item = updated["items"][0]
    assert [source["session_id"] for source in item["sources"]] == old_ids
    assert item["decision"] == "repeat"
    assert item["sources"][2]["same_date_group_count"] == 2
    assert "同日" in " ".join(item["sources"][2]["eligibility_gaps"])
    assert updated["dependency_version"] != initial["dependency_version"]
    assert proposal_status(db, proposal) == "expired"


def test_borrowed_transaction_sees_uncommitted_actual_weight(client, app):
    """同一事务里的原组更正必须反映到返回原值，不能混合旧归一化值与新来源哈希。"""
    db = app.state.db
    sheet, _ = setup_progression(client, db)
    with db.transaction() as conn:
        value = db.read(conn, "sets", "history-0:squat:1")
        db.write(conn, "sets", value["id"], {**value, "weight_kg": 70})
        report = assess_next_training(db, {"id": sheet["id"]}, conn=conn)
        assert report["items"][0]["sources"][0]["records"][0]["weight_kg"] == 70
        assert report["status"] == "needs_input"


def test_readiness_uses_borrowed_memory_snapshot(client, app):
    """用户刚确认的原话在提交前也属于调用方快照；旧正常核对不能覆盖新约束。"""
    db = app.state.db
    sheet, _ = setup_progression(client, db)
    with db.transaction() as conn:
        db.write(conn, "memories", "new-active", {"id": "new-active", "status": "active", "scope": "long_term",
            "content": "新确认的合成限制", "source_quote": "新确认的合成限制", "expires_on": None,
            "context": {"kind": "thread", "id": "synthetic"}, "created_at": "2026-10-18T00:00:00Z", "updated_at": "2026-10-18T00:00:00Z",
            "source": {"role": "user", "request_id": "synthetic", "session_id": None, "thread_id": "synthetic"}})
        state = current_readiness(db, conn)
        assert state["current_context"]["memories"][0]["id"] == "new-active"
        report = assess_next_training(db, {"id": sheet["id"]}, conn=conn)
        assert report["status"] == "needs_input" and "next_targets" not in report["items"][0]


def test_read_only_assessment_allows_writer_but_keeps_original_snapshot(client, app, monkeypatch):
    """真实WAL并发：读取期间另连接可提交，当前评估保持旧快照，下次必须看到更正。"""
    from fitness_agent import training_progression

    db = app.state.db
    sheet, _ = setup_progression(client, db)
    original = training_progression.source_groups
    committed = []

    def after_snapshot(*args):
        """评估已读训练单和实际组后，另连接在短超时内更正，不等待读者释放写锁。"""
        if not committed:
            with sqlite3.connect(db.path, timeout=.1) as writer:
                writer.execute("UPDATE entities SET data=json_set(data,'$.weight_kg',70) WHERE kind='sets' AND id='history-0:squat:1'")
            committed.append(True)
        return original(*args)

    monkeypatch.setattr(training_progression, "source_groups", after_snapshot)
    first = assess_next_training(db, {"id": sheet["id"]})
    assert committed and first["status"] == "ready"
    assert first["items"][0]["sources"][0]["records"][0]["weight_kg"] == 80
    second = assess_next_training(db, {"id": sheet["id"]})
    assert second["status"] == "needs_input" and first["assessment_version"] != second["assessment_version"]


def test_uncommitted_body_constraint_is_not_hidden_by_separate_connection(client, app):
    """授权身体记录与来源同快照；同一事务新授权限制时不能仍返回执行参数。"""
    from fitness_agent.personal_records import create_personal_record

    db = app.state.db
    sheet, _ = setup_progression(client, db)
    saved = create_personal_record(db, {"request_id": "snapshot-body", "record": {"kind": "body_status",
        "event_date": shanghai_today().isoformat(), "use_for_planning": False, "category": "current_limitation", "content": "合成当前限制",
        "resolved": False, "valid_until": None, "source_description": "测试本人自述"}})
    with db.transaction() as conn:
        conn.execute("UPDATE personal_records SET payload=json_set(payload,'$.use_for_planning',json('true')) WHERE id=?", (saved["id"],))
        report = assess_next_training(db, {"id": sheet["id"]}, conn=conn)
        assert report["constraints"]["constraints"] and report["status"] == "needs_input"
        assert "next_targets" not in report["items"][0]
