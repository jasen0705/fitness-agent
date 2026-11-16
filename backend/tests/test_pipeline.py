import copy
import json

import httpx
import pytest

from fitness_agent import pipeline
from fitness_agent.config import Settings
from fitness_agent.db import Database
from fitness_agent.models import WorkoutItem
from fitness_agent.providers import BailianProvider, ProviderError


def evidence(value, kind="explicit", start=1, quote="每组做10次"):
    """构造一条证据字典。"""
    return {"value": value, "kind": kind, "source_id": "hallucinated", "start_seconds": start, "end_seconds": start + 1, "quote": quote, "needs_review": False}


def draft_item(**values):
    """构造一个训练动作条目的字典。"""
    return WorkoutItem(name="深蹲", **values).model_dump()


def test_alignment_rejects_fabricated_times_and_demo_prescriptions():
    """验证对齐会拒绝伪造时间与示范性处方。"""
    raw = {"title": "训练", "items": [draft_item(
        cues=[evidence("核心收紧", kind="observed", start=9.7), evidence("膝盖向外", kind="inferred", start=10)],
        reps=evidence(10), sets=evidence(3, kind="observed", start=10, quote="示范3次"),
        rest_seconds=evidence(99, quote="休息30秒"), start_seconds=1.2, end_seconds=99)], "notes": []}
    transcript = [{"text": "每组做10次", "start_seconds": 1.5, "end_seconds": 3}]
    draft, warnings = pipeline.align_draft(raw, "real-source", 20, transcript, [{"timestamp": 10}])
    item = draft["items"][0]
    assert item["source_id"] == "real-source"
    assert item["reps"]["source_id"] == "real-source"
    assert (item["reps"]["start_seconds"], item["reps"]["end_seconds"]) == (1.5, 3)
    assert item["sets"] is None and item["rest_seconds"] is None
    assert all(cue["kind"] == "inferred" and cue["start_seconds"] is None for cue in item["cues"])
    assert warnings


def test_mismatched_numeric_value_is_not_supported_by_unrelated_quote():
    """验证数值不匹配的处方不会被无关引用支持。"""
    raw = {"title": "训练", "items": [draft_item(reps=evidence(99))], "notes": []}
    result, _ = pipeline.align_draft(raw, "source", 20, [{"text": "每组做10次", "start_seconds": 1, "end_seconds": 3}], [])
    assert result["items"][0]["reps"] is None


def test_quote_uses_exact_word_endpoints_inside_long_sentence():
    """验证引用使用长句内部的精确词边界。"""
    transcript = [{"text": "先热身，做3组，每组10次。", "start_seconds": 0, "end_seconds": 180, "words": [
        {"text": "先热身，", "start_seconds": 0, "end_seconds": 2},
        {"text": "做3组，", "start_seconds": 120, "end_seconds": 122},
        {"text": "每组10次。", "start_seconds": 123, "end_seconds": 125},
    ]}]
    raw = {"title": "训练", "items": [draft_item(start_seconds=123, end_seconds=125,
           reps=evidence(10, start=123, quote="每组10次"))]}
    draft, warnings = pipeline.align_draft(raw, "source", 180, transcript, [])
    item = draft["items"][0]
    assert (item["start_seconds"], item["end_seconds"]) == (123, 125)
    assert (item["reps"]["start_seconds"], item["reps"]["end_seconds"]) == (123, 125)
    assert warnings == []


def test_repeated_words_at_different_times_keep_closest_real_occurrence():
    """验证不同时间的重复词保留最近的真实出现。"""
    transcript = [{"text": "保持稳定。保持稳定。", "start_seconds": 1, "end_seconds": 64, "words": [
        {"text": "保持稳定。", "start_seconds": 1, "end_seconds": 3},
        {"text": "保持稳定。", "start_seconds": 62, "end_seconds": 64},
    ]}]
    raw = {"title": "训练", "items": [draft_item(cues=[evidence("保持稳定", start=62, quote="保持稳定")])]}
    draft, _ = pipeline.align_draft(raw, "source", 70, transcript, [])
    cue = draft["items"][0]["cues"][0]
    assert (cue["start_seconds"], cue["end_seconds"]) == (62, 64)


