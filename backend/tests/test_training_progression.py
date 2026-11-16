"""下一次安排闭环：真实接口、来源核对、完整正式组、失效和采用执行。"""
import json
from copy import deepcopy
from datetime import timedelta

import pytest
from test_conversation import app as conversation_app
from test_conversation import client as conversation_client
from test_conversation import fill_sheet, plan_and_sheet

from fitness_agent.agent_tools import READ_TOOLS, AgentTools
from fitness_agent.conversation import Message
from fitness_agent.db import now
from fitness_agent.training_adjustments import TrainingUpdate, create_update, proposal_status
from fitness_agent.training_analytics import shanghai_today
from fitness_agent.training_sheets import clean_setup

app = conversation_app
client = conversation_client


def history(db, sheet, count=2, reps=12, weight=80):
    """只在隔离库构造已完成的同变式实际组，保留执行预设和日期。"""
    for n in range(count):
        identity = f"history-{n}"
        day = shanghai_today()-timedelta(days=3+n*4)
        setup = [clean_setup(row) for row in sheet["setup"]]
        setup[0].update(sets=2, reps=12, weight_kg=weight)
        db.put("sessions", identity, {"id": identity, "status": "completed", "created_at": day.isoformat()+"T08:00:00Z",
               "plan_id": sheet["plan_id"], "plan_title": sheet["title"], "feedback": "", "completed_at": day.isoformat()+"T09:00:00Z", "setup": setup, "revision": 1})
        db.put("session_plans", identity, deepcopy(sheet["plan"]))
        for index in (1, 2):
            row_id = f"{identity}:squat:{index}"
            db.put("sets", row_id, {"id": row_id, "session_id": identity, "item_id": "squat", "set_index": index,
                   "kind": "working", "weight_kg": weight, "reps": reps, "effort": None, "notes": "", "created_at": day.isoformat()+"T08:10:00Z"})


def ready(client):
    """由用户接口明确核对本日状态，不让模型填写正常。"""
    state = client.get("/api/training-readiness").json()
    response = client.put("/api/training-readiness", json={"revision": state["revision"], "status": "normal", "context_version": state["current_context_version"]})
    assert response.status_code == 200, response.text


def review(client, sheet, source, **patch):
    """明确报告全部正式组的同器械口径、最低余力、完整性和动作质量。"""
    value = {"revision": (source.get("review") or {}).get("revision", 0), "item_id": "squat", "origin": source["origin"],
             "session_id": source["session_id"], "source_version": source["source_version"],
             "working_set_ids": [row["id"] for row in source["records"] if row["kind"] in ("working", "unknown")],
             "complete": True, "same_setup": True, "weight_basis": "total_including_bar", "equipment_key": "同一深蹲架和杠铃",
             "technique_ok": True, "symptoms": "clear", "minimum_rir": 2}
    value.update(patch)
    return client.put(f"/api/sheets/{sheet['id']}/performance-review", json=value)


def setup_progression(client, db, reps=12, count=2):
    """通过用户 API 建立规则和核对，返回与 Agent 相同的最新评估。"""
    _, sheet = plan_and_sheet(client)
    sheet = fill_sheet(client, sheet)
    history(db, sheet, count=count, reps=reps)
    policy = {"revision": 0, "origin": "local", "rep_min": 8, "rep_max": 12, "increment_kg": 2.5,
              "minimum_rir": 2, "qualifying_sessions": 2, "max_age_days": 30}
    response = client.put(f"/api/sheets/{sheet['id']}/progression/squat", json=policy)
    assert response.status_code == 200, response.text
    ready(client)
    report = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    for source in report["items"][0]["sources"]:
        response = review(client, sheet, source)
        assert response.status_code == 200, response.text
    return sheet, client.get(f"/api/sheets/{sheet['id']}/next-training").json()


def candidate(client, sheet, report, request_id="progression-test-candidate"):
    """只建立候选，不绕过用户确认。"""
    return client.post(f"/api/sheets/{sheet['id']}/next-training/proposal", json={"id": sheet["id"], "mode": report["mode"],
        "revision": sheet["revision"], "assessment_version": report["assessment_version"], "request_id": request_id})


