"""本次训练调整验收：连续修改、实际记录保护、组合与逐组结构、确认并发。"""
from copy import deepcopy

import pytest
from fastapi import HTTPException
from test_conversation import app as conversation_app
from test_conversation import client as conversation_client
from test_conversation import fill_sheet, plan_and_sheet, start_ready

from fitness_agent.agent_tools import AgentTools
from fitness_agent.conversation import Message, refresh_card
from fitness_agent.training_adjustments import TrainingUpdate, create_update, update_context

app = conversation_app
client = conversation_client


def propose(db, value, key="update-test-one", **patch):
    """通过真实领域工具创建候选，仅帮助测试构造合法用户请求。"""
    args = TrainingUpdate(target="sheet" if "title" in value else "session", id=value["id"],
                          revision=value.get("revision", 1), reason="今天减轻疲劳，保留主要动作", **patch)
    return create_update(db, args, key, "今天轻一点")


def back_sheet(client, groups=False):
    """三动作和可选超级组，便于验证保留重量及略过动作的真实执行结果。"""
    ev = lambda value: {"value": value, "kind": "user", "needs_review": False}
    body = {"title": "谭成义背部测试", "items": [{"id": identity, "name": name, "equipment": "绳索",
            "sets": ev(3), "reps": ev(8)} for identity, name in (("pull", "高位下拉"), ("row", "坐姿划船"), ("extra", "直臂下压"))]}
    if groups:
        body["combinations"] = [{"id": "pair", "title": "拉划超级组", "kind": "superset", "item_ids": ["pull", "row"], "evidence": ev("超级组")}]
    plan = client.post("/api/plans", json=body).json()
    sheet = client.post("/api/sheets", json={"plan_id": plan["id"], "request_id": "back-sheet-test"}).json()
    return plan, fill_sheet(client, sheet)


def confirm(client, proposal):
    """使用用户确认专用接口，不绕过版本门禁。"""
    return client.post(f"/api/proposals/{proposal['id']}/confirm", json={"revision": proposal["revision"]})


def test_reduce_volume_keep_load_skip_and_start(client, app):
    """少做组和动作实际进入执行快照，原计划不变且确认前不修改草稿。"""
    plan, sheet = back_sheet(client)
    proposal = propose(app.state.db, sheet, changes=[{"item_id": "row", "sets": 2}], excluded=["extra"])
    assert app.state.db.get("sheets", sheet["id"])["setup"] == sheet["setup"]
    assert {(d["name"], d["label"]) for d in proposal["diff"]} == {("坐姿划船", "组数"), ("直臂下压", "本次执行")}
    response = confirm(client, proposal)
    assert response.status_code == 200, response.text
    edited = response.json()
    assert edited["revision"] == sheet["revision"] + 1
    assert edited["setup"][0]["weight_kg"] == 80 and edited["setup"][0]["sets"] == 3
    assert edited["setup"][1]["sets"] == 2 and edited["setup"][1]["sources"]["sets"] == "suggested"
    assert confirm(client, proposal).json() == edited
    assert len(app.state.db.get("sheets", sheet["id"])["adjustments"]) == 1
    assert client.post(f"/api/sheets/{sheet['id']}/ready", json={"revision": edited["revision"]}).status_code == 200
    session = client.post(f"/api/sheets/{sheet['id']}/start", json={"revision": edited["revision"]}).json()
    assert [r["item_id"] for r in session["setup"]] == ["pull", "row"]
    assert app.state.db.list("sets") == []
    assert client.get(f"/api/plans/{plan['id']}").json() == plan


