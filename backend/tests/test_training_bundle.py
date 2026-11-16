"""待确认训练参数与日期、饮食在用户一次采用时保持原子性。"""
import importlib.util
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta

import pytest
from fastapi import HTTPException
from test_training_calendar import TODAY, message
from test_training_calendar import setup as calendar_setup

from fitness_agent import training_calendar as calendar
from fitness_agent.agent_tools import AgentTools
from fitness_agent.config import PROJECT_ROOT
from fitness_agent.context_management import project_turn
from fitness_agent.conversation import Message
from fitness_agent.db import now
from fitness_agent.training_adjustments import TrainingUpdate, create_update

setup = calendar_setup


def parameters(db, identity, request="bundle-parameters", based_on=None):
    """通过现有参数领域服务准备真实差异，不直接伪造候选快照。"""
    sheet = db.get("sheets", identity)
    return create_update(db, TrainingUpdate(target="sheet", id=identity, revision=sheet["revision"], based_on=based_on,
        changes=[{"item_id":"squat", "weight_kg":82.5, "reps":9}], reason="按实际表现调整下次目标",
        fallback="无法保持动作控制时退回80kg；疼痛时停止"), request, "合成参数请求")


def bundle(db, identity, update, *, native=True, swap=True, request="bundle-request", based_on=None):
    """完整走正式读取和准备入口；原话要求明确合并采用。"""
    body = message("把待确认的重量次数一起采用，训练挪到明天并交换饮食目标", request)
    args = {"id":identity, "training_update_id":update["id"], "target_date":TODAY+timedelta(days=1),
        "source_quote":body.text, "reason":"按用户要求一起核对"}
    if native:
        return calendar.prepare_nutrition_move(db, body, {**args, "replace_pending":bool(based_on)})
    query = {key:args[key] for key in ("id", "training_update_id")}
    if swap:
        query["target_date"] = args["target_date"]
    current = calendar.schedule_state(db, query, swap=swap, message=body)
    return calendar.propose_schedule(db, body, {**args, "context_version":current["context_version"], "based_on":based_on}, swap=swap)


@pytest.mark.parametrize("native,swap", [(True,True), (False,True), (False,False)])
def test_single_adoption_commits_parameters_date_and_optional_diet(setup, native, swap):
    """三种工具入口复用同一事务，未确认零实际变更、确认只增一个训练版本。"""
    app, client, identity = setup
    db = app.state.db
    update = parameters(db, identity)
    sheet, days = db.get("sheets", identity), db.list("nutrition_calendar")
    row = bundle(db, identity, update, native=native, swap=swap)
    assert row["preview"]["training_update"]["diff"] == update["diff"]
    assert row["preview"]["training_update"]["fallback"] == update["fallback"]
    assert row["adoption_ready"] and db.get("sheets", identity) == sheet
    assert db.list("nutrition_calendar") == days
    url = f"/api/training-schedule-proposals/{row['id']}/confirm"
    response = client.post(url, json={})
    assert response.status_code == 200, response.text
    saved = db.get("sheets", identity)
    assert saved["setup"][0]["weight_kg"] == 82.5 and saved["setup"][0]["reps"] == 9
    assert saved["scheduled_date"] == (TODAY+timedelta(days=1)).isoformat()
    assert saved["revision"] == sheet["revision"]+1 and saved["status"] == "draft"
    assert saved["adjustments"][-1]["proposal_id"] == update["id"]
    assert db.get("proposals", update["id"])["status"] == "confirmed"
    audit = db.get("training_schedule_revisions", f"{identity}:{saved['revision']}")
    assert audit["training_update_id"] == update["id"]
    assert client.post(url, json={}).json() == response.json()
    assert db.get("sheets", identity) == saved
    if swap:
        assert db.get("nutrition_calendar", TODAY.isoformat())["target"]["carbs"] == 200
    else:
        assert db.list("nutrition_calendar") == days
    assert not db.list("sets") and not db.list("sessions")
    assert client.post(f"/api/sheets/{identity}/start", json={"revision":saved["revision"]}).status_code == 409


