"""主动视觉复查：真实裁剪、模型回看、预算和失败重放的行为检查。"""
import json
import shutil
import struct
import subprocess
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_pipeline import graph_context as pipeline_graph_context
from test_pipeline import response_for

from fitness_agent import media, pipeline
from fitness_agent.api import create_app
from fitness_agent.config import Settings
from fitness_agent.db import Database
from fitness_agent.domain import exact_prescription
from fitness_agent.models import InspectionView
from fitness_agent.providers import BailianProvider, ReviewResult
from fitness_agent.video_agents import evidence_catalog, organize_video

graph_context = pipeline_graph_context


@pytest.mark.parametrize("view", [
    {"timestamps": [float("nan")]}, {"timestamps": [float("inf")]}, {"timestamps": [-1]},
    {"timestamps": []}, {"timestamps": [0] * 5},
    {"timestamps": [0], "region": {"x": .8, "y": 0, "width": .3, "height": 1}},
    {"timestamps": [0], "region": {"x": 0, "y": 0, "width": 0, "height": 1}},
    {"timestamps": [0], "path": "C:/private.png"},
])
def test_inspection_rejects_invalid_model_arguments(view):
    """模型只能选择有限时间点和合法区域，不能传文件路径或非有限数。"""
    with pytest.raises(ValidationError):
        InspectionView.model_validate(view)


def test_inspection_validates_all_views_before_decoding(tmp_path, monkeypatch):
    """后面的取景越界也必须在任何磁盘或解码操作前拒绝。"""
    monkeypatch.setattr(media, "_run", lambda *args, **kwargs: pytest.fail("invalid request decoded"))
    output = tmp_path / "frames"
    for views in ([{"timestamps": [1]}, {"timestamps": [10]}], [{"timestamps": [1]}] * 7):
        with pytest.raises(ValueError):
            media.inspect_frames(tmp_path / "video.mp4", output, views, 10)
    assert not output.exists()


