import copy
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from pydantic import ValidationError

from fitness_agent.config import Settings
from fitness_agent.db import Database
from fitness_agent.models import Evidence, WorkoutItem
from fitness_agent.providers import (
    ASR_PARSER_VERSION,
    AnalysisResult,
    BailianProvider,
    ConfigurationError,
    ProviderError,
    normalize_asr_result,
    parse_asr_events,
)
from fitness_agent.structure import VideoOutline


@pytest.fixture
def context(tmp_path):
    """搭建带数据库和音频文件的供应商测试上下文。"""
    settings = Settings(_env_file=None, data_dir=tmp_path, api_key="test-only", vision_input_per_million=1,
                        vision_output_per_million=2, asr_per_minute=.1)
    db = Database(settings.db_path)
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"RIFFtest")
    return settings, db, audio


def test_repaired_schema_reuses_already_paid_invalid_response(context):
    """验证已修复的模式复用已付费的无效响应。"""
    settings, db, _ = context
    # Cross-window alternatives are linked at reflection, not local extraction.
    raw = {"draft": {"title": "待关联的平替", "items": [{"name": "哈克深蹲", "role": "alternative"}]}}
    db.cache_set("invalid-json:partial", {"content": json.dumps(raw), "issues": [{"path": "draft.items.0"}]})
    with httpx.Client(transport=httpx.MockTransport(lambda request: pytest.fail("must reuse paid output"))) as client:
        result = BailianProvider(settings, db, client).json_completion("local", AnalysisResult, [], "partial")
    assert result["draft"]["items"][0]["alternative_to"] is None
    assert db.cache_get("partial") is not None and not db.cost_history()


def test_uploaded_food_image_uses_actual_image_label_and_only_vision_config(context):
    """饮食照片不是视频抽帧，缺少无关ASR价格不能阻止视觉识别。"""
    from fitness_agent.personal_intakes import IntakeObservation

    settings, db, _ = context
    settings.asr_per_minute, settings.asr_model = None, ""
    image = settings.data_dir / 'synthetic.jpg'
    image.write_bytes(b'synthetic-image-bytes')

    def handle(request):
        """校验真实HTTP载荷的图片身份，返回严格空结果而非示例餐。"""
        payload = json.loads(request.content)
        content = payload['messages'][1]['content']
        assert content[1]['text'] == '画面编号 1，用户上传的图片：'
        assert content[2]['image_url']['url'].startswith('data:image/jpeg;base64,')
        return httpx.Response(200, json={'choices': [{'message': {'content': '{"items":[]}'}}],
                                        'usage': {'prompt_tokens': 100, 'completion_tokens': 10}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = BailianProvider(settings, db, client).json_completion('饮食图片', IntakeObservation,
                    [{'path': str(image), 'max_side': 1536}], 'food-image', max_tokens=4096)
    assert result == {'items': [], 'warnings': []} and db.budget_summary()['spent'] > 0


def test_audio_transcription_does_not_require_unrelated_vision_prices(context):
    """语音步骤独立验证其模型和按时长价格，仍由同一预算账本预留。"""
    settings, db, audio = context
    settings.vision_model, settings.vision_input_per_million, settings.vision_output_per_million = '', None, None
    event = 'data:' + json.dumps({'output': {'text': '合成语音'}, 'usage': {'duration': 1}}) + '\n\n'
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200,
        headers={'content-type': 'text/event-stream'}, content=event))) as client:
        result = BailianProvider(settings, db, client).transcribe(audio, 0, 1, 'audio-only')
    assert result['text'] == '合成语音' and db.budget_summary()['spent'] == round(.1/60, 8)


