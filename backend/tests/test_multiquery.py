"""多说法RAG的同范围、去重、受控远程批次与真实运行图验收，不测假向量准确率。"""
import json

import pytest
from pydantic import ValidationError
from test_agents import ScriptedProvider, call, run
from test_retrieval import corpus as retrieval_corpus
from test_retrieval import note
from test_semantic_retrieval import enable, index
from test_semantic_retrieval import harness as semantic_harness

from fitness_agent.personal_records import create_personal_record
from fitness_agent.retrieval import EvidenceQuery, evidence_for_model, rank_fusion, search_evidence
from fitness_agent.semantic_retrieval import search_hybrid, update_consent, validate_hybrid_result

corpus = retrieval_corpus
harness = semantic_harness
WINDOW = {"start_date": "2025-01-01", "end_date": "2026-10-16", "collections": ["dialogue"]}


@pytest.mark.parametrize("variants", [["a", "b", "c"], [" "], [True], [1], ["x"*201]])
def test_variants_are_bounded_strict_and_do_not_accept_scope_overrides(variants):
    """额外查询仍是有界文本，不能用布尔、空白或任意数量绕过参数约束。"""
    with pytest.raises(ValidationError):
        EvidenceQuery.model_validate({"query": "设备排队", "query_variants": variants})


def test_variant_normalization_deduplicates_without_discarding_original_negation():
    """全半角、大小写和空白重复不增加投票；否定原查询仍完整保留。"""
    args = EvidenceQuery.model_validate({"query": "  不要诊断 A B  ", "query_variants": ["不要诊断 Ａ B", "不要诊断 a  b"]})
    assert args.query == "不要诊断 A B" and args.query_variants == []
    ranked, scores = rank_fusion(["a", "a", "b"], ["b"])
    assert ranked == ["b", "a"] and scores["a"] == pytest.approx(1/61)


def test_lexical_variants_find_paraphrase_with_exact_source_and_one_index_snapshot(corpus, monkeypatch):
    """原说法无命中时由同义说法召回原文，不创造回答或修改来源。"""
    db, body = corpus
    original = note(db, "target", "器材拥挤所以改练自由重量。")
    args = {**WINDOW, "query": "设备排队", "limit": 2}
    assert search_evidence(db, body, args)["items"] == []
    import fitness_agent.retrieval as module

    snapshots, original_sync = [], module.sync_index

    def counted(conn):
        """实际同步只发生一次，不因有三种说法扫描三次完整业务源。"""
        snapshots.append(conn)
        return original_sync(conn)

    monkeypatch.setattr(module, "sync_index", counted)
    result = search_evidence(db, body, {**args, "query_variants": ["器材拥挤", "自由重量"]})
    assert len(snapshots) == 1
    assert result["method"] == "multiquery_lexical_rrf60"
    assert result["query_expansion"]["queries"] == ["设备排队", "器材拥挤", "自由重量"]
    assert result["items"][0]["source_id"] == "target"
    item = result["items"][0]
    assert item["quote"] == original["text"][item["start_char"]:item["end_char"]]
    assert evidence_for_model(result)["query_expansion"] == result["query_expansion"]
    assert db.get("chat_turns", "target") == original


def test_every_variant_obeys_scope_dates_knowledge_cutoff_and_body_permission(corpus):
    """很相关的域外、未来、更正晚于截止和身体原话不能借改写进入候选。"""
    db, body = corpus
    note(db, "allowed", "器材拥挤改练哑铃。")
    note(db, "outside", "器材拥挤域外PRIVATE", thread="other")
    note(db, "future", "器材拥挤未来PRIVATE", day="2099-01-01")
    note(db, "corrected-late", "器材拥挤更正PRIVATE", updated_at="2026-10-16T08:00:00Z")
    body_row = create_personal_record(db, {"request_id": "body-multiquery-permission", "record": {"kind": "body_status",
        "event_date": "2026-01-01", "category": "current_limitation", "content": "器材拥挤身体PRIVATE", "use_for_planning": True}})
    args = {**WINDOW, "query": "设备排队", "query_variants": ["器材拥挤"], "collections": ["dialogue", "personal_notes"],
            "as_of": "2026-10-15T00:00:00Z"}
    result = search_evidence(db, body, args)
    assert {row["source_id"] for row in result["items"]} == {"allowed"}
    assert "PRIVATE" not in json.dumps(result, ensure_ascii=False)
    without_cutoff = {key: value for key, value in args.items() if key != "as_of"}
    assert all(row["source_id"] != body_row["id"] for row in search_evidence(db, body, without_cutoff)["items"])
    authorized = search_evidence(db, body, {**without_cutoff, "include_body_status": True})
    assert any(row["source_id"] == body_row["id"] for row in authorized["items"])
    db.update("chat_turns", "allowed", deleted_at="2026-10-02T00:00:00Z")
    assert search_evidence(db, body, args)["items"] == []


