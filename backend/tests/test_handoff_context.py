"""显式委派上下文：真正模型输入、稳定引用、来源失效、历史投影和检查点边界。"""
import json
from copy import deepcopy

import pytest
from pydantic import ValidationError
from test_agents import ScriptedProvider, call, run
from test_agents import app as conversation_app

from fitness_agent.agents import DELEGATE_SPEC
from fitness_agent.handoff_context import HandoffSelection, delegation_spec, fact_references, select_handoff
from fitness_agent.memory import revoke_memory
from fitness_agent.providers import ProviderError

app = conversation_app
ANSWER = {"role": "assistant", "content": "已据任务所选资料回答，缺项仍需核对。"}


def memory(db, identity, content):
    """合成已确认长期原话，具有真实状态及来源字段，不把助手摘要当记忆。"""
    value = {"id": identity, "content": content, "source_quote": content, "scope": "long_term", "expires_on": None,
             "status": "active", "created_at": "2026-01-01", "updated_at": "2026-01-01", "context": None,
             "source": {"role": "user", "request_id": "synthetic-user-memory", "session_id": None, "thread_id": None}}
    db.put("memories", identity, value)
    return value


def fact(identity, tool="get_profile", **result):
    """纯选择层合成包只用于字段保真；真实来源读写另走正式运行图。"""
    return {"id": identity, "tool": tool, "arguments": {}, "result": result}


def test_selection_is_empty_by_default_and_preserves_only_date_timezone():
    """默认不因角色叫训练/身体就复制全部记忆、会话或最近用户上下文。"""
    state = {"current_date": "2026-10-18", "timezone": "Asia/Shanghai", "memories": [{"id": "m", "content": "PRIVATE"}], "session": {"id": "s"}}
    selected = select_handoff({}, state, [fact("f", goal="PRIVATE_GOAL")], ["PRIVATE_HISTORY"])
    assert selected["current_state"] == {"current_date": "2026-10-18", "timezone": "Asia/Shanghai"}
    assert selected["shared_facts"] == selected["recent_user_context"] == []
    assert selected["manifest"]["omitted_fact_ids"] == ["f"] and selected["manifest"]["omitted_memory_ids"] == ["m"]
    assert "PRIVATE" not in json.dumps(selected)


def test_schema_enumerates_real_stable_references_without_copying_private_values():
    """参数枚举随本轮事实增长，引用含工具名，但不会把结果再复制进工具说明。"""
    first = fact("actual-id", goal="PRIVATE_GOAL")
    spec = delegation_spec(DELEGATE_SPEC, [first], {})
    schema = spec["function"]["parameters"]["$defs"]["HandoffSelection"]["properties"]["fact_refs"]
    assert schema["items"]["enum"] == ["f1:get_profile"]
    assert "PRIVATE_GOAL" not in json.dumps(spec)
    empty = delegation_spec(DELEGATE_SPEC, [], {})["function"]["parameters"]["$defs"]["HandoffSelection"]["properties"]["fact_refs"]
    assert empty["maxItems"] == 0 and "enum" not in empty["items"]
    assert "enum" not in DELEGATE_SPEC["function"]["parameters"]["$defs"]["HandoffSelection"]["properties"]["fact_refs"]["items"]
    assert list(fact_references([first, fact("another", "get_memories")])) == ["f1:get_profile", "f2:get_memories"]


def test_same_tool_references_include_query_scope_but_not_result_values():
    """同名两次查询可按字段和日期区分，不要求模型猜哪条引用属于当前任务。"""
    first = fact("goal", goal="PRIVATE_RESULT")
    first["arguments"] = {"fields": ["goal"]}
    second = fact("medical", medical_notes="PRIVATE_OTHER_RESULT")
    second["arguments"] = {"fields": ["medical_notes"]}
    field = delegation_spec(DELEGATE_SPEC, [first, second], {})["function"]["parameters"]["$defs"]["HandoffSelection"]["properties"]["fact_refs"]
    assert '"fields":["goal"]' in field["description"] and '"fields":["medical_notes"]' in field["description"]
    assert "PRIVATE" not in field["description"]


