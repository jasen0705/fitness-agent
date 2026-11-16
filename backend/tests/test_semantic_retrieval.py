"""隔离合成语料验证真实调用链、费用、授权失效；假向量只验证机制不测模型质量。"""
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from fitness_agent.api import create_app
from fitness_agent.config import Settings
from fitness_agent.db import Database
from fitness_agent.personal_records import create_personal_record
from fitness_agent.providers import ConfigurationError, ProviderError
from fitness_agent.retrieval_provider import RetrievalProvider, service_key, unit_vector
from fitness_agent.semantic_retrieval import (
    IndexRequest,
    eligible_snapshot,
    index_estimate,
    rank_candidates,
    reciprocal_rank_fusion,
    search_hybrid,
    update_consent,
    validate_hybrid_result,
)


def note(db, identity, text, thread="a", day="2026-01-01", **extra):
    """固定的非私人原话，故意让语义同义词不共享中文词项。"""
    db.put("chat_turns", identity, {"id": identity, "status": "completed", "text": text,
           "thread_id": thread, "created_at": day+"T00:00:00Z", **extra})


@pytest.fixture
def harness(tmp_path):
    """原生 HTTP 协议通过 MockTransport，所有收费仅写隔离账本。"""
    settings = Settings(_env_file=None, data_dir=tmp_path, api_base_url="https://vectors.example/v1", api_key="TEST_ONLY_KEY",
                        access_token="test-access", embedding_input_per_million=.5, embedding_dimensions=64,
                        rerank_api_url="https://vectors.example/rerank", rerank_input_per_million=.8)
    db = Database(settings.db_path)
    requests, hooks = [], []

    def transport(request):
        """同义语料返回相同向量，别的语料返回正交向量；不代表真实嵌入质量。"""
        payload = json.loads(request.content)
        requests.append(payload)
        if hooks:
            hooks.pop(0)()
        if request.url.path.endswith("embeddings"):
            vectors = []
            for index, text in enumerate(payload["input"]):
                axis = 0 if any(term in text for term in ("器材拥挤", "设备排队", "器械被占")) else 1
                vectors.append({"index": index, "embedding": [int(n == axis) for n in range(64)]})
            return httpx.Response(200, json={"data": list(reversed(vectors)), "usage": {"total_tokens": 100}})
        count = payload["parameters"]["top_n"]
        return httpx.Response(200, json={"output": {"results": [{"index": index, "relevance_score": 1/(1+index)} for index in range(count)]},
                                         "usage": {"total_tokens": 100}})

    client = httpx.Client(transport=httpx.MockTransport(transport))

    def factory(s, database, **kwargs):
        """复用测试传输，不替换预算、原生响应校验或真实持久化路径。"""
        return RetrievalProvider(s, database, client=client, **kwargs)

    body = SimpleNamespace(thread_id="a", session_id=None)
    args = {"query": "设备排队", "start_date": "2025-01-01", "end_date": "2026-10-16", "collections": ["dialogue"], "limit": 1}
    app = create_app(settings, run_workers=False)
    app.state.retrieval_jobs.provider_factory = factory
    note(db, "target", "器材拥挤所以改成自由重量训练。")
    note(db, "other", "午餐吃了三明治。")
    db.put("chat_threads", "a", {"id": "a", "title": "合成对话"})
    with TestClient(app) as api:
        api.headers["X-Access-Token"] = "test-access"
        yield SimpleNamespace(db=db, settings=settings, body=body, args=args, factory=factory,
                              requests=requests, hooks=hooks, api=api, jobs=app.state.retrieval_jobs)
    client.close()


def enable(h, rerank=True):
    """只有显式用户设置才开启；测试不接触正式数据库。"""
    return update_consent(h.db, h.settings, {"revision": 0, "remote_index": True, "remote_rerank": rerank})


def index(h, identity="index-request-01", **changes):
    """走真实受鉴权 API 创建幂等任务，再同步驱动同一后台工作函数。"""
    request = {"request_id": identity, "thread_id": "a", "evidence": h.args, **changes}
    response = h.api.post("/api/retrieval/jobs", json=request)
    assert response.status_code == 200, response.text
    job = response.json()
    h.jobs._run(job["id"])
    return h.db.get("retrieval_jobs", job["id"])