def test_repeated_adjacent_prescription_requires_variant_review():
    """验证相邻重复处方需要变式复核。"""
    transcript = [{"text": "每组10次。换内旋。每组10次。", "start_seconds": 1, "end_seconds": 8, "words": [
        {"text": "每组10次。", "start_seconds": 1, "end_seconds": 3},
        {"text": "换内旋。", "start_seconds": 4, "end_seconds": 5},
        {"text": "每组10次。", "start_seconds": 6, "end_seconds": 8}]}]
    raw = {"title": "训练", "items": [draft_item(reps=evidence(10, start=1, quote="每组10次"))]}
    draft, warnings = pipeline.align_draft(raw, "source", 10, transcript, [])
    assert draft["items"][0]["reps"]["needs_review"]
    assert any("变式" in warning for warning in warnings)


def test_cross_sentence_quote_uses_real_word_boundaries():
    """验证跨句引用使用真实词边界。"""
    transcript = [
        {"text": "接下来每组做", "start_seconds": 175, "end_seconds": 178.9, "words": [
            {"text": "接下来", "start_seconds": 175, "end_seconds": 176},
            {"text": "每组做", "start_seconds": 177.2, "end_seconds": 178.9}]},
        {"text": "12次，然后休息", "start_seconds": 179.4, "end_seconds": 183, "words": [
            {"text": "12次，", "start_seconds": 179.4, "end_seconds": 180.4},
            {"text": "然后休息", "start_seconds": 181, "end_seconds": 183}]},
    ]
    matches = pipeline._quote_candidates("每组做12次", transcript)
    assert matches == [{"text": "每组做12次", "start_seconds": 177.2, "end_seconds": 180.4}]


def test_asr_parser_upgrade_invalidates_derived_analysis_cache(graph_context, monkeypatch):
    """验证 ASR 解析器升级会使派生分析缓存失效。"""
    settings, _, _ = graph_context
    previous = pipeline._cache_scope(settings)
    monkeypatch.setattr(pipeline, "ASR_PARSER_VERSION", "future-parser")
    assert pipeline._cache_scope(settings) != previous


@pytest.mark.parametrize("value,quote,field,expected", [(3, "做三组", "sets", True), (12, "十二次", "reps", True),
    (60, "休息一分钟", "rest_seconds", True), (99, "每组10次", "reps", False), (1, "10次", "reps", False),
    ("8–12", "8到12次", "reps", True), ("力竭", "每组做到力竭", "reps", True)])
def test_prescription_quote_validation(value, quote, field, expected):
    """验证处方引用的数值与字段校验。"""
    assert pipeline._prescription_supported(value, quote, field) is expected


