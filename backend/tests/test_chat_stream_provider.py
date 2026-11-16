"""无收费网络请求的流式协议、工具续接、缓存幂等及预算结算验收。"""
import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from fitness_agent.chat_provider import ChatProvider
from fitness_agent.config import Settings
from fitness_agent.db import Database
from fitness_agent.providers import ProviderError


@pytest.fixture
def db(tmp_path):
    """每项测试使用独立 SQLite，费用记录与正式数据隔离。"""
    return Database(tmp_path / "stream.sqlite3")


@pytest.fixture
def provider_factory(db):
    """用真实 HTTPX 流读取测试传输，统一关闭连接且不接触真实密钥。"""
    clients = []

    def make(respond, stream=True):
        """构造价格已明确配置的 DeepSeek 实例，回调属于当前实例。"""
        settings = Settings(_env_file=None, chat_model="deepseek-flash",
                            chat_api_base_url="https://api.deepseek.com", chat_api_key="qa-not-a-key",
                            chat_input_per_million=2, chat_output_per_million=8,
                            chat_thinking=True, chat_max_output_tokens=8192)
        client = httpx.Client(transport=httpx.MockTransport(respond))
        clients.append(client)
        provider = ChatProvider(settings, db, client)
        output = []
        if stream:
            provider.on_text_delta = output.append
        return provider, output

    yield make
    for client in clients:
        client.close()


def chunk(delta=None, finish=None, usage=None):
    """生成带可选结束标记与用量的标准单候选增量。"""
    return {"choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}], "usage": usage}


def event(value):
    """中文以 UTF-8 原文发送，以检验 HTTPX 的逐行解码。"""
    return ("data: " + json.dumps(value, ensure_ascii=False) + "\n\n").encode()


def response(events, done=True):
    """常规 SSE 测试响应；缺少 DONE 时模拟静默断流。"""
    data = b"".join(event(row) for row in events)
    if done:
        data += b"data: [DONE]\n\n"
    return httpx.Response(200, headers={"Content-Type": "text/event-stream; charset=utf-8"}, content=data)


class StreamingBytes(httpx.SyncByteStream):
    """按测试生成器逐段供给字节，不能在回调之前预读完整回答。"""

    def __init__(self, iterator):
        """保留每次请求独立的网络字节迭代器。"""
        self.iterator = iterator

    def __iter__(self):
        """保持中间断连和增量到达顺序。"""
        yield from self.iterator


def usage_of(db):
    """读取唯一一次账目，验证失败也释放预留。"""
    costs = db.cost_history()
    assert len(costs) == 1 and costs[0]["reserved"] == 0
    return json.loads(costs[0]["usage"])


def test_stream_deltas_arrive_before_request_finishes_and_reasoning_stays_private(provider_factory, db):
    """真实流逐段回调正文，内部推理不回调，用量独立尾块也可结算。"""
    output = []

    def bytes_from_service():
        """下一段到达前断言上一段已经显示，不允许先缓冲整条 HTTP 回答。"""
        yield event(chunk({"role": "assistant", "reasoning_content": "内部判断"}))
        yield event(chunk({"content": "先核对"}))
        assert output == ["先核对"]
        second = event(chunk({"content": "训练记录。"}))
        split = second.index("训练".encode()) + 1
        yield second[:split]
        yield second[split:]
        assert output == ["先核对", "训练记录。"]
        yield event(chunk(finish="stop"))
        yield event({"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 50}})
        yield b"data: [DONE]"

    def respond(request):
        """流开关、用量开关及独立服务密钥都必须进入真实 HTTP 请求。"""
        body = json.loads(request.content)
        assert body["stream"] is True and body["stream_options"] == {"include_usage": True}
        assert body["thinking"] == {"type": "enabled"}
        assert body["messages"][0]["reasoning_content"] == ""
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              stream=StreamingBytes(bytes_from_service()))

    provider, output = provider_factory(respond)
    messages = [{"role": "assistant", "content": "旧回答"}, {"role": "user", "content": "查记录"}]
    result = provider.complete(messages, [], "live")
    assert result == {"role": "assistant", "content": "先核对训练记录。", "reasoning_content": "内部判断"}
    assert "reasoning_content" not in messages[0]
    assert usage_of(db)["estimated"] is False
    assert db.budget_summary()["spent"] == pytest.approx(.0006)


def test_tool_calls_are_interleaved_and_reasoning_roundtrips(provider_factory, db):
    """不同 index 的身份、名字和参数分别累积，原始推理随第二轮工具结果续接。"""
    captured = []

    def respond(request):
        """第二轮检查完整参数、工具身份及内部推理，而界面不接收推理。"""
        body = json.loads(request.content)
        captured.append(body)
        if len(captured) == 1:
            return response([
                chunk({"reasoning_content": "私有"}),
                chunk({"tool_calls": [
                    {"index": 0, "id": "call-", "type": "function", "function": {"name": "get_", "arguments": '{"id":'}},
                    {"index": 1, "id": "call-b", "type": "function", "function": {"name": "get_jobs", "arguments": "{"}},
                ]}),
                chunk({"reasoning_content": "工具续接", "tool_calls": [
                    {"index": 1, "function": {"arguments": "}"}},
                    {"index": 0, "id": "a", "function": {"name": "plan", "arguments": '"甲"}'}},
                ]}),
                chunk(finish="tool_calls", usage={"prompt_tokens": 100, "completion_tokens": 50}),
            ])
        assert body["messages"][1]["reasoning_content"] == "私有工具续接"
        assert body["messages"][-1]["tool_call_id"] == "call-b"
        return response([chunk({"content": "已核对"}), chunk(finish="stop")])

    provider, output = provider_factory(respond)
    messages = [{"role": "user", "content": "查看方案和任务"}]
    tools = [{"type": "function", "function": {"name": "get_plan"}}]
    first = provider.complete(messages, tools, "tools")
    assert output == [] and first["content"] == ""
    assert first["tool_calls"] == [
        {"id": "call-a", "type": "function", "function": {"name": "get_plan", "arguments": '{"id":"甲"}'}},
        {"id": "call-b", "type": "function", "function": {"name": "get_jobs", "arguments": "{}"}},
    ]
    messages += [first, {"role": "tool", "tool_call_id": "call-a", "content": "{}"},
                 {"role": "tool", "tool_call_id": "call-b", "content": "[]"}]
    assert provider.complete(messages, [], "tool-answer")["content"] == "已核对"
    assert output == ["已核对"] and len(db.cost_history()) == 2


@pytest.mark.parametrize("first_stream", [True, False])
def test_stream_and_plain_complete_share_cached_answer(provider_factory, db, first_stream):
    """改变展示方式不生成新缓存键，第二次读取不会重新付费。"""
    requests = []

    def respond(request):
        """第一次请求可能普通或流式，两者都保存同样的完整消息。"""
        body = json.loads(request.content)
        requests.append(body)
        if body.get("stream"):
            return response([chunk({"content": "完成回答", "reasoning_content": "内部"}), chunk(finish="stop")])
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "完成回答",
                                                                  "reasoning_content": "内部"}, "finish_reason": "stop"}]})

    provider, output = provider_factory(respond, first_stream)
    first = provider.complete([{"role": "user", "content": "问题"}], [], "cached")
    output.clear()
    provider.on_text_delta = output.append
    assert provider.complete([{"role": "user", "content": "问题"}], [], "cached") == first
    assert output == ["完成回答"] and len(requests) == 1 and len(db.cost_history()) == 1


