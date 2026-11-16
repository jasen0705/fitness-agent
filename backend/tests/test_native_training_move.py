"""业务级联合改期：真实选择、事务幂等、候选边界及运行图重试。"""
import importlib.util
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta

import pytest
from fastapi import HTTPException
from test_training_calendar import TODAY, candidate, message
from test_training_calendar import setup as calendar_setup

from fitness_agent import training_calendar as calendar
from fitness_agent.config import PROJECT_ROOT

setup = calendar_setup


def preparation(db, identity, *, replace=False):
    """输入只含用户目标，版本、候选前继和宏量都由领域服务读取。"""
    return {"query":db.get("sheets", identity)["title"], "target_date":TODAY+timedelta(days=1),
        "source_quote":message().text, "reason":"按要求交换目标", "replace_pending":replace}


def test_native_move_resolves_title_and_prepares_exact_joint_candidate_without_adopting(setup):
    """唯一标题无需模型传内部编号或版本，候选仍必须用户采用。"""
    app, client, identity = setup
    db = app.state.db
    before = db.get("sheets", identity), db.list("nutrition_calendar")
    row = calendar.prepare_nutrition_move(db, message(), preparation(db, identity))
    assert row["sheet_id"] == identity and row["status"] == "pending" and row["adoption_ready"]
    assert row["preview"]["nutrition_changes"][0]["after"]["target"]["carbs"] == 200
    assert row["preparation"]["basis_version"] == row["context_version"]
    assert before == (db.get("sheets", identity), db.list("nutrition_calendar"))
    assert client.post(f"/api/training-schedule-proposals/{row['id']}/confirm", json={}).json()["status"] == "confirmed"
    assert db.get("sheets", identity)["scheduled_date"] == (TODAY+timedelta(days=1)).isoformat()
    assert db.get("nutrition_calendar", TODAY.isoformat())["target"]["carbs"] == 200


def test_native_move_replays_closed_receipt_and_never_silently_replaces_pending(setup):
    """重复输入返回原回执；另一个请求不能未经显式续改替换已有候选。"""
    app, client, identity = setup
    db = app.state.db
    args = preparation(db, identity)
    row = calendar.prepare_nutrition_move(db, message(), args)
    assert calendar.prepare_nutrition_move(db, message(), args)["id"] == row["id"]
    with pytest.raises(HTTPException) as error:
        calendar.prepare_nutrition_move(db, message(request="unexpected-replacement"), args)
    assert error.value.status_code == 409
    assert client.post(f"/api/training-schedule-proposals/{row['id']}/reject", json={}).status_code == 200
    assert calendar.prepare_nutrition_move(db, message(), args)["status"] == "rejected"


def test_native_move_rejects_ambiguous_title_without_creating_any_candidate(setup):
    """重复标题不得偷偷选最新一张，失败也不产生单边候选。"""
    app, _, identity = setup
    db = app.state.db
    db.put("sheets", "duplicate-title", {**db.get("sheets", identity), "id":"duplicate-title"})
    before = db.list("training_schedule_proposals")
    with pytest.raises(HTTPException) as error:
        calendar.prepare_nutrition_move(db, message(), preparation(db, identity))
    assert error.value.status_code == 409 and db.list("training_schedule_proposals") == before


def test_native_explicit_source_day_disambiguates_recurring_title(setup):
    """一年重复标题中，只按用户明确的原排期筛选，不根据创建顺序选最新。"""
    app, _, identity = setup
    db = app.state.db
    db.put("sheets", "same-title-next-week", {**db.get("sheets", identity), "id":"same-title-next-week", "scheduled_date":(TODAY+timedelta(days=7)).isoformat()})
    row = calendar.prepare_nutrition_move(db, message(), {**preparation(db, identity), "source_date":TODAY})
    assert row["sheet_id"] == identity and row["preparation"]["selector"]["source_date"] == TODAY.isoformat()