@pytest.fixture
def graph_context(tmp_path, monkeypatch):
    """搭建带数据库和媒体替身的图形上下文夹具。"""
    settings = Settings(_env_file=None, data_dir=tmp_path, api_key="test", vision_input_per_million=1,
                        vision_output_per_million=2, asr_per_minute=.1)
    db = Database(settings.db_path)
    original = tmp_path / "original.mp4"
    original.write_bytes(b"test video")
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"RIFF audio")
    frame = tmp_path / "frame.jpg"
    frame.write_bytes(b"jpeg")
    db.put("sources", "source", {"id": "source", "kind": "upload", "original_path": str(original), "title": "训练"})
    db.put("jobs", "job", {"id": "job", "source_id": "source", "status": "queued", "stage": "queued"})
    probes = []
    monkeypatch.setattr(pipeline.media, "probe", lambda *args: probes.append(1) or {"duration_seconds": 10, "has_audio": True})
    monkeypatch.setattr(pipeline.media, "make_preview", lambda path, output: path)
    monkeypatch.setattr(pipeline.media, "audio_chunks", lambda *args: [{"path": str(audio), "start_seconds": 0, "duration_seconds": 10}])
    monkeypatch.setattr(pipeline.media, "sample_frames", lambda *args, **kwargs: [{"path": str(frame), "timestamp": 0}])
    monkeypatch.setattr(pipeline.media, "initial_frames", lambda *args, **kwargs: [{"path": str(frame), "timestamp": 0}])
    # These tests isolate checkpoint/ASR/local-review behavior. Full structure calls
    # and their replay behavior are exercised in test_structure.py.
    monkeypatch.setattr(pipeline, "build_outline", lambda *args: {"segments": [], "intensity": [], "notes": []})
    monkeypatch.setattr(pipeline, "_read_structure_facts", lambda *args: [])

    def organize(provider, title, analyses, transcript, outline, key, reviews=(), **kwargs):
        """只隔离检查点与媒体测试；真实整理和核验协议另有独立行为测试。"""
        notes = ["待人工确认：复查仍有缺口"] if any(not r["resolved"] for r in reviews) else []
        questions = [{**q, "priority": 1} for a in analyses for q in a["result"].get("questions", [])][:8]
        items = pipeline._join_window_items(analyses)
        for review in reviews:
            updates = {item["id"]: item for item in review["result"].get("updates", [])}
            if not review["resolved"]:
                for update in updates.values():
                    for cue in update.get("cues", []):
                        cue["needs_review"] = True
            items = [updates.get(item["id"], item) for item in items]
        return {"draft": {"title": title, "items": items, "notes": notes},
                "questions": [] if reviews else questions, "findings": []}

    monkeypatch.setattr(pipeline, "organize_video", organize)
    return settings, db, probes


def response_for(request):
    """根据请求构造 ASR 或视觉分析模拟响应。"""
    if "/chat/completions" not in str(request.url):
        return httpx.Response(200, json={"output": {"text": "做3组，每组10次", "sentence": {"sentence_id": 1, "sentence_end": True,
                   "begin_time": 1000, "end_time": 4000, "text": "做3组，每组10次", "words": []}}, "usage": {"duration": 10}})
    draft = {"draft": {"title": "深蹲训练", "items": [draft_item(sets=evidence(3, quote="做3组"), reps=evidence(10, quote="每组10次"))], "notes": []}, "questions": []}
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(draft, ensure_ascii=False)}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 100, "completion_tokens": 100}})


def test_finalized_video_runs_semantic_review_before_persisting(graph_context, monkeypatch):
    """视频主流程自动经过语义核对器，最终保存其结果而不是核对前草稿。"""
    settings, db, _ = graph_context
    calls = []

    def review(self, draft, catalog, source_id):
        """记录已对齐的来源，模拟核对器返回附带标记的草稿。"""
        calls.append((draft["items"][0]["sets"]["source_id"], source_id))
        draft["notes"].append("语义核对完成标记")
        return draft

    monkeypatch.setattr(pipeline.JevReviewer, "review", review)
    client = httpx.Client(transport=httpx.MockTransport(response_for))
    monkeypatch.setattr(pipeline, "BailianProvider", lambda config, database: BailianProvider(config, database, client))
    pipeline.run_job("job", db, settings)
    job = db.get("jobs", "job")
    assert job["status"] == "review" and calls == [("source", "source")]
    assert "语义核对完成标记" in job["draft"]["notes"]
    assert "evidence_catalog" in job


def test_checkpoint_pauses_for_missing_config_then_resumes(graph_context, monkeypatch):
    """验证缺少配置时检查点暂停并在配置后恢复。"""
    settings, db, probes = graph_context
    calls = []
    client = httpx.Client(transport=httpx.MockTransport(lambda request: calls.append(str(request.url)) or response_for(request)))
    monkeypatch.setattr(pipeline, "BailianProvider", lambda config, database: BailianProvider(config, database, client))
    settings.api_key = ""
    pipeline.run_job("job", db, settings)
    assert db.get("jobs", "job")["status"] == "needs_config"
    assert calls == []
    settings.api_key = "test"
    pipeline.run_job("job", db, settings)
    assert db.get("jobs", "job")["status"] == "review"
    assert db.get("jobs", "job")["draft"]["title"] == "训练"
    assert db.get("jobs", "job")["title"] == "训练"
    assert len(calls) == 2 and len(probes) == 1
    pipeline.run_job("job", db, settings)
    assert len(calls) == 2
    client.close()


