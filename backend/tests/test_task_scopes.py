"""任务级工具范围、首轮实际参数、加载越界和检查点恢复。"""
import importlib.util
import json
from copy import deepcopy
from datetime import timedelta

import pytest
from test_agents import ScriptedProvider, call
from test_training_calendar import TODAY, message
from test_training_calendar import setup as calendar_setup

from fitness_agent.agent_harness import AgentHarness, HarnessBlocked
from fitness_agent.agents import Delegation, FitnessAgent
from fitness_agent.config import PROJECT_ROOT
from fitness_agent.conversation import Message

setup = calendar_setup


def request(identity, key):
    """本轮业务字段取自隔离夹具，工具仍校验原话和采用边界。"""
    body = Message(text=message().text, request_id=key, thread_id="calendar-topic")
    args = {"id":identity, "target_date":(TODAY+timedelta(days=1)).isoformat(), "source_quote":body.text, "reason":"联合核对"}
    return body, args


@pytest.mark.parametrize("agent", ["training", "history", "body", "knowledge", "nutrition"])
def test_scope_cannot_expand_role_or_accept_unknown_scope(agent):
    """任务类型不为其他角色提权；一般营养任务仍有原有查询和规划能力。"""
    if agent == "nutrition":
        assert "propose_nutrition_plan" in AgentHarness.frame_tools({"agent":agent})
        scoped = AgentHarness.frame_tools({"agent":agent, "operation":"training_nutrition_move"})
        assert scoped < AgentHarness.allowed_tools(agent)
        assert "prepare_training_nutrition_move" in scoped and "propose_nutrition_plan" not in scoped
    else:
        with pytest.raises(ValueError):
            Delegation(agent=agent, operation="training_nutrition_move", task="联合改期")
        with pytest.raises(HarnessBlocked):
            AgentHarness.frame_tools({"agent":agent, "operation":"training_nutrition_move"})
    with pytest.raises(HarnessBlocked):
        AgentHarness.frame_tools({"agent":agent, "operation":"unknown"})


@pytest.mark.parametrize("mode", ["full", "progressive"])
def test_joint_scope_offers_native_schema_immediately_without_loader(setup, mode):
    """真实图首轮即提供业务参数，模型不需要一次加载调用才能实际准备候选。"""
    app, _, identity = setup
    db = app.state.db
    body, args = request(identity, "scope-first-"+mode)
    def prepare(messages, tools):
        """检查实际送给模型的目录，再执行真实领域工具，不凭固定文本判通过。"""
        names = {row["function"]["name"] for row in tools}
        assert "prepare_training_nutrition_move" in names
        assert not names & {"propose_training_nutrition_move", "get_training_nutrition_move", "propose_nutrition_plan"}
        packet = json.loads(next(row["content"] for row in messages if row["role"] == "user"))
        assert packet["operation"] == "training_nutrition_move"
        return call("prepare_training_nutrition_move", args)
    provider = ScriptedProvider([call("delegate", {"agent":"nutrition", "operation":"training_nutrition_move", "task":body.text}),
        prepare, {"role":"assistant", "content":"联合候选已准备，待本人核对"}, {"role":"assistant", "content":"请核对，尚未采用"}])
    provider.settings.chat_tool_mode = mode
    runner = FitnessAgent(provider, db, body, lambda *_:None)
    card = runner.run()
    assert card["agent_usage"] == {"model_calls":4, "tool_calls":1, "delegations":1}
    row = next(c["training_schedule"] for c in card["cards"] if c.get("training_schedule"))
    assert row["adoption_ready"] and row["swap_nutrition"]
    assert db.get("sheets", identity)["scheduled_date"] == TODAY.isoformat()
    assert card["context_manifest"]["handoffs"][0]["operation"] == "training_nutrition_move"


@pytest.mark.parametrize("mode,bypass", [("full","direct"), ("progressive","direct"), ("progressive","loader")])
def test_scope_rejects_legacy_proposal_and_loader_escape_before_business(setup, mode, bypass):
    """即使模型伪造旧工具调用或扩大加载集合，也不能逃出当前子任务。"""
    app, _, identity = setup
    db = app.state.db
    body, args = request(identity, "scope-escape-"+mode+bypass)
    attempted = call("load_tools", {"names":["propose_training_nutrition_move"]}) if bypass == "loader" else call("propose_training_nutrition_move", {})
    provider = ScriptedProvider([call("delegate", {"agent":"nutrition", "operation":"training_nutrition_move", "task":body.text}),
        attempted, call("prepare_training_nutrition_move", args), {"role":"assistant", "content":"已按允许入口生成候选"}, {"role":"assistant", "content":"待核对"}])
    provider.settings.chat_tool_mode = mode
    runner = FitnessAgent(provider, db, body, lambda *_:None)
    card = runner.run()
    assert any(row.get("success") is False and row["tool"] in {"load_tools", "propose_training_nutrition_move"} for row in runner.trace)
    assert len([row for row in db.list("training_schedule_proposals") if row["status"] == "pending"]) == 1
    assert any(c.get("training_schedule", {}).get("adoption_ready") for c in card["cards"])
    assert not any(f["tool"] == "propose_training_nutrition_move" for f in runner.facts)


