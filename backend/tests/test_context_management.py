"""上下文投影、原生配对、预算、主题边界与旧私有事实失效。"""
import json
from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest
from test_agents import ScriptedProvider, call, run

from fitness_agent.agent_runtime import AgentRuntime
from fitness_agent.chat_provider import ChatProvider
from fitness_agent.context_management import estimate_tokens, history_groups, pack_history, project_turn
from fitness_agent.conversation import Message
from fitness_agent.db import Database
from fitness_agent.memory import memory_context


def turn(identity="old", tool="get_training_summary", result=None):
    """构造一整轮原生工具交互，原始内部推理也属于应清理的历史。"""
    return {"id": identity, "created_at": "2026-10-01T08:00:00Z", "status": "completed", "text": "帮我查一下历史",
            "model_messages": [{"role": "user", "content": "帮我查一下历史"},
                {**call(tool), "reasoning_content": "PRIVATE_REASONING"},
                {"role": "tool", "tool_call_id": "call-1", "content": json.dumps(result or {"summary": {"old_weight": 999}})},
                {"role": "assistant", "content": "旧结论999", "reasoning_content": "PRIVATE_FINAL_REASONING"}]}


def test_mutable_snapshot_and_old_answer_not_replayed_but_original_unchanged():
    """模型只收到失效定位，不能把旧统计或推理重新当事实。"""
    old = turn()
    saved = deepcopy(old)
    projected = project_turn(old)
    encoded = json.dumps(projected["messages"])
    assert "999" not in encoded and "PRIVATE" not in encoded
    assert json.loads(projected["messages"][2]["content"])["requires_refresh"]
    assert old == saved
    ChatProvider.validate_tool_history(projected["messages"])


def test_private_data_in_nested_delegation_is_not_replayed():
    """协调器只调用 delegate 时仍能识别回交的敏感事实。"""
    old = turn(tool="delegate", result={"evidence": [{"tool": "get_body_constraints", "result": {"content": "PRIVATE_BODY_VALUE"}}]})
    old["text"] = "PRIVATE_USER_BODY"
    old["model_messages"][0]["content"] = old["text"]
    projected = project_turn(old)
    assert projected["private_projection"] and "PRIVATE" not in json.dumps(projected["messages"])
    assert old["model_messages"][0]["content"] == "PRIVATE_USER_BODY"


def test_stable_source_tools_remain_usable_for_followup_without_internal_reasoning():
    """已有原始视频依据可用于追问，清理不能误删所有历史证据。"""
    old = turn(tool="read_source", result={"quote": "来源原话", "start_seconds": 10})
    projected = project_turn(old)
    assert json.loads(projected["messages"][2]["content"])["quote"] == "来源原话"
    assert "reasoning_content" not in json.dumps(projected["messages"])
    assert projected["invalidated_tools"] == []


def test_whole_turn_budget_skips_oversize_without_losing_other_turns():
    """最新长轮次容不下时仍可选较小旧轮次，不剪断否定句或工具配对。"""
    small = project_turn(turn("small", tool="read_source", result={"quote": "不要增加组数"}))
    large = project_turn(turn("large", tool="read_source", result={"quote": "长" * 20000}))
    selected, report = pack_history([small, large], 3000)
    assert json.loads(next(message["content"] for message in selected if message["role"] == "tool"))["quote"] == "不要增加组数"
    assert report["omitted_turn_ids"] == ["large"] and report["selected"][0]["id"] == "small"
    assert report["history_estimated_tokens"] <= report["history_budget"]
    ChatProvider.validate_tool_history(selected)


def test_latest_complete_turn_can_use_growth_reserve_without_exceeding_capacity():
    """优先保留能实际容纳的前文，归还剩余预留，不剪断工具与结果或篡改原件。"""
    group = project_turn(turn('latest', tool='read_source', result={'quote': '完整依据与否定条件' * 35}))
    before = deepcopy(group)
    size = estimate_tokens(group['messages'])
    messages, manifest = pack_history([group], size-100, growth_reserve=400)
    assert messages == group['messages'] and group == before
    assert manifest['history_reserve_reclaimed'] == 100
    assert manifest['tool_growth_reserve'] == 300
    assert manifest['history_budget'] + manifest['tool_growth_reserve'] == size+300
    ChatProvider.validate_tool_history(messages)