@pytest.mark.parametrize("damage", ["replaced", "rejected", "adopted", "head", "payload", "sheet", "diet"])
def test_any_changed_dependency_expires_entire_bundle(setup, damage):
    """参数及原有日期/营养依据任一变化，旧联合候选不能继续采用。"""
    app, client, identity = setup
    db = app.state.db
    update = parameters(db, identity)
    row = bundle(db, identity, update)
    if damage == "replaced":
        parameters(db, identity, "replacement", update["id"])
    elif damage == "rejected":
        assert client.post(f"/api/proposals/{update['id']}/reject", json={"revision":update["revision"]}).status_code == 200
    elif damage == "adopted":
        assert client.post(f"/api/proposals/{update['id']}/confirm", json={"revision":update["revision"]}).status_code == 200
    elif damage == "head":
        db.put("adjustment_heads", "sheet:"+identity, {"id":"missing"})
    elif damage == "payload":
        db.update("proposals", update["id"], fallback="来源内容改变")
    elif damage == "sheet":
        db.update("sheets", identity, revision=99)
    else:
        day = db.get("nutrition_calendar", TODAY.isoformat())
        db.update("nutrition_calendar", day["date"], revision=day["revision"]+1)
    kinds = ("sheets", "proposals", "nutrition_calendar", "nutrition_plans", "training_schedule_revisions")
    before = {kind:db.list(kind) for kind in kinds}
    assert calendar.schedule_proposal(db, row["id"])["status"] == "expired"
    assert client.post(f"/api/training-schedule-proposals/{row['id']}/confirm", json={}).status_code == 409
    assert {kind:db.list(kind) for kind in kinds} == before


def test_failure_after_parameter_application_rolls_back_all_writes(setup, monkeypatch):
    """第二天写入真实失败时，已写参数、候选状态、日期和第一天一起回滚。"""
    app, _, identity = setup
    db = app.state.db
    update = parameters(db, identity)
    row = bundle(db, identity, update)
    kinds = ("sheets", "proposals", "nutrition_calendar", "nutrition_calendar_revisions", "nutrition_plans", "training_schedule_revisions", "training_schedule_proposals")
    before = {kind:db.list(kind) for kind in kinds}
    original = calendar.calendar_write
    def fail_second(conn, db, day, after, reason):
        """确认参数已在当前连接中生效，确保测试覆盖中途回滚。"""
        assert db.read(conn, "proposals", update["id"])["status"] == "confirmed"
        if day == (TODAY+timedelta(days=1)).isoformat():
            raise RuntimeError("second day failed")
        return original(conn, db, day, after, reason)
    monkeypatch.setattr(calendar, "calendar_write", fail_second)
    with pytest.raises(RuntimeError, match="second day"):
        calendar.confirm_schedule(db, row["id"])
    assert {kind:db.list(kind) for kind in kinds} == before


def test_cancel_bundle_does_not_cancel_independent_parameter_candidate(setup):
    """取消联合操作不擅自撤销用户原先准备的参数候选。"""
    app, client, identity = setup
    db = app.state.db
    update = parameters(db, identity)
    row = bundle(db, identity, update)
    assert client.post(f"/api/training-schedule-proposals/{row['id']}/reject", json={}).status_code == 200
    assert db.get("proposals", update["id"]) == update


def test_followup_cannot_silently_drop_attached_parameters(setup):
    """连续改日期时漏传参数引用须拒绝，不能交付看似完整的单边替代。"""
    app, _, identity = setup
    db = app.state.db
    update = parameters(db, identity)
    row = bundle(db, identity, update)
    body = message("改到后天，其他不变", "drop-parameters")
    with pytest.raises(HTTPException, match="training_update_id"):
        calendar.prepare_nutrition_move(db, body, {"id":identity, "target_date":TODAY+timedelta(days=2),
            "source_quote":body.text, "reason":"仅改日期", "replace_pending":True})
    assert calendar.schedule_proposal(db, row["id"])["adoption_ready"]


@pytest.mark.parametrize("damage", ["other_sheet", "session", "unknown"])
def test_wrong_parameter_reference_never_creates_bundle(setup, damage):
    """只接受同一训练单当前参数头，不靠引用编号绕过领域校验。"""
    app, _, identity = setup
    db = app.state.db
    update = parameters(db, identity)
    if damage != "unknown":
        db.update("proposals", update["id"], **({"target_id":"another-sheet"} if damage == "other_sheet" else {"target":"session"}))
    else:
        update["id"] = "unknown"
    before = db.list("training_schedule_proposals")
    with pytest.raises(HTTPException):
        bundle(db, identity, update)
    assert db.list("training_schedule_proposals") == before


def test_concurrent_bundle_confirmations_apply_once(setup):
    """重复并发采用只有一笔版本、参数审计和两天饮食写入。"""
    app, _, identity = setup
    db = app.state.db
    update = parameters(db, identity)
    row = bundle(db, identity, update)
    revision = db.get("sheets", identity)["revision"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _:calendar.confirm_schedule(db, row["id"]), range(2)))
    assert results[0] == results[1]
    sheet = db.get("sheets", identity)
    assert sheet["revision"] == revision+1 and len(sheet["adjustments"]) == 1