def test_weight_increase_adopt_start_and_followup_use_actuals(client, app):
    """整链保存可执行逐组目标和依据，后续用实际未达标结果而非计划继续加重。"""
    db = app.state.db
    sheet, report = setup_progression(client, db)
    assert report["status"] == "ready"
    item = report["items"][0]
    assert item["decision"] == "increase_weight" and item["qualified_sessions"] == 2
    assert [(t["weight_kg"], t["reps"]) for t in item["next_targets"]] == [(82.5, 8), (82.5, 8)]
    response = candidate(client, sheet, report)
    assert response.status_code == 200, response.text
    proposal = response.json()
    assert len(db.list("sets")) == 4 and db.get("sheets", sheet["id"])["setup"] == sheet["setup"]
    assert candidate(client, sheet, report).json()["id"] == proposal["id"]
    adopted = client.post(f"/api/proposals/{proposal['id']}/confirm", json={"revision": proposal["revision"]})
    assert adopted.status_code == 200, adopted.text
    adopted = adopted.json()
    assert adopted["setup"][0]["weight_kg"] == 82.5
    assert adopted["adjustments"][-1]["progression"]["assessment"]["assessment_version"] == report["assessment_version"]
    assert client.post(f"/api/sheets/{sheet['id']}/ready", json={"revision": adopted["revision"]}).status_code == 200
    session = client.post(f"/api/sheets/{sheet['id']}/start", json={"revision": adopted["revision"]}).json()
    assert session["preparation_adjustments"][-1]["proposal_id"] == proposal["id"]
    assert session["setup"][0]["set_targets"][0]["weight_kg"] == 82.5
    assert client.get(f"/api/sessions/{session['id']}").status_code == 200
    assert len(db.list("sets")) == 4
    for index in (1, 2):
        value = {"item_id": "squat", "set_index": index, "weight_kg": 82.5, "reps": 7, "effort": 9}
        current = db.get("sessions", session["id"])
        proposal_set = client.post(f"/api/sessions/{session['id']}/proposals", json={"revision": current["revision"], "request_id": f"actual-after-progression-{index}", "set": value}).json()
        assert client.post(f"/api/proposals/{proposal_set['id']}/confirm", json={"revision": proposal_set["revision"]}).status_code == 200
    assert client.post(f"/api/sessions/{session['id']}/complete", json={"feedback": "实际只做七次，未达到计划"}).status_code == 200
    new_sheet = client.post("/api/sheets", json={"plan_id": sheet["plan_id"], "request_id": "new-after-feedback"}).json()
    new_report = client.get(f"/api/sheets/{new_sheet['id']}/next-training").json()
    source = new_report["items"][0]["sources"][0]
    assert source["session_id"] == session["id"]
    assert review(client, new_sheet, source, minimum_rir=1).status_code == 200
    new_report = client.get(f"/api/sheets/{new_sheet['id']}/next-training").json()
    assert new_report["items"][0]["decision"] == "repeat"
    assert [t["reps"] for t in new_report["items"][0]["next_targets"]] == [7, 7]


@pytest.mark.parametrize(("reps", "count", "decision", "weight", "next_reps"), [(10, 2, "increase_reps", 80, 11), (12, 1, "repeat", 80, 12)])
def test_progress_requires_real_completed_sessions(client, app, reps, count, decision, weight, next_reps):
    """未达上限先加次数，缺少所需历史不因一次完成就加重。"""
    _, report = setup_progression(client, app.state.db, reps=reps, count=count)
    item = report["items"][0]
    assert item["decision"] == decision
    assert {(t["weight_kg"], t["reps"]) for t in item["next_targets"]} == {(weight, next_reps)}