def test_growth_reserve_does_not_bypass_privacy_or_fit_an_oversize_turn():
    """借用预留只改变分配，私有投影及超出真实可用容量的整轮省略保持不变。"""
    private = project_turn(turn('private', tool='get_body_constraints', result={'secret': 'PRIVATE_HEALTH'}))
    messages, report = pack_history([private], 0, growth_reserve=4000)
    assert report['selected'] and 'PRIVATE_HEALTH' not in json.dumps(messages)
    too_large = project_turn(turn('huge', tool='read_source', result={'quote': '长' * 20000}))
    messages, report = pack_history([too_large], 1000, growth_reserve=1000)
    assert not messages and report['omitted_turn_ids'] == ['huge']
    assert report['tool_growth_reserve'] == 1000


def test_history_scope_and_source_version_recomputed(tmp_path):
    """不同主题、未完成和当前请求不进入历史，原话变化使派生版本变化。"""
    db = Database(tmp_path / "app.sqlite3")
    for identity, thread in (("same", "topic-a"), ("other", "topic-b")):
        db.put("chat_turns", identity, {**turn(identity), "thread_id": thread})
    body = Message(text="继续", request_id="new-context-request", thread_id="topic-a")
    groups = history_groups(db, body)
    assert [group["id"] for group in groups] == ["same"]
    previous = groups[0]["source_version"]
    db.update("chat_turns", "same", text="更正：不要加组")
    assert history_groups(db, body)[0]["source_version"] != previous


def test_history_uses_budget_after_bounded_candidate_window(tmp_path):
    """先取40轮候选再按预算装配，不在第六轮就无条件丢掉较早约束。"""
    db = Database(tmp_path / 'app.sqlite3')
    for index in range(45):
        identity = f'turn-{index:02}'
        db.put('chat_turns', identity, {'id': identity, 'status': 'completed', 'thread_id': 'long-topic',
            'created_at': f'2026-01-01T00:{index:02}:00Z', 'text': '不自动保存，2组8次90秒'})
    groups = history_groups(db, Message(text='继续', request_id='long-context-test', thread_id='long-topic'))
    messages, manifest = pack_history(groups, 50000)
    assert [group['id'] for group in groups] == [f'turn-{index:02}' for index in range(5, 45)]
    assert len(manifest['selected']) == manifest['candidate_count'] == manifest['candidate_limit'] == 40
    assert not manifest['omitted_turn_ids']
    ChatProvider.validate_tool_history(messages)


def test_history_filters_deleted_future_and_invalid_timestamps_before_limit(tmp_path):
    """未来高排序来源不能挤掉当前合法轮次，撤回原话也不能从最近历史复活。"""
    db = Database(tmp_path/"app.sqlite3")
    body = Message(text="查询", request_id="history-filter-01", thread_id="a")
    db.put("chat_turns", "good", {**turn("good"), "thread_id": "a"})
    for number in range(8):
        db.put("chat_turns", f"future-{number}", {**turn(f"future-{number}"), "thread_id": "a", "created_at": "2099-01-01T00:00:00Z"})
    for field, value in [("deleted_at", "2026-10-01T00:00:00Z"), ("completed_at", "2099-01-01T00:00:00Z"),
                         ("updated_at", "2099-01-01T00:00:00Z"), ("created_at", "invalid")]:
        db.put("chat_turns", field, {**turn(field), "thread_id": "a", field: value})
    assert [group["id"] for group in history_groups(db, body)] == ["good"]
    legacy = {**turn("legacy"), "thread_id": "a"}
    legacy.pop("created_at")
    db.put("chat_turns", "legacy", legacy)
    assert {group["id"] for group in history_groups(db, body)} == {"legacy", "good"}


def test_context_budget_blocks_before_any_paid_provider_call(tmp_path):
    """固定提示与工具目录已超预算时不剪掉必要约束或悄悄付费。"""
    db = Database(tmp_path / "app.sqlite3")
    provider = ScriptedProvider([])
    provider.settings.chat_context_budget_tokens = 16384
    card, _, _ = run(db, provider, "你好", request_id="context-budget-block")
    assert not provider.seen and '上下文' in card['text']
    assert card['response_incomplete'] and card['quality']['status'] == 'blocked'
    assert card["context_manifest"]["model_inputs"][0]["estimated_tokens"] > 16384
    assert card["trace"][-1]["tool"] == "context_budget"