def test_continuous_correction_supersedes_one_candidate(client, app):
    """第二轮保留前轮减组，只恢复指定动作重量；旧卡和未知候选不能覆盖。"""
    _, sheet = back_sheet(client)
    first = propose(app.state.db, sheet, fallback="出现不适时停止", changes=[{"item_id": "pull", "weight_kg": 60}, {"item_id": "row", "sets": 2}])
    second = propose(app.state.db, sheet, "update-test-two", based_on=first["id"], changes=[{"item_id": "pull", "weight_kg": 80}])
    assert [d["name"] for d in second["diff"]] == ["坐姿划船"]
    continuation = second["continuation"]
    assert continuation["based_on"] == first["id"] and continuation["status_at_edit"] == "pending"
    assert [(row["item_id"], row["field"], row["before"], row["after"]) for row in continuation["diff"]] == [("pull", "weight_kg", 60, 80)]
    assert continuation["fallback_preserved"] and continuation["fallback_before"] == second["fallback"] == "出现不适时停止"
    assert update_context(app.state.db, "sheet", sheet["id"])["pending"]["continuation"] == continuation
    assert app.state.db.get("proposals", first["id"])["status"] == "superseded"
    assert confirm(client, first).status_code == 409
    assert update_context(app.state.db, "sheet", sheet["id"])["pending"]["id"] == second["id"]
    with pytest.raises(HTTPException, match="409"):
        propose(app.state.db, sheet, "missing-latest", changes=[{"item_id": "pull", "sets": 2}])
    assert confirm(client, second).status_code == 200


def test_continuation_exposes_changed_fallback_and_tool_kind_without_applying(client, app):
    """模型读到的是服务端真实基准差异；改了停止条件不能冒充保留，投影不修改候选。"""
    from fitness_agent.answer_quality import review_cards, review_context_guidance

    _, sheet = back_sheet(client)
    first = propose(app.state.db, sheet, changes=[{"item_id": "pull", "weight_kg": 60}], fallback="原停止条件")
    tools = AgentTools(app.state.db, Message(text="在上一候选基础上改为55kg并修改停止条件", request_id="continue-tool-request"), [])
    result = tools.invoke("propose_training_update", {"target": "sheet", "id": sheet["id"], "revision": sheet["revision"],
        "based_on": first["id"], "changes": [{"item_id": "pull", "weight_kg": 55}], "reason": "用户修改候选", "fallback": "新停止条件"}, "continue-tool")
    assert result["kind"] == "training_update" and result["status"] == "pending"
    assert result["continuation"]["fallback_preserved"] is False
    assert result["continuation"]["fallback_before"] == "原停止条件" and result["fallback"] == "新停止条件"
    assert result["diff"][0]["before"] == 80 and result["continuation"]["diff"][0]["before"] == 60
    assert result["continuation"]["diff"][0]["after"] == 55
    saved = deepcopy(app.state.db.get("proposals", result["id"]))
    projected = review_cards(tools.cards)
    assert projected[0]["proposal"]["continuation"] == result["continuation"]
    assert '不能用另一对象的ready否定真实pending' in review_context_guidance({'evidence': [{'tool': 'propose_training_update', 'result': result}]})
    assert app.state.db.get("proposals", result["id"]) == saved
    assert app.state.db.get("sheets", sheet["id"])["setup"] == sheet["setup"] and not app.state.db.list("sets")


def test_summary_distinguishes_sets_from_volume_and_excluded_items(client, app):
    """略过低重量动作只减少12.5%公斤次数，不能用三分之一组数代替。"""
    _, sheet = back_sheet(client)
    raw = app.state.db.get("sheets", sheet["id"])
    for row, weight in zip(raw["setup"], (80, 60, 20), strict=True):
        row["weight_kg"] = weight
    app.state.db.put("sheets", raw["id"], raw)
    candidate = propose(app.state.db, raw, excluded=["extra"])
    summary = candidate["summary"]
    assert summary["before"]["planned_sets_count"] == 9
    assert summary["after"]["planned_sets_count"] == 6
    assert summary["before"]["planned_volume_kg_reps"] == 3840
    assert summary["after"]["planned_volume_kg_reps"] == 3360
    assert summary["changes"]["planned_sets_count"] == {"difference": -3, "percent": -33.3}
    assert summary["changes"]["planned_volume_kg_reps"] == {"difference": -480, "percent": -12.5}
    assert [r["item_id"] for r in summary["after"]["items"]] == ["pull", "row"]
    tools = AgentTools(app.state.db, Message(text="看本次调整", request_id="stats-read"), [])
    assert tools.invoke("get_training_sheet", {"id": raw["id"]}, "read")["pending"]["summary"] == summary