def test_opt_in_index_hybrid_rerank_and_cache(harness):
    """词法无命中仍可由真实工具链召回同义原话，重复检索不再收费。"""
    h = harness
    first = search_hybrid(h.db, h.body, h.args, h.settings, provider_factory=h.factory)
    assert first["method"] == "lexical_fts5_bm25" and first["items"] == [] and not h.requests
    enable(h)
    incomplete = search_hybrid(h.db, h.body, h.args, h.settings, provider_factory=h.factory)
    assert "不完整" in incomplete["degradation"] and not h.requests
    estimate = h.api.post("/api/retrieval/estimate", json={"request_id": "estimate-01", "thread_id": "a", "evidence": h.args}).json()
    assert estimate["total"] == 2 and estimate["unique_texts_pending"] == 2 and not h.requests
    job = index(h)
    assert job["status"] == "completed" and job["indexed"] == 2 and job["calls"] == 1
    result = search_hybrid(h.db, h.body, h.args, h.settings, provider_factory=h.factory)
    assert result["method"] == "hybrid_rrf60_rerank" and result["items"][0]["source_id"] == "target"
    assert result["usage"]["calls"] == 2 and result["usage"]["cost"] == pytest.approx(.00013)
    count = len(h.requests)
    cached = search_hybrid(h.db, h.body, h.args, h.settings, provider_factory=h.factory)
    assert cached["items"] == result["items"] and cached["usage"] == {"calls": 0, "cost": 0, "cache_hit": True}
    validate_hybrid_result(h.db, h.settings, h.body, h.args, result)
    assert len(h.requests) == count


def test_scope_and_future_are_filtered_before_embedding_and_rerank(harness):
    """域外高相关内容连索引请求都不进入，不能先 TopK 后过滤。"""
    h = harness
    for n in range(30):
        note(h.db, f"outside-{n}", "器械被占，私有其他主题", thread="b")
    note(h.db, "future", "器械被占，未来记录", day="2099-01-01")
    enable(h)
    assert index(h)["total"] == 2
    result = search_hybrid(h.db, h.body, h.args, h.settings, provider_factory=h.factory)
    transmitted = json.dumps(h.requests, ensure_ascii=False)
    assert "私有其他主题" not in transmitted and "未来记录" not in transmitted
    assert result["items"][0]["source_id"] == "target"


def test_body_requires_both_record_permission_and_query_opt_in(harness):
    """身体原话额外授权在发送前执行，撤销记录权限立刻清理已派生向量。"""
    h = harness
    record = create_personal_record(h.db, {"request_id": "body-for-vector-01", "record": {
        "kind": "body_status", "event_date": "2026-01-01", "category": "current_limitation",
        "content": "身体专有合成描述，不代表真实用户", "use_for_planning": True}})
    h.args["collections"] = ["dialogue", "personal_notes"]
    enable(h)
    assert index(h)["total"] == 2
    assert "身体专有" not in json.dumps(h.requests, ensure_ascii=False)
    h.args["include_body_status"] = True
    assert index(h, "body-opt-in-01")["total"] == 3
    assert "身体专有" in json.dumps(h.requests, ensure_ascii=False)
    with h.db.transaction() as conn:
        payload = {**record["record"], "use_for_planning": False}
        conn.execute("UPDATE personal_records SET payload=? WHERE id=?", (json.dumps(payload), record["id"]))
        assert conn.execute("SELECT count(*) FROM retrieval_vector_links").fetchone()[0] == 2
    assert len(eligible_snapshot(h.db, h.body, h.args)[0]) == 2


def test_partial_batches_are_reused_only_after_manual_new_request(harness):
    """第二批失败不自动重试，显式新任务复用完成批次，重复原文只嵌入一次。"""
    h = harness
    for n in range(23):
        note(h.db, f"unique-{n}", f"独立合成原文编号{n}")
    note(h.db, "duplicate", "午餐吃了三明治。")
    enable(h)

    def fail():
        """模拟第二次收费请求已经发送但未得到可信响应。"""
        raise ProviderError("合成连接中断")

    h.hooks.extend([lambda: None, fail])
    failed = index(h)
    assert failed["status"] == "failed" and failed["calls"] == 2 and failed["indexed"] >= 10
    assert len(h.requests) == 2
    assert index(h) == failed and len(h.requests) == 2
    completed = index(h, "manual-retry-01")
    assert completed["status"] == "completed" and completed["indexed"] == 26
    assert completed["calls"] == 2 and len(h.requests) == 4


def test_delete_invalidates_vectors_and_resume_without_paid_requery(harness):
    """来源更新触发即时清理；恢复本地拒绝旧事实，不重发收费请求。"""
    h = harness
    enable(h)
    index(h)
    result = search_hybrid(h.db, h.body, h.args, h.settings, provider_factory=h.factory)
    before = len(h.requests)
    h.db.update("chat_turns", "target", text="已更正，现在原因未知。")
    with h.db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM retrieval_vector_links").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM retrieval_rank_cache").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM retrieval_vectors").fetchone()[0] == 1
    with pytest.raises(ValueError, match="检索来源已变化"):
        validate_hybrid_result(h.db, h.settings, h.body, h.args, result)
    fallback = search_hybrid(h.db, h.body, h.args, h.settings, provider_factory=h.factory)
    assert "不完整" in fallback["degradation"] and len(h.requests) == before


