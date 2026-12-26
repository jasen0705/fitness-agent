"""使用临时账本验证个人案例的归属、改判和真实对话边界。"""

from fastapi.testclient import TestClient
import pytest

from fitness_agent.api import create_app
from fitness_agent.config import Settings


@pytest.fixture
def cases(tmp_path):
    """模拟已完成的真实轮次，不连接供应商。"""
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, access_token="case-test-token"), run_workers=False)
    turn = {"id": "case-turn", "status": "completed", "text": "合成问题", "execution_mode": "real_execution",
            "created_at": "2026-01-01T00:00:00+00:00", "model_messages": ["internal-only"],
            "card": {"text": "合成回复", "type": "answer", "quality": {"status": "passed"},
                     "cards": [{"type": "record_receipt", "text": "公开回执"}]}}
    app.state.db.put("chat_turns", turn["id"], turn)
    with TestClient(app, headers={"X-Access-Token": "case-test-token"}) as client:
        yield app.state.db, client, turn


PATH = "/api/runs/case-turn/review"
LIST = "/api/evaluations/real-cases"


def test_case_review_lifecycle(cases):
    """即使自动通过也可人工判差，跨设备冲突不能覆盖，移除后对话和自动结果不变。"""
    db, client, turn = cases
    assert client.get(LIST).json() == []
    detail = client.get(PATH).json()
    assert detail["review"] is None and detail["request"] == turn["text"]
    assert detail["answer"] == "合成回复\n\n公开回执" and "internal-only" not in str(detail)
    body = {"label": "bad", "comment": "  遗漏了另一项请求  ", "revision": None}
    saved = client.put(PATH, json=body).json()
    assert saved["label"] == "bad" and saved["comment"] == "遗漏了另一项请求"
    assert client.get(PATH).json()["review"] == saved
    assert client.put(PATH, json=body).status_code == 409
    result = client.put(PATH, json={"label": "good", "revision": saved["revision"]}).json()
    items = client.get(LIST).json()
    assert len(items) == 1 and items[0]["label"] == "good" and items[0]["turn_id"] == turn["id"]
    assert client.put(PATH, json={"label": None, "revision": result["revision"]}).status_code == 200
    assert client.get(LIST).json() == []
    assert db.get("chat_turns", turn["id"]) == turn


def test_case_review_access_and_scope(cases):
    """拒绝未授权、伪造原文、合成记录和不可评审的状态；已移除来源不可见。"""
    db, client, turn = cases
    payload = {"label": "good", "revision": None}
    for path in (PATH, LIST):
        assert client.get(path, headers={"X-Access-Token": "invalid"}).status_code == 401
    assert client.put(PATH, json=payload, headers={"X-Access-Token": "invalid"}).status_code == 401
    for change in ({"label":"wrong"}, {"comment":"字"*1001}, {"answer":"改写"}):
        assert client.put(PATH, json={**payload, **change}).status_code == 422
    assert client.put(PATH, json=payload).status_code == 200
    for change in ({"deleted_at":"2026-01-02"}, {"execution_mode":"synthetic_saved"},
                   {"execution_mode":"scripted_offline"}, {"status":"failed"}, {"status":"running"}):
        db.put("chat_turns", turn["id"], {**turn, **change})
        assert client.get(LIST).json() == []
        assert client.get(PATH).status_code in (404, 409)
        assert client.put(PATH, json=payload).status_code in (404, 409)


def test_manual_rating_keeps_business_verdict(cases):
    """与自动结论相反的人工评价不应覆盖原始评审及其统计。"""
    db, client, turn = cases
    with db.transaction() as conn:
        conn.execute("INSERT INTO agent_business_reviews VALUES (?,?,?,?)",
                     ("history:" + turn["id"], "fulfilled", '{"reason":"自动通过"}', turn["created_at"]))
    before = client.get("/api/business-reviews/summary").json()
    assert client.put(PATH, json={"label": "bad", "revision": None}).status_code == 200
    detail = client.get(PATH).json()
    assert detail["automatic"] == {"status": "fulfilled", "reason": "自动通过"}
    assert detail["review"]["label"] == "bad"
    assert client.get("/api/business-reviews/summary").json() == before