def test_summary_preserves_missing_values_and_selected_alternative(client, app):
    """未填写重量或次数时容量未知，平替只计实际选择的动作及逐组安排。"""
    _, sheet = plan_and_sheet(client)
    candidate = propose(app.state.db, sheet, changes=[{"item_id": "squat", "sets": 1}])
    assert candidate["summary"]["after"]["planned_volume_kg_reps"] is None
    assert candidate["summary"]["changes"]["planned_volume_kg_reps"]["percent"] is None
    edited = confirm(client, candidate).json()
    targets = [{"kind": "warmup", "weight_kg": 20, "reps": 5}, {"kind": "working", "weight_kg": 60, "reps": 8},
               {"kind": "drop", "weight_kg": 57.5, "reps": 6, "drop_parent": 2}]
    candidate = propose(app.state.db, edited, "stats-alternative", choices={"squat": "smith"},
                        changes=[{"item_id": "smith", "set_targets": targets}])
    summary = candidate["summary"]["after"]
    assert summary["planned_sets_count"] == 3
    assert summary["planned_set_kinds"] == {"warmup": 1, "working": 1, "drop": 1, "unknown": 0}
    assert summary["planned_volume_kg_reps"] == 925
    assert [r["item_id"] for r in summary["items"]] == ["smith"]


def test_stale_manual_change_and_cancel_are_honest(client, app):
    """手工编辑让卡片失效，取消及重复取消不修改对象。"""
    _, sheet = back_sheet(client)
    candidate = propose(app.state.db, sheet, changes=[{"item_id": "row", "sets": 2}])
    newer = fill_sheet(client, sheet)
    assert confirm(client, candidate).status_code == 409
    card = {"proposal": candidate}
    refresh_card(app.state.db, card)
    assert card["proposal"]["status"] == "expired"
    pending = propose(app.state.db, newer, "new-after-edit", changes=[{"item_id": "row", "sets": 2}])
    url = f"/api/proposals/{pending['id']}/reject"
    for _ in range(2):
        assert client.post(url, json={"revision": pending["revision"]}).json()["status"] == "rejected"
    assert confirm(client, pending).status_code == 409
    assert app.state.db.get("sheets", newer["id"])["setup"] == newer["setup"]


def test_partial_combination_requires_explicit_dissolve(client, app):
    """不将超级组悄悄变成普通动作，解除关系同时显示在差异卡。"""
    _, sheet = back_sheet(client, groups=True)
    with pytest.raises(HTTPException, match="422"):
        propose(app.state.db, sheet, excluded=["row"])
    candidate = propose(app.state.db, sheet, excluded=["row"], dissolved_group_ids=["pair"])
    assert next(d for d in candidate["diff"] if d["field"] == "dissolved_group_ids")["after"] == ["拉划超级组"]
    edited = confirm(client, candidate).json()
    assert not edited["missing"]
    assert client.post(f"/api/sheets/{sheet['id']}/ready", json={"revision": edited["revision"]}).status_code == 200
    session = client.post(f"/api/sheets/{sheet['id']}/start", json={"revision": edited["revision"]}).json()
    assert not app.state.db.get("session_plans", session["id"])["combinations"]