def test_revoke_during_index_does_not_store_returned_vectors(harness):
    """HTTP 已发送不能撤回，但关闭许可后即使供应商返回也不写向量。"""
    h = harness
    enable(h)
    h.hooks.append(lambda: update_consent(h.db, h.settings, {"revision": 1, "remote_index": False, "remote_rerank": False}))
    job = index(h)
    assert job["status"] == "failed" and job["cost"] > 0 and job["calls"] == 1
    with h.db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM retrieval_vectors").fetchone()[0] == 0


def test_revoke_during_query_refreshes_fallback_and_does_not_rerank(harness):
    """嵌入过程中更正或撤回，不把旧候选继续发送给重排服务。"""
    h = harness
    enable(h)
    index(h)
    h.hooks.append(lambda: h.db.update("chat_turns", "target", text="设备排队并非实际原因。"))
    before = len(h.requests)
    result = search_hybrid(h.db, h.body, h.args, h.settings, provider_factory=h.factory)
    assert result["method"] == "lexical_fts5_bm25" and result["items"][0]["quote"] == "设备排队并非实际原因。"
    assert len(h.requests) == before+1 and result["usage"]["cost"] > 0


def test_consent_config_changed_opt_out_and_revision_conflict(harness):
    """服务端点变更不能沿用旧授权，关闭清理向量，旧页面写入冲突。"""
    h = harness
    enable(h)
    index(h)
    with pytest.raises(HTTPException) as error:
        enable(h)
    assert error.value.status_code == 409
    changed = h.settings.model_copy(update={"embedding_model": "another-model"})
    result = search_hybrid(h.db, h.body, h.args, changed, provider_factory=h.factory)
    assert "未开启" in result["degradation"]
    update_consent(h.db, h.settings, {"revision": 1, "remote_index": False, "remote_rerank": False})
    with h.db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM retrieval_vectors").fetchone()[0] == 0


def test_index_request_idempotency_budget_cancel_and_recovery(harness):
    """刷新复用任务；费用不足不发请求；重启不自动重发未定付费批次。"""
    h = harness
    enable(h)
    job = index(h)
    assert index(h) == job and len(h.requests) == 1
    request = {"request_id": "index-request-01", "thread_id": "a", "evidence": {**h.args, "query": "不同参数"}}
    assert h.api.post("/api/retrieval/jobs", json=request).status_code == 409
    note(h.db, "new", "新的原文需要索引")
    request.update(request_id="tiny-budget-01", max_cost=.00000001)
    assert h.api.post("/api/retrieval/jobs", json=request).status_code == 409
    request.update(request_id="cancel-request-01", max_cost=1)
    cancelled = h.api.post("/api/retrieval/jobs", json=request).json()
    assert h.api.post(f"/api/retrieval/jobs/{cancelled['id']}/cancel").json()["status"] == "cancelled"
    h.jobs._run(cancelled["id"])
    assert len(h.requests) == 1
    request.update(request_id="recover-request-01")
    interrupted = h.api.post("/api/retrieval/jobs", json=request).json()
    h.db.reserve_cost(f"retrieval:{interrupted['id']}:uncertain", .03)
    h.jobs.recover()
    assert h.db.get("retrieval_jobs", interrupted["id"])["status"] == "interrupted"
    assert h.db.budget_summary()["reserved"] == 0 and h.db.budget_summary()["spent"] >= .03


def test_paid_endpoint_requires_auth_and_scope_is_validated(harness):
    """身份不能由请求选择；语料预览和开通也必须登录。"""
    h = harness
    assert h.api.get("/api/retrieval/status").status_code == 200
    h.api.headers.pop("X-Access-Token")
    assert h.api.get("/api/retrieval/status").status_code == 401
    assert h.api.put("/api/retrieval/consent", json={"revision": 0, "remote_index": True, "remote_rerank": True}).status_code == 401
    h.api.headers["X-Access-Token"] = "test-access"
    request = {"request_id": "wrong-scope-01", "thread_id": "missing", "evidence": h.args}
    assert h.api.post("/api/retrieval/estimate", json=request).status_code == 404
    request.update(thread_id="a", session_id="other")
    assert h.api.post("/api/retrieval/jobs", json=request).status_code == 422
    assert not h.requests