@pytest.mark.parametrize("cached", [True, False])
def test_outline_wrong_level_is_repaired_for_cached_and_fresh_responses(context, cached):
    """验证总览字段归位同时覆盖已付费缓存和新响应，无需额外修复调用。"""
    settings, db, _ = context
    raw = {"segments": [{"start_seconds": 1, "end_seconds": 2, "kind": "alternative",
                         "title": "平替", "summary": "说明",
                         "evidence": {"value": "可选", "kind": "explicit", "quote": "改用哑铃",
                                      "related_title": "俯身侧平举"}}]}
    content = json.dumps(raw, ensure_ascii=False)
    if cached:
        db.cache_set("invalid-json:outline", {"content": content})
    calls = []

    def handle(request):
        """统计付费请求，已缓存的输出不应再次访问模型。"""
        assert not cached
        calls.append(1)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}],
                                        "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = BailianProvider(settings, db, client).json_completion("outline", VideoOutline, [], "outline")
    assert result["segments"][0]["related_title"] == "俯身侧平举"
    assert result["segments"][0]["evidence"]["quote"] == "改用哑铃"
    assert "related_title" not in result["segments"][0]["evidence"]
    assert db.cache_get("outline") == result
    assert len(calls) == len(db.cost_history()) == (0 if cached else 1)


def test_invalid_output_error_reports_field_paths_not_raw_values(context):
    """验证无效输出错误上报字段路径而非原始值。"""
    settings, db, _ = context
    response = {"choices": [{"message": {"content": json.dumps({"draft": {"title": "test", "items": [{"name": "x", "sets": "private-input"}]}})}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
    with (httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=response))) as client,
          pytest.raises(ProviderError, match=r"draft.items.0.sets") as error):
        BailianProvider(settings, db, client).json_completion("local", AnalysisResult, [], "invalid")
    assert "private-input" not in str(error.value)
    assert db.cache_get("invalid-json:invalid")["issues"]


@pytest.mark.parametrize("cached", [True, False])
def test_missing_prescription_envelopes_stay_missing_and_reuse_paid_output(context, cached):
    """验证未知处方归为空值，真实要点不丢失，缓存修复不额外收费。"""
    settings, db, _ = context
    empty = {"value": None, "kind": "inferred", "source_id": None, "start_seconds": None,
             "end_seconds": None, "quote": None, "needs_review": True}
    cue = {"value": "脚掌保持贴住踏板", "kind": "explicit", "quote": "脚掌保持贴住踏板",
           "start_seconds": 1, "end_seconds": 2}
    item = {"name": "腿举", "cues": [cue],
            **{field: copy.deepcopy(empty) for field in ("sets", "reps", "duration_seconds", "rest_seconds")}}
    raw = {"draft": {"title": "未知处方", "items": [item]}}
    before = copy.deepcopy(raw)
    content = json.dumps(raw, ensure_ascii=False)
    if cached:
        db.cache_set("invalid-json:missing", {"content": content})
    calls = []

    def handle(request):
        """缓存场景禁止访问模型，新响应仅允许一次请求。"""
        assert not cached
        calls.append(1)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}],
                                        "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = BailianProvider(settings, db, client).json_completion("test", AnalysisResult, [], "missing")
    output = result["draft"]["items"][0]
    assert all(output[field] is None for field in ("sets", "reps", "duration_seconds", "rest_seconds"))
    assert output["cues"] == [Evidence.model_validate(cue).model_dump()]
    assert raw == before and db.cache_get("missing") == result
    assert len(calls) == len(db.cost_history()) == (0 if cached else 1)


def test_missing_prescription_does_not_hide_existing_quotes_or_invalid_evidence():
    """验证有引用、缺值及不合法的证据仍报错，数值零不被当成缺失。"""
    empty = {"value": None, "kind": "inferred"}
    invalid = [dict(empty, quote="可能说了三组，需核对"), dict(empty, unexpected="不能忽略"),
               dict(empty, kind="unknown"), dict(empty, start_seconds=5, end_seconds=3),
               dict(empty, quote=[]), {"kind": "inferred"}]
    for candidate in invalid:
        with pytest.raises(ValidationError):
            WorkoutItem(name="腿举", sets=candidate)
    with pytest.raises(ValidationError):
        Evidence.model_validate(empty)
    zero = WorkoutItem(name="腿举", rest_seconds={"value": 0, "kind": "explicit", "quote": "不休息"})
    assert zero.rest_seconds.value == 0


