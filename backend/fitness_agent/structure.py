"""全视频上下文与受限反思，保留已抽取的证据。"""
from __future__ import annotations

import copy
import json
from typing import Literal

from pydantic import Field, model_validator

from .models import Evidence, StrictModel
from .providers import ProviderError, _prompt_transcript

STRUCTURE_VERSION = "outline-context-v2"
REFLECTION_VERSION = "relations-and-composite-v2"
INTENSITY_RULES = (
    "RM（Repetition Maximum）是某重量下最大重复次数的负荷表达，不是组数；5RM不能填sets=5，"
    "也不能自动填reps=5，除非另有明确的每组次数处方。8–12RM、%1RM、RPE、RIR放intensity。"
    "转写中的R M、阿尔艾姆等疑似术语须结合上下文和字幕核对，原quote保留，无法确认标needs_review。"
    "示范倒数、做了几次、5个呼吸都不等于建议次数或5秒。休息非必填；总体强度只记录博主明确的"
    "负荷/力竭余量/强度策略及其适用范围，不从视频时长、动作名称或休息单独推断机械张力或代谢压力。"
)


class OutlineSegment(StrictModel):
    """表示全片结构中的一个章节片段。"""
    start_seconds: float = Field(ge=0)
    end_seconds: float = Field(ge=0)
    kind: Literal["preview", "main", "alternative", "explanation"]
    title: str = Field(min_length=1, max_length=150)
    summary: str = Field(max_length=1500)
    related_title: str | None = None
    evidence: Evidence

    @model_validator(mode="before")
    @classmethod
    def relocate_related_title(cls, value):
        """纠正模型把关联标题放进证据的层级错误；冲突及其他字段仍严格校验。"""
        if not isinstance(value, dict) or not isinstance(value.get("evidence"), dict):
            return value
        evidence = value["evidence"]
        if "related_title" not in evidence:
            return value
        related = evidence["related_title"]
        if value.get("related_title") is not None and value["related_title"] != related:
            raise ValueError("章节与证据中的关联标题冲突，需重新核对")
        return {**value, "related_title": related,
                "evidence": {key: entry for key, entry in evidence.items() if key != "related_title"}}

    @model_validator(mode="after")
    def ordered(self):
        """校验章节的起止时间顺序。"""
        if self.end_seconds < self.start_seconds:
            raise ValueError("章节时间倒置")
        return self


class VideoOutline(StrictModel):
    """表示整条视频的结构大纲。"""
    segments: list[OutlineSegment] = Field(default_factory=list, max_length=100)
    intensity: list[Evidence] = Field(default_factory=list, max_length=20)
    notes: list[str] = Field(default_factory=list)


class StructureDecision(StrictModel):
    """表示对单个动作的角色与关系判定。"""
    item_id: str
    role: Literal["main", "preview", "alternative", "explanation", "continuation", "component"]
    target_id: str | None = None
    evidence: Evidence


class StructureReflection(StrictModel):
    """表示全片结构反思的整体结果。"""
    decisions: list[StructureDecision] = Field(max_length=100)
    intensity: list[Evidence] = Field(default_factory=list, max_length=20)
    notes: list[str] = Field(default_factory=list)