@pytest.mark.parametrize("change", ["missing_set", "deleted_session", "corrected_set", "review", "readiness", "policy", "body"])
def test_pending_expires_when_dependencies_change(client, app, change):
    """不只训练单版本：来源删除/更正、核对、当前状态、规则和身体限制均使旧候选失效。"""
    db = app.state.db
    sheet, report = setup_progression(client, db)
    proposal = candidate(client, sheet, report).json()
    if change == "missing_set":
        with db.transaction() as conn:
            conn.execute("DELETE FROM entities WHERE kind='sets' AND id='history-0:squat:2'")
    elif change == "deleted_session":
        db.update("sessions", "history-0", deleted_at=now())
    elif change == "corrected_set":
        db.update("sets", "history-0:squat:1", weight_kg=70)
    elif change == "review":
        assert review(client, sheet, report["items"][0]["sources"][0], symptoms="discomfort").status_code == 200
    elif change == "readiness":
        state = client.get("/api/training-readiness").json()
        client.put("/api/training-readiness", json={"revision": state["revision"], "status": "discomfort", "context_version": state["current_context_version"]})
    elif change == "policy":
        policy = report["items"][0]["policy"]
        value = {key: policy[key] for key in ("revision", "origin", "rep_min", "rep_max", "increment_kg", "minimum_rir", "qualifying_sessions", "max_age_days")}
        client.put(f"/api/sheets/{sheet['id']}/progression/squat", json={**value, "increment_kg": 1.25})
    else:
        record = {"kind": "body_status", "event_date": shanghai_today().isoformat(), "use_for_planning": True, "category": "current_limitation",
                  "content": "今天深蹲不适", "valid_until": None, "resolved": False, "source_description": "用户自述"}
        response = client.post("/api/personal-records", json={"request_id": "body-limit-progression", "record": record, "source_text": "今天深蹲不适"})
        assert response.status_code == 200, response.text
    assert proposal_status(db, db.get("proposals", proposal["id"])) == "expired"
    assert client.post(f"/api/proposals/{proposal['id']}/confirm", json={"revision": proposal["revision"]}).status_code == 409
    assert db.get("sheets", sheet["id"])["revision"] == sheet["revision"]


def test_unknown_state_does_not_publish_executable_numbers(client, app):
    """当前未知/不适时保留历史证据，但不对模型输出本次执行参数。"""
    sheet, _ = setup_progression(client, app.state.db)
    state = client.get("/api/training-readiness").json()
    client.put("/api/training-readiness", json={"revision": state["revision"], "status": "unknown", "context_version": state["current_context_version"]})
    report = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert report["status"] == "needs_input" and "next_targets" not in report["items"][0]
    assert candidate(client, sheet, report).status_code == 422


def test_source_review_cannot_omit_failed_work_or_reclassify_warmup(client, app):
    """不能只勾最好的一组来凑达标，热身也不能伪装正式组。"""
    sheet, report = setup_progression(client, app.state.db)
    source = report["items"][0]["sources"][0]
    assert review(client, sheet, source, working_set_ids=[source["records"][0]["id"]]).status_code == 422
    assert review(client, sheet, source, minimum_rir=None).status_code == 200
    latest = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert latest["status"] == "needs_input"


def test_agent_and_ui_share_assessment_and_user_only_settings(client, app):
    """Agent 不能修改规则/核对状态，只能读取同一结果并提出待确认候选。"""
    sheet, report = setup_progression(client, app.state.db)
    tools = AgentTools(app.state.db, Message(text="按已设规则准备下次", request_id="agent-next-training"), [])
    result = tools.invoke("get_next_training", {"id": sheet["id"]}, "read-next")
    assert result["assessment_version"] == report["assessment_version"]
    assert "propose_next_training" not in READ_TOOLS and "get_next_training" in READ_TOOLS
    assert not any(name in READ_TOOLS for name in ("edit_policy", "edit_review", "edit_readiness"))
    tools.invoke("propose_next_training", {"id": sheet["id"], "revision": sheet["revision"], "assessment_version": result["assessment_version"]}, "propose-next")
    assert tools.cards[-1]["proposal"]["status"] == "pending"