def test_invalid_scalar_union_errors_are_grouped_without_losing_local_diagnostics(context):
    """验证页面不重复列出同一字段的三种类型分支，本地仍保存完整诊断。"""
    settings, db, _ = context
    content = json.dumps({"draft": {"title": "test", "items": [{"name": "x", "sets": {
        "value": [], "kind": "explicit"}, "reps": {"value": {}, "kind": "explicit"}}]}})
    response = {"choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
    with (httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=response))) as client,
          pytest.raises(ProviderError) as error):
        BailianProvider(settings, db, client).json_completion("test", AnalysisResult, [], "bad-values")
    assert str(error.value).count("draft.items.0.sets.value") == 1
    assert str(error.value).count("draft.items.0.reps.value") == 1
    assert ".value.str" not in str(error.value)
    assert len(db.cache_get("invalid-json:bad-values")["issues"]) == 6


def test_concurrent_same_cached_call_is_billed_once(context):
    """验证并发相同缓存调用只计费一次。"""
    settings, db, _ = context
    entered, release = threading.Event(), threading.Event()
    calls = []

    def handle(request):
        """记录一次调用并等待释放后返回响应。"""
        calls.append(1)
        entered.set()
        assert release.wait(5)
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"draft":{"title":"test"}}'}}],
                                       "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client, ThreadPoolExecutor(2) as pool:
        providers = [BailianProvider(settings, Database(db.path), client) for _ in range(2)]
        first = pool.submit(providers[0].json_completion, "test", AnalysisResult, [], "same-call")
        assert entered.wait(5)
        second = pool.submit(providers[1].json_completion, "test", AnalysisResult, [], "same-call")
        release.set()
        assert first.result(5) == second.result(5)
    assert len(calls) == 1 and len(db.cost_history()) == 1


def sentence_event(sentence_id=1, begin=760, end=3800, text="每组做10次", done=True):
    """构造一条 ASR 句子事件。"""
    return {"output": {"text": text, "sentence": {"sentence_id": sentence_id, "sentence_end": done,
            "begin_time": begin, "end_time": end, "text": text, "words": [{"begin_time": begin, "end_time": end,
            "text": text, "punctuation": "。", "fixed": True}]}}, "usage": {"duration": 4}}


def test_asr_uses_only_final_timestamps_and_offsets():
    """验证 ASR 只使用最终时间戳和偏移。"""
    parsed = parse_asr_events([sentence_event(begin=700, done=False), sentence_event(), sentence_event(sentence_id=2, begin=999999)], 178, 180)
    assert len(parsed["sentences"]) == 1
    sentence = parsed["sentences"][0]
    assert sentence["start_seconds"] == 178.76
    assert sentence["end_seconds"] == 181.8
    assert sentence["words"][0]["start_seconds"] == 178.76


def test_text_without_timestamps_not_fabricated():
    """验证无时间戳的文本不会被伪造。"""
    parsed = parse_asr_events([{"output": {"text": "每组做10次"}}], 178, 180)
    assert parsed["sentences"] == []
    assert parsed["warnings"]


def snapshot_event(words, sentence_id, done=True):
    """构造一条 ASR 快照事件。"""
    text = "".join(word["text"] for word in words)
    return {"output": {"text": text, "sentence": {
        "sentence_id": sentence_id, "sentence_end": done, "text": text,
        "begin_time": words[0]["begin_time"], "end_time": words[-1]["end_time"], "words": words,
    }}, "usage": {"duration": 30}}


def test_cumulative_sse_snapshots_split_at_real_words_and_keep_later_repetition():
    """验证累积 SSE 快照按真实词切分并保留后续重复。"""
    words = [{"text": "深蹲。", "begin_time": 1000, "end_time": 2000},
             {"text": "每组", "begin_time": 2500, "end_time": 3000},
             {"text": "10次。", "begin_time": 3000, "end_time": 4000}]
    repeat = [{"text": "深蹲。", "begin_time": 21000, "end_time": 22000}]
    events = [snapshot_event(words[:1], 1), snapshot_event(words, 2),
              snapshot_event(repeat, 3), snapshot_event(repeat, 4, done=False)]
    parsed = parse_asr_events(events, 178, 30)
    assert [(row["text"], row["start_seconds"], row["end_seconds"]) for row in parsed["sentences"]] == [
        ("深蹲。", 179, 180), ("每组10次。", 180.5, 182), ("深蹲。", 199, 200),
    ]
    assert parsed["parser_version"] == ASR_PARSER_VERSION
    assert parsed["usage"] == {"duration": 30}
    assert normalize_asr_result(parsed, 178, 30) == parsed


