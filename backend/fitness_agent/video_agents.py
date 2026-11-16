"""全片整理与独立核验：窗口结果是来源事实，不是最终训练顺序。"""
from __future__ import annotations

import copy
import json
import re

from pydantic import Field

from .models import Draft, Evidence, StrictModel
from .providers import INSPECTION_RULES, InspectionCaption, ProviderError, ReviewQuestion

VIDEO_AGENTS_VERSION = "whole-video-facts-v4-inspection-captions"
REVIEW_RULES = (
    "审核只针对会改变用户采用的动作、顺序、参数、关系或技术结论的实质疑点。"
    "未说明的信息保持缺失，不生成要求用户补齐的issue：时长、休息、实际做完的次数、全部组次是否拍全等"
    "并非每条视频都必须交代。明确的计划字幕与只展示部分实做组次不构成冲突。"
    "仅属于个人表现或举例的重量读数不清，保留为非默认的来源补充，不阻塞保存。"
    "已经注明是博主个人经历/观点的内容，不因未提供诊断标准或普遍适用证据而再次要求核对；"
    "只有候选将其推广成用户处方或确定性结论时才纠正。"
    "不完整的闲聊/感叹如果没有承担任何要点的证据，也不生成核对任务。"
    "真实矛盾须保留具体异常原句和时间，说明它影响哪条结论；不能为了减少审核量掩盖矛盾。"
)
GROUNDING_RULES = (
    "每个非推断Evidence必须带basis，引用输入catalog中真实的t*/f*编号；quote逐字取来源，不使用省略号拼接。"
    "speech引用口播；subtitle引用视觉模型已读出的字幕；visual只描述观察。时间取所引用证据的真实起止。"
    "kind不得为user。scope必须区分prescription原视频明确安排、creator_actual博主当组表现、example举例、"
    "teaching技术讲解、opinion博主个人观点、unknown不明确。creator_actual/example/opinion不得填训练处方。"
    "没说的参数整体null；RM是负荷表达，不是组数；示范计数不是推荐次数。个人症状变化不推广为康复结论。"
)


class InspectionQuestion(ReviewQuestion):
    """按对训练单的影响排序的局部复查任务，不用视频时间顺序决定优先级。"""
    priority: int = Field(ge=1, le=3)


class VideoVerification(StrictModel):
    """独立核验后的完整候选版本和仍需视觉复查的问题。"""
    draft: Draft
    questions: list[InspectionQuestion] = Field(default_factory=list, max_length=8)
    findings: list[str] = Field(default_factory=list, max_length=30)


class VideoFacts(StrictModel):
    """视觉取证补充，保留标题字幕和组合参数，不生成训练顺序。"""
    facts: list[Evidence] = Field(default_factory=list, max_length=100)


def evidence_catalog(analyses, transcript, outline, reviews=()):
    """为原始口播和视觉取证分配局部编号，保留所有来源而不按动作名合并。"""
    catalog = {f"t{index}": {"value": row["text"], "quote": row["text"], "kind": "explicit",
               "origin": "speech", "start_seconds": row["start_seconds"], "end_seconds": row["end_seconds"]}
               for index, row in enumerate(transcript)}
    facts = []

    def collect(value, inspected_frames=None):
        """递归读取窗口与复查的证据，不把处理备注当作视频事实。"""
        if isinstance(value, dict):
            if "value" in value and value.get("kind") in ("explicit", "observed", "inferred"):
                fact = {key: val for key, val in value.items() if key not in ("basis", "source_id", "reviewed", "semantic_review")}
                if inspected_frames is not None and (fact["kind"] == "observed" or fact.get("origin") in ("visual", "subtitle")):
                    timestamp = fact.get("start_seconds")
                    matching = [frame for frame in inspected_frames if timestamp is not None and abs(frame["timestamp"] - timestamp) <= .25]
                    if matching:
                        fact["inspection_views"] = [{"timestamp": frame["timestamp"], "region": frame.get("region")} for frame in matching]
                    else:
                        fact.update(kind="inferred", needs_review=True, start_seconds=None, end_seconds=None)
                if fact not in facts:
                    facts.append(fact)
            else:
                for key, child in value.items():
                    if key not in ("notes", "questions"):
                        collect(child, inspected_frames)
        elif isinstance(value, list):
            for child in value:
                collect(child, inspected_frames)

    for analysis in analyses:
        collect(analysis["result"])
    collect(outline)
    for review in reviews:
        # 只收实际响应，不把下一轮请求或诊断记录当作来源事实。
        collect(review["result"].get("facts", []), review.get("frames", []))
        collect(review["result"].get("updates", []))
        frames = review.get("frames", [])
        for raw_caption in review["result"].get("captions", []):
            caption = InspectionCaption.model_validate(raw_caption, context={"frame_count": len(frames)})
            frame = frames[caption.frame_number - 1]
            collect(Evidence(value=caption.text, quote=caption.text, kind="explicit", origin="subtitle", scope="unknown",
                             start_seconds=frame["timestamp"], end_seconds=frame["timestamp"]).model_dump(), [frame])
    catalog.update({f"f{index}": fact for index, fact in enumerate(facts)})
    return catalog