def test_tool_shows_one_card_and_history_keeps_only_parameter_locator(setup):
    """本轮合并后只展示联合卡；下轮不重放重量、退阶条件或原话。"""
    app, _, identity = setup
    db = app.state.db
    update = parameters(db, identity)
    body = Message(text=message().text, request_id="bundle-tool", thread_id="calendar-topic")
    tools = AgentTools(db, body, [])
    tools.add_card(update["id"], {"type":"training_update", "proposal":deepcopy(update)})
    result = tools.invoke("prepare_training_nutrition_move", {"id":identity, "training_update_id":update["id"],
        "target_date":(TODAY+timedelta(days=1)).isoformat(), "source_quote":body.text, "reason":"一起采用"}, "bundle-call")
    assert len(tools.cards) == 1 and tools.cards[0]["type"] == "training_schedule"
    assert result["preview"]["training_update"]["diff"] == update["diff"]
    projected = project_turn({"id":"bundle-turn", "text":body.text, "card":{"cards":tools.cards}})
    assert projected["training_proposal_refs"] == [{"id":update["id"], "target":"sheet", "target_id":identity}]
    private = json.dumps(projected["messages"], ensure_ascii=False)
    assert "82.5" not in private and update["fallback"] not in private


@pytest.mark.parametrize("mode", ["full", "progressive"])
def test_graph_handoff_and_followup_preserve_one_complete_bundle(setup, tmp_path, mode):
    """固定响应经过真实协作图、私有历史投影和跨轮续改，最终用户一次采用。"""
    from fitness_agent.agents import FitnessAgent

    spec = importlib.util.spec_from_file_location("bundle_driver", PROJECT_ROOT/"scripts/evaluate_agent.py")
    driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(driver)
    app, client, identity = setup
    db = app.state.db
    update = parameters(db, identity)
    thread = "bundle-graph-"+mode
    db.put("chat_turns", "parameter-source", {"id":"parameter-source", "text":"请调整下次重量次数", "status":"completed",
        "thread_id":thread, "session_id":None, "created_at":now(), "card":{"cards":[{"type":"training_update", "proposal":update}]}})
    prompts = ["把刚才待确认的重量次数一起采用，训练挪到明天并交换两天饮食目标；请先让训练Agent核对，最后只给联合候选，不采用。",
        "把刚才联合候选改到后天，与今天交换饮食；重量次数和退阶条件保持不变，不采用。"]
    rows, counts = [], []
    for index, prompt in enumerate(prompts):
        def prepare(messages, tools, index=index, prompt=prompt):
            """参数编号来自本轮正式交接的当前状态，不在响应中硬编码候选编号。"""
            packet = json.loads(next(row["content"] for row in messages if row["role"] == "user"))
            candidate = next(row for row in packet["current_state"]["proposals"] if row["kind"] == "training_update" and row["status"] == "pending")
            return driver.call("prepare_training_nutrition_move", {"id":candidate["target_id"], "training_update_id":candidate["id"],
                "target_date":(TODAY+timedelta(days=index+1)).isoformat(), "source_quote":prompt, "reason":"合并明确要求", "replace_pending":bool(index)})
        prepare.tool_names = ["prepare_training_nutrition_move"]
        responses = []
        if index == 0:
            responses += [driver.call("delegate", {"agent":"training", "task":"核对待确认训练参数", "context":{"state_keys":["proposals"]}}),
                driver.call("get_training_sheet", {"id":identity}), driver.answer("参数候选待确认，保留退阶条件。")]
        responses += [driver.call("delegate", {"agent":"nutrition", "task":prompt,
            "context":{"state_keys":["proposals", "training_schedule_proposals"]} if index else {"state_keys":["proposals"]}}),
            prepare, driver.answer("联合候选待核对，尚未采用。"), driver.answer("请核对参数、日期与两天饮食的完整联合候选。")]
        provider = driver.ScriptedProvider(responses, tool_mode=mode)
        body = Message(text=prompt, request_id=thread+str(index), thread_id=thread)
        runner = FitnessAgent(provider, db, body, lambda *_:None)
        card = runner.run()
        assert not any(row.get("result", {}).get("error") for row in runner.facts)
        schedule_cards = [row for row in card["cards"] if row.get("training_schedule")]
        assert len(schedule_cards) == 1
        current = schedule_cards[0]["training_schedule"]
        assert current["adoption_ready"] and current["preview"]["training_update"]["id"] == update["id"]
        assert current["preview"]["training_update"]["fallback"] == update["fallback"]
        rows.append(current)
        counts.append(card["agent_usage"])
        db.put("chat_turns", body.request_id, {"id":body.request_id, "text":prompt, "status":"completed", "thread_id":thread,
            "session_id":None, "created_at":now(), "card":card, "model_messages":runner.messages})
    assert rows[1]["based_on"] == rows[0]["id"]
    assert calendar.schedule_proposal(db, rows[0]["id"])["status"] == "superseded"
    assert db.get("sheets", identity)["setup"][0]["weight_kg"] == 80
    assert db.get("nutrition_calendar", TODAY.isoformat())["target"]["carbs"] == 300
    assert client.post(f"/api/training-schedule-proposals/{rows[0]['id']}/confirm", json={}).status_code == 409
    assert client.post(f"/api/training-schedule-proposals/{rows[1]['id']}/confirm", json={}).status_code == 200
    assert db.get("sheets", identity)["scheduled_date"] == (TODAY+timedelta(days=2)).isoformat()
    assert db.get("sheets", identity)["setup"][0]["weight_kg"] == 82.5
    assert db.get("nutrition_calendar", (TODAY+timedelta(days=1)).isoformat())["target"]["carbs"] == 200
    (tmp_path/"bundle-metrics.json").write_text(json.dumps({"mode":mode, "counts":counts,
        "model":"scripted", "cost_cny":0, "content_review":"unverified"}), encoding="utf-8")