def test_checkpoint_after_vision_failure_reuses_completed_asr(graph_context, monkeypatch):
    """验证视觉失败后的检查点复用已完成的 ASR。"""
    settings, db, probes = graph_context
    calls = []

    def handle(request):
        """记录请求并在第二次视觉调用时返回失败。"""
        calls.append(str(request.url))
        if "/chat/completions" in str(request.url) and len(calls) == 2:
            return httpx.Response(503, json={"error": "transient"})
        return response_for(request)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(pipeline, "BailianProvider", lambda config, database: BailianProvider(config, database, client))
        pipeline.run_job("job", db, settings)
        assert db.get("jobs", "job")["status"] == "failed"
        assert db.get("sources", "source")["transcript"]
        pipeline.run_job("job", db, settings)
    assert db.get("jobs", "job")["status"] == "review"
    assert len(calls) == 3 and len(probes) == 1
    assert len(db.cost_history()) == 3


def test_job_estimate_stops_before_paid_calls(graph_context, monkeypatch):
    """验证作业估算会在付费调用前停止。"""
    settings, db, _ = graph_context
    db.monthly_budget = .00001
    with httpx.Client(transport=httpx.MockTransport(lambda request: pytest.fail("must not call paid API"))) as client:
        monkeypatch.setattr(pipeline, "BailianProvider", lambda config, database: BailianProvider(config, database, client))
        pipeline.run_job("job", db, settings)
    assert db.get("jobs", "job")["status"] == "needs_config"
    assert "预估" in db.get("jobs", "job")["error"]


def test_review_each_question_at_most_twice(graph_context, monkeypatch):
    """验证每个问题最多复核两次。"""
    settings, db, _ = graph_context
    vision_calls = []

    def handle(request):
        """返回响应并在复核中逐步加入问题。"""
        response = response_for(request)
        if "/chat/completions" in str(request.url):
            vision_calls.append(1)
            body = response.json()
            content = json.loads(body["choices"][0]["message"]["content"])
            if len(vision_calls) > 1:
                content = {"updates": [], "notes": []}
            content["questions"] = [{"start_seconds": 0, "end_seconds": 4, "question": "字幕中的次数看不清"}]
            body["choices"][0]["message"]["content"] = json.dumps(content)
            return httpx.Response(200, json=body)
        return response

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(pipeline, "BailianProvider", lambda config, database: BailianProvider(config, database, client))
        pipeline.run_job("job", db, settings)
    job = db.get("jobs", "job")
    assert job["status"] == "review"
    assert len(vision_calls) == 3  # Initial look plus exactly two reviews.
    assert any("待人工确认" in note for note in job["draft"]["notes"])


def test_silent_video_skips_asr_but_analyzes_frames(graph_context, monkeypatch):
    """验证无声视频跳过 ASR 但仍分析帧。"""
    settings, db, _ = graph_context
    monkeypatch.setattr(pipeline.media, "probe", lambda *args: {"duration_seconds": 10, "has_audio": False})
    calls = []

    def handle(request):
        """记录请求并确保调用的是视觉接口。"""
        calls.append(str(request.url))
        assert "/chat/completions" in str(request.url)
        return response_for(request)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(pipeline, "BailianProvider", lambda config, database: BailianProvider(config, database, client))
        pipeline.run_job("job", db, settings)
    job = db.get("jobs", "job")
    assert job["status"] == "review" and len(calls) == 1
    assert any("没有音轨" in note for note in job["warnings"])
    assert job["draft"]["items"][0]["sets"] is None


def test_duplicate_video_cache_rebinds_new_source(graph_context, monkeypatch):
    """验证重复视频缓存重新绑定新来源。"""
    settings, db, _ = graph_context
    calls = []
    with httpx.Client(transport=httpx.MockTransport(lambda request: calls.append(str(request.url)) or response_for(request))) as client:
        monkeypatch.setattr(pipeline, "BailianProvider", lambda config, database: BailianProvider(config, database, client))
        pipeline.run_job("job", db, settings)
        db.put("sources", "another-source", {**db.get("sources", "source"), "id": "another-source"})
        db.put("jobs", "another-job", {"id": "another-job", "source_id": "another-source", "status": "queued"})
        pipeline.run_job("another-job", db, settings)
    assert len(calls) == 2
    copied = db.get("jobs", "another-job")["draft"]["items"][0]
    assert copied["source_id"] == "another-source"
    assert copied["reps"]["source_id"] == "another-source"