def test_schema_only_offers_existing_state_keys_without_copying_private_values():
    """冻结真实失败：没有sheets和饮食候选时，不能把它们列为本轮可选资料。"""
    state = {"current_date":"2026-10-19", "timezone":"Asia/Shanghai", "sheets":[{"id":"PRIVATE_SHEET"}],
             "training_schedule_proposals":[], "profile":{"medical_notes":"PRIVATE_UNLISTED"}}
    spec = delegation_spec(DELEGATE_SPEC, [], state)
    fields = spec["function"]["parameters"]["$defs"]["HandoffSelection"]["properties"]
    assert fields["state_keys"]["items"]["enum"] == ["sheets", "training_schedule_proposals"]
    assert "PRIVATE" not in json.dumps(spec) and "profile" not in fields["state_keys"]["items"]["enum"]
    assert "nutrition_plan_proposals" not in fields["state_keys"]["items"]["enum"]
    empty = delegation_spec(DELEGATE_SPEC, [], {"current_date":"2026-10-19"})
    assert empty["function"]["parameters"]["$defs"]["HandoffSelection"]["properties"]["state_keys"]["maxItems"] == 0
    assert "enum" not in empty["function"]["parameters"]["$defs"]["HandoffSelection"]["properties"]["state_keys"]["items"]
    assert DELEGATE_SPEC["function"]["parameters"]["$defs"]["HandoffSelection"]["properties"]["state_keys"]["maxItems"] == 8


def test_explicit_fields_are_lossless_ordered_and_dont_modify_original_state():
    """保留选择资料的值、来源和未知，不用助手转述；审计只记编号与指纹。"""
    facts = [fact("one", weight_kg=0), fact("two", medical_notes="PRIVATE_UNRELATED"), fact("three", "get_history", sets=None)]
    state = {"current_date": "2026-10-18", "timezone": "Asia/Shanghai", "session": {"id": "s", "revision": 2},
             "memories": [{"id": "relevant", "content": "本次四十分钟"}, {"id": "private", "content": "PRIVATE_MEMORY"}]}
    original = deepcopy(state)
    result = select_handoff({"fact_refs": ["f3:get_history", "f1:get_profile", "f1:get_profile"],
        "memory_ids": ["relevant"], "state_keys": ["session"], "include_recent_user_context": True}, state, facts, ["一", "二", "三", "四", "五"])
    assert result["shared_facts"] == [facts[0], facts[2]] and result["recent_user_context"] == ["二", "三", "四", "五"]
    assert result["current_state"]["memories"] == [state["memories"][0]]
    assert "PRIVATE" not in json.dumps(result) and len(result["manifest"]["facts"][0]["source_version"]) == 64
    result["current_state"]["session"]["revision"] = 99
    assert state == original


@pytest.mark.parametrize("selection", [{"fact_refs": ["f9:get_profile"]}, {"memory_ids": ["not-visible"]}, {"state_keys": ["session"]}])
def test_missing_reference_rejects_whole_selection_instead_of_falling_back_to_all(selection):
    """不存在的引用不是空数据或共享全部的理由。"""
    with pytest.raises(ValueError):
        select_handoff(selection, {}, [], [])


@pytest.mark.parametrize("selection", [{"include_recent_user_context": "yes"}, {"fact_refs": [True]},
    {"fact_refs": ["x"]*7}, {"state_keys": ["profile"]}, {"all_private_data": True}])
def test_selection_shape_is_strict_at_tool_boundary(selection):
    """模型不能用字符串布尔、额外字段或超长列表扩大上下文。"""
    with pytest.raises(ValidationError):
        HandoffSelection.model_validate(selection)