def model_data(value):
    """人工确认是本地状态，不发给整理模型，也不让它改变取证缓存。"""
    if isinstance(value, dict):
        return {key: model_data(row) for key, row in value.items() if key not in ("reviewed", "semantic_review")}
    if isinstance(value, list):
        return [model_data(row) for row in value]
    return value


def speech_quote_support(quote, catalog, refs, requested):
    """跨相邻口播句核对完整引文，不能跨静音间隔或无关片段拼接。"""
    spoken = sorted(((int(key[1:]), key, row) for key, row in catalog.items()
                     if re.fullmatch(r"t\d+", key) and row.get("origin") == "speech"
                     and row.get("start_seconds") is not None and row.get("end_seconds") is not None), key=lambda entry: entry[0])
    matches = []
    for index, (_, _, first) in enumerate(spoken):
        rows, text = [], ""
        for number, key, row in spoken[index:index + 3]:
            if rows and (number != rows[-1][0] + 1 or row["start_seconds"] > rows[-1][2]["end_seconds"] + 1.5):
                break
            rows.append((number, key, row))
            text += re.sub(r"\W", "", row.get("quote") or "").lower()
            if quote in text:
                matches.append({"kind": "explicit", "origin": "speech", "start_seconds": first["start_seconds"],
                                "end_seconds": row["end_seconds"], "basis": [entry[1] for entry in rows]})
                break
    if not matches:
        return None
    chosen = min(matches, key=lambda match: abs(match["start_seconds"] - (requested or 0)))
    if not set(chosen["basis"]).intersection(refs) and not any(
        quote in re.sub(r"\W", "", catalog[key].get("quote") or "").lower() for key in refs
    ):
        return None
    return chosen


def ground_draft(draft, catalog):
    """验证智能体引用属于本次视频且有真实来源，禁止通过新标签提升无依据事实。"""
    data = Draft.model_validate(draft, context={"model_generated": True}).model_dump()

    def check(value):
        """逐条校验引用及用途；正文是否忠于原意交给独立核验，不能用字符串相同替代。"""
        if isinstance(value, dict):
            if "value" in value and "kind" in value:
                if value.get("reviewed"):
                    raise ProviderError("视频智能体不能代替本人确认内容")
                if value["kind"] == "user":
                    raise ProviderError("视频智能体不能生成本人填写的证据")
                if value["kind"] == "inferred":
                    value["needs_review"] = True
                    if not value.get("basis"):
                        return
                refs = value.get("basis", [])
                if not refs or any(ref not in catalog for ref in refs):
                    raise ProviderError("全片整理引用了缺失或未知的来源编号；已保留素材，可重试")
                supports = [catalog[ref] for ref in refs]
                if value["kind"] != "inferred" and all(row.get("kind") == "inferred" for row in supports):
                    raise ProviderError("全片整理不能把未经核对的推断标成明确事实")
                if value.get("scope") is None:
                    raise ProviderError("全片整理未区分事实用途，不能生成训练单")
                # 来源通道由引用决定，不能只相信模型给出的 subtitle 标签。
                quote = re.sub(r"\W", "", str(value.get("quote") or "")).lower()
                matching = [row for row in supports if quote and quote in
                            re.sub(r"\W", "", str(row.get("quote") or "")).lower()]
                if quote and value["kind"] in ("explicit", "inferred"):
                    joined = speech_quote_support(quote, catalog, refs, value.get("start_seconds"))
                    if joined:
                        matching.append(joined)
                        value["basis"] = list(dict.fromkeys(refs + joined["basis"]))[:30]
                spoken = any(row.get("origin") == "speech" for row in matching)
                if value["kind"] in ("explicit", "inferred"):
                    if spoken:
                        value["origin"] = "speech"
                    elif any(row.get("origin") == "subtitle" for row in matching):
                        value["origin"] = "subtitle"
                    else:
                        value["needs_review"] = True
                else:
                    value["origin"] = "visual"
                # 有效编号不能为另一个片段的时间背书，越界引用仍需人工核对。
                times = [(row.get("start_seconds"), row.get("end_seconds")) for row in matching or supports
                         if row.get("start_seconds") is not None]
                if value.get("start_seconds") is not None and times and not any(
                    start - 1 <= value["start_seconds"] <= (end if end is not None else start) + 1
                    for start, end in times
                ):
                    value["needs_review"] = True
            else:
                for child in value.values():
                    check(child)
        elif isinstance(value, list):
            for child in value:
                check(child)

    check(data)
    for item in data["items"]:
        for field in ("sets", "reps", "rest_seconds", "duration_seconds", "intensity"):
            evidence = item.get(field)
            if evidence and evidence.get("scope") != "prescription":
                item["source_notes"].append(evidence)
                item[field] = None
    for group in data["combinations"]:
        if group.get("sets") and group["sets"]["scope"] != "prescription":
            note = group["sets"]
            note["needs_review"] = True
            data["issues"].append(note)
            group["sets"] = None
    for issue in data["issues"]:
        issue["needs_review"] = True
    # 模型可自主组织内容，但不能生成无法执行的引用关系。
    from fastapi import HTTPException

    from .domain import validate_alternatives, validate_combinations

    try:
        validate_alternatives(data["items"])
        validate_combinations(data)
    except HTTPException as exc:
        raise ProviderError(str(exc.detail)) from exc
    return data


