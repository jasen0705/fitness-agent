"""Harness 行为验收：重复保护、权限、原生工具配对及检查点恢复。"""
import json

import pytest
from test_agents import ScriptedProvider, call, run
from test_agents import app as conversation_app

from fitness_agent.agent_tools import AgentTools
from fitness_agent.providers import ProviderError

app = conversation_app


def test_repeated_batch_stops_before_execution_and_pairs_every_call(app, monkeypatch):
    """重复调用关闭本帧工具，但同批所有请求仍收到结果，最终模型可以正常续接。"""
    executed = []
    original = AgentTools.invoke

    def record(self, name, args, key):
        """记录真实领域执行，避免仅凭提示文字判断阻断成功。"""
        executed.append(name)
        return original(self, name, args, key)

    monkeypatch.setattr(AgentTools, "invoke", record)
    response = call("find_plans", {"query": "深蹲", "limit": 3}, "first")
    for identity in ("second", "third", "fourth"):
        response["tool_calls"] += call("find_plans", {"limit": 3, "query": "深蹲"}, identity)["tool_calls"]
    response["tool_calls"] += call("get_history", call_id="other")["tool_calls"]
    provider = ScriptedProvider([response, {"role": "assistant", "content": "查询已停止，现有资料不足。"}])
    card, steps, _ = run(app.state.db, provider)
    messages, tools = provider.seen[-1]
    results = [m for m in messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in results] == ["first", "second", "third", "fourth", "other"]
    assert executed == ["find_plans", "find_plans"]
    assert all("连续相同" in json.loads(m["content"])["error"] for m in results[2:])
    assert tools == [] and card["agent_usage"]["tool_calls"] == 2
    assert len([row for row in card["trace"] if not row["success"]]) == 3
    assert any(tool == "blocked" for _, tool, _ in steps)
    assert not app.state.db.list("sets")


@pytest.mark.parametrize("calls", [
    [call("find_plans", {"query": query}, str(i)) for i, query in enumerate(("深蹲", "深蹲", "划船"))],
    [call("find_plans", call_id="a"), call("find_plans", call_id="b"),
     call("get_history", call_id="c"), call("find_plans", call_id="d")],
])
def test_changed_query_or_intervening_tool_is_not_a_consecutive_loop(app, calls):
    """不同参数和中间有其他工具的查询保留正常执行能力。"""
    response = calls[0]
    response["tool_calls"] = [row for message in calls for row in message["tool_calls"]]
    provider = ScriptedProvider([response, {"role": "assistant", "content": "已按不同条件查询。"}])
    card, _, _ = run(app.state.db, provider)
    assert card["agent_usage"]["tool_calls"] == len(response["tool_calls"])
    assert all(row["success"] for row in card["trace"])
    assert provider.seen[-1][1]


def test_failed_queries_also_trigger_repeat_protection(app):
    """不存在的实体连续查询仍属于重复尝试，不能只计算成功工具。"""
    provider = ScriptedProvider([call("get_plan", {"id": "missing"}) for _ in range(3)] +
                                [{"role": "assistant", "content": "该方案不存在，查询已停止。"}])
    card, _, _ = run(app.state.db, provider)
    assert card["agent_usage"]["tool_calls"] == 2
    assert "连续相同" in card["trace"][-1]["error"]
    assert not provider.seen[-1][1]


def test_repeat_guard_survives_restart_and_keeps_original_call_number(app):
    """重启从已持久化轨迹判断重复，保护状态落盘后不会恢复工具权限。"""
    def crash(messages, tools):
        """在模型请求中断，保留前面两次查询的检查点。"""
        raise ProviderError("模拟中断")

    first = ScriptedProvider([call("find_plans"), call("find_plans"), crash])
    with pytest.raises(ProviderError):
        run(app.state.db, first, request_id="harness-restart")
    second = ScriptedProvider([call("find_plans"), crash])
    with pytest.raises(ProviderError):
        run(app.state.db, second, request_id="harness-restart")
    assert second.keys[0] == first.keys[-1]
    third = ScriptedProvider([{"role": "assistant", "content": "已保留前两次查询结果。"}])
    card, _, _ = run(app.state.db, third, request_id="harness-restart")
    assert third.keys[0] == second.keys[-1]
    assert third.seen[0][1] == []
    assert card["agent_usage"]["tool_calls"] == 2
    assert "连续相同" in card["trace"][-1]["error"]


def test_child_stop_does_not_disable_coordinator_and_review_still_runs(app):
    """子 Agent 收尾后主 Agent 仍可查询，最终回答仍须通过原有只读复查。"""
    batch = call("find_plans", call_id="a")
    batch["tool_calls"] += call("find_plans", call_id="b")["tool_calls"]
    batch["tool_calls"] += call("find_plans", call_id="c")["tool_calls"]
    provider = ScriptedProvider([
        call("delegate", {"agent": "knowledge", "task": "查询方案"}), batch,
        {"role": "assistant", "content": "重复查询已停止，没有找到方案。"},
        call("get_history"), {"role": "assistant", "content": "资料不足，请补充方案。"},
        {"role": "assistant", "content": '{"status":"pass","issues":[]}'},
    ])
    provider.settings.chat_review_enabled = True
    provider.settings.chat_review_mode = "always"
    card, _, _ = run(app.state.db, provider)
    assert provider.seen[2][1] == [] and provider.seen[3][1]
    assert card["agent_usage"] == {"model_calls": 6, "tool_calls": 3, "delegations": 1}
    assert card["quality"]["status"] == "passed"


def test_invalid_argument_container_can_be_corrected(app):
    """非对象参数本地返回错误，模型修正后仍能正常执行合法查询。"""
    invalid = call("find_plans")
    invalid["tool_calls"][0]["function"]["arguments"] = "[]"
    provider = ScriptedProvider([invalid, call("find_plans"), {"role": "assistant", "content": "已查询。"}])
    card, _, _ = run(app.state.db, provider)
    assert card["agent_usage"]["tool_calls"] == 1
    assert "JSON 对象" in card["trace"][0]["error"]
    assert card["trace"][1]["success"]


def test_repeated_delegation_compares_validated_default_arguments(app):
    """委派省略 reason 或显式传入空值应视为同一次重复任务，第三次不创建子 Agent。"""
    args = {"agent": "knowledge", "task": "核对同一资料"}
    provider = ScriptedProvider([
        call("delegate", args), {"role": "assistant", "content": "资料不足。"},
        call("delegate", {**args, "reason": ""}), {"role": "assistant", "content": "资料不足。"},
        call("delegate", args), {"role": "assistant", "content": "重复委派已停止，请补充资料。"},
    ])
    card, _, _ = run(app.state.db, provider)
    assert card["agent_usage"]["delegations"] == 2
    assert provider.seen[-1][1] == []
    assert "连续相同" in card["trace"][-1]["error"]
