"""本地媒体原语；网络导入仅限受支持的公开视频。"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import re
import shutil
import socket
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

import httpx

from .models import InspectionView

INSPECTION_MAX_SIDE = 1536
INSPECTION_IMAGE_TOKENS = 16384


class MediaError(RuntimeError):
    """表示媒体处理或导入过程中发生的错误。"""


PLATFORM_DOMAINS = ("bilibili.com", "b23.tv", "douyin.com", "iesdouyin.com")
# 在选择格式时排除非标准端口，避免选中后才被下载层拒绝；公网与重定向检查仍逐跳执行。
HTTP_PORT_FILTER = "[url~='^https?://[^/:]+(?::(?:80|443))?/']"
HTTP_FORMAT_SELECTOR = (
    f"bestvideo[protocol=https]{HTTP_PORT_FILTER}+bestaudio[protocol=https]{HTTP_PORT_FILTER}/"
    f"best[protocol=https]{HTTP_PORT_FILTER}/best[protocol=http]{HTTP_PORT_FILTER}"
)


def _platform_host(host: str) -> bool:
    """判断主机名是否属于受支持的视频平台域名。"""
    return any(host == domain or host.endswith("." + domain) for domain in PLATFORM_DOMAINS)


def validate_public_url(url: str, *, platform_only: bool = False, resolve: bool = True) -> str:
    """校验链接为公开的 HTTP(S) 视频地址。"""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme not in ("http", "https") or not host or parsed.username or parsed.password:
        raise MediaError("仅支持公开的 HTTP(S) 视频链接")
    try:
        port = parsed.port
    except ValueError as exc:
        raise MediaError("链接端口无效") from exc
    if port not in (None, 80, 443) or (platform_only and not _platform_host(host)):
        raise MediaError("链接必须来自 B站或抖音")
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
            raise MediaError("不能访问本机或内网地址")
        if not resolve:
            return url
        try:
            addresses = [ipaddress.ip_address(row[4][0]) for row in socket.getaddrinfo(host, port or 443, type=socket.SOCK_STREAM)]
        except OSError as exc:
            raise MediaError("无法解析视频域名，请检查网络") from exc
    if not addresses or any(not address.is_global for address in addresses):
        raise MediaError("不能访问本机、内网或保留地址")
    return url


def extract_share_url(text: str) -> str:
    """从分享文本中提取受支持的视频链接。"""
    matches = re.findall(r"https?://[^\s<>\"'，。！；、）)]+", text)
    for candidate in matches:
        candidate = candidate.rstrip(".,!;:?】]")
        try:
            return validate_public_url(candidate, platform_only=True, resolve=False)
        except MediaError:
            continue
    raise MediaError("分享内容中没有有效的 B站或抖音视频链接")


def resolve_share_url(text: str, part: int | None = None, client: httpx.Client | None = None) -> str:
    """在请求前逐跳校验短链接，绝不跟随任意重定向。"""
    url = extract_share_url(text)
    owned = client is None
    client = client or httpx.Client(timeout=20, follow_redirects=False, trust_env=False)
    try:
        for _ in range(6):
            validate_public_url(url, platform_only=True)
            parsed = urlparse(url)
            path = parsed.path
            if "bilibili.com" in (parsed.hostname or "") and re.fullmatch(r"/video/(?:BV[0-9A-Za-z]+|av[0-9]+)/?", path):
                supplied = parse_qs(parsed.query).get("p", ["1"])[0]
                try:
                    selected_part = part if part is not None else int(supplied)
                except ValueError as exc:
                    raise MediaError("B站分集 p 必须是正整数") from exc
                if selected_part < 1 or selected_part > 1000:
                    raise MediaError("B站分集必须在 1–1000 之间")
                return urlunparse(("https", "www.bilibili.com", path, "", urlencode({"p": selected_part}), ""))
            match = re.fullmatch(r"/(?:share/)?video/(\d+)/?", path)
            if match and any(domain in (parsed.hostname or "") for domain in ("douyin.com", "iesdouyin.com")):
                return f"https://www.douyin.com/video/{match.group(1)}"
            with client.stream("GET", url, headers={"User-Agent": "Mozilla/5.0"}, follow_redirects=False) as response:
                if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("location"):
                    url = urljoin(url, response.headers["location"])
                    continue
                raise MediaError("未能解析到单条视频；请粘贴具体视频链接，或上传已保存的视频")
        raise MediaError("视频链接重定向次数过多")
    except httpx.HTTPError as exc:
        raise MediaError("视频链接暂时无法访问，请上传已保存的视频") from exc
    finally:
        if owned:
            client.close()


def _run(args: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    """运行媒体命令并检查返回结果与超时。"""
    if not shutil.which(args[0]):
        raise MediaError(f"缺少 {args[0]}，请安装 FFmpeg 并加入 PATH")
    try:
        result = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise MediaError("媒体处理超时；原视频保留，可重试") from exc
    if result.returncode:
        raise MediaError(f"{args[0]} 处理失败：{result.stderr[-500:]}")
    return result


def probe(path: Path, max_seconds: float = 3600, max_bytes: int = 2 * 1024**3) -> dict:
    """读取视频时长、音轨与大小等元数据。"""
    path = Path(path)
    if not path.is_file() or path.stat().st_size == 0:
        raise MediaError("视频文件不存在或为空")
    if path.stat().st_size > max_bytes:
        raise MediaError("视频超过 2GB 上限")
    result = _run(["ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe", "-show_format", "-show_streams", "-of", "json", str(path)], timeout=60)
    try:
        info = json.loads(result.stdout)
        duration = float(info["format"]["duration"])
        streams = info["streams"]
    except (ValueError, KeyError) as exc:
        raise MediaError("无法读取视频时长和轨道") from exc
    if not math.isfinite(duration) or duration <= 0 or duration > max_seconds:
        raise MediaError(f"视频时长须在 0–{max_seconds / 60:g} 分钟之间")
    if not any(stream.get("codec_type") == "video" for stream in streams):
        raise MediaError("文件没有视频轨道")
    return {"duration_seconds": duration, "has_audio": any(stream.get("codec_type") == "audio" for stream in streams), "size_bytes": path.stat().st_size, "streams": streams}


def file_hash(path: Path) -> str:
    """计算文件的 SHA-256 摘要。"""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _download_public_file(url: str, target: Path, max_bytes: int, headers: dict | None = None) -> None:
    """通过受校验的重定向循环下载公开文件到本地。"""
    safe_headers = {key: value for key, value in (headers or {}).items() if key.lower() in ("user-agent", "referer", "accept", "accept-language")}
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".part")
    try:
        with httpx.Client(timeout=90, follow_redirects=False, trust_env=False) as client:
            for _ in range(6):
                validate_public_url(url)
                with client.stream("GET", url, headers=safe_headers, follow_redirects=False) as response:
                    if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("location"):
                        url = urljoin(url, response.headers["location"])
                        continue
                    response.raise_for_status()
                    if int(response.headers.get("content-length", "0")) > max_bytes:
                        raise MediaError("下载视频超过 2GB 上限")
                    size = 0
                    with temporary.open("wb") as handle:
                        for block in response.iter_bytes(1024 * 1024):
                            size += len(block)
                            if size > max_bytes:
                                raise MediaError("下载视频超过 2GB 上限")
                            handle.write(block)
                    temporary.replace(target)
                    return
            raise MediaError("媒体下载重定向次数过多")
    finally:
        temporary.unlink(missing_ok=True)


def _platform_info(text: str, part: int | None = None) -> tuple[str, dict]:
    """只提取单个分集的平台元数据，供免费预检和正式下载复用。"""
    url = resolve_share_url(text, part)
    try:
        import yt_dlp

        options = {"quiet": True, "no_warnings": True, "noplaylist": True, "skip_download": True, "socket_timeout": 20,
                   "retries": 0, "extractor_retries": 0,
                   "playlist_items": str(part or 1), "format": HTTP_FORMAT_SELECTOR}
        with yt_dlp.YoutubeDL(options) as downloader:
            info = downloader.extract_info(url, download=False)
        if info and info.get("entries"):
            entries = [entry for entry in info["entries"] if entry]
            if len(entries) != 1:
                raise MediaError("请指定具体分集，首版每次只导入一条视频")
            info = entries[0]
        if not info:
            raise MediaError("平台未返回可访问的视频")
        return url, info
    except MediaError:
        raise
    except Exception as exc:
        raise MediaError("无法读取平台视频参数，请上传本地文件或使用明确标注的保守上限") from exc


def inspect_video_link(text: str, part: int | None = None) -> dict:
    """预检时长、音轨和尺寸；不下载媒体、不解析内容，也不调用模型。"""
    url, info = _platform_info(text, part)
    try:
        duration = float(info.get("duration") or 0)
    except (TypeError, ValueError) as exc:
        raise MediaError("平台未提供有效时长") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise MediaError("平台未提供有效时长")
    formats = info.get("requested_formats") or [info]
    codecs = [fmt.get("acodec") for fmt in formats]
    has_audio = True if any(codec and codec != "none" for codec in codecs) else False if all(codec == "none" for codec in codecs) else None
    sizes = [fmt.get("filesize") for fmt in formats]
    size = sum(sizes) if all(isinstance(value, int) and value > 0 for value in sizes) else None
    return {"url": url, "title": info.get("title") or "平台视频", "duration_seconds": duration,
            "has_audio": has_audio, "size_bytes": size,
            "width": info.get("width"), "height": info.get("height"), "metadata_source": "platform"}


def download_video(text: str, output_dir: Path, part: int | None = None, max_bytes: int = 2 * 1024**3, max_seconds: float = 3600) -> dict:
    """复用预检提取方式下载公开视频，媒体请求仍逐跳校验，仅本地文件交给 FFmpeg。"""
    try:
        url, info = _platform_info(text, part)
        if info.get("duration") and float(info["duration"]) > max_seconds:
            raise MediaError("视频超过 60 分钟上限")
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        formats = info.get("requested_formats") or [info]
        if len(formats) > 2:
            raise MediaError("暂不支持该视频轨道组合，请上传文件")
        paths = []
        remaining = max_bytes
        for index, fmt in enumerate(formats):
            media_url = fmt.get("url", "")
            if fmt.get("protocol") not in (None, "http", "https") or ".m3u8" in urlparse(media_url).path:
                raise MediaError("该视频仅提供分段流，请上传已保存的视频")
            target = output_dir / f"track-{index}.mp4"
            _download_public_file(media_url, target, remaining, fmt.get("http_headers") or info.get("http_headers"))
            remaining -= target.stat().st_size
            paths.append(target)
        original = output_dir / "original.mp4"
        if len(paths) == 1:
            paths[0].replace(original)
        else:
            _run(["ffmpeg", "-y", "-v", "error", "-protocol_whitelist", "file,pipe", "-i", str(paths[0]), "-protocol_whitelist", "file,pipe", "-i", str(paths[1]), "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-movflags", "+faststart", str(original)])
        return {"original_path": str(original), "url": url, "title": info.get("title") or "导入的视频",
                "uploader": info.get("uploader") or info.get("creator") or info.get("channel") or ""}
    except MediaError:
        raise
    except Exception as exc:
        # Do not echo provider cookies, signed URLs, or arbitrary HTML in the UI.
        raise MediaError("平台获取失败（可能需要登录或受平台限制）；来源已保留，请上传已保存的视频") from exc


def make_preview(path: Path, output: Path) -> Path:
    """生成适合网页预览的低分辨率视频。"""
    output = Path(output)
    if output.is_file() and output.stat().st_size:
        return output
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_name(output.stem + ".building.mp4")
    _run(["ffmpeg", "-y", "-v", "error", "-protocol_whitelist", "file,pipe", "-i", str(path), "-map", "0:v:0", "-map", "0:a:0?", "-vf", "scale=w='min(1280,iw)':h='min(720,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2", "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", str(temp)], timeout=7200)
    temp.replace(output)
    return output


def audio_chunks(path: Path, output_dir: Path, duration: float, chunk_seconds: float = 180, overlap: float = 2) -> list[dict]:
    """将音轨按固定时长切分为带重叠的 WAV 分片。"""
    if not 0 < chunk_seconds <= 180 or not 0 <= overlap < chunk_seconds:
        raise ValueError("ASR 分片必须不超过 180 秒，重叠小于分片")
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    chunks = []
    start = 0.0
    while start < duration:
        length = min(chunk_seconds, duration - start)
        output = output_dir / f"audio-{start:.3f}-{length:.3f}.wav"
        if not output.is_file() or output.stat().st_size <= 44:
            temp = output.with_suffix(".building.wav")
            _run(["ffmpeg", "-y", "-v", "error", "-ss", str(start), "-protocol_whitelist", "file,pipe", "-i", str(path), "-t", str(length), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(temp)])
            temp.replace(output)
        chunks.append({"path": str(output), "start_seconds": start, "duration_seconds": length})
        if start + length >= duration:
            break
        start += chunk_seconds - overlap
    return chunks


def sample_frames(path: Path, output_dir: Path, start: float, end: float, interval: float = 10, max_frames: int = 24) -> list[dict]:
    """按固定间隔均匀采样视频关键帧。"""
    if end <= start or interval <= 0:
        return []
    count = min(max_frames, max(1, math.ceil((end - start) / interval)))
    step = max(interval, (end - start) / count)
    timestamps = [round(min(start + index * step, end - 0.001), 3) for index in range(count)]
    return _frames_at_times(path, output_dir, timestamps)


def inspect_frames(path: Path, output_dir: Path, views: list[dict], duration: float) -> list[dict]:
    """按模型选择从原视频先裁剪再缩放，最多返回 24 张有取景记录的 PNG。"""
    if not 1 <= len(views) <= 6:
        raise ValueError("一次检查需要 1–6 个取景")
    selected = [InspectionView.model_validate(view) for view in views]
    if not math.isfinite(duration) or duration <= 0 or any(
        round(timestamp, 6) >= duration for view in selected for timestamp in view.timestamps
    ):
        raise ValueError("检查时间必须位于原视频时长内")
    output_dir.mkdir(parents=True, exist_ok=True)
    frames = []
    for view in selected:
        region = view.region.model_dump() if view.region else None
        identity = hashlib.sha256(json.dumps(region, sort_keys=True).encode()).hexdigest()[:12]
        filters = []
        if view.region:
            r = view.region
            filters.append(f"crop=w=max(1\\,iw*{r.width}):h=max(1\\,ih*{r.height}):x=iw*{r.x}:y=ih*{r.y}:exact=1")
        filters.append(f"scale=w='min({INSPECTION_MAX_SIDE},iw)':h='min({INSPECTION_MAX_SIDE},ih)':force_original_aspect_ratio=decrease")
        for timestamp in sorted({round(value, 6) for value in view.timestamps}):
            output = output_dir / f"inspect-v1-{timestamp:.6f}-{identity}.png"
            if not output.is_file() or not output.stat().st_size:
                temporary = output.with_name(output.stem + ".building.png")
                _run(["ffmpeg", "-y", "-v", "error", "-ss", str(timestamp), "-protocol_whitelist", "file,pipe",
                      "-i", str(path), "-frames:v", "1", "-vf", ",".join(filters), str(temporary)], timeout=120)
                if not temporary.is_file() or not temporary.stat().st_size:
                    raise MediaError("请求时间未能解码出画面，不能把缺失画面当成已检查")
                temporary.replace(output)
            frames.append({"path": str(output), "timestamp": timestamp, "region": region,
                           "media_type": "image/png", "max_side": INSPECTION_MAX_SIDE})
    return frames


def _frames_at_times(path: Path, output_dir: Path, timestamps: list[float]) -> list[dict]:
    """在给定时间点提取并缓存方形关键帧。"""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    frames = []
    for timestamp in sorted(set(timestamps)):
        output = output_dir / f"frame-square768-{timestamp:.3f}.jpg"
        if not output.is_file() or output.stat().st_size == 0:
            temporary = output.with_name(output.stem + ".building.jpg")
            _run(["ffmpeg", "-y", "-v", "error", "-ss", str(timestamp), "-protocol_whitelist", "file,pipe", "-i", str(path), "-frames:v", "1", "-vf", "scale=768:768:force_original_aspect_ratio=decrease", "-q:v", "3", str(temporary)], timeout=120)
            if temporary.is_file() and temporary.stat().st_size:
                temporary.replace(output)
        if output.is_file():
            frames.append({"path": str(output), "timestamp": timestamp})
    return frames


SAMPLING_VERSION = "window60-baseline5-scene028x4-asrcuex4-square768-v2"


def _evenly_select(values: list[float], count: int) -> list[float]:
    """从时间点列表中均匀选出不超过指定数量的值。"""
    values = sorted(set(values))
    if len(values) <= count:
        return values
    return [values[round(index * (len(values) - 1) / (count - 1))] for index in range(count)] if count > 1 else values[:1]


def scene_timestamps(path: Path, output_dir: Path, start: float, end: float) -> list[float]:
    """本地检测场景切换点以覆盖剪辑位置，且最多只发四帧。"""
    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    cache = directory / f"scenes-028-{start:.3f}-{end:.3f}.json"
    if cache.is_file():
        try:
            result = json.loads(cache.read_text(encoding="utf-8"))
            if isinstance(result, list) and all(isinstance(value, (int, float)) and start <= value < end for value in result):
                return result
        except (ValueError, OSError):
            pass
    result = _run(["ffmpeg", "-v", "info", "-ss", str(start), "-protocol_whitelist", "file,pipe", "-i", str(path),
                   "-t", str(end - start), "-an", "-vf", "scale=320:-2,select='gt(scene,0.28)',showinfo", "-f", "null", "-"], timeout=300)
    timestamps = [round(start + float(value) + .1, 3) for value in re.findall(r"\bpts_time:([0-9.]+)", result.stderr)]
    timestamps = _evenly_select([value for value in timestamps if start <= value < end], 4)
    cache.write_text(json.dumps(timestamps), encoding="utf-8")
    return timestamps


def initial_frame_times(start: float, end: float, transcript: list[dict], scenes: list[float]) -> list[float]:
    """在 60 秒窗口内选取不超过 12 张基线、4 张场景和 4 张语音提示帧。"""
    end = min(end, start + 60)
    if end <= start:
        return []
    baseline = [round(start + index * 5, 3) for index in range(math.ceil((end - start) / 5))]
    selected = list(baseline)
    for timestamp in _evenly_select([value for value in scenes if start <= value < end], 4):
        if not any(abs(timestamp - existing) < .3 for existing in selected):
            selected.append(round(timestamp, 3))
    cue_times = []
    pattern = r"动作|接下来|下一个|换|组|次|深蹲|硬拉|推|拉|弯举|划船|平板"
    for sentence in transcript:
        units = sentence.get("words") or [sentence]
        for unit in units:
            timestamp = unit.get("start_seconds")
            if timestamp is not None and start <= timestamp < end and re.search(pattern, unit.get("text", "")):
                candidate = round(min(timestamp + .1, end - .001), 3)
                if not any(abs(candidate - existing) < .3 for existing in selected):
                    cue_times.append(candidate)
    selected.extend(_evenly_select(cue_times, 4))
    return sorted(set(selected))[:20]


def initial_frames(path: Path, output_dir: Path, start: float, end: float, transcript: list[dict]) -> list[dict]:
    """提取窗口内用于初次分析的场景与语音提示帧。"""
    scenes = scene_timestamps(path, output_dir, start, end)
    return _frames_at_times(path, output_dir, initial_frame_times(start, end, transcript, scenes))


def merge_transcripts(chunks: list[dict]) -> list[dict]:
    """保留服务返回的时间戳，仅去除重叠区间内重复的文本。"""
    merged: list[dict] = []
    for chunk in chunks:
        for sentence in chunk.get("sentences", []):
            if sentence.get("start_seconds") is None or sentence.get("end_seconds") is None:
                continue
            current = dict(sentence)
            normalized = re.sub(r"\W", "", current.get("text", "")).lower()
            duplicate = any(re.sub(r"\W", "", previous.get("text", "")).lower() == normalized
                            and max(previous["start_seconds"], current["start_seconds"]) <= min(previous["end_seconds"], current["end_seconds"]) + .25
                            for previous in merged[-12:])
            if not duplicate:
                merged.append(current)
    return sorted(merged, key=lambda sentence: (sentence["start_seconds"], sentence["end_seconds"]))
