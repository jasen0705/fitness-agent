import shutil
import socket
import subprocess
import wave

import httpx
import pytest

from fitness_agent import media


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/video/123", "http://192.168.1.1/video/123", "http://[::1]/video/123",
    "https://bilibili.com.evil.example/video/BV123", "https://user:pass@www.bilibili.com/video/BV123",
    "https://www.bilibili.com:8443/video/BV123", "file:///C:/secret.mp4",
])
def test_share_rejects_local_or_foreign_urls(url):
    """验证分享链接拒绝本地或境外 URL。"""
    with pytest.raises(media.MediaError):
        media.extract_share_url(url)


def test_share_extracts_chinese_text():
    """验证分享链接能从中文字符串中提取。"""
    assert media.extract_share_url("复制此链接打开抖音 https://v.douyin.com/abc/ 看训练！") == "https://v.douyin.com/abc/"


def test_format_selection_uses_standard_port_video_and_audio():
    """真实 yt-dlp 选择器应避开最高排序的 8082 节点，保留同清晰度 HTTPS 音视频。"""
    from yt_dlp import YoutubeDL

    formats = [
        {"format_id": "audio", "url": "https://cdn.example/audio.m4s", "protocol": "https", "ext": "m4a", "vcodec": "none", "acodec": "aac"},
        {"format_id": "public-video", "url": "https://cdn.example:443/video.m4s", "protocol": "https", "ext": "mp4", "vcodec": "h264", "acodec": "none", "height": 1920},
        {"format_id": "nonstandard-video", "url": "https://node.mcdn.bilivideo.cn:8082/video.m4s", "protocol": "https", "ext": "mp4", "vcodec": "av1", "acodec": "none", "height": 1920},
    ]
    with YoutubeDL({"quiet": True}) as downloader:
        select = downloader.build_format_selector(media.HTTP_FORMAT_SELECTOR)
        selected = list(select({"formats": formats, "has_merged_format": False, "incomplete_formats": False}))
        assert len(selected) == 1
        assert [row["format_id"] for row in selected[0]["requested_formats"]] == ["public-video", "audio"]
        assert list(select({"formats": formats[2:], "has_merged_format": False, "incomplete_formats": False})) == []


def test_dns_result_must_be_public(monkeypatch):
    """验证 DNS 解析结果必须是公网地址。"""
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [(2, 1, 6, "", ("127.0.0.1", 443))])
    with pytest.raises(media.MediaError, match="内网"):
        media.validate_public_url("https://www.bilibili.com/video/BV123", platform_only=True)


def test_short_link_rejects_redirect_before_request(monkeypatch):
    """验证短链接在发起请求前就拒绝重定向。"""
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [(2, 1, 6, "", ("8.8.8.8", 443))])
    requested = []

    def handle(request):
        """记录请求地址并返回本地重定向。"""
        requested.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client, pytest.raises(media.MediaError):
        media.resolve_share_url("https://b23.tv/abc", client=client)
    assert requested == ["https://b23.tv/abc"]


def test_bilibili_part_override_and_canonicalization(monkeypatch):
    """验证 B 站分P 覆盖与链接规范化。"""
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [(2, 1, 6, "", ("8.8.8.8", 443))])
    assert media.resolve_share_url("https://m.bilibili.com/video/BV123?p=2&evil=discard", part=3) == "https://www.bilibili.com/video/BV123?p=3"


def test_boundary_merge_deduplicates_only_overlapping_identical_speech():
    """验证边界合并只去除重叠且相同的语音。"""
    chunks = [{"sentences": [{"text": "收紧核心。", "start_seconds": 178.2, "end_seconds": 179.4}]},
              {"sentences": [{"text": "收紧核心", "start_seconds": 178.25, "end_seconds": 179.5},
                             {"text": "收紧核心", "start_seconds": 220.0, "end_seconds": 221.0}]}]
    merged = media.merge_transcripts(chunks)
    assert len(merged) == 2
    assert merged[1]["start_seconds"] == 220


@pytest.fixture
def real_video(tmp_path):
    """生成一段带音轨的真实测试视频。"""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg not installed")
    path = tmp_path / "sample.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=160x120:r=10",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000", "-t", "3.2",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)], check=True)
    return path


def test_real_media_probe_preview_audio_and_frames(real_video, tmp_path):
    """验证真实媒体的探测、预览、音频分段与抽帧。"""
    info = media.probe(real_video)
    assert 3 <= info["duration_seconds"] < 3.5 and info["has_audio"]
    preview = media.make_preview(real_video, tmp_path / "preview.mp4")
    assert media.probe(preview)["has_audio"]
    chunks = media.audio_chunks(real_video, tmp_path / "audio", info["duration_seconds"], chunk_seconds=2, overlap=.5)
    assert [row["start_seconds"] for row in chunks] == [0, 1.5]
    for chunk in chunks:
        with wave.open(chunk["path"]) as handle:
            assert (handle.getframerate(), handle.getnchannels(), handle.getsampwidth()) == (16000, 1, 2)
            assert handle.getnframes() / 16000 <= 2.01
    frames = media.sample_frames(real_video, tmp_path / "frames", 0, 3, interval=1)
    assert [frame["timestamp"] for frame in frames] == [0, 1, 2]
    with pytest.raises(media.MediaError):
        media.probe(real_video, max_seconds=1)
    with pytest.raises(media.MediaError):
        media.probe(real_video, max_bytes=2)


def test_download_redirect_rejects_local_target(monkeypatch, tmp_path):
    """验证下载重定向到本地目标时被拒绝。"""
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [(2, 1, 6, "", ("8.8.8.8", 443))])
    requested = []

    def handle(request):
        """记录请求地址并返回指向本地元数据的重定向。"""
        requested.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})

    client = httpx.Client(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: client)
    with pytest.raises(media.MediaError):
        media._download_public_file("https://cdn.example/video.mp4", tmp_path / "out.mp4", 100)
    assert len(requested) == 1


def test_initial_sampling_keeps_baseline_and_bounds_cost():
    """验证初始采样保留基线并限制成本。"""
    transcript = [{"text": "下一个动作做12次", "start_seconds": value, "end_seconds": value + .5} for value in range(62, 121, 2)]
    timestamps = media.initial_frame_times(60, 120, transcript, [59, 61, 67, 83, 93, 118, 121])
    assert set(range(60, 120, 5)).issubset(timestamps)
    assert len(timestamps) <= 20
    assert all(60 <= value < 120 for value in timestamps)
    assert any(value % 5 != 0 for value in timestamps)


def test_scene_detection_uses_original_time_after_seek(tmp_path):
    """验证场景检测在跳转后仍使用原始时间。"""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg not installed")
    path = tmp_path / "scene.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=black:s=160x120:r=10:d=2",
                    "-f", "lavfi", "-i", "color=white:s=160x120:r=10:d=2", "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
                    "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)], check=True)
    scenes = media.scene_timestamps(path, tmp_path / "cache", 1, 4)
    assert any(abs(timestamp - 2.1) <= .15 for timestamp in scenes)
    frames = media.initial_frames(path, tmp_path / "frames", 1, 4, [])
    assert any(abs(frame["timestamp"] - 2.1) <= .15 for frame in frames)