@pytest.mark.parametrize("damage", ["none", "answer", "card", "diet", "reference"])
def test_bundle_retains_existing_numeric_answer_gate(setup, damage):
    """合并卡不绕过已有单动作数值核对，篡改展示或失效日期不能被摘要掩盖。"""
    from fitness_agent.answer_quality import candidate_answer_check

    app, _, identity = setup
    db = app.state.db
    sheet = db.get("sheets", identity)
    setup_row = {**sheet["setup"][0], "set_targets":[{"kind":"working", "weight_kg":80, "reps":8} for _ in range(2)]}
    db.update("sheets", identity, setup=[setup_row])
    args = TrainingUpdate(target="sheet", id=identity, revision=sheet["revision"], changes=[{"item_id":"squat",
        "weight_kg":82.5, "reps":9, "set_targets":[{"kind":"working", "weight_kg":82.5, "reps":9} for _ in range(2)]}], reason="调整")
    update = create_update(db, args, "bundle-numeric", "合成请求")
    row = bundle(db, identity, update)
    cards = [{"training_schedule":deepcopy(row)}]
    facts = [{"id":"native-evidence", "tool":"prepare_training_nutrition_move", "result":deepcopy(row)}]
    answer = json.dumps({"status":"pending", "weight_kg":85 if damage == "answer" else 82.5, "sets":2, "reps":9})
    if damage == "card":
        cards[0]["training_schedule"]["preview"]["training_update"]["fallback"] = "伪造条件"
    elif damage == "diet":
        db.update("nutrition_calendar", TODAY.isoformat(), revision=99)
    elif damage == "reference":
        facts[0]["result"]["id"] = "unrelated-bundle"
    checked = candidate_answer_check(db, {"fields":["status", "weight_kg", "sets", "reps"]}, answer, cards, facts)
    if damage == "reference":
        assert checked is None
    else:
        assert checked is not None
        assert checked["candidate_current"] == (damage in {"none", "answer"})
        assert checked["fields"]["weight_kg"]["matched"] == (damage != "answer")


def test_new_actual_record_invalidates_progression_inside_bundle(setup):
    """已有进阶候选绑定真实历史，实际正式组更正后整个联合计划失效。"""
    from fitness_agent.training_progression import assess_next_training, create_next_training

    spec = importlib.util.spec_from_file_location("bundle_progression_driver", PROJECT_ROOT/"scripts/evaluate_agent.py")
    driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(driver)
    app, client, _ = setup
    db = app.state.db
    driver.seed_progression(db)
    identity = "eval-next-sheet"
    db.update("sheets", identity, scheduled_date=TODAY.isoformat())
    assessment = assess_next_training(db, {"id":identity})
    assert assessment["status"] == "ready"
    update = create_next_training(db, {"id":identity, "revision":assessment["sheet_revision"],
        "assessment_version":assessment["assessment_version"]}, "progression-bundle", "按历史准备下次")
    row = bundle(db, identity, update)
    actual = db.list("sets")[0]
    db.update("sets", actual["id"], reps=1)
    assert calendar.schedule_proposal(db, row["id"])["status"] == "expired"
    assert client.post(f"/api/training-schedule-proposals/{row['id']}/confirm", json={}).status_code == 409
    assert db.get("sheets", identity)["setup"][0]["weight_kg"] == 75