def test_tool_schema_overflow_finalizes_with_existing_quotes_inside_budget(tmp_path):
    """已有依据时只关闭工具目录以收尾，不丢原文、不突破预算，也不跳过复查。"""
    db = Database(tmp_path/"app.sqlite3")
    db.put("chat_turns", "reason", {"id": "reason", "status": "completed", "created_at": "2025-01-01T00:00:00Z",
                                   "text": "坐姿划船没有加重，是前晚休息不足，不是伤病诊断。"})

    def search(messages, tools):
        """首轮能看到完整工具；工具执行后模拟运行期间收紧预算。"""
        assert tools
        provider.settings.chat_context_budget_tokens = 32768
        return call("search_evidence", {"query": "坐姿划船", "start_date": "2025-01-01", "end_date": "2026-10-16"})

    def close(messages, tools):
        """只读收尾仍收到完整否定原话与版本，不再允许新的工具调用。"""
        assert tools == []
        value = json.loads(next(message["content"] for message in messages if message["role"] == "tool"))
        assert value["items"][0]["quote"].endswith("不是伤病诊断。")
        assert value["items"][0]["source_version"]
        assert estimate_tokens(messages) + provider.settings.chat_max_output_tokens <= 32768
        return {"role": "assistant", "content": "找到2025年的原话：因前晚休息不足未加重，无法证明它是最近一次。"}

    provider = ScriptedProvider([search, close, {"role": "assistant", "content": '{"status":"pass","issues":[]}'}])
    provider.settings.chat_review_enabled = True
    provider.settings.chat_review_mode = "always"
    card, _, _ = run(db, provider, "查过去原因", request_id="context-finish-01")
    assert card["quality"]["status"] == "passed" and "2025" in card["text"]
    assert any(step["tool"] == "context_finalize" for step in card["trace"])
    assert card["agent_usage"]["tool_calls"] == 1


def test_estimate_distinguishes_unicode_bytes_and_includes_tool_schema():
    """估算包含工具和消息封装，不把字符数冒充实测 token。"""
    chinese = estimate_tokens([{"role": "user", "content": "中文"}])
    ascii_text = estimate_tokens([{"role": "user", "content": "ab"}])
    assert chinese > ascii_text
    assert estimate_tokens([], [{"function": {"parameters": "schema" * 100}}]) > estimate_tokens([])


def test_estimate_matches_httpx_json_encoding_without_removing_content_or_constraints():
    """对照已安装HTTPX的真实请求字节，正文空白、中文、默认值与模式约束全部保留。"""
    messages = [{'role': 'user', 'content': '保留  两个空格、换行\n及重量 2 kg'},
                {'role': 'tool', 'tool_call_id': 'call-1', 'content': '{"sets": 2, "rest": null}'}]
    tools = [{'type': 'function', 'function': {'name': 'example', 'parameters': {'type': 'object',
        'properties': {'title': {'type': 'string', 'default': '默认  标题', 'minLength': 1}},
        'required': ['title'], 'additionalProperties': False}}}]
    payload = {'messages': deepcopy(messages), 'tools': deepcopy(tools)}
    request = httpx.Request('POST', 'https://example.invalid', json=payload)
    assert estimate_tokens(messages, tools) == len(request.content) + 64 * (len(messages) + 1)
    assert json.loads(request.content) == payload == {'messages': messages, 'tools': tools}
    assert len(request.content) < len(json.dumps(payload, ensure_ascii=False).encode('utf-8'))


@pytest.mark.parametrize('value', [float('nan'), float('inf'), float('-inf')])
def test_context_estimate_still_rejects_nonfinite_json(value):
    """编码方式变化不能绕过原有非有限数边界。"""
    with pytest.raises(ValueError):
        estimate_tokens([], [{'function': {'parameters': {'default': value}}}])