def test_continuous_user_adjustment_preserves_lineage(client, app):
    """用户后续改次数保留原依据和失效链，不让一次修订丢失来源校验。"""
    sheet, report = setup_progression(client, app.state.db)
    prior = candidate(client, sheet, report).json()
    targets = deepcopy(report["items"][0]["next_targets"])
    targets[0]["reps"] = 7
    updated = create_update(app.state.db, TrainingUpdate(target="sheet", id=sheet["id"], revision=sheet["revision"], based_on=prior["id"],
        changes=[{"item_id": "squat", "set_targets": targets}], reason="本人要求第一组先七次"), "user-adjust-next", "第一组改七次")
    assert updated["progression"] == prior["progression"]
    assert app.state.db.get("proposals", prior["id"])["status"] == "superseded"
    app.state.db.update("sets", "history-0:squat:1", reps=10)
    assert proposal_status(app.state.db, updated) == "expired"


@pytest.mark.parametrize("patch", [{"rep_min": True}, {"increment_kg": True}, {"rep_min": 15}, {"minimum_rir": -1}, {"qualifying_sessions": 0}, {"owner_id": "other"}])
def test_rule_validation(client, app, patch):
    """拒绝布尔数值、反序范围、越权字段和无效阈值。"""
    sheet, report = setup_progression(client, app.state.db)
    policy = report["items"][0]["policy"]
    values = {key: policy[key] for key in ("revision", "origin", "rep_min", "rep_max", "increment_kg", "minimum_rir", "qualifying_sessions", "max_age_days")}
    assert client.put(f"/api/sheets/{sheet['id']}/progression/squat", json={**values, **patch}).status_code == 422


def test_adopted_sources_rechecked_at_ready_and_start(client, app):
    """采用后出现不适，原参数仍留档，但不能拿旧状态直接开始。"""
    sheet, report = setup_progression(client, app.state.db)
    proposal = candidate(client, sheet, report).json()
    adopted = client.post(f"/api/proposals/{proposal['id']}/confirm", json={"revision": proposal["revision"]}).json()
    assert client.post(f"/api/sheets/{sheet['id']}/ready", json={"revision": adopted["revision"]}).status_code == 200
    state = client.get("/api/training-readiness").json()
    client.put("/api/training-readiness", json={"revision": state["revision"], "status": "discomfort", "context_version": state["current_context_version"]})
    assert client.post(f"/api/sheets/{sheet['id']}/start", json={"revision": adopted["revision"]}).status_code == 409
    assert app.state.db.list("sessions")[0]["status"] == "completed"
    ready(client)
    assert client.post(f"/api/sheets/{sheet['id']}/start", json={"revision": adopted["revision"]}).status_code == 409
    refreshed = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert refreshed["needs_reconfirmation"] and refreshed["has_changes"]
    refreshed_sheet = {**sheet, "revision": adopted["revision"]}
    newer = candidate(client, refreshed_sheet, refreshed, "refresh-evidence-test").json()
    assert newer["diff"] == []
    final = client.post(f"/api/proposals/{newer['id']}/confirm", json={"revision": newer["revision"]}).json()
    assert len(final["adjustments"]) == 2
    assert client.post(f"/api/sheets/{sheet['id']}/ready", json={"revision": final["revision"]}).status_code == 200
    assert client.post(f"/api/sheets/{sheet['id']}/start", json={"revision": final["revision"]}).status_code == 200


def test_modes_and_cross_equipment_do_not_invent_load(client, app):
    """主动重复/减轻可复用同口径；不同器械核对不能合成加重证据。"""
    sheet, report = setup_progression(client, app.state.db)
    repeat = client.get(f"/api/sheets/{sheet['id']}/next-training?mode=repeat").json()
    lighter = client.get(f"/api/sheets/{sheet['id']}/next-training?mode=lighter").json()
    assert {t["weight_kg"] for t in repeat["items"][0]["next_targets"]} == {80}
    assert {t["weight_kg"] for t in lighter["items"][0]["next_targets"]} == {77.5}
    assert review(client, sheet, report["items"][0]["sources"][1], equipment_key="另一支不同杠铃").status_code == 200
    changed = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert changed["items"][0]["decision"] == "repeat"