def test_repeated_daily_notes_do_not_fill_variant_top_k(corpus):
    """重复日常备忘在融合前按同文去重，保留原始全部记录和独立目标来源。"""
    db, body = corpus
    for number in range(30):
        note(db, f"noise-{number:02}", "器材拥挤。")
    note(db, "target", "器材拥挤改练哑铃，保留原因。")
    result = search_evidence(db, body, {**WINDOW, "query": "器材拥挤", "query_variants": ["改练哑铃"], "limit": 2})
    assert len(result["items"]) == 2 and any(row["source_id"] == "target" for row in result["items"])
    assert len({row["quote"] for row in result["items"]}) == 2
    assert len(db.list("chat_turns")) == 31
    raw = search_evidence(db, body, {**WINDOW, "query": "器材拥挤", "limit": 2}, deduplicate=False)
    current = search_evidence(db, body, {**WINDOW, "query": "器材拥挤", "limit": 2})
    assert len({row["quote"] for row in raw["items"]}) == 1
    assert len({row["quote"] for row in current["items"]}) == 2
    with pytest.raises(ValueError):
        EvidenceQuery.model_validate({**WINDOW, "query": "器材拥挤", "deduplicate": False})


def test_real_agent_uses_variants_in_loaded_tool_and_returns_source_card(corpus):
    """按需Schema、真实工具、原文卡和公开来源清单均走实际执行图，不额外调用改写器。"""
    db, _ = corpus
    note(db, "target", "器材拥挤所以改练哑铃。", thread="legacy")
    args = {**WINDOW, "query": "设备排队", "query_variants": ["器材拥挤"]}
    model = ScriptedProvider([call("load_tools", {"names": ["search_evidence"]}), call("search_evidence", args),
        {"role": "assistant", "content": "保存原话说器材拥挤，不能据此推断身体原因。"}])
    model.settings = model.settings.model_copy(update={"chat_tool_mode": "progressive"})
    card, _, _ = run(db, model)
    assert card["agent_usage"]["model_calls"] == 3 and card["agent_usage"]["delegations"] == 0
    source = next(row for row in card["cards"] if row["type"] == "retrieval")["retrieval"]["items"][0]
    assert source["source_id"] == "target"
    assert card["context_manifest"]["retrieval_sources"][0]["source_id"] == "target"
    spec = next(row for row in model.seen[1][1] if row["function"]["name"] == "search_evidence")
    assert spec["function"]["parameters"]["properties"]["query_variants"]["maxItems"] == 2


def test_semantic_variants_share_one_embedding_batch_original_rerank_and_cache(harness):
    """原查询和改写只做一个受控批次，重排保持原问题，缓存与恢复不再次收费。"""
    h = harness
    enable(h)
    index(h)
    args = {**h.args, "query_variants": ["器械被占", "器材拥挤"]}
    before = len(h.requests)
    result = search_hybrid(h.db, h.body, args, h.settings, provider_factory=h.factory)
    assert result["method"] == "multiquery_hybrid_rrf60_rerank"
    assert h.requests[before]["input"] == [h.args["query"], "器材拥挤", "器械被占"]
    assert h.requests[before+1]["input"]["query"] == h.args["query"]
    assert len(h.requests) == before+2 and result["usage"]["calls"] == 2
    assert result["items"][0]["source_id"] == "target"
    cached = search_hybrid(h.db, h.body, args, h.settings, provider_factory=h.factory)
    validate_hybrid_result(h.db, h.settings, h.body, args, cached)
    assert cached["usage"]["cache_hit"] and cached["usage"]["cost"] == 0 and len(h.requests) == before+2
    reordered = search_hybrid(h.db, h.body, {**args, "query_variants": list(reversed(args["query_variants"]))}, h.settings, provider_factory=h.factory)
    assert reordered["usage"]["cache_hit"] and len(h.requests) == before+2
    different = {**h.args, "query_variants": ["器械被占"]}
    search_hybrid(h.db, h.body, different, h.settings, provider_factory=h.factory)
    assert len(h.requests) == before+4


def test_revoke_during_batch_drops_stale_result_without_rerank_or_retry(harness):
    """多条查询不增加许可或重试；网络期间撤回后不继续发送候选，也不保存旧缓存。"""
    h = harness
    enable(h)
    index(h)
    h.hooks.append(lambda: update_consent(h.db, h.settings, {"revision": 1, "remote_index": False, "remote_rerank": False}))
    before = len(h.requests)
    result = search_hybrid(h.db, h.body, {**h.args, "query_variants": ["器材拥挤"]}, h.settings, provider_factory=h.factory)
    assert len(h.requests) == before+1 and result["method"] == "multiquery_lexical_rrf60"
    assert result["usage"]["calls"] == 1 and result["usage"]["cost"] > 0
    with h.db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM retrieval_rank_cache").fetchone()[0] == 0


def test_variant_batch_keeps_original_operation_budget_not_one_budget_per_query(harness):
    """即使索引已完整，多条远程查询也只共用原0.10元上限，超额预留不发送。"""
    h = harness
    h.settings.embedding_input_per_million = 1000
    enable(h)
    assert index(h, max_cost=10)["status"] == "completed"
    before = len(h.requests)
    result = search_hybrid(h.db, h.body, {**h.args, "query_variants": ["器材拥挤", "器械被占"]}, h.settings, provider_factory=h.factory)
    assert len(h.requests) == before
    assert result["usage"]["calls"] == 0 and result["usage"]["cost"] == 0
    assert result["method"] == "multiquery_lexical_rrf60" and "预算" in result["degradation"]


def test_single_query_ranking_is_identical_when_variants_normalize_to_empty(corpus):
    """重复说法退化为原路径，不能通过多投同一查询人为提高分数。"""
    db, body = corpus
    note(db, "target", "器材拥挤。")
    args = {**WINDOW, "query": "器材拥挤"}
    expected = search_evidence(db, body, args)
    actual = search_evidence(db, body, {**args, "query_variants": [" 器材拥挤 "]})
    expected.pop("index")
    actual.pop("index")
    assert actual == expected