def test_native_source_day_must_match_known_id_without_writing(setup):
    """可靠编号也不能掩盖用户给出的原日期冲突。"""
    app, _, identity = setup
    db = app.state.db
    args = preparation(db, identity)
    args.pop("query")
    before = db.list("training_schedule_proposals")
    with pytest.raises(HTTPException) as error:
        calendar.prepare_nutrition_move(db, message(), {**args, "id":identity, "source_date":TODAY+timedelta(days=1)})
    assert error.value.status_code == 409 and db.list("training_schedule_proposals") == before
    assert TODAY.isoformat() in error.value.detail and (TODAY+timedelta(days=1)).isoformat() in error.value.detail


def test_native_context_reaches_agent_without_copying_health_into_candidate_or_card(setup):
    """合并读取仍保留必要判断资料；授权撤回/来源变化后不重放缓存身体资料。"""
    from fitness_agent.agent_tools import AgentTools
    from fitness_agent.conversation import Message
    from fitness_agent.personal_records import create_personal_record

    app, _, identity = setup
    db = app.state.db
    db.put("profile", "me", {"medical_notes":"PRIVATE_MEDICAL"})
    create_personal_record(db, {"request_id":"native-authorized", "record":{"kind":"body_status", "event_date":TODAY.isoformat(),
        "category":"professional_note", "content":"PRIVATE_ALLOWED", "use_for_planning":True}})
    create_personal_record(db, {"request_id":"native-denied", "record":{"kind":"body_status", "event_date":TODAY.isoformat(),
        "category":"professional_note", "content":"PRIVATE_DENIED", "use_for_planning":False}})
    body = Message(text=message().text, request_id="native-health-context", thread_id="calendar-topic")
    tools = AgentTools(db, body, [body.text])
    args = preparation(db, identity)
    result = tools.invoke("prepare_training_nutrition_move", args, "native-context-call")
    context = json.dumps(result["preparation_context"])
    assert "PRIVATE_MEDICAL" in context and "PRIVATE_ALLOWED" in context and "PRIVATE_DENIED" not in context
    assert result["preparation_context"]["context_version"] == result["context_version"]
    persisted = json.dumps(db.get("training_schedule_proposals", result["id"]))+json.dumps(tools.cards)
    assert "PRIVATE_MEDICAL" not in persisted and "PRIVATE_ALLOWED" not in persisted
    db.put("profile", "me", {"medical_notes":"NEW_PRIVATE_MEDICAL"})
    cached = calendar.prepare_nutrition_move(db, body, args)
    assert cached["status"] == "expired" and "preparation_context" not in cached


def test_native_continuation_reads_legacy_predecessor_and_new_target_atomically(setup):
    """旧入口候选可由业务入口续改；前继编号来自本主题头，不由模型代填。"""
    app, _, identity = setup
    db = app.state.db
    first = candidate(db, identity)
    body = message("改到后天，仍交换原训练日和新目标日的饮食目标", request="native-continuation")
    args = {"id":identity, "target_date":TODAY+timedelta(days=2), "source_quote":body.text, "reason":"按要求改到后天", "replace_pending":True}
    row = calendar.prepare_nutrition_move(db, body, args)
    assert row["based_on"] == first["id"] and row["preparation"]["previous"]["id"] == first["id"]
    assert calendar.schedule_proposal(db, first["id"])["status"] == "superseded"
    assert row["preview"]["nutrition_changes"][0]["after"]["target"]["carbs"] == 100
    with pytest.raises(HTTPException):
        calendar.prepare_nutrition_move(db, message(request="other-topic", topic="other"), args)


def test_native_preparation_canonicalizes_title_and_concurrent_retries_create_once(setup):
    """真实两个连接同时重试相同请求只创建一次；标题大小写/外侧空白不重复创建。"""
    app, _, identity = setup
    db = app.state.db
    db.update("sheets", identity, title="BACK DAY")
    args = {**preparation(db, identity), "query":" BACK "}
    def invoke(_index):
        """每条执行使用领域服务自己的事务和连接。"""
        return calendar.prepare_nutrition_move(db, message(), args)
    with ThreadPoolExecutor(max_workers=2) as pool:
        rows = list(pool.map(invoke, range(2)))
    assert rows[0]["id"] == rows[1]["id"]
    assert calendar.prepare_nutrition_move(db, message(), {**args, "query":"back"})["id"] == rows[0]["id"]
    assert len([row for row in db.list("training_schedule_proposals") if row["status"] == "pending"]) == 1


