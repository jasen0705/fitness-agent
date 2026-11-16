"""视频入口下线后，仅保留历史元数据工具的离线兼容验证。"""
from fitness_agent import media


def test_platform_extraction_is_metadata_only_and_selects_one_part(monkeypatch):
    """元数据提取显式禁用下载，区分无音轨和未知，不混入其他分集。"""
    import yt_dlp
    seen = {}
    class Extractor:
        """保留 yt-dlp 的公开上下文接口，阻止任何网络和媒体下载。"""
        def __init__(self, options):
            """记录无下载配置。"""
            seen.update(options)
        def __enter__(self):
            """进入隔离提取上下文。"""
            return self
        def __exit__(self, *args):
            """关闭测试上下文。"""
        def extract_info(self, url, download):
            """返回仅一个分集，不包含媒体地址或完整文件。"""
            assert download is False and url.endswith("p=2")
            return {"entries": [{"duration": 210, "title": "分集二", "acodec": "none", "filesize": 1000}]}
    monkeypatch.setattr(yt_dlp, "YoutubeDL", Extractor)
    monkeypatch.setattr(media, "resolve_share_url", lambda text, part: "https://www.bilibili.com/video/BVtest?p=2")
    metadata = media.inspect_video_link("分享链接", 2)
    assert metadata["duration_seconds"] == 210 and metadata["has_audio"] is False and metadata["size_bytes"] == 1000
    assert seen["skip_download"] and seen["playlist_items"] == "2"