def test_suggestion_preserves_original_and_rebinds_replacement_source(graph_context, monkeypatch):
    """验证建议保留原计划并重新绑定替换来源。"""
    settings, db, _ = graph_context
    original = {"title": "原计划", "source_id": "source", "items": [draft_item(id="one", exercise_id="ex-one", source_id="source", start_seconds=2, end_seconds=5, reps=evidence(10))], "notes": []}
    before = copy.deepcopy(original)
    exercise = {"id": "ex-two", "name": "划船", "variant": "", "source_id": "source-two", "start_seconds": 50, "end_seconds": 60, "verified": True}
    proposed = WorkoutItem.model_validate({**original["items"][0], "name": "划船", "exercise_id": "ex-two"}).model_dump()

    class FakeProvider:
        """模拟供应商以返回预设建议。"""

        def __init__(self, *args):
            """初始化模拟供应商。"""

        def close(self):
            """空实现的关闭方法。"""

        def suggest(self, *args):
            """返回预设的建议内容。"""
            return {"title": "建议", "items": [copy.deepcopy(proposed)], "changes": [], "notes": [], "missing_information": []}

    monkeypatch.setattr(pipeline, "BailianProvider", FakeProvider)
    result = pipeline.suggest_plan(original, {}, [exercise], "更换器械", db, settings)
    assert original == before
    replacement = result["items"][0]
    assert (replacement["source_id"], replacement["start_seconds"]) == ("source-two", 50)
    assert replacement["reps"]["kind"] == "inferred" and replacement["reps"]["source_id"] is None
    proposed["name"] = "另一动作"
    with pytest.raises(ProviderError, match="编号不匹配"):
        pipeline.suggest_plan(original, {}, [exercise], "更换器械", db, settings)


def test_pain_context_returns_information_gap_without_model_call(graph_context, monkeypatch):
    """验证疼痛语境返回信息缺口且不调用模型。"""
    settings, db, _ = graph_context
    monkeypatch.setattr(pipeline, "BailianProvider", lambda *args: pytest.fail("No rehab prescription should be generated"))
    result = pipeline.suggest_plan({"title": "原计划", "items": []}, {"limitations": "目前膝盖疼痛"}, [], "继续练腿", db, settings)
    assert result["missing_information"] and not result["changes"]


def test_local_review_uses_identity_and_preserves_unseen_actions():
    """验证本地复核使用身份并保留未见的动作。"""
    first = draft_item(id="first", start_seconds=0, end_seconds=20, cues=[evidence("之前的要点", "explicit", 1, "之前的要点")])
    repeat = draft_item(id="repeat", start_seconds=40, end_seconds=50)
    original = {"title": "原训练", "items": [first, repeat], "notes": ["保留"]}
    changed = copy.deepcopy(first)
    changed["cues"] = [evidence("新的局部要点", "observed", 10)]
    changed["start_seconds"], changed["end_seconds"] = 10, 12
    targets = pipeline._review_targets(original["items"], 10, 15)
    result, warnings = pipeline._apply_review_patch(original, {"updates": [changed], "notes": []}, targets, 10, 15)
    assert not warnings
    assert result["items"][1] == repeat
    assert result["items"][0]["start_seconds"] == 0 and result["items"][0]["end_seconds"] == 20
    assert first["cues"][0] in result["items"][0]["cues"]
    assert original["items"][0] == first  # The input/checkpoint remains immutable.