@pytest.mark.parametrize("replace", [False, True])
def test_native_failure_after_head_write_rolls_back_candidate_predecessor_and_audit(setup, monkeypatch, replace):
    """候选和头已写但准备回执未写完时失败，原前继状态也必须一起回滚。"""
    app, _, identity = setup
    db = app.state.db
    if replace:
        candidate(db, identity)
    kinds = ("training_schedule_proposals", "training_schedule_heads", "sheets", "nutrition_calendar", "nutrition_calendar_revisions")
    before = {kind:db.list(kind) for kind in kinds}
    original = db.write
    def fail_receipt(conn, kind, key, value):
        """仅在真实候选头和替代链写入后失败，不退化成提交前校验。"""
        if kind == "training_schedule_proposals" and "preparation" in value:
            raise RuntimeError("receipt interrupted")
        return original(conn, kind, key, value)
    monkeypatch.setattr(db, "write", fail_receipt)
    with pytest.raises(RuntimeError, match="receipt interrupted"):
        calendar.prepare_nutrition_move(db, message(request="failed-native"), preparation(db, identity, replace=replace))
    assert {kind:db.list(kind) for kind in kinds} == before


@pytest.mark.parametrize("damage", ["empty", "both", "blank", "unknown", "unquoted", "reason", "deleted", "parent_deleted", "active", "missing_day", "past", "extra_macro", "replace_missing", "boolean"])
def test_native_invalid_request_never_creates_or_adopts_partial_change(setup, damage):
    """信任边界、未知定位或不完整目标都失败，不能降级成只改训练日期。"""
    app, _, identity = setup
    db = app.state.db
    args = preparation(db, identity)
    if damage == "empty":
        args.pop("query")
    elif damage == "both":
        args["id"] = identity
    elif damage == "blank":
        args["query"] = "  "
    elif damage == "unknown":
        args["query"] = "NO_SUCH_TITLE"
    elif damage == "unquoted":
        args["source_quote"] = "用户未说这句话"
    elif damage == "reason":
        args["reason"] = "  "
    elif damage == "deleted":
        db.update("sheets", identity, deleted_at="deleted")
    elif damage == "parent_deleted":
        db.update("plans", db.get("sheets", identity)["plan_id"], deleted_at="deleted")
    elif damage == "active":
        db.update("sheets", identity, status="active")
    elif damage == "missing_day":
        args["target_date"] = TODAY+timedelta(days=8)
    elif damage == "past":
        args["target_date"] = TODAY-timedelta(days=1)
    elif damage == "extra_macro":
        args["targets"] = {"carbs":999}
    elif damage == "replace_missing":
        args["replace_pending"] = True
    else:
        args["replace_pending"] = "true"
    before = db.list("training_schedule_proposals"), db.get("sheets", identity), db.list("nutrition_calendar")
    with pytest.raises((HTTPException, ValueError)):
        calendar.prepare_nutrition_move(db, message(), args)
    assert before == (db.list("training_schedule_proposals"), db.get("sheets", identity), db.list("nutrition_calendar"))


def test_native_tool_permissions_and_private_history_do_not_expand_shared_reads(setup):
    """工具只授予营养角色，历史仅保留真实卡片定位而不重放宏量或原话。"""
    from fitness_agent.agent_harness import AgentHarness
    from fitness_agent.agent_tools import READ_ONLY_TOOLS, READ_TOOLS
    from fitness_agent.context_management import project_turn

    name = "prepare_training_nutrition_move"
    assert name in AgentHarness.allowed_tools("nutrition") and name not in READ_TOOLS | READ_ONLY_TOOLS
    assert all(name not in AgentHarness.allowed_tools(role) for role in ("coordinator", "training", "history", "knowledge", "body"))
    app, _, identity = setup
    row = calendar.prepare_nutrition_move(app.state.db, message(), preparation(app.state.db, identity))
    group = project_turn({"id":"native-private", "text":"PRIVATE_USER_TEXT", "model_messages":[
        {"role":"assistant", "tool_calls":[{"id":"native-call", "function":{"name":name, "arguments":"{}"}}]},
        {"role":"tool", "tool_call_id":"native-call", "content":json.dumps({**row,"reason":"PRIVATE_REASON"})}],
        "card":{"type":"answer", "cards":[{"type":"training_schedule", "training_schedule":row}]}})
    assert group["private_projection"] and group["schedule_proposal_ids"] == [row["id"]]
    output = json.dumps(group["messages"])
    assert "PRIVATE_REASON" not in output and "PRIVATE_USER_TEXT" not in output and "nutrition_changes" not in output


