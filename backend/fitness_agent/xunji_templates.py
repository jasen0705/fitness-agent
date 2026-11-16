"""把已审核方案整理为可核对交付稿；未验证训记协议前不执行外部写入。"""
from fastapi import HTTPException
from pydantic import Field

from .domain import require_active_plan, resolve_session_plan
from .models import StrictModel
from .xunji_movements import movement_candidates, movement_names


class TemplatePreview(StrictModel):
    """平替与标准动作名只影响交付稿，不修改原模板。"""
    choices: dict[str, str] = Field(default_factory=dict, max_length=100)
    names: dict[str, str] = Field(default_factory=dict, max_length=100)


def has_pending(value):
    """检查包括嵌套证据在内的待审核项，不让导出绕过原审核流程。"""
    if isinstance(value, dict):
        return bool(value.get("needs_review")) or any(has_pending(child) for child in value.values())
    return isinstance(value, list) and any(has_pending(child) for child in value)


def prescription(evidence):
    """保留已确认处方原值；举例、博主实际完成与未确认推断不能变成计划。"""
    if not evidence or evidence.get("needs_review"):
        return None
    if evidence.get("kind") not in {"explicit", "user"}:
        return None
    if evidence.get("kind") != "user" and evidence.get("scope") not in {None, "prescription"}:
        return None
    value = evidence.get("value")
    return value if value is not None and not isinstance(value, bool) and str(value).strip() else None


def timestamp(seconds):
    """以视频原始时间显示出处，不创建不存在的回看片段。"""
    minutes, remaining = divmod(int(seconds), 60)
    return f"{minutes:02d}:{remaining:02d}"


def template_preview(db, plan_id, request):
    """按实际选择保留顺序、缺项与来源，返回明确标记的手动交付文本。"""
    original = require_active_plan(db, plan_id)
    plan = resolve_session_plan(original, request.choices)
    selected = {item["id"] for item in plan["items"]}
    if set(request.names) - selected:
        raise HTTPException(422, "标准动作名包含未选择的动作，请重新核对平替")
    standard_names = set(movement_names())
    if any(name not in standard_names for name in request.names.values()):
        raise HTTPException(422, "请选择训记官方动作表中的名称")
    warnings = ["训记 Agent 模板完整协议尚未验证；此稿用于核对和手动录入，不表示已导入训记。"]
    if has_pending(plan):
        warnings.append("方案仍有待审核证据，请先完成来源核对；此稿保持待确认。")
    items, text = [], [f"训练模板：{plan['title']}", "状态：待核对交付稿（尚未导入训记）", ""]
    for index, item in enumerate(plan["items"], 1):
        label = " · ".join(filter(None, (item["name"], item.get("variant"), item.get("equipment"))))
        canonical = request.names.get(item["id"])
        if not canonical and not item.get("variant") and item["name"] in standard_names:
            canonical = item["name"]
        issues = []
        if not canonical:
            issues.append("训记动作名称待核对")
        fields = {key: prescription(item.get(key)) for key in
                  ("sets", "reps", "duration_seconds", "rest_seconds", "intensity")}
        if fields["sets"] is None:
            issues.append("组数待填写")
        if fields["reps"] is None and fields["duration_seconds"] is None:
            issues.append("次数或时长待填写；RM不等于具体次数")
        if fields["rest_seconds"] is None:
            issues.append("休息时间未说明")
        if has_pending(item):
            issues.append("动作或参数仍有待审核证据")
        evidence = {key: item.get(key) for key in fields}
        notes = [str(cue["value"]) for cue in item.get("cues", []) if cue.get("value") is not None]
        source_id = item.get("source_id") or plan.get("source_id")
        source = db.get("sources", source_id) if source_id else None
        entry = {"id": item["id"], "name": label, "canonical_name": canonical,
                 "candidates": movement_candidates(item["name"], item.get("variant", ""), item.get("equipment", "")),
                 **fields, "notes": notes, "issues": issues, "evidence": evidence,
                 "source_id": source_id, "source_url": source.get("url") if source else None,
                 "start_seconds": item.get("start_seconds")}
        items.append(entry)
        text.append(f"{index}. {canonical or label}")
        if canonical and canonical != label:
            text.append(f"   原动作：{label}")
        for key, title in (("sets", "组数"), ("reps", "每组次数"), ("duration_seconds", "每组时长（秒）"),
                           ("rest_seconds", "休息（秒）"), ("intensity", "强度 / RM 原文")):
            value = fields[key]
            if value is not None:
                text.append(f"   {title}：{value}")
        text.append("   重量：待本人填写（不把视频举例或历史负荷当作模板默认重量）")
        for key, value in evidence.items():
            if not value or fields[key] is None:
                continue
            origin = "本人填写" if value.get("kind") == "user" else "视频明确给出"
            location = f" {timestamp(value['start_seconds'])}" if value.get("start_seconds") is not None else ""
            quote = f"「{value['quote']}」" if value.get("quote") else ""
            text.append(f"   参数依据 [{key}]：{origin}{location} {quote}".rstrip())
        if source and source.get("url"):
            text.append(f"   来源：{source['url']}")
        elif source:
            text.append(f"   来源：本地视频 {source.get('title') or source_id}")
        text.extend(f"   要点：{note}" for note in notes)
        text.extend(f"   待核对：{issue}" for issue in issues)
        text.append("")
    by_id = {item["id"]: item["canonical_name"] or item["name"] for item in items}
    for group in plan.get("combinations", []):
        title = group.get("title") or "组合"
        labels = [by_id[identity] for identity in group.get("item_ids", []) if identity in by_id]
        rounds = prescription(group.get("sets"))
        text.append(f"组合：{title} [{group.get('kind', '')}] · {' → '.join(labels)}")
        text.append(f"组合轮数：{rounds if rounds is not None else '待核对'}；保留组合顺序，不把轮数复制为各动作组数。")
    text.extend(["", "交接说明：在训记中按确认后的动作和参数建立模板，完成后逐项核对。缺失项先补全。",
                 "这份模板描述训练计划，不代表任何训练已完成。"])
    return {"title": plan["title"], "plan_id": plan_id, "format": "manual", "native_import_verified": False,
            "text": "\n".join(text), "payload": None, "warnings": warnings, "items": items,
            "combinations": plan.get("combinations", []), "has_pending_review": has_pending(plan)}


def register_xunji_templates(app, db):
    """注册鉴权保护内的只读预览接口；不联网写入训记账号。"""
    @app.get("/api/xunji/movements")
    def movements():
        """提供固定官方动作表，便于用户明确选择名称。"""
        return {"names": movement_names(), "source_url": "https://github.com/Foveluy/Xunji-movements"}

    @app.post("/api/xunji/templates/{plan_id}/preview")
    def preview(plan_id: str, body: TemplatePreview):
        """将已保存方案整理为带出处的交付稿。"""
        return template_preview(db, plan_id, body)