def test_unknown_duplicate_all_skipped_and_group_rounds_rejected(client, app):
    """本地校验阻止无法执行的动作编号、空训练及不等轮次组合。"""
    _, sheet = back_sheet(client, groups=True)
    for patch in ({"changes": [{"item_id": "unknown", "sets": 1}]},
                  {"changes": [{"item_id": "row", "sets": 1}, {"item_id": "row", "sets": 2}]},
                  {"excluded": sheet["order"]}):
        with pytest.raises(HTTPException, match="422"):
            propose(app.state.db, sheet, **patch)
    candidate = propose(app.state.db, sheet, changes=[{"item_id": "row", "sets": 2}])
    assert any("基础轮次数" in m for m in candidate["missing"])
    edited = confirm(client, candidate).json()
    assert client.post(f"/api/sheets/{sheet['id']}/ready", json={"revision": edited["revision"]}).status_code == 422


def test_warmup_drop_chain_and_rm_preserved(client, app):
    """减组需明确处理整条递减链，不能默认把所有组变成正式组。"""
    _, sheet = plan_and_sheet(client)
    sheet = fill_sheet(client, sheet)
    raw = app.state.db.get("sheets", sheet["id"])
    targets = [{"kind": "warmup", "weight_kg": 40, "reps": 10}, {"kind": "working", "weight_kg": 80, "reps": 8},
               {"kind": "drop", "weight_kg": 77.5, "reps": 8, "drop_parent": 2}]
    raw["setup"][0].update(sets=3, set_targets=targets)
    app.state.db.put("sheets", sheet["id"], raw)
    with pytest.raises(HTTPException, match="422"):
        propose(app.state.db, raw, changes=[{"item_id": "squat", "sets": 2}])
    candidate = propose(app.state.db, raw, changes=[{"item_id": "squat", "sets": 2, "set_targets": targets[:2]}])
    edited = confirm(client, candidate).json()
    assert edited["setup"][0]["prescription"] == "8–12RM"
    assert [t["kind"] for t in edited["setup"][0]["set_targets"]] == ["warmup", "working"]


def test_session_change_only_unfinished_preserves_records_and_sheet(client, app):
    """现场减量不改实际记录或训练前快照，重复确认只增加一次版本。"""
    plan, sheet, session = start_ready(client)
    before_sheet = app.state.db.get("sheets", sheet["id"])
    record = client.post(f"/api/sessions/{session['id']}/proposals", json={"revision": 1, "request_id": "record-before-adjust", "set": {"item_id": "squat", "set_index": 1, "weight_kg": 82.5, "reps": 6}}).json()
    session = confirm(client, record).json()
    actual = deepcopy(app.state.db.list("sets"))
    targets = deepcopy(session["setup"][0]["set_targets"])
    targets[1]["weight_kg"] = 70
    candidate = propose(app.state.db, session, changes=[{"item_id": "squat", "set_targets": targets}])
    changed = confirm(client, candidate)
    assert changed.status_code == 200, changed.text
    assert changed.json()["setup"][0]["set_targets"][1]["weight_kg"] == 70
    assert changed.json()["setup"][0]["rest_seconds"] == session["setup"][0]["rest_seconds"]
    assert confirm(client, candidate).json()["revision"] == 3
    assert app.state.db.list("sets") == actual
    assert app.state.db.get("sheets", sheet["id"]) == before_sheet
    assert app.state.db.get("plans", plan["id"]) == plan
    targets[0]["weight_kg"] = 60
    with pytest.raises(HTTPException, match="422"):
        propose(app.state.db, changed.json(), "rewrite-actual-target", changes=[{"item_id": "squat", "set_targets": targets}])


def test_missing_personal_parameters_remain_missing(client, app):
    """可以先提出减量草稿，但绝不能把未知重量或 RM 自动补成次数。"""
    _, sheet = plan_and_sheet(client)
    candidate = propose(app.state.db, sheet, changes=[{"item_id": "squat", "sets": 1}])
    assert any("重量待填写" in m for m in candidate["missing"])
    edited = confirm(client, candidate).json()
    assert edited["setup"][0]["weight_kg"] is None and edited["setup"][0]["reps"] is None
    assert client.post(f"/api/sheets/{sheet['id']}/ready", json={"revision": edited["revision"]}).status_code == 422