def test_local_review_missing_or_unknown_ids_cannot_delete_or_resolve():
    """验证缺失或未知编号无法删除或解析。"""
    item = draft_item(id="one", start_seconds=2, end_seconds=5)
    original = {"title": "训练", "items": [item], "notes": []}
    result, warnings = pipeline._apply_review_patch(original, {"updates": [], "questions": []}, [item], 0, 10)
    assert result["items"] == [item] and warnings
    spoofed = {**item, "id": "unknown"}
    result, warnings = pipeline._apply_review_patch(original, {"updates": [spoofed]}, [item], 0, 10)
    assert result["items"] == [item] and any("未知" in warning for warning in warnings)


def test_window_join_removes_only_identical_boundary_evidence():
    """验证窗口合并只去除相同的边界证据。"""
    overlap = draft_item(id="a", start_seconds=59, end_seconds=61, reps=evidence(10, start=59))
    second_window_copy = {**copy.deepcopy(overlap), "id": "b"}
    later_repeat = {**copy.deepcopy(overlap), "id": "c", "start_seconds": 90, "end_seconds": 95}
    analyses = [{"result": {"draft": {"items": [overlap]}}}, {"result": {"draft": {"items": [second_window_copy, later_repeat]}}}]
    assert [item["id"] for item in pipeline._join_window_items(analyses)] == ["a", "c"]


def test_completed_video_cache_costs_zero_even_when_budget_exhausted(graph_context, monkeypatch):
    """验证已完成的视频缓存即使预算耗尽也零成本。"""
    settings, db, _ = graph_context
    calls = []
    with httpx.Client(transport=httpx.MockTransport(lambda request: calls.append(str(request.url)) or response_for(request))) as client:
        monkeypatch.setattr(pipeline, "BailianProvider", lambda config, database: BailianProvider(config, database, client))
        pipeline.run_job("job", db, settings)
        db.monthly_budget = db.budget_summary()["spent"]
        db.put("sources", "copy-source", {**db.get("sources", "source"), "id": "copy-source"})
        db.put("jobs", "copy-job", {"id": "copy-job", "source_id": "copy-source", "status": "queued"})
        pipeline.run_job("copy-job", db, settings)
    job = db.get("jobs", "copy-job")
    assert job["status"] == "review" and job["estimated_cost"] == 0
    assert len(calls) == 2
    assert job["draft"]["items"][0]["source_id"] == "copy-source"
    assert job["draft"]["items"][0]["reps"]["source_id"] == "copy-source"


def test_completed_cache_distinguishes_review_limit_and_keeps_asr_cache(graph_context, monkeypatch):
    """验证已完成缓存区分复核限制并保留 ASR 缓存。"""
    settings, db, _ = graph_context
    settings.max_review_rounds = 0
    calls = []
    with httpx.Client(transport=httpx.MockTransport(lambda request: calls.append(str(request.url)) or response_for(request))) as client:
        monkeypatch.setattr(pipeline, "BailianProvider", lambda config, database: BailianProvider(config, database, client))
        pipeline.run_job("job", db, settings)
        old_scope = pipeline._cache_scope(settings)
        settings.max_review_rounds = 2
        assert pipeline._cache_scope(settings) != old_scope
        db.put("jobs", "new-review-job", {"id": "new-review-job", "source_id": "source", "status": "queued"})
        pipeline.run_job("new-review-job", db, settings)
    assert db.get("jobs", "new-review-job")["status"] == "review"
    assert len(calls) == 3  # New visual strategy, but not a second ASR call.


def test_switching_asr_model_recomputes_transcript_and_derived_analysis(graph_context, monkeypatch):
    """验证切换 ASR 模型会重新计算转写与派生分析。"""
    settings, db, _ = graph_context
    settings.asr_model = "fun-asr-flash-2026-06-15"
    calls = []

    def handle(request):
        """记录请求地址与请求体并返回响应。"""
        calls.append((str(request.url), json.loads(request.content)))
        return response_for(request)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(pipeline, "BailianProvider", lambda config, database: BailianProvider(config, database, client))
        pipeline.run_job("job", db, settings)
        settings.asr_model = "qwen-audio-3.0-asr-flash"
        db.put("jobs", "qwen-job", {"id": "qwen-job", "source_id": "source", "status": "queued"})
        pipeline.run_job("qwen-job", db, settings)
    assert db.get("jobs", "qwen-job")["status"] == "review"
    assert len(calls) == 4
    assert [body["model"] for url, body in calls if "/chat/completions" not in url] == [
        "fun-asr-flash-2026-06-15", "qwen-audio-3.0-asr-flash",
    ]