def organize_video(provider, title, analyses, transcript, outline, key, reviews=(), on_step=None):
    """让整理智能体自主重建全片内容，再由不同职责的核验智能体纠正遗漏与矛盾。"""
    catalog = evidence_catalog(analyses, transcript, outline, reviews)
    inputs = {"title": title, "catalog": catalog, "duration_seconds": max((a["end"] for a in analyses), default=0),
              "observations": [{"start": a["start"], "end": a["end"],
                                "items": [{k: i.get(k) for k in ("name", "variant", "equipment", "start_seconds", "end_seconds", "group")}
                                          for i in a["result"]["draft"]["items"]]} for a in analyses],
              "chapters": outline.get("segments", []),
              "initial_questions": [q for a in analyses for q in a["result"].get("questions", [])],
              "review_findings": [{"question": r.get("question"), "resolved": r.get("resolved"),
                                   "notes": r.get("result", {}).get("notes", [])} for r in reviews]}
    prompt = (
        "职责：全片内容整理。通读全部来源，先判断视频目的，再自主组织成清楚、可追溯的知识。"
        "窗口里的items只是观察到的动作/事件，不能照搬为最终训练顺序。允许重建名称、关系、要点和参数，"
        "不要被既有条目数量或分类限制。训练日记标training_log，动作讲解标tutorial，完整处方标workout。"
        "summary一句定位，overview最多5条核心归纳；章节原文已另外保存，不堆进overview。"
        "同一计划环节的再次示范、细讲、不同组、加重合成一个item，用demonstrations保存多个真实片段，"
        "source_notes保存博主实际表现/举例/个人观点。真实变式保留；不以名称相同或不同决定是否合并。"
        "没有再次独立编排的证据，不能把每组变成新动作。加重不是动作变式。"
        "role=main是计划中的一个动作槽位；alternative是该槽位的可选姿势/器械替代，指向main且只出现一次；"
        "reference是个人练前准备等参考内容，不进入必做顺序。stage区分preparation/warmup/working/teaching。"
        "教学视频整理为一个教学主题及有依据的真实变式，不把学员每次练习编成多个必做动作。"
        "组合combinations使用有序item_ids和独立sets保存整体轮次，kind=superset/circuit/sequence；"
        "组件保留自己的次数，组合的组数不能丢失或变成新动作。无需执着于特定‘算一组’措辞。"
        "总组数与第几组分开；字幕标题与口播一起核对。第一组、完成了几次、举了多重保存source_notes。"
        "同义表达综合并列引用，不虚报冲突；真实矛盾、适用范围不明的结论放issues并needs_review=true。"
        "原始引用不改写；来源有口误或矛盾时利用多处证据归纳，并保留异常出处供核对。"
        "notes只写用户需要知道的缺口，不能写不可追溯的医学/RM概念结论或窗口处理日志。"
        + REVIEW_RULES + GROUNDING_RULES + "\n来源数据：" + json.dumps(model_data(inputs), ensure_ascii=False)
    )
    if on_step:
        on_step("organizing")
    assembled = provider.json_completion(prompt, Draft, key + ":organize")
    assembled = ground_draft(assembled, catalog)
    verify_prompt = (
        "职责：独立内容核验。你没有参与前面的整理，不接受其分类和摘要作为事实。"
        "通读来源catalog和candidate，检查是否漏字幕参数、夸大原意、错配动作、把例子当处方、"
        "把重复组次当新动作、丢失组合/替代、忽略跨片段矛盾。不要只查JSON格式。"
        "发现有充分来源的问题直接修正draft；真实变式要保留。相容的补充不要标冲突。"
        "无法确定的高影响问题进入issues，附原句、位置和具体影响；"
        "需要重看画面的questions最多8个，priority=1参数/来源冲突，2动作身份/关系，3普通细节；"
        "时间跨度最多30秒。按影响选择全片问题，不能把名额都用在开头。"
        + INSPECTION_RULES +
        "findings简要记录实质核验结果。draft是最终完整候选；不补没有依据的参数。"
        + REVIEW_RULES + GROUNDING_RULES + "\n来源与候选：" + json.dumps(model_data({"catalog": catalog, "candidate": assembled,
                                                                "duration_seconds": inputs["duration_seconds"],
                                                                "initial_questions": inputs["initial_questions"],
                                                                "review_findings": inputs["review_findings"]}), ensure_ascii=False)
    )
    if on_step:
        on_step("verifying")
    checked = provider.json_completion(verify_prompt, VideoVerification, key + ":verify")
    checked["raw_verified_draft"] = copy.deepcopy(checked["draft"])
    checked["draft"] = ground_draft(checked["draft"], catalog)
    checked["questions"].sort(key=lambda question: (question["priority"], question["start_seconds"]))
    return {**checked, "catalog": catalog, "initial_draft": copy.deepcopy(assembled)}