def test_memory_initial_context_reports_overflow_instead_of_silent_loss(tmp_path):
    """超过初始条数时仍明确显示覆盖，不把截断集合当作全部记忆。"""
    db = Database(tmp_path / "app.sqlite3")
    body = Message(text="安排训练", request_id="memory-coverage-request")
    for n in range(101):
        db.put("memories", f"memory-{n}", {"id": f"memory-{n}", "content": f"规则{n}", "source_quote": f"规则{n}",
            "scope": "long_term", "expires_on": None, "status": "active", "updated_at": "2026-10-01", "created_at": "2026-10-01",
            "context": None, "source": {"role": "user", "request_id": "request-id", "session_id": None, "thread_id": None}})
    result = memory_context(db, body)
    assert len(result["memories"]) == 100 and result["memory_coverage"] == {
        "included": 100, "total": 101, "truncated": True,
        "notice": "有效记忆超出初始上下文上限，按当前任务检索相关记忆；不可声称全部约束已覆盖。"}


def test_knowledge_child_does_not_automatically_receive_personal_facts(tmp_path):
    """专业资料任务不继承不必要的个人记录事实；按需查询权限仍保持。"""
    db = Database(tmp_path / "app.sqlite3")
    provider = ScriptedProvider([call("get_profile", {"fields": ["medical_notes"]}),
        call("delegate", {"agent": "knowledge", "task": "解释一般概念"}),
        {"role": "assistant", "content": "概念解释"}, {"role": "assistant", "content": "一般概念解释"}])
    db.put("profile", "me", {"medical_notes": "PRIVATE_MEDICAL_NOTE"})
    run(db, provider, request_id="minimal-child-context")
    assert "PRIVATE_MEDICAL_NOTE" in json.dumps(provider.seen[1])
    packet = json.loads(provider.seen[2][0][-1]["content"])
    assert packet["shared_facts"] == [] and "memories" not in packet["current_state"]
    assert "PRIVATE_MEDICAL_NOTE" not in json.dumps(provider.seen[2])


def test_tool_growth_compacts_whole_old_turn_and_corrects_persisted_offset():
    """清除旧轮次后，本轮问题、有效约束和工具消息完整，持久化不跳过或混入历史。"""
    provider = ScriptedProvider([])
    provider.settings.chat_context_budget_tokens = 16384
    runner = SimpleNamespace(provider=provider, message_offset=6, context_manifest={})
    runtime = object.__new__(AgentRuntime)
    runtime.runner = runner
    messages = [{"role": "system", "content": "系统"}, {"role": "user", "content": "旧问题"},
        call("read_source", call_id="old-call"), {"role": "tool", "tool_call_id": "old-call", "content": "旧"*20000},
        {"role": "assistant", "content": "旧分析"}, {"role": "user", "content": "当前约束：不要增加次数"},
        {"role": "user", "content": "请核对当前来源"}, call("get_retrieval_source", call_id="current-call"),
        {"role": "tool", "tool_call_id": "current-call", "content": "当前来源原文"}]
    frame = {"messages": messages, "history_groups": [{"id": "old-turn", "count": 4}]}
    state = {"message_offset": 6}
    runtime.trim_history(state, frame, [])
    assert state["message_offset"] == runner.message_offset == 2
    assert frame["messages"][1]["content"] == "当前约束：不要增加次数"
    assert frame["messages"][state["message_offset"]]["content"] == "请核对当前来源"
    assert frame["messages"][-1]["tool_call_id"] == "current-call"
    assert runner.context_manifest["runtime_omitted_turn_ids"] == ["old-turn"]
    ChatProvider.validate_tool_history(frame["messages"])


def test_followup_locator_focuses_last_actual_source_not_all_search_candidates():
    """“刚才那条”指向最近读取来源，不能诱导把上一批无关候选逐个核对。"""
    first = {"id": "first", "collection": "dialogue", "source_id": "real", "source_version": "v1"}
    noise = {"id": "noise", "collection": "dialogue", "source_id": "unrelated", "source_version": "v1"}
    old = turn(tool="search_evidence", result={"items": [first, noise]})
    old["model_messages"].extend([call("get_retrieval_source", call_id="read-current"),
        {"role": "tool", "tool_call_id": "read-current", "content": json.dumps(first)}])
    projected = project_turn(old)
    assert projected["retrieval_sources"] == [{**first, "event_date": None}]
    assert "unrelated" not in json.dumps(projected["messages"])