def test_checkpoint_retains_scoped_permissions_after_native_commit(setup):
    """中断恢复不恢复为普通营养角色，也不丢预加载集合或重复建候选。"""
    app, _, identity = setup
    db = app.state.db
    body, args = request(identity, "scope-resume")
    def crash(messages, tools):
        """真实候选提交后的下一次模型调用中断。"""
        raise RuntimeError("scope interrupted")
    before = ScriptedProvider([call("delegate", {"agent":"nutrition", "operation":"training_nutrition_move", "task":body.text}),
        call("prepare_training_nutrition_move", args), crash])
    before.settings.chat_tool_mode = "progressive"
    with pytest.raises(RuntimeError, match="scope interrupted"):
        FitnessAgent(before, db, body, lambda *_:None).run()
    after = ScriptedProvider([{"role":"assistant", "content":"联合候选待核对"}, {"role":"assistant", "content":"尚未采用"}])
    after.settings.chat_tool_mode = "progressive"
    card = FitnessAgent(after, db, body, lambda *_:None).run()
    offered = {row["function"]["name"] for row in after.seen[0][1]}
    assert "prepare_training_nutrition_move" in offered and "propose_nutrition_plan" not in offered
    assert len([row for row in db.list("training_schedule_proposals") if row["status"] == "pending"]) == 1
    assert any(c.get("training_schedule") for c in card["cards"])


@pytest.mark.parametrize("mode", ["full", "progressive"])
def test_scoped_task_can_resolve_and_include_existing_training_parameters(setup, mode):
    """保留必要的参数读取，任务范围不能把完整联合要求缩成只改日期。"""
    from test_training_bundle import parameters

    app, _, identity = setup
    db = app.state.db
    update = parameters(db, identity)
    body, args = request(identity, "scope-parameters-"+mode)
    body = body.model_copy(update={"text":"把待确认的重量次数与改到明天、交换两天饮食目标一起准备成候选，不采用"})
    args["source_quote"] = body.text
    def prepare(messages, tools):
        """从真实参数读取结果引用当前候选，不让营养角色重新填写重量次数。"""
        state = json.loads(messages[-1]["content"])
        return call("prepare_training_nutrition_move", {**args, "training_update_id":state["pending"]["id"]})
    responses = [call("delegate", {"agent":"nutrition", "operation":"training_nutrition_move", "task":body.text})]
    if mode == "progressive":
        responses.append(call("load_tools", {"names":["get_training_sheet"]}))
    responses += [call("get_training_sheet", {"id":identity}), prepare,
        {"role":"assistant", "content":"参数、日期与饮食一起待核对"}, {"role":"assistant", "content":"尚未采用"}]
    provider = ScriptedProvider(responses)
    provider.settings.chat_tool_mode = mode
    card = FitnessAgent(provider, db, body, lambda *_:None).run()
    row = next(c["training_schedule"] for c in card["cards"] if c.get("training_schedule"))
    assert row["adoption_ready"] and row["preview"]["training_update"]["id"] == update["id"]
    assert row["preview"]["training_update"]["diff"] == update["diff"]
    assert db.get("proposals", update["id"])["status"] == "pending"


@pytest.fixture(scope="module")
def scoped_workflows(tmp_path_factory):
    """两种模式复用正式评测入口和完整宏量金标，固定响应只验证机制。"""
    spec = importlib.util.spec_from_file_location("task_scope_eval", PROJECT_ROOT/"scripts/evaluate_agent.py")
    driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(driver)
    scenario = next(case for case in driver.SCENARIOS if case.id == "training.calendar_scoped")
    results = {}
    for mode in ("full", "progressive"):
        provider = driver.ScriptedProvider(driver.scripted_responses(scenario.id), tool_mode=mode)
        turns, observed = driver.run_scenario(scenario, tmp_path_factory.mktemp("scope-"+mode), provider)
        results[mode] = scenario, turns, observed
    return results


@pytest.mark.parametrize("mode", ["full", "progressive"])
def test_scoped_workflow_keeps_complete_gold_and_confirmation_boundary(scoped_workflows, mode):
    """缩小目录不缩小任务：两轮日期、全部宏量、前继及交付仍须全部通过。"""
    from fitness_agent.evaluation import evaluate_run

    scenario, turns, observed = scoped_workflows[mode]
    result = evaluate_run(scenario, turns, observed)
    assert result["deterministic_status"] == "passed", result["checks"]
    assert result["content_review"]["status"] == "unverified"
    assert not observed["protected_entities_changed"] and observed["personal_records_unchanged"]


@pytest.mark.parametrize("damage", ["delegate", "manifest", "missing_schema", "extra_schema"])
def test_correct_candidate_cannot_mask_missing_task_scope(scoped_workflows, damage):
    """模型文本或正确候选不能代替真实任务范围和首轮提供参数的证据。"""
    from fitness_agent.evaluation import evaluate_run

    scenario, turns, observed = deepcopy(scoped_workflows["progressive"])
    first = turns[0]
    if damage == "delegate":
        next(row for row in first["steps"] if row["tool"] == "delegate")["args"]["operation"] = "general"
    elif damage == "manifest":
        first["card"]["context_manifest"]["handoffs"][0]["operation"] = "general"
    else:
        schema = next(row for row in first["card"]["context_manifest"]["model_inputs"] if row["agent"] == "nutrition")["tool_names"]
        if damage == "missing_schema":
            schema.remove("prepare_training_nutrition_move")
        else:
            schema.append("propose_nutrition_plan")
    result = evaluate_run(scenario, turns, observed, judge=lambda _: {"status":"passed", "issues":[]})
    assert any(row["id"] == "task_scoped_preload:0" and row["status"] == "failed" for row in result["checks"])
    assert result["deterministic_status"] == "failed"