def test_snapshot_collapse_needs_same_start_and_matching_prefix():
    """验证快照折叠需要相同起点和匹配前缀。"""
    raw = {"text": "", "usage": {}, "warnings": [], "sentences": [
        {"text": "先做深蹲", "start_seconds": 1, "end_seconds": 3, "words": []},
        {"text": "先做深蹲，再做硬拉", "start_seconds": 1, "end_seconds": 7, "words": []},
        {"text": "先做深蹲", "start_seconds": 8, "end_seconds": 10, "words": []},
        {"text": "先做划船", "start_seconds": 1, "end_seconds": 4, "words": []},
    ]}
    result = normalize_asr_result(raw, 0, 30)
    assert [(row["text"], row["start_seconds"]) for row in result["sentences"]] == [
        ("先做划船", 1), ("先做深蹲，再做硬拉", 1), ("先做深蹲", 8),
    ]


def test_long_unpunctuated_text_splits_only_on_existing_word_endpoints():
    """验证长段无标点文本只在已有词边界切分。"""
    words = [{"text": str(i), "begin_time": i * 1000, "end_time": (i + 1) * 1000} for i in range(50)]
    result = parse_asr_events([snapshot_event(words, 1)], 100, 60)
    assert len(result["sentences"]) == 3
    assert "".join(row["text"] for row in result["sentences"]) == "".join(w["text"] for w in words)
    for row in result["sentences"]:
        assert row["start_seconds"] == row["words"][0]["start_seconds"]
        assert row["end_seconds"] == row["words"][-1]["end_seconds"]


def test_incomplete_word_alignment_does_not_fabricate_sentence_times():
    """验证不完整词对齐不会伪造句子时间。"""
    raw = {"text": "做深蹲。再做硬拉。", "sentences": [{
        "text": "做深蹲。再做硬拉。", "start_seconds": 1, "end_seconds": 10,
        "words": [{"text": "做深蹲。", "start_seconds": 1, "end_seconds": 3}],
    }], "usage": {}, "warnings": []}
    assert normalize_asr_result(raw, 0, 20)["sentences"] == raw["sentences"]


@pytest.mark.parametrize("begin,end,expected", [(100100, 100200, []), (99900, 100200, [(99.9, 100)])])
def test_tail_tolerance_cannot_invert_sentence_or_word_bounds(begin, end, expected):
    """验证尾部容差不能颠倒句子或词边界。"""
    parsed = parse_asr_events([sentence_event(begin=begin, end=end)], 0, 100)
    assert [(row["start_seconds"], row["end_seconds"]) for row in parsed["sentences"]] == expected
    for row in parsed["sentences"]:
        assert [(word["start_seconds"], word["end_seconds"]) for word in row["words"]] == expected


def test_out_of_range_tail_word_is_ignored_inside_valid_sentence():
    """验证越界尾部词在有效句子内被忽略。"""
    event = snapshot_event([{"text": "有效。", "begin_time": 1000, "end_time": 2000},
                            {"text": "越界。", "begin_time": 100100, "end_time": 100200}], 1)
    result = parse_asr_events([event], 0, 100)
    assert len(result["sentences"]) == 1
    assert [word["text"] for word in result["sentences"][0]["words"]] == ["有效。"]
    assert result["sentences"][0]["end_seconds"] == 100