@pytest.mark.parametrize("response", [[], {"usage": []}, {"data": []}, {"data": [{"index": 0, "embedding": [0]*64}]}])
def test_malformed_embedding_settles_conservative_cost(harness, response):
    """畸形响应不能泄漏原始服务正文，已发请求仍计费。"""
    h = harness
    client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response)))
    provider = RetrievalProvider(h.settings, h.db, client=client)
    with pytest.raises(ProviderError):
        provider.embed(["合成内容"])
    assert provider.spent > 0 and h.db.budget_summary()["reserved"] == 0
    client.close()


@pytest.mark.parametrize("values", [[0]*64, [True]*64, [float("nan")]*64, [1]*63, [10**1000]*64])
def test_bad_vector_rejected(values):
    """严格维度与有限数值，零向量不能变成伪有效语义结果。"""
    with pytest.raises(ProviderError):
        unit_vector(values, 64)


def test_credentials_budget_and_configuration_boundary(harness):
    """同源可复用密钥，跨主机、跨端口及 HTTP 必须另行配置。"""
    h = harness
    assert service_key(h.settings, "https://vectors.example/other", "") == "TEST_ONLY_KEY"
    assert service_key(h.settings, "https://elsewhere.example", "") == ""
    assert service_key(h.settings, "https://vectors.example:8443", "") == ""
    with pytest.raises(ConfigurationError):
        service_key(h.settings, "http://vectors.example", "explicit")
    for endpoint in ("https://[", "https://vectors.example:99999", "https://key@vectors.example", "https://vectors.example?secret=hidden"):
        with pytest.raises(ConfigurationError):
            service_key(h.settings, endpoint, "explicit")
    provider = h.factory(h.settings, h.db, max_cost=.00000001)
    with pytest.raises(ProviderError, match="费用上限"):
        provider.embed(["合成内容"])
    assert not h.requests
    h.db.monthly_budget = 0
    with pytest.raises(ValueError, match="本月模型预算"):
        h.factory(h.settings, h.db).embed(["合成内容"])
    assert not h.requests


def test_rerank_failure_keeps_hybrid_and_records_fee(harness):
    """重排失败不能伪装为成功或自动重试，混合候选仍保留原始出处。"""
    h = harness
    enable(h)
    index(h)
    original = h.factory

    def failing_factory(*args, **kwargs):
        """仅替换 HTTP 重排响应，保留计费客户端。"""
        provider = original(*args, **kwargs)
        previous = provider.rerank

        def rerank(*values):
            """调用后模拟结构校验失败，不能抹去费用。"""
            previous(*values)
            raise ProviderError("无效结果")

        provider.rerank = rerank
        return provider

    result = search_hybrid(h.db, h.body, h.args, h.settings, provider_factory=failing_factory)
    assert result["method"] == "hybrid_rrf60" and "失败" in result["degradation"] and result["usage"]["calls"] == 2
    assert result["items"][0]["source_id"] == "target"


def test_rrf_uses_rank_and_window_validation(harness):
    """融合不直接比较量纲不同的 BM25 与余弦分数，非法参数在收费前拒绝。"""
    ranked, scores = reciprocal_rank_fusion(["a", "b"], ["b", "c"])
    assert ranked[0] == "b" and scores["b"] == pytest.approx(1/62+1/61)
    with pytest.raises(ValueError):
        IndexRequest.model_validate({"request_id": "invalid-01", "evidence": {"query": "test", "owner_id": "other"}})
    h = harness
    items, _, _ = eligible_snapshot(h.db, h.body, h.args)
    assert len(items) == 2
    assert index_estimate(h.db, h.settings, {"request_id": "estimate-01", "thread_id": "a", "evidence": h.args}, provider_factory=h.factory)["indexed"] == 0


def test_repeated_daily_notes_do_not_crowd_out_distinct_dense_candidates():
    """三十条同文原本能占满 Top20，去重后仍给较低相似度的真正原因进入重排机会。"""
    items = [{"id": f"noise-{n:02}", "collection": "dialogue", "quote": "完全相同的每日备忘", "event_date": f"2026-01-{n+1:02}"} for n in range(30)]
    items.append({"id": "reason", "collection": "dialogue", "quote": "疲劳所以没有挑战负荷", "event_date": "2025-01-01"})
    vectors = {item["id"]: [0., 1.] if item["id"] == "reason" else [1., 0.] for item in items}
    dense, fused, _ = rank_candidates([item["id"] for item in items[:-1]], items, vectors, [1., .1])
    assert dense == ["noise-29", "reason"] and "reason" in fused and len(fused) == 2
    assert len(items) == 31