def test_missing_work_and_future_data_are_not_success(client, app):
    """漏组不能由自述完整补成实际完成；未来记录不能成为最近基线。"""
    sheet, report = setup_progression(client, app.state.db)
    app.state.db.update("sessions", "history-1", created_at=(shanghai_today()+timedelta(days=2)).isoformat()+"T08:00:00Z")
    report = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert len(report["items"][0]["sources"]) == 1
    assert report["items"][0]["decision"] == "repeat"
    with app.state.db.transaction() as conn:
        conn.execute("DELETE FROM entities WHERE kind='sets' AND id='history-0:squat:2'")
    report = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert review(client, sheet, report["items"][0]["sources"][0]).status_code == 200
    report = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert report["status"] == "needs_input"
    assert any("漏记" in gap for gap in report["items"][0]["gaps"])


def test_imported_unknown_sets_need_explicit_classification(client, app):
    """真实导入接口保留未知组别，只有用户核对后才可作为进阶依据。"""
    sheet, report = setup_progression(client, app.state.db)
    days = [(shanghai_today()-timedelta(days=n)).isoformat() for n in (2, 6)]
    rows = [{"date": day, "exercise": "杠铃深蹲", "weight": 80, "reps": 12, "unit": "kg"} for day in days for _ in range(2)]
    draft = client.post("/api/external-records/preview", json={"source_name": "合成训记.csv", "format": "json", "content": json.dumps(rows)}).json()
    saved = client.post("/api/external-records/confirm", json={"preview_id": draft["preview_id"], "accepted_row_ids": [r["row_id"] for r in draft["rows"]]})
    assert saved.status_code == 200, saved.text
    policy = report["items"][0]["policy"]
    values = {key: policy[key] for key in ("revision", "origin", "rep_min", "rep_max", "increment_kg", "minimum_rir", "qualifying_sessions", "max_age_days")}
    assert client.put(f"/api/sheets/{sheet['id']}/progression/squat", json={**values, "origin": "external"}).status_code == 200
    report = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert report["status"] == "needs_input"
    assert all(r["kind"] == "unknown" for s in report["items"][0]["sources"] for r in s["records"])
    for source in report["items"][0]["sources"]:
        assert review(client, sheet, source).status_code == 200
    report = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert report["items"][0]["decision"] == "increase_weight"
    assert all(row["kind"] == "unknown" for row in app.state.db.list("external_sets"))
    proposal = candidate(client, sheet, report).json()
    source_id = report["items"][0]["sources"][0]["records"][0]["id"]
    response = client.patch(f"/api/external-records/{source_id}", json={"row_id": source_id, "revision": 1, "weight": 70, "reason": "核对后更正"})
    assert response.status_code == 200, response.text
    assert proposal_status(app.state.db, proposal) == "expired"


def test_warmup_drop_preserved_and_reduction_cannot_break_chain(client, app):
    """双进阶只动正式组，减轻后若破坏递减关系就保留缺口而非偷偷改递减组。"""
    sheet, _ = setup_progression(client, app.state.db)
    targets = [{"kind": "warmup", "weight_kg": 20, "reps": 10}, {"kind": "working", "weight_kg": 80, "reps": 8},
               {"kind": "working", "weight_kg": 80, "reps": 8}, {"kind": "drop", "weight_kg": 79, "reps": 10, "drop_parent": 3}]
    rows = [clean_setup(row) for row in sheet["setup"]]
    rows[0].update(sets=4, set_targets=targets)
    updated = client.put(f"/api/sheets/{sheet['id']}", json={"revision": sheet["revision"], "order": sheet["order"], "choices": sheet["choices"], "setup": rows})
    assert updated.status_code == 200, updated.text
    report = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert [row["weight_kg"] for row in report["items"][0]["next_targets"]] == [20, 82.5, 82.5, 79]
    lighter = client.get(f"/api/sheets/{sheet['id']}/next-training?mode=lighter").json()
    assert lighter["status"] == "needs_input"
    assert "next_targets" not in lighter["items"][0]