def build_outline(provider, title, duration, transcript, frames, key):
    """调用模型生成整片结构初读大纲。"""
    prompt = (
        f"全片结构初读：视频《{title}》，总长{duration:.3f}秒。先阅读完整带时间口播和稀疏全片关键帧，"
        "再划分章节，暂不生成训练处方。segments按时间覆盖主要内容，可重叠以标记插入讲解。"
        "preview仅为本期内容预告、动作清单/简短预热介绍；真正的热身训练是main，不因为在开头就判preview。"
        "main是正式教学/训练；alternative是针对某动作明确提出的可选替代，不是接下来必做；"
        "explanation是错误示范、技术对比或一般讲解，不能独立加入训练。related_title指出替代/预告对应动作，"
        "必须放在segment对象内，与title、summary、evidence同级，不能放入evidence。"
        "同动作后续细讲、再次示范或重新开始一组不是新动作；实际姿势/器械变式保持语境。"
        "分类evidence给出支持判断的逐字quote和真实时间；判断不足用inferred/needs_review。"
        "时间只取输入时间，不臆测边界；notes只记录缺口。" + INTENSITY_RULES
        + "\n完整口播：" + json.dumps(_prompt_transcript(transcript), ensure_ascii=False)
    )
    result = provider.json_completion(prompt, VideoOutline, frames, key)
    if any(segment["end_seconds"] > duration for segment in result["segments"]):
        raise ProviderError("全片章节时间超出视频范围，已保留转写和抽帧供重试")
    return result


def reflect_structure(provider, draft, outline, transcript, frames, key):
    """调用模型对整片动作关系进行结构反思。"""
    prompt = (
        "全片结构反思：现在已具备完整口播、总览及逐段动作证据。为每个输入item_id恰好返回一个decision，"
        "不能发明ID或遗漏。保留动作证据，不重写动作。role=main正式动作；preview内容预告移到总览；"
        "explanation仅讲解/错误示范也移总览；alternative明确平替，target_id指其正式main；"
        "continuation只是同一动作的连续细讲，target_id指已有main或alternative，不能形成链或循环。"
        "component用于视频明确‘算一组’的组合内部步骤：如果输入已有完整组合条目，保留完整组合为main，"
        "将其被重复提取的内部步骤指向完整组合，不把内部步骤再做成独立多组。"
        "例如已有内旋6次+外旋6次算一组的腿弯举完整条目，就把独立的内旋和外旋两项标component，"
        "target_id为完整组合项，evidence必须引用‘算一组’的明确原话。没有明确组合或没有完整条目不能强行合并。"
        "不同握法/器械/单侧双侧等实际变式不得因同名合并；同一环节的再次训练组不能另设main。"
        "真实热身步骤是main，内容预告才是preview；不是所有开头动作都算预告。"
        "例如‘本期练A/B’，后文才详细教学A/B：开头两项preview；‘没有器械也可以C替代A’：C为alternative，"
        "不能作为A之后的下一动作。‘不要这样做’的反例为explanation。"
        "evidence必须说明判断依据并引用逐字口播/字幕真实时间；无法确认关系则放explanation并needs_review，"
        "不能强行当新动作或替代。main也说明为何保留。notes只保留待确认事项，不输出未经引用的知识结论。"
        + INTENSITY_RULES + "\n输入数据："
        + json.dumps({"draft": draft, "outline": outline, "transcript": _prompt_transcript(transcript)}, ensure_ascii=False)
    )
    return provider.json_completion(prompt, StructureReflection, frames, key + ":" + REFLECTION_VERSION, max_tokens=12288)