def test_snapshot_is_frozen_and_removable(cases):
    """首次收录保留可核对的技术数值，过期后改判不能伪造证据，撤销移除快照。"""
    db, client, turn = cases
    turn.update(trace_id="run-1", text="test case-test-token sk-123456789")
    turn["card"]["trace"] = [{"agent": "history", "tool": "get_history", "success": True,
                              "args": {"query": "hidden-args"}}]
    db.put("chat_turns", turn["id"], turn)
    with db.transaction() as conn:
        conn.execute("INSERT INTO agent_observations VALUES (?,?,?,?,?,?,?,?,?,?)",
                     ("run-1", turn["id"], turn["created_at"], "v-original", "test", "real_execution",
                      '{"duration_ms":124,"usage":{"prompt_tokens":98},"internal":"ignore-data"}',
                      '[]', '{"first_ms":21}', '{"first_ms":45}'))
    body = {"label": "bad", "comment": "识别漏项", "outcome": "partial", "problem": "missing_intent",
            "cause": "context", "confirmed": True, "expectation": "保留其他项目", "revision": None}
    for bad in ({"cause": None}, {"comment": "  "}, {"outcome": "invalid"}, {"snapshot": {}}):
        assert client.put(PATH, json={**body, **bad}).status_code == 422
    saved = client.put(PATH, json=body).json()
    evidence = saved["snapshot"]
    assert evidence["events"][0]["tool"] == "get_history"
    assert evidence["observation"]["version"] == "v-original"
    assert evidence["observation"]["browser_first_ms"] == 45
    assert all(s not in str(saved) for s in ("hidden-args", "case-test-token", "sk-123456789", "ignore-data", "internal-only"))
    with db.transaction() as conn:
        conn.execute("DELETE FROM agent_observations")
    db.put("chat_turns", turn["id"], {**turn, "card": {"text": "后来变化的内容"}})
    changed = client.put(PATH, json={**body, "revision": saved["revision"], "confirmed": False}).json()
    assert changed["snapshot"] == evidence
    assert client.get(PATH).json()["answer"] == evidence["answer"]
    assert "snapshot" not in client.get(LIST).json()[0]
    client.put(PATH, json={"revision": changed["revision"], "label": None}).raise_for_status()
    assert db.get("real_case_reviews", turn["id"]) is None
    assert db.get("chat_turns", turn["id"])


def test_blind_sample_excludes_nonreal_and_rated(cases):
    """随机盲审不触发业务写入，人工收录后不再抽到同一条。"""
    db, client, turn = cases
    for key, change in (("seed", {"execution_mode": "scripted_offline"}), ("draft", {"status": "running"}),
                        ("removed", {"deleted_at": "2026-01-01"})):
        db.put("chat_turns", key, {**turn, "id": key, **change})
    assert client.get(LIST + "/sample", headers={"X-Access-Token":"invalid"}).status_code == 401
    assert client.get(LIST + "/sample").json()["turn_id"] == turn["id"]
    assert client.get(PATH + "?blind=true").json()["automatic"] is None
    assert client.put(PATH, json={"label":"good","revision":None}).status_code == 200
    assert client.get(LIST + "/sample").json()["turn_id"] is None
    assert client.get(LIST + "?overview=true").json()["calibration"]["paired"] == 0


def test_comparison_excludes_unmatched_votes(cases):
    """好差评、证据不足与完成判定不能混用，自动历史补评与人工判定按轮次对齐。"""
    db, client, turn = cases
    for i, (auto, human) in enumerate([("fulfilled", None), ("misunderstood", "partial"), ("fulfilled", "fulfilled"),
                                       ("needs_clarification", "needs_clarification"), ("insufficient_evidence", "partial")]):
        key = f"human-{i}"
        db.put("chat_turns", key, {**turn, "id": key})
        with db.transaction() as conn:
            conn.execute("INSERT INTO agent_business_reviews VALUES (?,?,?,?)",
                         ("history:" + key, auto, '{"reason":"自动通过"}', turn["created_at"]))
        path = f"/api/runs/{key}/review"
        assert "自动通过" not in client.get(path + "?blind=true").text
        assert client.put(path, json={"label":"bad", "outcome":human, "revision":None}).status_code == 200
    stats = client.get(LIST + "?overview=true").json()["calibration"]
    assert stats["paired"] == 3 and stats["agree"] == 2 and stats["disagree"] == stats["signals"] == 1
    assert stats["matrix"]["partial"]["misunderstood"] == 1


def test_followup_blind_context_and_original_vote(cases):
    """根据前文才能理解的跟进只取当前对话真实可见轮次，改判不覆盖首次盲审。"""
    db, client, turn = cases
    turn = {**turn, "thread_id": "t", "text": "就这样改"}
    db.put("chat_turns", turn["id"], turn)
    for i, change in enumerate(({}, {}, {}, {"thread_id":"other"}, {"deleted_at":"old"},
                                {"execution_mode":"scripted_offline"}, {"status":"running"}, {"session_id":"another"})):
        db.put("chat_turns", str(i), {**turn, "id": str(i), "text": f"前文{i} case-test-token",
                                     "created_at": f"2025-12-31T12:00:0{i}+08:00", **change})
    assert client.get(PATH).json()["history"] == []
    reply = client.get(PATH+"?blind=true").json()
    assert [r["request"].split()[0] for r in reply["history"]] == ["前文1", "前文2"]
    assert "internal-only" not in str(reply) and "case-test-token" not in str(reply)
    saved = client.put(PATH+"?blind=true", json={"revision":None, "label":"bad", "outcome":"partial"}).json()
    assert saved["blind_outcome"] == "partial" and "前文1" not in str(saved)
    assert client.get(PATH+"?blind=true").status_code == 409
    body = {"revision":saved["revision"], "label":"good", "outcome":"fulfilled"}
    assert client.put(PATH+"?blind=true",json=body).status_code == 409
    revised = client.put(PATH,json=body).json()
    assert revised["blind_outcome"] == "partial" and revised["outcome"] == "fulfilled"
    prior = db.get("chat_turns", "2")
    db.put("chat_turns", "2", {**prior, "deleted_at": "now"})
    assert "前文2" not in client.get(PATH+"?conversation=true").text