def test_legacy_cache_is_normalized_once_without_configuration_or_paid_request(context, monkeypatch):
    """验证旧缓存只规范化一次且无需配置或付费请求。"""
    settings, db, audio = context
    settings.api_key = ""
    words = [{"text": "深蹲。", "start_seconds": 179, "end_seconds": 180},
             {"text": "硬拉。", "start_seconds": 181, "end_seconds": 182}]
    legacy = {"text": "深蹲。硬拉。", "usage": {"duration": 30}, "warnings": ["原有提醒"], "sentences": [
        {"text": "深蹲。", "start_seconds": 179, "end_seconds": 180, "words": words[:1]},
        {"text": "深蹲。硬拉。", "start_seconds": 179, "end_seconds": 182, "words": words},
        {"text": "无效尾部", "start_seconds": 208.1, "end_seconds": 208, "words": []},
    ]}
    db.cache_set("legacy", legacy)
    writes = []
    original = db.cache_set
    monkeypatch.setattr(db, "cache_set", lambda key, value: writes.append(key) or original(key, value))
    with httpx.Client(transport=httpx.MockTransport(lambda request: pytest.fail("cached ASR must not be billed"))) as client:
        provider = BailianProvider(settings, db, client)
        result = provider.transcribe(audio, 178, 30, "legacy")
        assert provider.transcribe(audio, 178, 30, "legacy") == result
    assert [row["text"] for row in result["sentences"]] == ["深蹲。", "硬拉。"]
    assert result["parser_version"] == ASR_PARSER_VERSION
    assert result["usage"] == legacy["usage"]
    assert "原有提醒" in result["warnings"] and len(result["warnings"]) == 2
    assert db.cache_get("legacy") == result and writes == ["legacy"]
    assert db.cost_history() == []


@pytest.mark.parametrize("method", ["analyze", "review"])
def test_prompts_send_sentence_context_without_mutating_local_word_evidence(context, monkeypatch, method):
    """验证提示词发送句子语境且不改动本地词证据。"""
    settings, db, _ = context
    transcript = [{"text": "深蹲做10次。", "start_seconds": 1, "end_seconds": 3,
                   "words": [{"text": "深蹲", "start_seconds": 1, "end_seconds": 2}]}]
    before = copy.deepcopy(transcript)
    prompts = []
    with httpx.Client(transport=httpx.MockTransport(lambda request: pytest.fail("request should be captured"))) as client:
        provider = BailianProvider(settings, db, client)
        monkeypatch.setattr(provider, "json_completion", lambda prompt, *args: prompts.append(prompt) or {})
        if method == "analyze":
            provider.analyze("source", "训练", 0, 10, transcript, [], "key")
            context_text = prompts[0].split("转写数据：", 1)[1]
        else:
            provider.review("source", 0, 10, [], transcript, [], "检查", "key")
            context_text = prompts[0].split("本段转写：", 1)[1]
    assert json.loads(context_text) == [{"text": "深蹲做10次。", "start_seconds": 1, "end_seconds": 3}]
    assert '"words"' not in context_text
    assert "notes仅用于缺失、冲突或处理说明" in prompts[0]
    assert transcript == before


@pytest.mark.parametrize("model,vocabulary", [
    ("fun-asr-flash-2026-06-15", {}),
    ("fun-asr-flash-2026-06-15", {"深蹲": 3}),
    ("qwen-audio-3.0-asr-flash", {}),
    ("qwen-audio-3.0-asr-flash", {"深蹲": 3, "罗马尼亚硬拉": 5}),
])
def test_real_asr_wire_shape_and_persistent_cache(context, model, vocabulary):
    """验证真实 ASR 请求格式与持久缓存。"""
    settings, db, audio = context
    settings.asr_model = model
    settings.asr_vocabulary = vocabulary
    requests = []

    def handle(request):
        """校验请求格式并返回 SSE 事件响应。"""
        requests.append(request)
        payload = json.loads(request.content)
        assert payload["model"] == model
        assert request.headers["X-DashScope-SSE"] == "enable"
        assert payload["input"]["messages"][0]["content"][0]["input_audio"]["data"].startswith("data:audio/wav;base64,")
        expected = {"format": "wav", "sample_rate": "16000"}
        if model == "qwen-audio-3.0-asr-flash" and vocabulary:
            expected["vocabulary"] = vocabulary
        assert payload["parameters"] == expected
        event = "data:" + json.dumps(sentence_event()) + "\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=event)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        provider = BailianProvider(settings, db, client)
        first = provider.transcribe(audio, 178, 180, "cache-asr")
        assert provider.transcribe(audio, 178, 180, "cache-asr") == first
    assert len(requests) == 1
    assert first["sentences"][0]["start_seconds"] == 178.76
    assert db.budget_summary()["spent"] == pytest.approx(4 / 60 * .1)
    assert db.budget_summary()["reserved"] == 0