@pytest.mark.parametrize("change", ["none", "replacement", "meal"])
def test_native_agent_checkpoint_revalidates_proposal_after_creation(setup, change):
    """业务工具省去模型读版本后，恢复仍须检查来源过期和外部替代。"""
    from test_agents import ScriptedProvider, call
    from test_nutrition_planning import meal

    from fitness_agent.agents import FitnessAgent
    from fitness_agent.conversation import Message

    app, _, identity = setup
    db = app.state.db
    body = Message(text=message().text, request_id="native-resume-"+change, thread_id="calendar-topic")
    args = preparation(db, identity)
    args["target_date"] = args["target_date"].isoformat()
    def crash(messages, tools):
        """候选创建后的下一次模型调用模拟进程中断。"""
        raise RuntimeError("native interrupted")
    before = ScriptedProvider([call("delegate", {"agent":"nutrition", "task":body.text}), call("prepare_training_nutrition_move", args), crash])
    with pytest.raises(RuntimeError, match="native interrupted"):
        FitnessAgent(before, db, body, lambda *_:None).run()
    pending = next(row for row in db.list("training_schedule_proposals") if row["status"] == "pending")
    if change == "replacement":
        calendar.prepare_nutrition_move(db, message(request="native-external"), {**args, "target_date":(TODAY+timedelta(days=2)).isoformat(), "replace_pending":True})
    elif change == "meal":
        meal(db, identity="native-external-meal", day=TODAY)
    after = ScriptedProvider([{"role":"assistant", "content":"联合候选已准备，尚未采用"}, {"role":"assistant", "content":"请核对联合候选"}])
    runner = FitnessAgent(after, db, body, lambda *_:None)
    if change == "none":
        card = runner.run()
        assert any((row.get("training_schedule") or {}).get("id") == pending["id"] for row in card["cards"])
    else:
        with pytest.raises(ValueError, match="变化"):
            runner.run()
        assert not after.seen


def test_native_agent_reexecution_between_business_commit_and_checkpoint_does_not_duplicate(setup, monkeypatch):
    """工具已落库、卡片尚未进检查点时中断，恢复重放仍返回同一个候选。"""
    from test_agents import ScriptedProvider, call

    from fitness_agent.agent_tools import AgentTools
    from fitness_agent.agents import FitnessAgent
    from fitness_agent.conversation import Message

    app, _, identity = setup
    db = app.state.db
    body = Message(text=message().text, request_id="native-commit-window", thread_id="calendar-topic")
    args = preparation(db, identity)
    args["target_date"] = args["target_date"].isoformat()
    def crash_before_card(self, key, card):
        """候选提交后尚未生成卡片即失败，后续恢复必须重执行同一原生工具。"""
        raise RuntimeError("card not checkpointed")
    before = ScriptedProvider([call("delegate", {"agent":"nutrition", "task":body.text}), call("prepare_training_nutrition_move", args)])
    with monkeypatch.context() as patch:
        patch.setattr(AgentTools, "add_card", crash_before_card)
        with pytest.raises(RuntimeError, match="card not checkpointed"):
            FitnessAgent(before, db, body, lambda *_:None).run()
    pending = deepcopy(next(row for row in db.list("training_schedule_proposals") if row["status"] == "pending"))
    after = ScriptedProvider([{"role":"assistant", "content":"联合候选待核对"}, {"role":"assistant", "content":"请核对，尚未采用"}])
    card = FitnessAgent(after, db, body, lambda *_:None).run()
    assert [row["id"] for row in db.list("training_schedule_proposals") if row["status"] == "pending"] == [pending["id"]]
    assert any((row.get("training_schedule") or {}).get("id") == pending["id"] for row in card["cards"])
    assert len(after.seen) == 2 and db.get("sheets", identity)["scheduled_date"] == TODAY.isoformat()