def test_changed_vocabulary_recomputes_evidence_but_key_order_reuses_cache(graph_context, monkeypatch):
    """验证词汇表变化会重算证据而键序变化复用缓存。"""
    settings, db, _ = graph_context
    settings.asr_model = "qwen-audio-3.0-asr-flash"
    settings.asr_vocabulary = {"深蹲": 3, "硬拉": 3}
    calls = []

    def handle(request):
        """记录请求地址与请求体并返回响应。"""
        calls.append((str(request.url), json.loads(request.content)))
        return response_for(request)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(pipeline, "BailianProvider", lambda config, database: BailianProvider(config, database, client))
        pipeline.run_job("job", db, settings)
        settings.asr_vocabulary = {"深蹲": 5, "硬拉": 3}
        db.put("jobs", "changed-job", {"id": "changed-job", "source_id": "source", "status": "queued"})
        pipeline.run_job("changed-job", db, settings)
        assert len(calls) == 4
        settings.asr_vocabulary = {"硬拉": 3, "深蹲": 5}
        db.put("jobs", "same-job", {"id": "same-job", "source_id": "source", "status": "queued"})
        pipeline.run_job("same-job", db, settings)
    assert len(calls) == 4
    assert db.get("jobs", "same-job")["estimated_cost"] == 0
    assert db.get("jobs", "same-job")["status"] == "review"
    assert [body["parameters"]["vocabulary"] for url, body in calls if "/chat/completions" not in url] == [
        {"深蹲": 3, "硬拉": 3}, {"深蹲": 5, "硬拉": 3},
    ]


@pytest.mark.parametrize("vocabulary,asr_calls", [({}, 0), ({"深蹲": 3}, 1)])
def test_legacy_asr_cache_only_migrates_when_vocabulary_is_empty(graph_context, monkeypatch, vocabulary, asr_calls):
    """验证旧 ASR 缓存仅在词汇表为空时迁移。"""
    settings, db, _ = graph_context
    settings.asr_model = "qwen-audio-3.0-asr-flash"
    settings.asr_vocabulary = vocabulary
    digest = pipeline.media.file_hash(settings.data_dir / "original.mp4")
    db.cache_set(f"evidence-v1:asr:{digest}:{settings.asr_model}:0",
                 {"text": "old transcription", "sentences": [], "warnings": [], "usage": {}})
    calls = []
    with httpx.Client(transport=httpx.MockTransport(lambda request: calls.append(str(request.url)) or response_for(request))) as client:
        monkeypatch.setattr(pipeline, "BailianProvider", lambda config, database: BailianProvider(config, database, client))
        pipeline.run_job("job", db, settings)
    assert db.get("jobs", "job")["status"] == "review"
    assert sum("/chat/completions" not in url for url in calls) == asr_calls