def test_real_graph_shares_only_chosen_fact_and_memory_and_keeps_current_negation(app):
    """真实委派模型输入收紧，不仅检查独立辅助函数的返回值。"""
    db = app.state.db
    db.put("profile", "me", {"goal": "提高可持续性", "medical_notes": "PRIVATE_MEDICAL_UNRELATED"})
    memory(db, "relevant-memory", "本次最多四十分钟")
    memory(db, "other-memory", "PRIVATE_UNRELATED_MEMORY")
    first = call("get_profile", {"fields": ["goal"]})
    first["tool_calls"].append(call("get_profile", {"fields": ["medical_notes"]}, "second-profile")["tool_calls"][0])

    def choose(messages, tools):
        """主模型根据真正提供的引用，选择目标资料及相关原话。"""
        delegate = next(tool["function"] for tool in tools if tool["function"]["name"] == "delegate")
        assert delegate["parameters"]["$defs"]["HandoffSelection"]["properties"]["fact_refs"]["items"]["enum"] == ["f1:get_profile", "f2:get_profile"]
        state_fields = delegate["parameters"]["$defs"]["HandoffSelection"]["properties"]["state_keys"]
        assert "sheets" not in state_fields["items"].get("enum", [])
        assert "nutrition_plan_proposals" not in state_fields["items"].get("enum", [])
        return call("delegate", {"agent": "training", "task": "仅解释如何按目标组织时间", "context": {
            "fact_refs": ["f1:get_profile"], "memory_ids": ["relevant-memory"]}})

    def child(messages, tools):
        """子角色拿原始所选字段，不继承无关病史、记忆或过去助手推理。"""
        encoded = json.dumps(messages, ensure_ascii=False)
        packet = json.loads(messages[-1]["content"])
        assert "PRIVATE" not in encoded and "本次最多四十分钟" in encoded
        assert "不要开始，也不要记录" in packet["user_request"]
        assert packet["shared_facts"][0]["result"] == {"goal": "提高可持续性"}
        assert packet["recent_user_context"] == []
        return ANSWER

    card, _, _ = run(db, ScriptedProvider([first, choose, child, ANSWER]), "按目标解释时间组织，不要开始，也不要记录")
    audit = card["context_manifest"]["handoffs"][0]
    assert audit["facts"][0]["ref"] == "f1:get_profile" and audit["memories"][0]["id"] == "relevant-memory"
    assert audit["omitted_memory_ids"] == ["other-memory"] and audit["history"] == []
    assert not db.list("sessions") and not db.list("proposals") and card["agent_usage"]["model_calls"] == 4


def test_same_batch_new_fact_cannot_be_shared_before_it_was_offered(app):
    """复制本批查询的新结果不能追认原请求中并未暴露的引用。"""
    first = call("get_profile", {"fields": ["goal"]})
    first["tool_calls"].append(call("delegate", {"agent": "training", "task": "解释目标", "context": {"fact_refs": ["f1:get_profile"]}}, "premature-delegate")["tool_calls"][0])
    card, _, _ = run(app.state.db, ScriptedProvider([first, ANSWER]))
    entry = next(row for row in card["trace"] if row["tool"] == "delegate")
    assert not entry["success"] and "未提供" in entry["error"]
    assert card["agent_usage"]["delegations"] == 0


def test_selected_memory_is_rechecked_after_human_revocation(app):
    """读取本轮状态后用户撤权，委派不能继续复制旧有效记忆。"""
    db = app.state.db
    memory(db, "memory-to-revoke", "本次最多四十分钟")

    def choose(messages, tools):
        """模拟主请求与委派之间的真实人工撤销。"""
        revoke_memory(db, "memory-to-revoke")
        return call("delegate", {"agent": "training", "task": "组织时间", "context": {"memory_ids": ["memory-to-revoke"]}})

    card, _, _ = run(db, ScriptedProvider([choose, ANSWER]))
    assert card["agent_usage"]["delegations"] == 0
    assert "记忆已变化" in next(row for row in card["trace"] if row["tool"] == "delegate")["error"]