def test_real_inspection_crops_original_pixels_and_keeps_views_separate(tmp_path, monkeypatch):
    """真实视频先裁剪后缩放，同一时刻的整帧和局部缓存互不覆盖。"""
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg not installed")
    video = tmp_path / "original.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=red:s=1920x1080:r=2:d=2",
                    "-vf", "drawbox=x=960:y=0:w=960:h=1080:color=blue:t=fill,drawbox=x=0:y=0:w=iw:h=ih:color=yellow:t=fill:enable='gte(t,1)'",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)], check=True)
    region = {"x": .5, "y": 0, "width": .5, "height": 1}
    views = [{"timestamps": [0]}, {"timestamps": [0, 1], "region": region}]
    frames = media.inspect_frames(video, tmp_path / "frames", views, 2)
    assert len({frame["path"] for frame in frames}) == 3
    sizes = [struct.unpack(">II", Path(frame["path"]).read_bytes()[16:24]) for frame in frames]
    assert sizes == [(1536, 864), (960, 1080), (960, 1080)]
    for frame, color in zip(frames[1:], ((0, 0, 255), (255, 255, 0)), strict=True):
        pixel = subprocess.run(["ffmpeg", "-v", "error", "-i", frame["path"], "-vf", "scale=1:1",
                                "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], check=True, capture_output=True).stdout
        assert all(abs(actual - expected) < 15 for actual, expected in zip(pixel, color, strict=True))
        assert frame["region"] == region and frame["media_type"] == "image/png"
    monkeypatch.setattr(media, "_run", lambda *args, **kwargs: pytest.fail("cache decoded again"))
    assert media.inspect_frames(video, tmp_path / "frames", views, 2) == frames


def test_model_selects_cross_segment_crops_and_retry_reuses_paid_round(graph_context, monkeypatch):
    """第二轮按第一轮要求比较远处画面，网络失败重试不重复付费第一轮。"""
    settings, db, _ = graph_context
    region = {"x": 0, "y": .75, "width": 1, "height": .25}
    views = [{"timestamps": [1], "region": region}, {"timestamps": [8], "region": region}]
    calls, review_payloads, decoded = [], [], []

    def inspect(path, output, selected, duration):
        """只替换解码层，真实 HTTP 封装和模型返回协议仍走生产代码。"""
        assert path.name == "original.mp4" and selected == views and duration == 10
        decoded.append(selected)
        frames = []
        for timestamp in (1, 8):
            target = settings.data_dir / f"crop-{timestamp}.png"
            target.write_bytes(b"PNG-test-frame")
            frames.append({"path": str(target), "timestamp": timestamp, "region": region,
                           "max_side": 1536, "media_type": "image/png"})
        return frames

    def handle(request):
        """模拟先发现字幕疑点、再主动回看，以及第二轮的一次网络故障。"""
        calls.append(str(request.url))
        if "/chat/completions" not in str(request.url):
            return response_for(request)
        payload = json.loads(request.content)
        content = payload["messages"][1]["content"]
        prompt = content[0]["text"]
        if "局部补丁接口" not in prompt:
            result = json.loads(response_for(request).json()["choices"][0]["message"]["content"])
            result["questions"] = [{"start_seconds": 0, "end_seconds": 2, "question": "核对标题中的组数"}]
        else:
            review_payloads.append(content)
            if len(review_payloads) == 1:
                result = {"notes": ["需要比较开头和结尾的标题字幕"], "questions": [
                    {"start_seconds": 0, "end_seconds": 2, "question": "放大开头字幕", "views": views[:1]},
                    {"start_seconds": 7, "end_seconds": 9, "question": "与结尾比较", "views": views[1:]}]}
            else:
                assert "需要比较开头和结尾的标题字幕" in prompt and "剩余复查轮次 0" in prompt
                images = [row for row in content if row["type"] == "image_url"]
                assert len(images) == 2 and all(row["image_url"]["url"].startswith("data:image/png;base64,") for row in images)
                assert "局部裁剪" in content[1]["text"] and "8.000000" in content[3]["text"]
                if len(review_payloads) == 2:
                    return httpx.Response(503)
                result = {"captions": [{"frame_number": 2, "text": "3组"}]}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(result)}}],
                                        "usage": {"prompt_tokens": 100, "completion_tokens": 100}})

    monkeypatch.setattr(media, "inspect_frames", inspect)
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(pipeline, "BailianProvider", lambda config, database: BailianProvider(config, database, client))
        pipeline.run_job("job", db, settings)
        assert db.get("jobs", "job")["status"] == "failed"
        pipeline.run_job("job", db, settings)
        assert db.get("jobs", "job")["status"] == "review", db.get("jobs", "job").get("error")
        pipeline.run_job("job", db, settings)
    assert len(calls) == 5 and len(review_payloads) == 3 and len(decoded) == 2
    assert not any("复查仍不明确" in note for note in db.get("jobs", "job")["warnings"])
    assert [frame["timestamp"] for frame in db.get("sources", "source")["frames"] if frame.get("region")] == [1, 8]
    # 新来源复用完整缓存时，也要保留裁剪及核验记录，不能只留下文字结论。
    db.put("sources", "copy", {**db.get("sources", "source"), "id": "copy"})
    db.put("jobs", "copy-job", {"id": "copy-job", "source_id": "copy", "status": "queued"})
    with httpx.Client(transport=httpx.MockTransport(lambda request: pytest.fail("cache called model"))) as client:
        monkeypatch.setattr(pipeline, "BailianProvider", lambda config, database: BailianProvider(config, database, client))
        pipeline.run_job("copy-job", db, settings)
    assert db.get("jobs", "copy-job")["status"] == "review"
    assert db.get("sources", "copy")["frames"] == db.get("sources", "source")["frames"]


def test_out_of_video_request_stays_unresolved_without_paid_review(graph_context, monkeypatch):
    """时长外的请求没有画面，不应调用模型或清除疑点。"""
    settings, db, _ = graph_context
    calls = []

    def handle(request):
        """让核验请求合法结构但越过实际时长的取景。"""
        calls.append(str(request.url))
        response = response_for(request)
        if "/chat/completions" in str(request.url):
            body = response.json()
            result = json.loads(body["choices"][0]["message"]["content"])
            result["questions"] = [{"start_seconds": 0, "end_seconds": 2, "question": "比较标题", "views": [{"timestamps": [100]}]}]
            body["choices"][0]["message"]["content"] = json.dumps(result)
            return httpx.Response(200, json=body)
        return response

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(pipeline, "BailianProvider", lambda config, database: BailianProvider(config, database, client))
        pipeline.run_job("job", db, settings)
    job = db.get("jobs", "job")
    assert job["status"] == "review" and len(calls) == 2
    assert any("复查仍不明确" in note for note in job["warnings"])
    assert all(frame["timestamp"] < 10 for frame in db.get("sources", "source")["frames"])