@pytest.mark.parametrize("model", [
    "qwen-audio-3.1-asr-flash", "qwen-audio-3.1-asr-flash-message",
    "qwen-audio-3.0-asr-flash-streaming", "qwen-audio-3.0-asr-flash-filetrans",
    "fun-asr-flash-8k-realtime", "fun-asr-flash-unknown", "fun-asr", "qwen3-asr-flash",
])
def test_unsupported_asr_protocol_or_billing_never_sends_or_reserves(context, model):
    """验证不支持的 ASR 协议或计费模式不会发送或预留。"""
    settings, db, audio = context
    settings.asr_model = model
    with (
        httpx.Client(transport=httpx.MockTransport(lambda request: pytest.fail("must not call incompatible model"))) as client,
        pytest.raises(ConfigurationError, match="独立接口或计费适配"),
    ):
        BailianProvider(settings, db, client).transcribe(audio, 0, 180, "unsupported")
    assert db.cost_history() == []


def test_missing_prices_prevents_network_request(context):
    """验证缺少价格会阻止网络请求。"""
    settings, db, audio = context
    settings.asr_per_minute = None
    with (
        httpx.Client(transport=httpx.MockTransport(lambda request: pytest.fail("must not call provider"))) as client,
        pytest.raises(ConfigurationError),
    ):
        BailianProvider(settings, db, client).transcribe(audio, 0, 180, "missing")
    assert db.cost_history() == []


def test_duplicate_reservation_does_not_send_paid_call(context, monkeypatch):
    """验证重复预留不会发送付费调用。"""
    settings, db, audio = context
    monkeypatch.setattr(db, "reserve_cost", lambda *args: False)
    with (
        httpx.Client(transport=httpx.MockTransport(lambda request: pytest.fail("must not pay twice"))) as client,
        pytest.raises(ProviderError, match="重复付费"),
    ):
        BailianProvider(settings, db, client).transcribe(audio, 0, 180, "same")


def test_timeout_is_conservatively_charged_and_retry_has_new_reservation(context):
    """验证超时被保守计费且重试使用新预留。"""
    settings, db, audio = context

    def fail(request):
        """抛出读取超时异常以模拟失败。"""
        raise httpx.ReadTimeout("secret must not surface", request=request)

    with httpx.Client(transport=httpx.MockTransport(fail)) as client:
        for _ in range(2):
            with pytest.raises(ProviderError) as error:
                BailianProvider(settings, db, client).transcribe(audio, 0, 180, "same-cache")
            assert "secret" not in str(error.value)
    assert len(db.cost_history()) == 2
    assert db.budget_summary()["spent"] == pytest.approx(.6)
    assert db.cache_get("same-cache") is None


def test_vision_structural_failure_still_records_actual_usage(context):
    """验证视觉结构失败仍记录实际用量。"""
    settings, db, _ = context

    def handle(request):
        """校验响应格式并返回结构错误的 JSON。"""
        payload = json.loads(request.content)
        assert payload["response_format"] == {"type": "json_object"}
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"invented":"schema"}'}}],
                                        "usage": {"prompt_tokens": 100, "completion_tokens": 20}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client, pytest.raises(ProviderError):
        BailianProvider(settings, db, client).json_completion("test", AnalysisResult, [], "invalid-json")
    assert db.budget_summary()["spent"] == pytest.approx(.00014)
    assert db.cache_get("invalid-json") is None