def test_restart_during_review_keeps_patch_ids_and_cached_round(graph_context, monkeypatch):
    """验证复核期间重启保留补丁编号与缓存轮次。"""
    settings, db, _ = graph_context
    calls = []
    patch_requests = []

    def handle(request):
        """根据提示词构造复核补丁或初始草稿响应。"""
        calls.append(str(request.url))
        if "/chat/completions" not in str(request.url):
            return response_for(request)
        payload = json.loads(request.content)
        prompt = payload["messages"][1]["content"][0]["text"]
        if "局部补丁接口" not in prompt:
            result = {"draft": {"title": "重复动作", "items": [draft_item(start_seconds=1, end_seconds=4), draft_item(start_seconds=6, end_seconds=9)], "notes": []},
                      "questions": [{"start_seconds": 0, "end_seconds": 4, "question": "检查第一个动作"}]}
        else:
            targets = json.loads(prompt.split("目标动作：", 1)[1].split("\n本段转写：", 1)[0])
            patch_requests.append([item["id"] for item in targets])
            assert len(targets) == 1  # Same name later in the window is not a target.
            if len(patch_requests) == 2:
                return httpx.Response(503)
            targets[0]["cues"] = [evidence("脊柱中立", "observed", 0, "")]
            result = {"updates": targets, "notes": [], "questions": [{"start_seconds": 0, "end_seconds": 4, "question": "仍需确认"}]}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(result)}}], "usage": {"prompt_tokens": 100, "completion_tokens": 100}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(pipeline, "BailianProvider", lambda config, database: BailianProvider(config, database, client))
        pipeline.run_job("job", db, settings)
        assert db.get("jobs", "job")["status"] == "failed"
        pipeline.run_job("job", db, settings)
    job = db.get("jobs", "job")
    assert job["status"] == "review" and len(job["draft"]["items"]) == 2
    assert len(calls) == 5  # ASR + initial + first review + failed review + retry only.
    assert len(patch_requests) == 3 and patch_requests[0] == patch_requests[1] == patch_requests[2]
    assert job["draft"]["items"][0]["cues"][0]["needs_review"]


def test_prescription_crossing_asr_chunk_boundary_uses_real_endpoints():
    """验证跨越 ASR 分块边界的处方使用真实端点。"""
    transcript = [{"text": "每组做", "start_seconds": 178.7, "end_seconds": 179.8},
                  {"text": "12次", "start_seconds": 179.8, "end_seconds": 181.1}]
    draft = {"title": "训练", "items": [draft_item(reps=evidence(12, start=179, quote="每组做12次"))], "notes": []}
    result, _ = pipeline.align_draft(draft, "source", 200, transcript, [])
    prescription = result["items"][0]["reps"]
    assert prescription is not None
    assert (prescription["start_seconds"], prescription["end_seconds"]) == (178.7, 181.1)
    transcript[1]["start_seconds"] = 190
    transcript[1]["end_seconds"] = 192
    result, _ = pipeline.align_draft(draft, "source", 200, transcript, [])
    assert result["items"][0]["reps"] is None


@pytest.mark.parametrize("both_invalid", [False, True])
def test_invalid_optional_review_is_bounded_without_accepting_its_facts(graph_context, monkeypatch, both_invalid):
    """复查格式错误最多换密度再试一次，不采用错误事实，也不使已整理素材整批失败。"""
    settings, db, _ = graph_context
    reviews = []

    def handle(request):
        """模拟初读成功、局部事实用途字段错位及下一轮可能恢复。"""
        prompt = json.loads(request.content)["messages"][-1]["content"][0]["text"] if '/chat/' in str(request.url) else ''
        if "局部补丁接口" not in prompt:
            response = response_for(request)
            if '/chat/' in str(request.url):
                payload = response.json()
                body = json.loads(payload['choices'][0]['message']['content'])
                body['questions'] = [{'start_seconds': 0, 'end_seconds': 4, 'question': '核对轨迹'}]
                payload['choices'][0]['message']['content'] = json.dumps(body)
                return httpx.Response(200, json=payload)
            return response
        reviews.append(prompt)
        fact = {**evidence('无效事实' if len(reviews)==1 or both_invalid else '真实观察', 'observed', 0, ''),
                'scope': 'speech' if len(reviews)==1 or both_invalid else 'teaching'}
        result = {'facts': [fact], 'updates': [], 'questions': [], 'notes': []}
        return httpx.Response(200, json={'choices':[{'message':{'content':json.dumps(result)}}],
                                       'usage':{'prompt_tokens':100,'completion_tokens':100}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(pipeline, 'BailianProvider', lambda config, database: BailianProvider(config, database, client))
        pipeline.run_job('job', db, settings)
        job = db.get('jobs','job')
        assert job['status']=='review' and len(reviews)==2
        assert '无效事实' not in json.dumps(job['draft'],ensure_ascii=False)
        if both_invalid:
            assert any('复查仍有缺口' in note for note in job['draft']['notes'])
        db.update('jobs','job',status='failed')
        pipeline.run_job('job',db,settings)
        assert db.get('jobs','job')['status']=='review' and len(reviews)==2