def test_png_evidence_api_keeps_crop_metadata_and_path_boundary(tmp_path):
    """来源页面可读取裁剪 PNG，仍不能读取应用目录外的文件。"""
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", access_token="test")
    app = create_app(settings, run_workers=False)
    inside = settings.data_dir / "crop.png"
    inside.write_bytes(b"PNG-evidence")
    outside = tmp_path / "private.png"
    outside.write_bytes(b"private")
    region = {"x": 0, "y": .75, "width": 1, "height": .25}
    app.state.db.put("sources", "s", {"id": "s", "frames": [
        {"timestamp": 1, "path": str(inside), "region": region}, {"timestamp": 1, "path": str(outside)}]})
    with TestClient(app, headers={"X-Access-Token": "test"}) as client:
        public = client.get("/api/sources/s/analysis").json()
        assert public["frames"][0]["region"] == region and "path" not in public["frames"][0]
        response = client.get(public["frames"][0]["url"])
        assert response.status_code == 200 and response.content == b"PNG-evidence"
        assert response.headers["content-type"] == "image/png"
        assert client.get(public["frames"][1]["url"]).status_code == 404


def test_high_resolution_reservation_and_paid_cache(tmp_path):
    """高清图片提高预留费用，重复同一调用只读已付费缓存。"""
    settings = Settings(_env_file=None, data_dir=tmp_path, api_key="unused", vision_input_per_million=1,
                        vision_output_per_million=2, asr_per_minute=.1)
    db = Database(settings.db_path)
    image = tmp_path / "frame.png"
    image.write_bytes(b"PNG-test")
    calls = []

    def handle(request):
        """缺失用量时必须采用保守估价，不把费用算为零。"""
        calls.append(1)
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        provider = BailianProvider(settings, db, client)
        frame = {"timestamp": 0, "path": str(image)}
        provider.json_completion("检查", ReviewResult, [frame], "small", max_tokens=32)
        small = db.budget_summary()["spent"]
        provider.json_completion("检查", ReviewResult, [{**frame, "max_side": 1536}], "large", max_tokens=32)
        total = db.budget_summary()["spent"]
        assert total - small > small + .012
        provider.json_completion("检查", ReviewResult, [{**frame, "max_side": 1536}], "large", max_tokens=32)
        assert db.budget_summary()["spent"] == total and len(calls) == 2


def test_visual_facts_must_point_to_returned_frames_not_requested_views():
    """申请了但没返回的画面不能获得事实来源编号的背书。"""
    fact = {"value": "3组", "kind": "explicit", "origin": "subtitle", "quote": "3组", "scope": "prescription", "reviewed": True}
    region = {"x": 0, "y": .75, "width": 1, "height": .25}
    reviews = [{"request": {"views": [{"timestamps": [1, 8]}]}, "frames": [{"timestamp": 1, "region": region}],
                "result": {"facts": [{**fact, "start_seconds": 1}, {**fact, "start_seconds": 8}]}}]
    catalog = evidence_catalog([], [], {}, reviews)
    assert catalog["f0"]["kind"] == "explicit" and catalog["f0"]["inspection_views"] == [{"timestamp": 1, "region": region}]
    assert catalog["f1"]["kind"] == "inferred" and catalog["f1"]["needs_review"] and catalog["f1"]["start_seconds"] is None
    assert all("reviewed" not in row for row in catalog.values())


def test_followup_combines_views_without_exceeding_budget():
    """分成多个问题的取景仍共享一次调用；超额选择不能被静默标为已解决。"""
    questions = [{"start_seconds": 0, "end_seconds": 2, "question": "标题", "views": [{"timestamps": [i]} for i in range(6)]},
                 {"start_seconds": 100, "end_seconds": 102, "question": "结尾", "views": [{"timestamps": [100]}]}]
    request = pipeline._followup_inspection(questions)
    assert len(request["views"]) == 6 and request["omitted_views"] == 1
    assert "标题" in request["question"] and "结尾" in request["question"]
    assert len(questions[0]["views"]) == 6 and questions[0]["question"] == "标题"