def test_sse_multiline_comments_and_bom(provider_factory):
    """注释、事件名称和多行 JSON 不影响标准 SSE 内容拼接。"""
    formatted = json.dumps(chunk({"content": "深蹲"}), ensure_ascii=False, indent=2)
    data = "\ufeff: heartbeat\r\nevent: message\r\n" + "".join("data: " + line + "\r\n" for line in formatted.splitlines())
    data += "\r\n: keepalive\r\n" + event(chunk(finish="stop")).decode() + "data: [DONE]\n\n"
    provider, output = provider_factory(lambda request: httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                                                     content=data.encode()))
    assert provider.complete([{"role": "user", "content": "问题"}], [], "multiline")["content"] == "深蹲"
    assert output == ["深蹲"]


@pytest.mark.parametrize("end", ["eof", "missing-finish", "length", "content_filter"])
def test_incomplete_stream_is_not_cached_and_settles_once(provider_factory, db, end):
    """断流或截断保留已经发出的正文，但不能标记完整、写缓存或自动再次收费。"""
    requests = []

    def respond(request):
        """模拟不同终止异常，length 仍能从尾块结算准确用量。"""
        requests.append(request)
        events = [chunk({"content": "未完成"})]
        if end != "missing-finish":
            events.append(chunk(finish="stop" if end == "eof" else end,
                                usage={"prompt_tokens": 100, "completion_tokens": 50}))
        return response(events, done=end != "eof")

    provider, output = provider_factory(respond)
    with pytest.raises(ProviderError):
        provider.complete([{"role": "user", "content": "问题"}], [], "incomplete")
    assert output == ["未完成"] and len(requests) == 1
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM cache WHERE key LIKE 'chat-tools-v1:%'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM cache WHERE key LIKE 'chat-truncated:%'").fetchone()[0] == (end == "length")
    usage = usage_of(db)
    assert usage["estimated"] is (end == "missing-finish")
    if end != "missing-finish":
        assert db.budget_summary()["spent"] == pytest.approx(.0006)


