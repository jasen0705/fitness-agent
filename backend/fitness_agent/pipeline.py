"""可断点续传的证据优先分析图；每次付费调用都有各自的持久化缓存。"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import uuid
from pathlib import Path
from typing import TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from . import media
from .chat_provider import ChatProvider
from .jev_review import VERSION as JEV_VERSION
from .jev_review import JevReviewer
from .models import Draft, Evidence, evidence_hash
from .providers import (
    ASR_PARSER_VERSION,
    BailianProvider,
    ConfigurationError,
    ProviderError,
    ReviewResult,
    require_config,
)
from .structure import (
    STRUCTURE_VERSION,
    build_outline,
)
from .video_agents import VIDEO_AGENTS_VERSION, VideoFacts, ground_draft, organize_video

PIPELINE_VERSION = "evidence-v2-local-patches"
PROMPT_VERSION = "window60-source-facts-v5"
WINDOW_SECONDS = 60
PRESCRIPTION_FIELDS = ("sets", "reps", "duration_seconds", "rest_seconds")


class JobState(TypedDict, total=False):
    """定义分析图各节点之间流转的任务状态字段。"""
    job_id: str
    source_id: str
    media_path: str
    sha256: str
    duration: float
    has_audio: bool
    directory: str
    chunks: list[dict]
    transcript: list[dict]
    analyses: list[dict]
    warnings: list[str]
    draft: dict
    estimated_cost: float
    cached_result: dict
    outline: dict
    overview_frames: list[dict]
    structured_draft: dict
    verification: dict
    inspections: list[dict]
    reused_evidence: bool


def _normalized(value: str) -> str:
    """去除文本中的非字母数字字符并转为小写。"""
    return re.sub(r"\W", "", value).lower()


def _fingerprint(*values) -> str:
    """为任意值生成稳定的 SHA-256 指纹。"""
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _cache_scope(settings) -> str:
    """根据影响结果的关键配置生成缓存作用域指纹。"""
    values = [PIPELINE_VERSION, PROMPT_VERSION, media.SAMPLING_VERSION, settings.asr_model,
              settings.vision_model, settings.asr_api_url, settings.api_base_url, settings.max_review_rounds,
              ASR_PARSER_VERSION, STRUCTURE_VERSION]
    if settings.effective_asr_vocabulary:
        values.append({"asr_vocabulary": settings.effective_asr_vocabulary})
    return _fingerprint(*values)


def _semantic_scope(settings) -> str:
    """文本模型或语义策略变化只影响整合缓存，不使已完成的取证失效。"""
    return _fingerprint(VIDEO_AGENTS_VERSION, settings.chat_model or settings.vision_model,
                        settings.chat_api_base_url or settings.api_base_url,
                        settings.chat_thinking, settings.chat_reasoning_effort)


def _item_bounds(item: dict) -> tuple[float | None, float | None]:
    """返回动作及其证据覆盖的起止时间范围。"""
    if item.get("start_seconds") is not None:
        return item["start_seconds"], item.get("end_seconds") if item.get("end_seconds") is not None else item["start_seconds"]
    starts = [item.get("start_seconds")]
    ends = [item.get("end_seconds")]
    for evidence in item.get("cues", []) + [item.get(field) for field in (*PRESCRIPTION_FIELDS, "rationale", "intensity", "relationship")]:
        if evidence:
            starts.append(evidence.get("start_seconds"))
            ends.append(evidence.get("end_seconds"))
    starts = [value for value in starts if value is not None]
    ends = [value for value in ends if value is not None]
    return (min(starts), max(ends or starts)) if starts else (None, None)


def _review_targets(items: list[dict], start: float, end: float) -> list[dict]:
    """筛选出与复查时间窗口有交叠的动作。"""
    targets = []
    for item in items:
        first, last = _item_bounds(item)
        if first is not None and first < end and last >= start:
            targets.append(copy.deepcopy(item))
    return targets


def _followup_inspection(questions: list[dict]) -> dict:
    """把同一疑点的多个取景合并到下一轮，超出六个的部分明确保留为未检查。"""
    request = copy.deepcopy(questions[0])
    views = [view for question in questions for view in question.get("views", [])]
    request.update(question="\n".join(question["question"] for question in questions), views=views[:6],
                   omitted_views=max(0, len(views) - 6))
    return request


def _apply_review_patch(draft: dict, patch: dict, targets: list[dict], start: float, end: float) -> tuple[dict, list[str]]:
    """只允许写入已知的目标编号，遗漏不视为删除。"""
    updated = copy.deepcopy(draft)
    positions = {item["id"]: index for index, item in enumerate(updated["items"])}
    allowed = {item["id"] for item in targets}
    seen = set()
    warnings = []

    def outside(evidence):
        """判断证据的时间是否落在复查窗口之外。"""
        return evidence and evidence.get("start_seconds") is not None and (
            evidence["start_seconds"] >= end or (evidence.get("end_seconds") or evidence["start_seconds"]) < start)

    for replacement in patch.get("updates", []):
        identity = replacement.get("id")
        if identity not in allowed or identity in seen:
            warnings.append("复查返回未知或重复的动作编号，已忽略该修改并保留原动作")
            continue
        seen.add(identity)
        old = updated["items"][positions[identity]]
        replacement = copy.deepcopy(replacement)
        replacement["exercise_id"], replacement["source_id"] = old.get("exercise_id"), old.get("source_id")
        # A short review must not erase a long action's earlier/later evidence.
        for cue in old.get("cues", []):
            if outside(cue) and cue not in replacement["cues"]:
                replacement["cues"].append(copy.deepcopy(cue))
        for field in (*PRESCRIPTION_FIELDS, "rationale", "intensity", "relationship"):
            if outside(old.get(field)):
                replacement[field] = copy.deepcopy(old[field])
            elif old.get(field) and replacement.get(field) is None:
                # A review's missing field cannot silently erase an earlier source
                # claim. Final alignment still rejects unsupported prescriptions.
                replacement[field] = copy.deepcopy(old[field])
                replacement[field]["needs_review"] = True
                warnings.append("局部复查未保留已有参数，已保留原证据并标记待核对")
            elif (old.get(field) and replacement.get(field)
                  and old[field]["value"] != replacement[field]["value"]):
                prior = copy.deepcopy(old[field])
                prior.update(value=f"此前{field}说明：{prior['value']}", needs_review=True)
                replacement["cues"].append(prior)
                replacement[field]["needs_review"] = True
                warnings.append("复查前后参数表述不同，已并列保留证据；不自动以后一处覆盖前一处")
        if old.get("start_seconds") is not None and old["start_seconds"] < start:
            replacement["start_seconds"] = old["start_seconds"]
        if old.get("end_seconds") is not None and old["end_seconds"] > end:
            replacement["end_seconds"] = old["end_seconds"]
        updated["items"][positions[identity]] = replacement
    if allowed - seen:
        warnings.append("复查未返回全部目标动作的可核对结果，已保留缺失目标，疑点仍需确认")
    updated["notes"] = list(dict.fromkeys(updated.get("notes", []) + patch.get("notes", []) + warnings))
    return updated, warnings


def _join_window_items(analyses: list[dict]) -> list[dict]:
    """移除相邻窗口重复读取的证据，绝不按名称合并。"""
    joined = []
    previous_signatures = set()
    for analysis in analyses:
        current_signatures = set()
        for item in analysis["result"]["draft"]["items"]:
            first, _ = _item_bounds(item)
            signature = _fingerprint({key: value for key, value in item.items() if key not in ("id", "source_id", "exercise_id")})
            if first is not None:
                current_signatures.add(signature)
            if first is not None and signature in previous_signatures:
                continue
            joined.append(item)
        previous_signatures = current_signatures
    return joined


def _prescription_supported(value, quote: str, field: str) -> bool:
    """仅有合法引文还不够，引文必须实际包含该处方。"""
    if re.search(r"\b\d+\s*r\s*m\b", str(value), re.IGNORECASE):
        return False
    translated = quote.translate(str.maketrans("零一二三四五六七八九", "0123456789"))
    translated = re.sub(r"(\d)?十(\d)?", lambda m: str(int(m[1] or 1) * 10 + int(m[2] or 0)), translated)
    translated = translated.replace("两", "2")
    numbers = re.findall(r"\d+(?:\.\d+)?", str(value))
    if not numbers:
        return bool(str(value).strip()) and _normalized(str(value)) in _normalized(quote)
    unit = "组" if field == "sets" else "次" if field == "reps" else "秒|分钟|分"
    matches = re.findall(rf"(?<![第\d])(\d+(?:\.\d+)?(?:\s*[-—–到至~～]\s*\d+(?:\.\d+)?)?)\s*({unit})", translated)
    mentioned = []
    for values, found_unit in matches:
        factor = 60 if found_unit in ("分", "分钟") else 1
        mentioned.extend(float(number) * factor for number in re.findall(r"\d+(?:\.\d+)?", values))
    return bool(mentioned) and all(float(number) > 0 and float(number) in mentioned for number in numbers)


def _quote_candidates(quote: str, transcript: list[dict]) -> list[dict]:
    """忽略标点与空白定位原句，保留原始引文和服务返回的时间区间。"""
    quote = _normalized(quote)
    candidates = []
    if not quote:
        return candidates
    def precise_spans(rows):
        """利用词级时间戳精确计算引文的起止区间。"""
        words = [word for row in rows for word in row.get("words", [])]
        word_text = [_normalized(word.get("text", "")) for word in words]
        text = "".join(word_text)
        # Only use word timing when words faithfully cover the recognized text.
        if not words or text != "".join(_normalized(row.get("text", "")) for row in rows):
            return []
        positions = [index for index, value in enumerate(word_text) for _ in value]
        found, spans = text.find(quote), []
        while found >= 0:
            first, last = words[positions[found]], words[positions[found + len(quote) - 1]]
            start, end = first.get("start_seconds"), last.get("end_seconds")
            if (isinstance(start, (int, float)) and isinstance(end, (int, float))
                    and math.isfinite(start) and math.isfinite(end) and 0 <= start <= end):
                spans.append({"text": quote, "start_seconds": start, "end_seconds": end})
            found = text.find(quote, found + 1)
        return spans

    for index, sentence in enumerate(transcript):
        text = _normalized(sentence.get("text", ""))
        end = sentence["end_seconds"]
        if quote in text:
            candidates.extend(precise_spans([sentence]) or [sentence])
            continue
        # A prescription may cross the 180s ASR cut. Keep the provider's real
        # interval endpoints instead of inventing word times for the joined text.
        rows = [sentence]
        for following in transcript[index + 1:index + 3]:
            if following["start_seconds"] > end + 1.5:
                break
            text += _normalized(following.get("text", ""))
            rows.append(following)
            end = max(end, following["end_seconds"])
            if quote in text:
                candidates.extend(precise_spans(rows) or [{"text": text, "start_seconds": sentence["start_seconds"], "end_seconds": end}])
                break
    return candidates


def align_draft(raw: dict, source_id: str, duration: float, transcript: list[dict], frames: list[dict], catalog: dict | None = None) -> tuple[dict, list[str]]:
    """拒绝无依据的处方，并将每个时间戳绑定到已提交的证据。"""
    draft = Draft.model_validate(raw).model_dump()
    frame_times = sorted({float(frame["timestamp"]) for frame in frames})
    warnings = []
    known_times = frame_times + [float(s[key]) for s in transcript for key in ("start_seconds", "end_seconds")]
    known_times.extend(float(word[key]) for sentence in transcript for word in sentence.get("words", [])
                       for key in ("start_seconds", "end_seconds")
                       if isinstance(word.get(key), (int, float)) and math.isfinite(word[key]) and 0 <= word[key] <= duration)

    def known_time(timestamp):
        """将时间戳吸附到最近的有效采样时间。"""
        if timestamp is None or not math.isfinite(timestamp) or not 0 <= timestamp <= duration:
            return None
        closest = min(known_times, key=lambda value: abs(value - timestamp)) if known_times else None
        return closest if closest is not None and abs(closest - timestamp) <= .25 else None

    def align(evidence: dict | None, field: str) -> dict | None:
        """按证据类型对齐并校验单条证据。"""
        if evidence is None:
            return None
        evidence = dict(evidence)
        raw_requested = evidence.get("start_seconds")
        kind = evidence["kind"]
        if kind == "user":
            kind = evidence["kind"] = "inferred"
        if kind == "inferred":
            requested = evidence.get("start_seconds") or 0
            evidence.update(source_id=None, start_seconds=None, end_seconds=None, needs_review=True)
            # 推断结论仍可回看它引用的原句，不能因结论待确认而丢掉真实上下文。
            if evidence.get("basis") and evidence.get("quote"):
                candidates = _quote_candidates(evidence["quote"], transcript)
                if candidates:
                    chosen = min(candidates, key=lambda row: abs(row["start_seconds"] - requested))
                    evidence.update(source_id=source_id, start_seconds=chosen["start_seconds"], end_seconds=chosen["end_seconds"])
        elif kind == "explicit":
            quote = _normalized(evidence.get("quote") or "")
            candidates = _quote_candidates(quote, transcript)
            if candidates:
                requested = evidence.get("start_seconds")
                chosen = min(candidates, key=lambda row: abs(row["start_seconds"] - requested)) if requested is not None else candidates[0]
                evidence.update(source_id=source_id, start_seconds=chosen["start_seconds"], end_seconds=chosen["end_seconds"])
                # Repeated prescriptions can belong to adjacent variants. A short,
                # identical quote alone cannot establish which variant it describes.
                if field in PRESCRIPTION_FIELDS and any(
                    0 < abs(row["start_seconds"] - chosen["start_seconds"]) <= 10 for row in candidates
                ):
                    evidence["needs_review"] = True
                    warnings.append("相邻片段重复出现同一处方，请核对它对应的动作变式")
            else:
                claimed = evidence.get("start_seconds")
                nearest = min(frame_times, key=lambda timestamp: abs(timestamp - claimed)) if claimed is not None and frame_times else None
                if quote and nearest is not None and abs(nearest - claimed) <= .25:
                    evidence.update(source_id=source_id, start_seconds=nearest, end_seconds=nearest)
                    if evidence.get("origin") != "subtitle" or not evidence.get("basis"):
                        evidence["needs_review"] = True
                else:
                    evidence.update(kind="inferred", source_id=None, start_seconds=None, end_seconds=None, needs_review=True)
                    warnings.append("存在无法对齐讲解或抽帧的内容，已标为待确认推断")
        elif kind == "observed":
            claimed = evidence.get("start_seconds")
            nearest = min(frame_times, key=lambda timestamp: abs(timestamp - claimed)) if claimed is not None and frame_times else None
            if nearest is not None and abs(nearest - claimed) <= .25:
                evidence.update(source_id=source_id, start_seconds=nearest, end_seconds=nearest)
            else:
                evidence.update(kind="inferred", source_id=None, start_seconds=None, end_seconds=None, needs_review=True)
        if evidence["kind"] == "inferred" and evidence.get("quote") and evidence.get("basis") and evidence.get("start_seconds") is None and catalog:
            # 引文未通过逐字校验时，只提供已验证引用的上下文位置，仍保留推断和待确认状态。
            cited = [catalog[ref] for ref in evidence["basis"] if ref in catalog]
            contexts = [row for row in cited if known_time(row.get("start_seconds")) is not None]
            if contexts:
                context = min(contexts, key=lambda row: abs(row["start_seconds"] - (raw_requested or 0)))
                evidence.update(source_id=source_id, start_seconds=known_time(context["start_seconds"]),
                                end_seconds=known_time(context.get("end_seconds")))
        if field in PRESCRIPTION_FIELDS and (evidence["kind"] != "explicit"
                or evidence.get("scope") not in (None, "prescription")
                or not _prescription_supported(evidence["value"], evidence.get("quote") or "", field)):
            warnings.append(f"{field} 缺少可核对的明确处方，已留空；画面示范次数不会当作训练处方")
            return None
        return evidence

    identities = {item["id"]: str(uuid.uuid5(uuid.NAMESPACE_URL, f"{source_id}:{index}:{item['name']}:{item['variant']}"))
                  for index, item in enumerate(draft["items"]) if item.get("id")}
    for index, item in enumerate(draft["items"]):
        item["id"] = identities.get(item["id"]) or str(uuid.uuid5(uuid.NAMESPACE_URL, f"{source_id}:{index}:{item['name']}:{item['variant']}"))
        if item.get("alternative_to"):
            item["alternative_to"] = identities.get(item["alternative_to"], item["alternative_to"])
        item["source_notes"] = [align(evidence, "source_notes") for evidence in item.get("source_notes", [])]
        clips = []
        for clip in item.get("demonstrations", []):
            first, last = known_time(clip["start_seconds"]), known_time(clip.get("end_seconds"))
            if first is not None:
                clips.append({"source_id": source_id, "start_seconds": first,
                              "end_seconds": last if last is not None and last >= first else None})
        item["demonstrations"] = clips
        item["source_id"] = source_id
        item["exercise_id"] = None
        item["start_seconds"] = known_time(item.get("start_seconds"))
        item["end_seconds"] = known_time(item.get("end_seconds"))
        if item["start_seconds"] is None or (item["end_seconds"] is not None and item["end_seconds"] < item["start_seconds"]):
            item["end_seconds"] = None
        item["cues"] = [align(evidence, "cues") for evidence in item["cues"]]
        for field in ("sets", "reps"):
            evidence = item.get(field)
            if evidence and re.search(r"\d+\s*r\s*m\b", str(evidence["value"]), re.IGNORECASE):
                if not item.get("intensity"):
                    item["intensity"] = copy.deepcopy(evidence)
                elif evidence != item["intensity"]:
                    preserved = align(evidence, "intensity")
                    preserved["needs_review"] = True
                    item["intensity"]["needs_review"] = True
                    if preserved not in item["cues"]:
                        item["cues"].append(preserved)
                item[field] = None
                warnings.append("RM 已单独保留为负荷强度，未当作组数或实际次数")
        for field in (*PRESCRIPTION_FIELDS, "rationale", "intensity", "relationship"):
            item[field] = align(item.get(field), field)
        if item["start_seconds"] is None:
            aligned = [e for e in item["cues"] + [item.get(field) for field in (*PRESCRIPTION_FIELDS, "rationale", "intensity")] if e and e.get("start_seconds") is not None]
            if aligned:
                item["start_seconds"] = min(e["start_seconds"] for e in aligned)
                item["end_seconds"] = max(e.get("end_seconds") or e["start_seconds"] for e in aligned)
            else:
                warnings.append(f"动作“{item['name']}”没有可对齐的示范时间，保存前需核对")
    for combination in draft.get("combinations", []):
        combination["item_ids"] = [identities.get(identity, identity) for identity in combination["item_ids"]]
        combination["evidence"] = align(combination["evidence"], "relationship")
        combination["sets"] = align(combination.get("sets"), "sets")
    for field in ("overview", "intensity", "issues"):
        draft[field] = [align(evidence, field) for evidence in draft.get(field, [])]
    draft["notes"] = list(dict.fromkeys(draft["notes"] + warnings))
    return Draft.model_validate(draft).model_dump(), list(dict.fromkeys(warnings))


def _estimated_job_cost(duration: float, has_audio: bool, settings) -> float:
    """保守估算一次完整分析任务的总费用。"""
    segments = max(1, math.ceil(duration / WINDOW_SECONDS))
    audio_segments = 1 + math.ceil(max(0, duration - 180) / 178)
    asr = (duration + max(0, audio_segments - 1) * 2) / 60 * settings.asr_per_minute if has_audio else 0
    # 全片最多八个疑点、每个两轮；包含 24 张高清取景和前轮观察的预留。
    reviews = 8 * min(2, settings.max_review_rounds)
    visual_input = segments * (20 * 4096 + 70_000) + reviews * (24 * media.INSPECTION_IMAGE_TOKENS + 100_000)
    # Global outline and caption extraction use bounded frame sets.
    visual_input += 2 * (24 * 4096 + 250_000)
    visual = (visual_input * settings.vision_input_per_million + ((segments + reviews) * 8192 + 20480) * settings.vision_output_per_million) / 1_000_000
    same = (settings.chat_model or settings.vision_model) == settings.vision_model and (
        settings.chat_api_base_url or settings.api_base_url) == settings.api_base_url
    input_rate = settings.chat_input_per_million if settings.chat_input_per_million is not None else settings.vision_input_per_million if same else 0
    output_rate = settings.chat_output_per_million if settings.chat_output_per_million is not None else settings.vision_output_per_million if same else 0
    ceiling = settings.video_text_max_output_tokens
    attempts = 2 if ceiling > 16384 else 1
    output_bound = min(16384, ceiling) + (ceiling if attempts == 2 else 0)
    semantic = (4 * attempts * (segments * 16000 + 50000) * input_rate + 4 * output_bound * output_rate) / 1_000_000
    return round(asr + visual + semantic + settings.jev_review_max_cost, 6)


def retain_intensity_context(draft: dict, transcript: list[dict], source_id: str) -> dict:
    """保留博主明确的强度策略，而不自行评判生理指标。"""
    result = copy.deepcopy(draft)
    evidence = result.setdefault("intensity", [])
    quoted = {_normalized(ev.get("quote") or "") for ev in evidence}
    for sentence in transcript:
        text = sentence.get("text", "")
        if not re.search(r"代谢压力|机械张力|力竭余量|\bRPE\b|\bRIR\b", text, re.IGNORECASE):
            continue
        if _normalized(text) not in quoted:
            evidence.append({"value": "博主原话：" + text, "kind": "explicit", "source_id": source_id,
                             "start_seconds": sentence["start_seconds"], "end_seconds": sentence["end_seconds"],
                             "quote": text, "needs_review": False})
            quoted.add(_normalized(text))
    return result


def _prior_observations(db, source, settings):
    """重新整理时复用同一媒体已完成的取证；旧训练草稿不是新的最终答案。"""
    with db.connect() as conn:
        rows = conn.execute("SELECT value FROM cache WHERE key LIKE ? ORDER BY rowid DESC",
                            (f"%:complete:%:{source['sha256']}",))
        for row in rows:
            previous = json.loads(row[0])
            if previous.get("transcript") == source.get("transcript") and previous.get("analyses") and all(
                Path(frame["path"]).is_file() and Path(frame["path"]).resolve().is_relative_to(settings.data_dir.resolve())
                for analysis in previous["analyses"] for frame in analysis["frames"]):
                return previous
    return None


def _read_structure_facts(provider, state, key):
    """复看章节交界与已有字幕参数帧，补足被动作字段丢弃的组合标题和轮次。"""
    frames = {frame["timestamp"]: frame for a in state["analyses"] for frame in a["frames"]}
    ordered = sorted(frames)
    selected = set()
    for segment in state["outline"].get("segments", []):
        for boundary in (segment["start_seconds"], segment["end_seconds"]):
            selected.update([time for time in ordered if boundary - 8 <= time <= boundary][-2:])
    for analysis in state["analyses"]:
        for item in analysis["result"]["draft"]["items"]:
            for field in ("sets", "reps"):
                evidence = item.get(field)
                if evidence and evidence.get("start_seconds") in frames:
                    selected.add(evidence["start_seconds"])
    selected = media._evenly_select(list(selected), 48)
    if not selected:
        return []
    prompt = (
        "你只负责视觉取证。下面是同一视频章节交界、动作标题与参数的真实画面。"
        "逐字读取可见标题字幕，特别是动作序号、组合组成、整体组数；facts逐条保留原文、真实帧时间。"
        "kind=explicit、origin=subtitle，scope=prescription用于明确安排；一般观点标opinion。"
        "不要凭动作次数补组数，不生成训练顺序，不把场景切换当新动作。看不清就needs_review=true。"
    )
    return provider.json_completion(prompt, VideoFacts, [frames[time] for time in selected],
                                    key + ":" + _fingerprint(selected))["facts"]


def run_job(job_id: str, db, settings) -> None:
    """运行可断点续跑的证据优先分析图。"""
    job = db.get("jobs", job_id)
    if not job or job.get("status") in ("completed", "review"):
        return
    source_id = job["source_id"]
    cache_scope = _cache_scope(settings)
    semantic_scope = _semantic_scope(settings)
    complete_key = f"{cache_scope}:complete:{semantic_scope}"
    runtime_signature = _fingerprint(cache_scope, semantic_scope, settings.max_review_rounds, str(settings.data_dir.resolve()),
                                     JEV_VERSION, settings.jev_review_enabled, settings.jev_model,
                                     settings.jev_api_base_url, settings.jev_review_threshold)
    provider = BailianProvider(settings, db)

    def progress(stage: str, **extra):
        """更新任务为运行中状态并写入当前阶段。"""
        db.update("jobs", job_id, status="running", stage=stage, error=None, **extra)

    def acquire(state: JobState) -> dict:
        """下载并校验视频来源，返回媒体元数据。"""
        progress("acquiring")
        source = db.get("sources", source_id)
        if not source:
            raise media.MediaError("视频来源记录不存在")
        if not source.get("original_path"):
            imported = media.download_video(source.get("url") or source.get("text") or "", settings.data_dir / "imports" / source_id,
                                            source.get("part"), settings.max_upload_bytes, settings.max_video_seconds)
            source = db.update("sources", source_id, **imported)
        path = Path(source["original_path"])
        # Only files owned by this application can enter ffmpeg.
        if not path.resolve().is_relative_to(settings.data_dir.resolve()):
            raise media.MediaError("视频路径不在应用数据目录内")
        info = media.probe(path, settings.max_video_seconds, settings.max_upload_bytes)
        digest = media.file_hash(path)
        db.update("sources", source_id, sha256=digest, duration_seconds=info["duration_seconds"], has_audio=info["has_audio"])
        db.update("jobs", job_id, title=source.get("title") or "健身视频")
        return {"job_id": job_id, "source_id": source_id, "sha256": digest, "media_path": str(path), "duration": info["duration_seconds"],
                "has_audio": info["has_audio"], "directory": str(settings.data_dir / "media" / digest), "warnings": []}

    def prepare(state: JobState) -> dict:
        """生成视频预览文件。"""
        progress("preparing")
        preview = media.make_preview(Path(state["media_path"]), Path(state["directory"]) / "preview.mp4")
        db.update("sources", source_id, media_path=str(preview))
        return {}

    def configure(state: JobState) -> dict:
        """检查配置、预算与已有缓存并估算费用。"""
        progress("checking_config")
        cached = db.cache_get(f"{complete_key}:{state['sha256']}")
        if cached is not None and all(Path(frame["path"]).is_file() and Path(frame["path"]).resolve().is_relative_to(settings.data_dir.resolve())
                                      for analysis in [*cached["analyses"], *cached.get("inspections", [])]
                                      for frame in analysis["frames"]):
            db.update("jobs", job_id, estimated_cost=settings.jev_review_max_cost, reused_analysis=True)
            return {"estimated_cost": settings.jev_review_max_cost, "cached_result": cached, "inspections": cached.get("inspections", []),
                    "verification": cached.get("verification", {})}
        require_config(settings)
        if settings.chat_missing_config:
            raise ConfigurationError("全片整理需要对话模型配置：" + "、".join(settings.chat_missing_config))
        estimated = _estimated_job_cost(state["duration"], state["has_audio"], settings)
        # On resumed jobs the calls already cached will not be charged again. The
        # full-task gate applies only before the first paid stage.
        current = db.get("jobs", job_id)
        budget_signature = _fingerprint(runtime_signature, settings.asr_per_minute, settings.vision_input_per_million, settings.vision_output_per_million)
        if current.get("budget_signature") != budget_signature and estimated > db.budget_summary()["remaining"]:
            raise ConfigurationError(f"本次完整分析保守预估 {estimated:.2f} 元，超过本月剩余额度；已停止新任务")
        db.update("jobs", job_id, estimated_cost=estimated, budget_checked=True, budget_signature=budget_signature)
        if job.get("reanalysis_of"):
            previous = _prior_observations(db, db.get("sources", source_id), settings)
            if previous:
                db.update("jobs", job_id, reused_evidence=True)
                return {"estimated_cost": estimated, "reused_evidence": True,
                        "analyses": previous["analyses"], "transcript": previous["transcript"],
                        "outline": previous["outline"], "overview_frames": previous["overview_frames"],
                        "inspections": previous.get("inspections", [])}
        return {"estimated_cost": estimated}

    def transcribe(state: JobState) -> dict:
        """切分音轨并调用语音识别生成转写。"""
        if state.get("reused_evidence"):
            return {}
        if state.get("cached_result"):
            cached = state["cached_result"]
            db.update("sources", source_id, transcript=cached["transcript"])
            return {"chunks": [], "transcript": cached["transcript"], "warnings": cached["warnings"]}
        if not state["has_audio"]:
            db.update("sources", source_id, transcript=[])
            return {"chunks": [], "transcript": [], "warnings": state.get("warnings", []) + ["该视频没有音轨，采用画面和字幕分析"]}
        progress("transcribing", progress={"done": 0, "total": math.ceil(state["duration"] / 178)})
        chunks = media.audio_chunks(Path(state["media_path"]), Path(state["directory"]), state["duration"])
        results = []
        warnings = list(state.get("warnings", []))
        for index, chunk in enumerate(chunks):
            key = f"asr-native-v1:{state['sha256']}:{settings.asr_model}:{_fingerprint(settings.asr_api_url)}:{chunk['start_seconds']}:{chunk['duration_seconds']}"
            if settings.effective_asr_vocabulary:
                key += ":vocabulary:" + _fingerprint(settings.effective_asr_vocabulary)
            # The visual strategy changed; finalized ASR protocol and offsets did not.
            if (not settings.effective_asr_vocabulary
                    and settings.asr_api_url == "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"
                    and db.cache_get(key) is None):
                legacy = db.cache_get(f"evidence-v1:asr:{state['sha256']}:{settings.asr_model}:{chunk['start_seconds']}")
                if legacy is not None:
                    db.cache_set(key, legacy)
            result = provider.transcribe(Path(chunk["path"]), chunk["start_seconds"], chunk["duration_seconds"], key)
            results.append(result)
            warnings.extend(result.get("warnings", []))
            progress("transcribing", progress={"done": index + 1, "total": len(chunks)})
        transcript = media.merge_transcripts(results)
        db.update("sources", source_id, transcript=transcript)
        return {"chunks": chunks, "transcript": transcript, "warnings": list(dict.fromkeys(warnings))}

    def outline_video(state: JobState) -> dict:
        """生成全片结构大纲与总览帧。"""
        if state.get("reused_evidence"):
            return {}
        progress("outlining")
        if state.get("cached_result"):
            cached = state["cached_result"]
            outline, frames = cached["outline"], cached["overview_frames"]
        else:
            frames = media.sample_frames(Path(state["media_path"]), Path(state["directory"]), 0, state["duration"],
                                         interval=max(5, state["duration"] / 24), max_frames=24)
            # Expose evidence before semantic calls, including when a model request fails.
            db.update("sources", source_id, frames=frames)
            key = f"{cache_scope}:outline:{state['sha256']}:" + _fingerprint(state.get("transcript", []), frames)
            outline = build_outline(provider, db.get("sources", source_id).get("title") or "健身视频", state["duration"],
                                    state.get("transcript", []), frames, key)
        checked, _ = align_draft({"title": "全片结构", "items": [], "overview": [s["evidence"] for s in outline["segments"]],
                                   "intensity": outline.get("intensity", [])}, source_id, state["duration"], state.get("transcript", []), frames)
        outline = copy.deepcopy(outline)
        for segment, evidence in zip(outline["segments"], checked["overview"], strict=True):
            segment["evidence"] = evidence
        outline["intensity"] = checked["intensity"]
        db.update("sources", source_id, outline=outline, frames=frames)
        return {"outline": outline, "overview_frames": frames}

    def analyze(state: JobState) -> dict:
        """按窗口逐段调用视觉模型提取动作证据。"""
        if state.get("reused_evidence"):
            return {}
        if state.get("cached_result"):
            return {"analyses": state["cached_result"]["analyses"]}
        analyses = []
        source = db.get("sources", source_id)
        count = math.ceil(state["duration"] / WINDOW_SECONDS)
        for index in range(count):
            start, end = index * WINDOW_SECONDS, min(state["duration"], (index + 1) * WINDOW_SECONDS)
            progress("analyzing", progress={"done": index, "total": count})
            transcript = [row for row in state.get("transcript", []) if row["end_seconds"] >= start and row["start_seconds"] <= end]
            frames = media.initial_frames(Path(state["media_path"]), Path(state["directory"]), start, end, transcript)
            key = f"{cache_scope}:vision:{state['sha256']}:{index}:" + _fingerprint([frame["timestamp"] for frame in frames], transcript, state["outline"])
            result = provider.analyze(source_id, source.get("title") or "健身视频", start, end, transcript, frames, key, outline=state["outline"])
            for item_index, item in enumerate(result["draft"]["items"]):
                item["id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{state['sha256']}:{cache_scope}:{index}:{item_index}"))
                # Stable cross-window relationships are resolved only in reflection.
                item["role"], item["alternative_to"] = "main", None
            analyses.append({"start": start, "end": end, "frames": frames, "result": result})
            progress("analyzing", progress={"done": index + 1, "total": count})
        return {"analyses": analyses}

    def source_facts(state: JobState) -> dict:
        """补充章节标题证据；有完整新版缓存时不重复调用。"""
        if state.get("cached_result"):
            return {}
        progress("source_facts")
        facts = _read_structure_facts(provider, state, f"{cache_scope}:caption:{state['sha256']}")
        analyses = [copy.deepcopy(row) for row in state["analyses"]
                    if row["result"]["draft"].get("title") != "章节取证"]
        if facts:
            analyses.append({"start": 0, "end": state["duration"], "frames": [],
                             "result": {"draft": {"title": "章节取证", "items": [], "notes": []},
                                        "facts": facts, "questions": []}})
        return {"analyses": analyses}

    def reflect(state: JobState) -> dict:
        """全片整理和独立核验由文本智能体负责，允许自主重建内容而非只分类旧条目。"""
        if state.get("cached_result"):
            return {"structured_draft": state["cached_result"]["structured_draft"]}
        progress("reflecting")
        source = db.get("sources", source_id)
        key = f"{semantic_scope}:organize:{state['sha256']}:" + _fingerprint(
            state["analyses"], state["transcript"], state["outline"], state.get("inspections", []))
        text_provider = ChatProvider(settings, db)
        try:
            checked = organize_video(text_provider, source.get("title") or "健身视频", state["analyses"],
                                     state["transcript"], state["outline"], key, state.get("inspections", []), on_step=progress)
        finally:
            text_provider.close()
        db.update("jobs", job_id, verification_findings=checked["findings"], analysis_version=VIDEO_AGENTS_VERSION)
        return {"structured_draft": checked["draft"], "verification": checked}

    def review(state: JobState) -> dict:
        """按影响复查；视觉模型可根据前轮证据改选时间和区域，仍受两轮预算约束。"""
        if state.get("cached_result"):
            return {}
        inspections, warnings = list(state.get("inspections", [])), list(state.get("warnings", []))
        questions = state["verification"]["questions"][:8]
        for index, question in enumerate(questions):
            if not settings.max_review_rounds:
                continue
            request, previous = question, None
            resolved = False
            for round_index in range(settings.max_review_rounds):
                start = max(0, request["start_seconds"])
                end = min(state["duration"], request["end_seconds"], start + 30)
                progress("reviewing", progress={"done": index + 1, "round": round_index + 1, "total": len(questions)})
                try:
                    if not math.isfinite(start) or not math.isfinite(end) or start > end or (start == end and not request.get("views")):
                        raise ValueError("复查片段时间无效")
                    if request.get("views"):
                        frames = media.inspect_frames(Path(state["media_path"]), Path(state["directory"]),
                                                      request["views"], state["duration"])
                    else:
                        frames = media.sample_frames(Path(state["media_path"]), Path(state["directory"]), start, end,
                                                     interval=2 / (round_index + 1))
                    if not frames:
                        raise media.MediaError("复查未取得画面")
                except (ValueError, media.MediaError):
                    inspections.append({"question": question["question"], "request": request, "resolved": False,
                                        "frames": [], "result": {"facts": [], "updates": [], "questions": [request],
                                        "notes": ["复查取景无效或无法解码，未把请求位置当作已检查的证据。"]}})
                    break
                intervals = [(start, end)] + [(frame["timestamp"] - 1, frame["timestamp"] + 1) for frame in frames]
                targets = list({item["id"]: item for left, right in intervals
                                for item in _review_targets(state["structured_draft"]["items"], left, right)}.values())
                speech = [row for row in state["transcript"] if any(
                    row["end_seconds"] >= left and row["start_seconds"] <= right for left, right in intervals)]
                key = f"{semantic_scope}:inspect:{state['sha256']}:" + _fingerprint(
                    request, question["question"], round_index, targets, speech, previous,
                    [{k: frame.get(k) for k in ("timestamp", "region", "max_side", "path")} for frame in frames])
                try:
                    # 已付费但格式错误的同一复查不重复请求；下一轮使用更密集的真实画面。
                    invalid = db.cache_get("invalid-json:" + key)
                    if invalid:
                        ReviewResult.model_validate_json(invalid["content"])
                    result = provider.review(source_id, start, end, targets, speech, frames,
                                             question["question"] + "\n本轮检查：" + request["question"], key,
                                             duration=state["duration"], previous=previous,
                                             remaining_rounds=settings.max_review_rounds - round_index - 1)
                except (ValidationError, ProviderError) as exc:
                    if not isinstance(exc, ValidationError) and not isinstance(exc.__cause__, ValidationError):
                        raise
                    inspections.append({"question": question["question"], "request": request, "resolved": False, "frames": [],
                                        "result": {"facts": [], "updates": [], "questions": [question],
                                                   "notes": ["本轮复查响应格式不合格，未采用任何内容，疑点仍未解决。"]}})
                    continue
                resolved = not result.get("questions") and not request.get("omitted_views") and bool(result.get("facts") or result.get("updates") or result.get("captions"))
                inspections.append({"question": question["question"], "request": request, "resolved": resolved,
                                    "result": result, "frames": frames})
                if resolved:
                    break
                previous = result
                if result.get("questions"):
                    request = _followup_inspection(result["questions"])
            if not resolved:
                warnings.append(f"{start:.1f}–{end:.1f}秒复查仍不明确：{question['question']}")
        return {"inspections": inspections, "warnings": list(dict.fromkeys(warnings))}

    def reconcile(state: JobState) -> dict:
        """局部复查有新证据时再次全片整合和核验，最多一次，不循环消耗预算。"""
        return reflect(state) if state.get("inspections") else {}

    def finalize(state: JobState) -> dict:
        """完成最终对齐并把草稿置为待核对状态。"""
        progress("validating")
        frames = list(state["overview_frames"])
        for analysis in state["analyses"]:
            frames.extend(analysis["frames"])
        for inspection in state.get("inspections", []):
            frames.extend(inspection["frames"])
        frames = sorted({frame["path"]: frame for frame in frames}.values(), key=lambda frame: frame["timestamp"])
        structured = copy.deepcopy(state["structured_draft"])
        verification = state.get("verification") or state.get("cached_result", {}).get("verification", {})
        # 原始已付费核验输出单独保留，校验代码升级时重新核验，不沿用旧校验误加的疑点。
        raw_verified = verification.get("raw_verified_draft")
        if raw_verified:
            structured = copy.deepcopy(raw_verified)
        if verification.get("catalog"):
            structured = ground_draft(structured, verification["catalog"])
        draft, aligned_warnings = align_draft(structured, source_id, state["duration"], state.get("transcript", []), frames,
                                              catalog=verification.get("catalog"))
        progress("semantic_review")
        draft = JevReviewer(settings, db).review(draft, verification.get("catalog", {}), source_id)
        context_warnings = [note for note in state.get("warnings", []) if "没有音轨" in note or "复查仍不明确" in note]
        warnings = list(dict.fromkeys(context_warnings + aligned_warnings))
        db.update("sources", source_id, frames=frames)
        db.cache_set(f"{complete_key}:{state['sha256']}", {"transcript": state.get("transcript", []), "analyses": state["analyses"], "warnings": warnings,
                     "outline": state["outline"], "overview_frames": state["overview_frames"],
                     "inspections": state.get("inspections", []), "verification": state.get("verification", {}),
                     "structured_draft": structured})
        db.update("jobs", job_id, status="review", stage="review", draft=draft, warnings=warnings, error=None, progress=None,
                  evidence_catalog=verification.get("catalog", {}))
        return {"draft": draft, "warnings": warnings}

    graph = StateGraph(JobState)
    nodes = [("acquire", acquire), ("prepare", prepare), ("configure", configure), ("transcribe", transcribe), ("outline", outline_video),
             ("analyze", analyze), ("source_facts", source_facts), ("reflect", reflect), ("review", review),
             ("reconcile", reconcile), ("finalize", finalize)]
    previous = START
    for name, function in nodes:
        graph.add_node(name, function)
        graph.add_edge(previous, name)
        previous = name
    graph.add_edge(previous, END)
    try:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        with SqliteSaver.from_conn_string(str(settings.checkpoint_path)) as saver:
            compiled = graph.compile(checkpointer=saver)
            # Keep old checkpoints intact; incompatible strategies start a new graph
            # namespace while reusing compatible per-call caches (including ASR).
            config = {"configurable": {"thread_id": f"{job_id}:{runtime_signature}"}}
            snapshot = compiled.get_state(config)
            if snapshot.values and not snapshot.next and snapshot.values.get("draft"):
                # Reapply deterministic validation fixes without paying for analysis again.
                saved = db.cache_get(f"{complete_key}:{snapshot.values['sha256']}")
                restored = {**snapshot.values, "verification": saved["verification"]} if saved and saved.get("verification") else snapshot.values
                finalize(restored)
                return
            compiled.invoke(None if snapshot.values else {"job_id": job_id, "source_id": source_id}, config=config)
    except ConfigurationError as exc:
        db.update("jobs", job_id, status="needs_config", error=str(exc))
    except Exception as exc:  # noqa: BLE001 -- persist failures from graph, SQLite, and external media tools
        # Provider errors are deliberately sanitized before reaching this point.
        message = str(exc) if isinstance(exc, (media.MediaError, ProviderError, ValueError)) else "处理失败；已保留来源、媒体和检查点，可重试"
        db.update("jobs", job_id, status="failed", error=message)
    finally:
        provider.close()


def suggest_plan(plan: dict, profile: dict, exercises: list[dict], request: str, db, settings) -> dict:
    """基于用户资料与已确认动作生成独立调整建议。"""
    require_config(settings)
    original = copy.deepcopy(plan)
    approved = [exercise for exercise in exercises if exercise.get("verified")]
    limitations = str(profile.get("limitations") or "") + " " + str(profile.get("medical_notes") or "")
    if re.search(r"疼痛|受伤|术后|麻木|医生.*(?:禁止|避免)|(?:目前|现在|今天|最近|仍).{0,8}(?:疼|痛)", limitations) and not re.search(r"(?:没有|无|不再)(?:明显)?(?:疼痛|受伤|麻木)", limitations):
        return {"title": original["title"] + " · 待确认", "items": original.get("items", []), "changes": [],
                "notes": ["保留当前计划，尚未生成可采用的训练调整。"],
                "missing_information": ["资料中包含疼痛、受伤或明确活动限制。请先补充已确认可以进行及需要避免的活动范围；本工具不制定康复方案。"]}
    key = f"{PIPELINE_VERSION}:suggest:{settings.vision_model}:" + _fingerprint(original, profile, approved, request)
    provider = BailianProvider(settings, db)
    try:
        result = provider.suggest(original, profile, approved, request, key)
    finally:
        provider.close()
    approved_by_id = {exercise["id"]: exercise for exercise in approved}
    source_ids = {e.get("source_id") for item in original.get("items", []) for e in item.get("cues", []) + [item.get(field) for field in (*PRESCRIPTION_FIELDS, "rationale")] if e and e.get("source_id")}
    existing_items = {item.get("id"): item for item in original.get("items", [])}

    def restore_or_mark(evidence, previous):
        """逐字未改的原证据恢复本地审核；新建议不能继承旧核对凭据。"""
        if not evidence:
            return
        for old in previous:
            normalized = Evidence.model_validate(old).model_dump()
            if evidence_hash(evidence) == evidence_hash(normalized):
                evidence.update(copy.deepcopy(normalized))
                return
        evidence.update(kind="inferred", needs_review=True, source_id=None, start_seconds=None, end_seconds=None,
                        quote=None, reviewed=False, semantic_review=None)

    for index, item in enumerate(result["items"]):
        prior = existing_items.get(item.get("id"), {})
        unchanged_action = prior and (item["name"], item.get("variant", ""), item.get("exercise_id")) == (prior["name"], prior.get("variant", ""), prior.get("exercise_id"))
        if unchanged_action:
            item["source_id"] = prior.get("source_id") or original.get("source_id")
            item["start_seconds"], item["end_seconds"] = prior.get("start_seconds"), prior.get("end_seconds")
        else:
            replacement = approved_by_id.get(item.get("exercise_id"))
            if not replacement or (item["name"], item.get("variant", "")) != (replacement["name"], replacement.get("variant", "")):
                raise ProviderError("建议包含未确认动作或动作编号不匹配，未生成个人方案；请先确认动作 Wiki")
            item["source_id"] = replacement.get("source_id")
            item["start_seconds"], item["end_seconds"] = replacement.get("start_seconds"), replacement.get("end_seconds")
            prior = {}
        item["id"] = item.get("id") or str(uuid.uuid5(uuid.NAMESPACE_URL, f"{key}:{index}"))
        for evidence in item["cues"]:
            restore_or_mark(evidence, prior.get("cues", []))
        for field in (*PRESCRIPTION_FIELDS, "rationale", "intensity", "relationship"):
            evidence = item.get(field)
            restore_or_mark(evidence, [prior[field]] if prior.get(field) else [])
    for field in ("overview", "intensity"):
        if not result.get(field):
            result[field] = copy.deepcopy(original.get(field, []))
        for evidence in result[field]:
            restore_or_mark(evidence, original.get(field, []))
    for change in result["changes"]:
        change["source_ids"] = [source_id for source_id in change["source_ids"] if source_id in source_ids]
    return result