def test_caption_reaches_combination_prescription_through_grounding(tmp_path):
    """字幕按实际图编号绑定，再经全片整理与处方校验保留组合三组，不误用口播第一组。"""
    settings = Settings(_env_file=None, data_dir=tmp_path, api_key="unused", vision_input_per_million=1,
                        vision_output_per_million=2, asr_per_minute=.1)
    db = Database(settings.db_path)
    image = tmp_path / "caption.png"
    image.write_bytes(b"PNG-test")
    region = {"x": 0, "y": .4, "width": 1, "height": .6}
    frames = [{"path": str(image), "timestamp": 230}, {"path": str(image), "timestamp": 232, "region": region}]
    text = "动作一：蝴蝶机夹胸+俯卧撑（3组）"
    speech = [{"text": "刚才是正式组第一组", "start_seconds": 234, "end_seconds": 236}]
    calls = []

    def handle(request):
        """视觉响应仅负责逐字抄字幕，不提供可伪造的来源、时间或人工确认字段。"""
        calls.append(1)
        payload = json.loads(request.content)
        assert "画面编号 2" in payload["messages"][1]["content"][3]["text"]
        result = {"captions": [{"frame_number": 2, "text": text}]}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(result)}}],
                                        "usage": {"prompt_tokens": 100, "completion_tokens": 100}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        provider = BailianProvider(settings, db, client)
        result = provider.review("source", 230, 240, [], speech, frames, "标题写了几组", "caption")
        assert provider.review("source", 230, 240, [], speech, frames, "标题写了几组", "caption") == result
    assert len(calls) == 1 and db.cache_get("caption") == result
    reviews = [{"frames": frames, "result": result}]
    catalog = evidence_catalog([], speech, {}, reviews)
    fact = catalog["f0"]
    assert fact["origin"] == "subtitle" and fact["kind"] == "explicit" and fact["scope"] == "unknown"
    assert fact["quote"] == text and fact["start_seconds"] == fact["end_seconds"] == 232
    assert fact["inspection_views"] == [{"timestamp": 232, "region": region}] and "reviewed" not in fact
    sets = {"value": 3, "kind": "explicit", "quote": text, "origin": "subtitle", "scope": "prescription",
            "start_seconds": 232, "end_seconds": 232, "basis": ["f0"]}
    draft = {"title": "胸训", "items": [{"id": "a", "name": "蝴蝶机夹胸"}, {"id": "b", "name": "俯卧撑"}],
             "combinations": [{"id": "g", "title": "组合", "kind": "superset", "item_ids": ["a", "b"],
                               "sets": sets, "evidence": {**sets, "value": "蝴蝶机夹胸+俯卧撑"}}]}

    class TextOrganizer:
        """固定模型输出，仅验证生产链路的证据约束，不冒充真实模型内容验收。"""

        def json_completion(self, prompt, schema, key):
            """整理和独立核验都接收原始字幕目录，随后运行真实来源校验。"""
            assert text in prompt and "刚才是正式组第一组" in prompt
            output = {"draft": draft} if key.endswith(":verify") else draft
            return schema.model_validate(output).model_dump()

    checked = organize_video(TextOrganizer(), "胸训", [], speech, {}, "text", reviews)
    final, _ = pipeline.align_draft(checked["draft"], "source", 300, speech, frames)
    assert exact_prescription(final["combinations"][0]["sets"], "sets") == 3
    assert final["combinations"][0]["sets"]["source_id"] == "source"
    assert all(item["sets"] is None for item in final["items"])


@pytest.mark.parametrize("number", [0, -1, True, 1.5, 2])
def test_caption_rejects_missing_frame_even_on_cache_replay(tmp_path, number):
    """缓存不能让不存在的画面编号或非整数绕过真实图片数量检查。"""
    settings = Settings(_env_file=None, data_dir=tmp_path)
    db = Database(settings.db_path)
    db.cache_set("caption", {"captions": [{"frame_number": number, "text": "3组"}]})
    with httpx.Client(transport=httpx.MockTransport(lambda request: pytest.fail("cache called model"))) as client:
        provider = BailianProvider(settings, db, client)
        with pytest.raises(ValidationError):
            provider.review("source", 0, 2, [], [], [{"timestamp": 1}], "标题", "caption")