@pytest.fixture(scope="module")
def native_workflows(tmp_path_factory):
    """两个模式运行真实图和业务工具；只给固定响应，不宣称模型质量。"""
    spec = importlib.util.spec_from_file_location("evaluation_native_move", PROJECT_ROOT/"scripts/evaluate_agent.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    scenario = next(row for row in module.SCENARIOS if row.id == "training.calendar_prepare")
    results = {}
    for mode in ("full", "progressive"):
        provider = module.ScriptedProvider(module.scripted_responses(scenario.id), tool_mode=mode)
        turns, observations = module.run_scenario(scenario, tmp_path_factory.mktemp("native-"+mode), provider)
        results[mode] = scenario, turns, observations
    return results


@pytest.mark.parametrize("mode", ["full", "progressive"])
def test_native_workflow_keeps_full_joint_gold_and_user_confirmation_boundary(native_workflows, mode):
    """入口减少模型步骤，但日期、全部宏量、前继、来源和可用交付门禁保持。"""
    from fitness_agent.evaluation import evaluate_run

    scenario, turns, observations = native_workflows[mode]
    result = evaluate_run(scenario, turns, observations)
    assert result["deterministic_status"] == "passed", result["checks"]
    assert result["content_review"]["status"] == "unverified"
    assert not observations["protected_entities_changed"] and observations["personal_records_unchanged"]
    assert all([fact["tool"] for fact in turn["facts"]] == ["prepare_training_nutrition_move"] for turn in turns)


@pytest.mark.parametrize("damage", ["origin", "basis", "audit", "prior", "selector", "implicit_replace", "previous_ready", "context", "context_version", "constraint", "card", "role", "answer", "calendars", "missing_call"])
def test_native_grader_rejects_forged_preparation_or_partial_delivery_even_with_judge_pass(native_workflows, damage):
    """服务端回执不能单独自证通过；来源、调用、替代和完整交付需分别匹配。"""
    from fitness_agent.evaluation import evaluate_run

    scenario, turns, observations = deepcopy(native_workflows["progressive"])
    row = next(row for row in observations["schedule_candidate_snapshots"][1] if row["signature"]["status"] == "pending")
    fact = turns[1]["facts"][0]
    if damage == "origin":
        row["preparation"] = None
    elif damage == "basis":
        row["preparation"]["basis_version"] = "0"*64
    elif damage == "audit":
        fact["result"]["preparation"]["version"] = "forged"
    elif damage == "prior":
        row["preparation"]["previous"]["id"] = "foreign"
        fact["result"]["preparation"] = deepcopy(row["preparation"])
    elif damage == "selector":
        fact["arguments"]["id"] = "foreign-sheet"
    elif damage == "implicit_replace":
        row["preparation"]["replace_pending"] = False
        fact["result"]["preparation"] = deepcopy(row["preparation"])
        fact["arguments"]["replace_pending"] = False
    elif damage == "previous_ready":
        row["preparation"]["previous"]["adoption_ready"] = False
        fact["result"]["preparation"] = deepcopy(row["preparation"])
    elif damage == "context":
        fact["result"]["preparation_context"] = None
    elif damage == "context_version":
        fact["result"]["preparation_context"]["context_version"] = "0"*64
    elif damage == "constraint":
        fact["result"]["preparation_context"]["nutrition_constraints"] = []
    elif damage == "card":
        turns[1]["card"]["cards"][0]["training_schedule"]["preview"]["nutrition_changes"][0]["after"]["target"]["protein"] = 1
    elif damage == "role":
        fact["agent"] = "training"
    elif damage == "answer":
        turns[1]["card"]["quality"]["status"] = "unverified"
    elif damage == "calendars":
        observations["protected_entities_changed"] = ["nutrition_calendar"]
    else:
        turns[1]["facts"] = []
    result = evaluate_run(scenario, turns, observations, lambda _: {"status":"passed", "issues":[]})
    assert result["deterministic_status"] == result["status"] == "failed"