def test_network_disconnect_is_private_and_conservatively_billed(provider_factory, db):
    """已开始生成后网络错误只结算一次，异常中的授权信息不返回界面。"""
    def bytes_from_service():
        """生成一段后模拟读取超时。"""
        yield event(chunk({"content": "已生成"}))
        raise httpx.ReadTimeout("Bearer secret-from-service")

    provider, output = provider_factory(lambda request: httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                                                     stream=StreamingBytes(bytes_from_service())))
    with pytest.raises(ProviderError, match="超时") as error:
        provider.complete([{"role": "user", "content": "问题"}], [], "disconnect")
    assert "secret" not in str(error.value) and output == ["已生成"]
    assert usage_of(db)["estimated"] is True and db.budget_summary()["spent"] > 0


def test_http_error_does_not_expose_response_body(provider_factory, db):
    """上游错误正文与密钥隐藏，HTTP 状态可以帮助排查权限问题。"""
    provider, output = provider_factory(lambda request: httpx.Response(401, text="secret service credentials"))
    with pytest.raises(ProviderError, match="HTTP 401") as error:
        provider.complete([{"role": "user", "content": "问题"}], [], "http-error")
    assert "secret" not in str(error.value) and output == []
    assert usage_of(db)["estimated"] is True


@pytest.mark.parametrize("delta", [
    {"content": ["invalid"]}, {"reasoning_content": {"invalid": True}},
    {"tool_calls": [{"index": True}]}, {"tool_calls": [{"index": 8}]},
    {"tool_calls": [{"index": 0, "id": "a", "type": "function", "function": {"name": "x", "arguments": {}}}]},
    {"tool_calls": [{"index": 0, "id": "a", "function": {"name": "x", "arguments": "{}"}}]},
])
def test_invalid_delta_never_enters_cache(provider_factory, db, delta):
    """错误文本、工具索引和参数不能成为可执行的完整消息。"""
    provider, _ = provider_factory(lambda request: response([chunk(delta), chunk(finish="stop")]))
    with pytest.raises(ProviderError):
        provider.complete([{"role": "user", "content": "问题"}], [], "invalid")
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM cache").fetchone()[0] == 0
    assert usage_of(db)["estimated"] is True


def test_stream_without_usage_keeps_conservative_estimate(provider_factory, db):
    """兼容缺少尾块用量的服务，成功时也不能把估计冒充账单。"""
    provider, _ = provider_factory(lambda request: response([chunk({"content": "完整"}), chunk(finish="stop")]))
    assert provider.complete([{"role": "user", "content": "问题"}], [], "no-usage")["content"] == "完整"
    assert usage_of(db)["estimated"] is True and db.budget_summary()["spent"] > .06


def test_budget_refusal_does_not_start_request(provider_factory, db):
    """预算不足时不启动收费连接，也不产生无法结算的预留记录。"""
    def forbidden(request):
        """任何调用都代表预算检查发生得太晚。"""
        pytest.fail("budget must block HTTP")

    db.monthly_budget = 0
    provider, output = provider_factory(forbidden)
    with pytest.raises(ValueError, match="预算不足"):
        provider.complete([{"role": "user", "content": "问题"}], [], "budget")
    assert output == [] and not db.cost_history()


def test_two_provider_instances_reuse_one_charge_and_keep_callbacks_local(provider_factory, db):
    """同一请求并发只发一次 HTTP，两个实例各自收到正文且不串到别的会话。"""
    requests = []

    def respond(request):
        """缓存锁负责收费幂等，网络端无需自行重试。"""
        requests.append(request)
        return response([chunk({"content": "并发回答"}), chunk(finish="stop")])

    first, left = provider_factory(respond)
    second, right = provider_factory(respond)
    args = ([{"role": "user", "content": "同一问题"}], [], "same-concurrent-key")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda provider: provider.complete(*args), [first, second]))
    assert results[0] == results[1] and left == right == ["并发回答"]
    assert len(requests) == 1 and len(db.cost_history()) == 1