def test_selected_profile_fact_is_rechecked_before_handoff(app):
    """已查字段变化时，不把旧结果发给子角色再加警告。"""
    db = app.state.db
    db.put("profile", "me", {"goal": "原目标"})

    def choose(messages, tools):
        """模拟人工在查询之后更正目标。"""
        db.update("profile", "me", goal="新目标")
        return call("delegate", {"agent": "training", "task": "解释目标", "context": {"fact_refs": ["f1:get_profile"]}})

    card, _, _ = run(db, ScriptedProvider([call("get_profile", {"fields": ["goal"]}), choose, ANSWER]))
    assert card["agent_usage"]["delegations"] == 0
    assert "个人资料已变化" in next(row for row in card["trace"] if row["tool"] == "delegate")["error"]


def test_selected_training_statistics_are_rechecked_before_handoff(app):
    """训练组更正后，不能把旧窗口统计作为本次共享依据。"""
    from test_longitudinal_context import training

    db = app.state.db
    training(db)

    def choose(messages, tools):
        """模拟统计读取之后对实际组进行更正。"""
        db.update("external_sets", "set-1", weight_kg=50, revision=2)
        return call("delegate", {"agent": "history", "task": "复盘组数", "context": {"fact_refs": ["f1:get_training_summary"]}})

    model = ScriptedProvider([call("get_training_summary", {"start_date": "2025-01-01", "end_date": "2025-01-31"}), choose, ANSWER])
    card, _, _ = run(db, model)
    assert card["agent_usage"]["delegations"] == 0
    assert "训练统计来源已变化" in next(row for row in card["trace"] if row["tool"] == "delegate")["error"]


def test_only_projected_user_history_is_opted_in_without_old_assistant_reasoning(app):
    """开启指代上下文也不复活已收起的个人记录或旧助手推理。"""
    db = app.state.db
    db.put("chat_turns", "private-old", {"id": "private-old", "text": "PRIVATE_OLD_USER", "status": "completed", "created_at": "2026-01-01",
        "model_messages": [{"role": "user", "content": "PRIVATE_OLD_USER"}, call("get_profile", {"fields": ["medical_notes"]}),
            {"role": "tool", "tool_call_id": "call-1", "content": '{"medical_notes":"PRIVATE_OLD_FACT"}'},
            {"role": "assistant", "content": "PRIVATE_OLD_ANALYSIS", "reasoning_content": "PRIVATE_THOUGHT"}]})

    def child(messages, tools):
        """只见来源定位说明，确需原事实时仍须按当前权限重查。"""
        packet = json.loads(messages[-1]["content"])
        assert len(packet["recent_user_context"]) == 1
        assert "PRIVATE" not in json.dumps(packet) and "historical_turn_id" in packet["recent_user_context"][0]
        return ANSWER

    card, _, _ = run(db, ScriptedProvider([call("delegate", {"agent": "body", "task": "核对上文指向", "context": {"include_recent_user_context": True}}), child, ANSWER]))
    assert card["context_manifest"]["handoffs"][0]["history"][0]["id"] == "private-old"


def test_checkpoint_keeps_chosen_packet_without_repeating_delegation(app):
    """子角色中断后回交错误，主角色网络中断可恢复同一选择清单。"""
    db = app.state.db
    db.put("profile", "me", {"goal": "可持续"})

    def fail(messages, tools):
        """模拟主角色回交阶段供应商中断。"""
        raise ProviderError("合成续接中断")

    model = ScriptedProvider([call("get_profile", {"fields": ["goal"]}),
        call("delegate", {"agent": "training", "task": "解释目标", "context": {"fact_refs": ["f1:get_profile"]}}), ANSWER, fail])
    with pytest.raises(ProviderError):
        run(db, model, request_id="selected-context-resume")
    card, _, _ = run(db, ScriptedProvider([ANSWER]), request_id="selected-context-resume")
    assert card["agent_usage"]["delegations"] == 1 and len(card["context_manifest"]["handoffs"]) == 1
    assert card["context_manifest"]["handoffs"][0]["facts"][0]["ref"] == "f1:get_profile"


