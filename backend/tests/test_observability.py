"""合成请求覆盖真实调用链、统计分母和客户端重放，HTTP 不离开测试进程。"""
import json
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from test_agents import ScriptedProvider, call
from test_chat_stream_provider import chunk, response
from test_conversation import app, client  # noqa: F401 -- 按正式 API 鉴权与运行图验收

from fitness_agent.chat_provider import ChatProvider
from fitness_agent.config import Settings
from fitness_agent.observability import RunObservation, active_run


def chat_settings():
    """测试提供商采用已知价格，使用假密钥和 HTTPX 模拟传输。"""
    return Settings(_env_file=None, chat_review_enabled=False, chat_model="synthetic-model",
                    chat_api_key="not-a-real-secret", chat_api_base_url="https://models.example",
                    chat_input_per_million=2, chat_output_per_million=8)


def submit(client, identity=None):
    """用同一个编号重放可模拟重复提交。"""
    return client.post("/api/chat", json={"text": "PRIVATE_TEST_INPUT", "request_id": identity or str(uuid4())})


def test_trace_dashboard_uses_http_chunks_settlements_and_idempotent_client_report(client, app, monkeypatch):
    """真实 HTTP 路径、首段正文、用量及前端补报落在同一条可授权查询的链。"""
    captured = []

    def upstream(request):
        """内部推理片段不能当作首字或外发内容，结算值来自模拟用量。"""
        captured.append(request)
        return response([chunk({"reasoning_content": "PRIVATE_THINKING"}), chunk({"content": "PRIVATE_RESPONSE"}),
                         chunk({"content": " 第二段"}), chunk(finish="stop"),
                         chunk(usage={"prompt_tokens": 10, "completion_tokens": 5})])

    app.state.execution_mode = "scripted_offline"
    with httpx.Client(transport=httpx.MockTransport(upstream)) as transport:
        monkeypatch.setattr(app.state, "chat_provider_factory",
                            lambda _s, db, _b: ChatProvider(chat_settings(), db, transport), raising=False)
        identity = str(uuid4())
        sent = submit(client, identity)
        assert sent.status_code == 200
        trace_id = sent.json()["trace_id"]
        assert submit(client, identity).json()["trace_id"] == trace_id
        assert len(captured) == 1
        assert client.get(f"/api/chat/{identity}/stream").status_code == 200
        path = f"/api/observability/turns/{identity}/browser"
        payload = {"trace_id": trace_id, "first_ms": 120, "max_gap_ms": 56}
        assert client.post(path, json=payload).status_code == 204
        assert client.post(path, json={**payload, "first_ms": 500}).status_code == 204
        assert client.post(path, json={**payload, "first_ms": -1}).status_code == 422

    url = f"/api/observability/traces/{trace_id}"
    assert TestClient(app).get(url).status_code == 401
    trace = client.get(url).json()
    assert trace["browser"] == {"first_ms": 120, "max_gap_ms": 56}
    upstream_span = next(row for row in trace["spans"] if row["kind"] == "upstream")
    model_span = next(row for row in trace["spans"] if row["kind"] == "model")
    assert upstream_span["parent_span_id"] == model_span["span_id"]
    assert upstream_span["text"]["count"] == 2
    assert upstream_span["text"]["first_ms"] >= 0
    assert trace["summary"]["status"] == "completed"
    assert trace["summary"]["upstream_requests"] == 1
    assert trace["summary"]["usage"] == {"prompt_tokens": 10, "completion_tokens": 5, "cost": pytest.approx(.00006)}
    assert not any(value in json.dumps(trace) for value in ["PRIVATE_", "not-a-real-secret", "models.example"])
    overview = "/api/observability/summary"
    assert client.get(overview).json()["count"] == 0
    dashboard = client.get(overview, params={"mode": "scripted_offline", "hours": 168, "model": "synthetic-model"}).json()
    assert dashboard["count"] == dashboard["totals"]["upstream_requests"] == 1
    assert dashboard["totals"]["cost_samples"] == int(dashboard["totals"]["cost"] is not None)
    assert dashboard["latency"]["browser_first"] == {"p50": 120, "p95": 120, "count": 1}
    assert dashboard["latency"]["sse_first"]["count"] == 0  # 读取终态重放不会伪造实时推送
    assert client.get(overview, params={"hours": 32}).status_code == 422