def test_first_blind_disagreement_survives_revision(cases):
    """先看自动结论后做的修订不应虚增首次盲审一致率。"""
    db, client, turn = cases
    with db.transaction() as conn:
        conn.execute("INSERT INTO agent_business_reviews VALUES (?,?,?,?)",
                     ("history:"+turn["id"], "fulfilled", "{}", turn["created_at"]))
    first = client.put(PATH+"?blind=true", json={"revision":None, "label":"bad", "outcome":"partial"}).json()
    client.put(PATH, json={"revision":first["revision"], "label":"good", "outcome":"fulfilled"}).raise_for_status()
    stats = client.get(LIST+"?overview=true").json()["calibration"]
    assert stats["blind_paired"] == stats["paired"] == stats["agree"] == 1
    assert stats["blind_agree"] == 0
    assert stats["blind_problems"] == 1 and stats["blind_detected"] == 0


def test_dashboard_recall_uses_only_comparable_blind_problems(cases):
    """漏标、检出和结论分歧分开统计；首页不携带原话、评论或案例标识。"""
    db, client, turn = cases
    pairs = [("partial", "misunderstood"), ("fulfilled", "partial"), ("partial", "fulfilled"),
             ("insufficient_evidence", "partial"), ("partial", None)]
    for i, (auto, human) in enumerate(pairs):
        key = f"blind-user-{i}"
        db.put("chat_turns", key, {**turn, "id": key, "text": "PRIVATE MESSAGE"})
        with db.transaction() as conn:
            conn.execute("INSERT INTO agent_business_reviews VALUES (?,?,?,?)",
                         ("history:" + key, auto, '{}', turn["created_at"]))
        response = client.put(f"/api/runs/{key}/review?blind=true",
                              json={"label": "bad", "revision": None, "outcome": human, "comment": "PRIVATE"})
        assert response.status_code == 200
    summary = client.get(LIST + "?stats_only=true")
    assert "blind-user" not in summary.text and "PRIVATE" not in summary.text
    stats = summary.json()
    assert (stats["blind_paired"], stats["blind_problems"], stats["blind_detected"]) == (3, 2, 1)
    assert stats == client.get(LIST + "?overview=true").json()["calibration"]


def test_retest_requires_later_archived_reply_and_current_revision(cases):
    """人工复测只能绑定后续已收录的版本，不重复写入业务记录，换题或改要求时原结论失效。"""
    db, client, turn = cases
    later = {**turn, "id":"later", "text":"第二条合成提问", "created_at":"2026-01-02T00:00:00+00:00"}
    db.put("chat_turns", "later", later)
    target_path = "/api/runs/later/review"
    original = client.put(PATH, json={"label":"bad","revision":None, "expectation":"保留其余内容"}).json()
    other = client.put(target_path, json={"label":"good","revision":None}).json()
    link = {"turn_id":"later", "revision":other["revision"], "status":"passed", "evidence":"其余内容一致"}
    body = {"label":"bad","revision":original["revision"],"retest":link}
    assert client.put(PATH, json={**body, "retest":dict(link,turn_id=turn["id"])}).status_code == 422
    assert client.put(PATH, json={**body, "retest":dict(link,evidence=" ")}).status_code == 422
    assert client.put(PATH, json={**body, "retest":dict(link,revision="stale")}).status_code == 409
    assert client.put(PATH, json={**body, "expectation":"另外的要求"}).status_code == 409
    marked = client.put(PATH, json=body).json()
    assert marked["retest"] == link and "第二条合成提问" not in str(marked)
    assert client.get(LIST).json()[0]["retest_status"] == "passed"
    assert db.get("chat_turns","later") == later and db.get("chat_turns",turn["id"]) == turn
    client.put(target_path, json={"label":"bad","revision":other["revision"]}).raise_for_status()
    assert next(r for r in client.get(LIST).json() if r["turn_id"] == turn["id"])["retest_status"] == "stale"
    changed = client.put(PATH, json={"label":"bad","revision":marked["revision"],"expectation":"修改后的要求"}).json()
    assert not changed.get("retest")