def apply_reflection(draft: dict, reflection: dict) -> dict:
    """应用完整的角色映射，绝不用品生成的文字替换整条动作。"""
    reflection = StructureReflection.model_validate(reflection).model_dump()
    result = copy.deepcopy(draft)
    items = {item["id"]: item for item in result["items"]}
    decisions = {decision["item_id"]: decision for decision in reflection["decisions"]}
    if len(decisions) != len(reflection["decisions"]) or set(decisions) != set(items):
        raise ProviderError("结构反思的动作编号缺失、重复或未知，未覆盖原草稿，请重试")
    warnings = []
    for identity, decision in decisions.items():
        role, target = decision["role"], decision["target_id"]
        if role in ("alternative", "continuation", "component"):
            if target == identity or target not in decisions:
                raise ProviderError("结构反思引用了无效目标动作，未生成训练顺序")
            allowed = ("main",) if role in ("alternative", "component") else ("main", "alternative")
            if decisions[target]["role"] not in allowed:
                raise ProviderError("结构反思存在循环或间接替代，请核对目标")
            variants = [items[i].get("variant", "").strip() for i in (identity, target)]
            if role == "continuation" and all(variants) and variants[0] != variants[1]:
                # Free-text labels may describe a real change or merely a teaching
                # phase. Keep both until confirmed instead of failing the whole job.
                decision.update(role="explanation", target_id=None)
                note = f"{items[identity]['name']}：疑似续讲，但变式标注与前文不一致，已移入总览待核对，未自动增加训练动作。"
                warnings.append(note)
                decision["evidence"].update(value=note, needs_review=True)
            if role == "component":
                quote = decision["evidence"].get("quote") or ""
                target_quotes = [str((items[target].get(f) or {}).get("quote") or "") for f in ("sets", "reps")]
                if decision["evidence"]["kind"] != "explicit" or "算一组" not in quote or not any("算一组" in q for q in target_quotes):
                    raise ProviderError("组合步骤缺少明确的整组依据，未合并训练动作")
        elif target is not None:
            raise ProviderError("非替代/续讲动作不应引用目标")
    overview = result.setdefault("overview", [])
    kept = []
    for identity, item in items.items():
        decision = decisions[identity]
        role = decision["role"]
        if role in ("preview", "explanation"):
            entry = copy.deepcopy(decision["evidence"])
            label = "内容预告" if role == "preview" else "讲解 / 待核对"
            entry["value"] = f"{label} · {item['name']}：{entry['value']}"
            overview.append(entry)
            # Removed from the workout sequence does not mean its teaching is lost.
            for field in ("cues", "sets", "reps", "duration_seconds", "rest_seconds", "rationale", "intensity"):
                entries = item.get(field, []) if field == "cues" else [item.get(field)]
                for original in entries:
                    if original:
                        detail = copy.deepcopy(original)
                        detail["value"] = f"{item['name']} · {detail['value']}"
                        if detail not in overview:
                            overview.append(detail)
        elif role in ("main", "alternative"):
            item.update(role=role, alternative_to=decision["target_id"],
                        relationship=copy.deepcopy(decision["evidence"]) if role == "alternative" else None)
            kept.append(item)
    for identity, decision in decisions.items():
        if decision["role"] not in ("continuation", "component"):
            continue
        continuation, target = items[identity], items[decision["target_id"]]
        target["cues"] = list(target.get("cues", []))
        for cue in continuation.get("cues", []):
            if decision["role"] == "component":
                cue = copy.deepcopy(cue)
                cue["value"] = f"{continuation['name']}（{continuation.get('variant') or '组合步骤'}）：{cue['value']}"
            if cue not in target["cues"]:
                target["cues"].append(cue)
        for field in ("sets", "reps", "duration_seconds", "rest_seconds", "intensity", "rationale"):
            value = continuation.get(field)
            if not value:
                continue
            if decision["role"] == "component" and field in ("sets", "reps"):
                # Component counts are not a second full prescription.
                continue
            if not target.get(field):
                target[field] = value
            elif target[field]["value"] != value["value"]:
                # Contradictions remain separate, visibly unresolved evidence.
                target[field]["needs_review"] = True
                conflict = copy.deepcopy(value)
                conflict.update(value=f"同一动作另一处{field}表述：{value['value']}", needs_review=True)
                target["cues"].append(conflict)
        starts = [i.get("start_seconds") for i in (target, continuation) if i.get("start_seconds") is not None]
        ends = [i.get("end_seconds") for i in (target, continuation) if i.get("end_seconds") is not None]
        target["start_seconds"] = min(starts) if starts else None
        target["end_seconds"] = max(ends) if ends else None
    result["items"] = kept
    intensity = result.setdefault("intensity", [])
    for evidence in reflection["intensity"]:
        if evidence not in intensity:
            intensity.append(evidence)
    result["notes"] = list(dict.fromkeys(result.get("notes", []) + reflection["notes"] + warnings))
    return result