def test_runtime_trimmed_history_is_not_reintroduced_by_explicit_history_flag(app, monkeypatch):
    """允许指代上下文也只能共享当前仍保留的投影轮次，不复活已移出的历史。"""
    from fitness_agent.agent_runtime import AgentRuntime
    from fitness_agent.context_management import estimate_tokens

    db = app.state.db
    db.put("chat_turns", "old-to-trim", {"id": "old-to-trim", "text": "OLD_TRIMMED_USER", "status": "completed",
        "created_at": "2026-01-01", "card": {"type": "answer", "text": "旧说明"}})
    original = AgentRuntime.trim_history

    def force_real_trim(self, state, frame, tools):
        """只在测试中制造输入超界，仍调用正式完整轮次裁剪，并在模型请求前恢复额度。"""
        original(self, state, frame, tools)
        if self.runner.calls and frame.get("history_groups"):
            settings = self.runner.provider.settings
            budget = settings.chat_context_budget_tokens
            try:
                settings.chat_context_budget_tokens = estimate_tokens(frame["messages"], tools)+settings.chat_max_output_tokens-1
                original(self, state, frame, tools)
            finally:
                settings.chat_context_budget_tokens = budget

    def child(messages, tools):
        """旧原话在父角色已移出，子角色也必须看不到。"""
        packet = json.loads(messages[-1]["content"])
        assert packet["recent_user_context"] == [] and "OLD_TRIMMED_USER" not in json.dumps(packet)
        return ANSWER

    monkeypatch.setattr(AgentRuntime, "trim_history", force_real_trim)
    model = ScriptedProvider([call("get_profile", {"fields": ["goal"]}),
        call("delegate", {"agent": "training", "task": "只回答当前问题", "context": {"include_recent_user_context": True}}), child, ANSWER])
    card, _, _ = run(db, model)
    assert "old-to-trim" in card["context_manifest"]["runtime_omitted_turn_ids"]
    assert card["context_manifest"]["handoffs"][0]["history"] == []


def test_selected_context_does_not_grant_role_write_tools(app):
    """拿到所选事实不等于获得该角色原本没有的记录或确认权限。"""
    db = app.state.db
    db.put("profile", "me", {"goal": "可持续"})
    model = ScriptedProvider([call("get_profile", {"fields": ["goal"]}),
        call("delegate", {"agent": "knowledge", "task": "解释资料", "context": {"fact_refs": ["f1:get_profile"]}}),
        call("propose_record", {"revision": 1, "weight_kg": 100, "reps": 10, "report_quote": "伪造"}), ANSWER, ANSWER])
    card, _, _ = run(db, model)
    forbidden = next(row for row in card["trace"] if row["tool"] == "propose_record")
    assert not forbidden["success"] and "没有此工具权限" in forbidden["error"]
    assert not db.list("sets") and not db.list("proposals")


def test_developer_evaluation_keeps_negative_overhead_and_detects_dropped_required_source(monkeypatch):
    """评测金标独立于选择器输出，删掉必要来源会失败，不能用空集合自证保真。"""
    import importlib.util

    from fitness_agent.config import PROJECT_ROOT

    spec = importlib.util.spec_from_file_location("handoff_evaluation", PROJECT_ROOT/"scripts/evaluate_handoff_context.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    report = module.evaluate()
    assert all(row["all_gold_checks_passed"] for row in report["cases"])
    assert report["cases"][-1]["handoff_only_reduction_percent"] < 0
    assert report["coordinator_schema_control"]["added_estimate"] > 0
    assert not report["older_source_coverage"]["automatic_includes_required_source"]
    assert report["older_source_coverage"]["selected_includes_required_source"]
    original = module.select_handoff

    def drop_source(*args):
        """模拟选择器退化，验证报告不会仍然宣称所有金标通过。"""
        value = original(*args)
        value["shared_facts"] = []
        return value

    monkeypatch.setattr(module, "select_handoff", drop_source)
    assert not module.evaluate()["cases"][0]["all_gold_checks_passed"]