def test_pending_visible_after_reload_even_if_requested_mode_differs(client, app):
    """Agent/页面创建的候选重新打开仍可处理，不因默认模式不同而丢失采用入口。"""
    sheet, _ = setup_progression(client, app.state.db)
    lighter = client.get(f"/api/sheets/{sheet['id']}/next-training?mode=lighter").json()
    created = candidate(client, sheet, lighter).json()
    reopened = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert reopened["pending"]["id"] == created["id"]
    assert reopened["pending"]["diff"] == created["diff"]
    assert candidate(client, sheet, reopened, "second-candidate-blocked").status_code == 409


def test_missing_rir_stops_model_before_conditional_load_advice(client, app):
    """真实运行器不再让模型在缺口后补‘如果满足就82.5kg’，关闭复查也执行领域约束。"""
    from test_agents import ScriptedProvider, call

    from fitness_agent.agents import FitnessAgent

    sheet, report = setup_progression(client, app.state.db)
    assert review(client, sheet, report["items"][0]["sources"][0], minimum_rir=None).status_code == 200
    provider = ScriptedProvider([call("get_next_training", {"id": sheet["id"]})])
    runner = FitnessAgent(provider, app.state.db, Message(text="根据过去记录准备下次", request_id="missing-rir-guard"), lambda *args: None)
    card = runner.run()
    assert len(provider.seen) == 1
    assert "82.5" not in card["text"] and "RIR" in card["text"]
    assert card["quality"]["status"] == "blocked"
    with pytest.raises(ValueError, match="不能改用通用工具"):
        runner.tools.invoke("propose_training_update", {"target": "sheet", "id": sheet["id"], "revision": sheet["revision"],
            "changes": [{"item_id": "squat", "weight_kg": 82.5}], "reason": "尝试绕过缺口"}, "bypass-missing")


def test_current_session_detail_ignores_ungrouped_legacy_rows(client, app):
    """无方案归属的旧记录不能让开始后的训练详情整个返回500。"""
    sheet, report = setup_progression(client, app.state.db)
    app.state.db.put("sessions", "legacy-ungrouped", {"id": "legacy-ungrouped", "status": "completed", "created_at": "2025-01-01T00:00:00Z"})
    proposal = candidate(client, sheet, report).json()
    saved = client.post(f"/api/proposals/{proposal['id']}/confirm", json={"revision": proposal["revision"]}).json()
    assert client.post(f"/api/sheets/{sheet['id']}/ready", json={"revision": saved["revision"]}).status_code == 200
    session = client.post(f"/api/sheets/{sheet['id']}/start", json={"revision": saved["revision"]}).json()
    detail = client.get(f"/api/sessions/{session['id']}")
    assert detail.status_code == 200, detail.text
    assert len(detail.json()["previous_sets"]) == 2


def test_review_packet_preserves_actuals_and_diff_without_duplicate_snapshots(client, app):
    """缩小的是重复元数据，不能丢来源实际值、核对阈值或候选逐组差异。"""
    from fitness_agent.answer_quality import review_cards

    sheet, report = setup_progression(client, app.state.db)
    proposal = candidate(client, sheet, report).json()
    cards = [{"type": "next_training", "next_training": report}, {"type": "training_update", "proposal": proposal}]
    original = deepcopy(cards)
    projected = review_cards(cards)
    assert projected[1]["proposal"]["diff"] == proposal["diff"]
    assert "after" not in projected[1]["proposal"] and "progression" not in projected[1]["proposal"]
    source = projected[0]["next_training"]["items"][0]["sources"][0]
    assert {r["weight_kg"] for r in source["records"]} == {80}
    assert source["review"]["minimum_rir"] == 2 and source["source_version"]
    assert projected[0]["next_training"]["items"][0]["policy"]["rep_max"] == 12
    assert cards == original
    assert len(json.dumps(projected, ensure_ascii=False)) < len(json.dumps(cards, ensure_ascii=False))*.75