def test_tool_session_binding_and_history_equipment(client, app):
    """普通聊天不能调整别的活动会话，历史不能混器械。"""
    _, _, session = start_ready(client)
    args = {"target": "session", "id": session["id"], "revision": 1, "excluded": [], "changes": [], "reason": "建议"}
    tools = AgentTools(app.state.db, Message(text="今天轻一点", request_id="tool-bind-test"), [])
    with pytest.raises(ValueError, match="绑定"):
        tools.invoke("propose_training_update", args, "binding")
    db = app.state.db
    db.put("sessions", "past", {"id": "past", "status": "completed"})
    db.put("session_plans", "past", {"items": [{"id": "bar", "name": "卧推", "equipment": "杠铃"}, {"id": "smith", "name": "卧推", "equipment": "史密斯"}]})
    for identity in ("bar", "smith"):
        db.put("sets", identity, {"id": identity, "session_id": "past", "item_id": identity, "set_index": 1, "weight_kg": 30, "reps": 8})
    result = tools.invoke("get_history", {"query": "卧推", "equipment": "杠铃"}, "history")
    assert len(result["performances"]) == 1 and result["performances"][0]["equipment"] == "杠铃"
    assert "不能推断" in result["comparability"]


def test_session_standalone_warmup_does_not_block_other_adjustments(client, app):
    """独立热身动作的组别留在执行快照，调整正式动作时不误报缺少正式组。"""
    plan, sheet = back_sheet(client)
    raw = app.state.db.get("sheets", sheet["id"])
    raw["plan"]["items"][0]["stage"] = "warmup"
    app.state.db.put("sheets", sheet["id"], raw)
    assert client.post(f"/api/sheets/{sheet['id']}/ready", json={"revision": sheet["revision"]}).status_code == 200
    session = client.post(f"/api/sheets/{sheet['id']}/start", json={"revision": sheet["revision"]}).json()
    targets = deepcopy(session["setup"][1]["set_targets"][:2])
    candidate = propose(app.state.db, session, changes=[{"item_id": "row", "sets": 2, "set_targets": targets}])
    updated = confirm(client, candidate)
    assert updated.status_code == 200, updated.text
    assert all(t["kind"] == "warmup" for t in updated.json()["setup"][0]["set_targets"])
    assert app.state.db.get("plans", plan["id"]) == plan


def test_structured_targets_counted_and_malformed_draft_rejected(client, app):
    """逐组列表自动计算总组数；显式不一致不能作为待确认草稿保存。"""
    _, sheet = plan_and_sheet(client)
    sheet = fill_sheet(client, sheet)
    targets = [{"kind": "warmup", "weight_kg": 40, "reps": 10}, {"kind": "working", "weight_kg": 80, "reps": 8},
               {"kind": "working", "weight_kg": 80, "reps": 8}]
    with pytest.raises(HTTPException, match="422"):
        propose(app.state.db, sheet, changes=[{"item_id": "squat", "sets": 2, "set_targets": targets}])
    assert not app.state.db.list("proposals")
    candidate = propose(app.state.db, sheet, changes=[{"item_id": "squat", "set_targets": targets}])
    assert candidate["after"]["setup"][0]["sets"] == 3 and not candidate["missing"]
    tools = AgentTools(app.state.db, Message(text="今天轻一点", request_id="bound-request"), [])
    latest = tools.invoke("propose_training_update", {"target": "sheet", "id": sheet["id"], "revision": sheet["revision"],
        "based_on": candidate["id"], "changes": [{"item_id": "squat", "cue_notes": "留余力"}], "reason": "维持重量，保留余力"}, "next-card")
    assert app.state.db.get("proposals", latest["id"])["user_request"] == "今天轻一点"