@pytest.mark.parametrize(("status", "expected"), [(429, "http_429"), (None, "timeout")])
def test_trace_attributes_upstream_failure_and_retry(client, app, monkeypatch, status, expected):
    """真正失败的位置和重试标识都可查，重复 GET 不会触发模型。"""
    requests = []

    def upstream(request):
        """首轮失败，显式续接走原检查点并获得新 trace。"""
        requests.append(request)
        if len(requests) == 1:
            if status is None:
                raise httpx.ReadTimeout("PRIVATE_PROVIDER_EXCEPTION", request=request)
            return httpx.Response(status, text="PRIVATE_PROVIDER_FAILURE")
        return response([chunk({"content": "回答成功"}), chunk(finish="stop")])

    with httpx.Client(transport=httpx.MockTransport(upstream)) as transport:
        monkeypatch.setattr(app.state, "chat_provider_factory",
                            lambda _s, db, _b: ChatProvider(chat_settings(), db, transport), raising=False)
        sent = submit(client).json()
        trace = client.get(f"/api/observability/traces/{sent['trace_id']}").json()
        assert trace["summary"]["status"] == "failed"
        assert trace["summary"]["upstream_requests"] == trace["summary"]["cost_estimated"] == 1
        assert expected in trace["summary"]["errors"]
        assert next(row for row in trace["spans"] if row["kind"] == "upstream")["error_code"] == expected
        assert "PRIVATE_" not in json.dumps(trace)
        retried = client.post(f"/api/chat/{sent['id']}/retry").json()
        assert retried["trace_id"] != sent["trace_id"]
        latest = client.get(f"/api/observability/turns/{sent['id']}").json()
        assert latest["trace_id"] == retried["trace_id"] and latest["summary"]["status"] == "completed"
        assert client.post(f"/api/chat/{sent['id']}/retry").json()["trace_id"] == retried["trace_id"]
    assert len(requests) == 2
    dashboard = client.get("/api/observability/summary").json()
    assert dashboard["count"] == 2 and dashboard["outcomes"] == {"completed": 1, "failed": 1}
    assert dashboard["attention"][0]["trace_id"] == sent["trace_id"]


def test_trace_links_specialist_and_tool_error_with_review(client, app, monkeypatch):
    """真实图节点跨线程关联同一条链，捕获已处理工具失败和独立审核。"""
    def answer(value):
        """构造走原生模型协议的隔离回复。"""
        return {"role": "assistant", "content": value}

    scripted = ScriptedProvider([call("delegate", {"agent": "history", "task": "PRIVATE_TASK"}),
        call("get_history", {"since": 7}), answer("历史工具执行完毕"), answer("回答"),
        answer(json.dumps({"status": "pass", "issues": []}))])
    scripted.settings.chat_review_enabled = True
    scripted.settings.chat_review_mode = "always"
    scripted.close = lambda: None
    monkeypatch.setattr(app.state, "chat_provider_factory", lambda *_: scripted, raising=False)
    sent = submit(client).json()
    trace = client.get(f"/api/observability/traces/{sent['trace_id']}").json()
    specialist = next(row for row in trace["spans"] if row["name"] == "specialist")
    history = next(row for row in trace["spans"] if row["name"] == "get_history")
    assert history["parent_span_id"] == specialist["span_id"]
    assert history["status"] == "error"
    assert next(row for row in trace["spans"] if row["name"] == "review")["agent"] == "reviewer"
    assert trace["summary"]["upstream_requests"] == 0
    assert "PRIVATE_TASK" not in json.dumps(trace)
    assert app.state.db.cost_history() == []


def test_provider_cache_hit_is_not_an_upstream_request(app):
    """同一 Provider 一次命中缓存，只记命中且费用账本保持一笔。"""
    def upstream(_request):
        """普通非流式返回用于复用相同缓存键。"""
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
            "message": {"content": "缓存"}}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}})

    from time import perf_counter

    with httpx.Client(transport=httpx.MockTransport(upstream)) as transport:
        provider = ChatProvider(chat_settings(), app.state.db, transport)
        messages = [{"role": "user", "content": "相同文本"}]
        provider.complete(messages, [], "same-request")
        run = RunObservation({"id": "cache-probe"}, "synthetic", "local", perf_counter())
        token = active_run.set(run)
        try:
            provider.complete(messages, [], "same-request")
        finally:
            active_run.reset(token)
    result = run.finish("completed")
    assert result["upstream_requests"] == result["settlements"] == 0
    assert result["cache_hits"] == 1
    assert len(app.state.db.cost_history()) == 1


def test_sse_timing_ignores_reconnect_replays_and_tracks_stalls(monkeypatch):
    """用受控时钟复现 3.5 秒断续，终态和重连不产生假间隔。"""
    values = iter([10, 11, 14.5])
    monkeypatch.setattr("fitness_agent.observability.perf_counter", lambda: next(values))
    run = RunObservation({"id": "timing-probe"}, "synthetic", "local", 10)
    run.observe_sse("第一段", 1)
    run.observe_sse("第一段", 1)
    run.observe_sse("第一段加第二段", 2)
    run.observe_sse("第一段", 1)
    run.observe_sse("审阅后定稿", 3, final=True)
    assert run.sse_snapshot() == {"first_ms": 1000, "max_gap_ms": 3500, "count": 2}
