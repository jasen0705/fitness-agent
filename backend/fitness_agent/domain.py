"""导入复核、个性化计划、训练与 Wiki 导出共享的规则。"""
import re
from copy import deepcopy
from uuid import uuid4

from fastapi import HTTPException

from .db import now
from .models import RM_PATTERN, SET_COUNT_PATTERN, Draft, Evidence, WorkoutItem, evidence_hash

EVIDENCE_FIELDS = ("sets", "reps", "duration_seconds", "rest_seconds", "rationale", "intensity", "relationship")
PRESCRIPTION_FIELDS = ("sets", "reps", "duration_seconds", "rest_seconds")
DRAFT_FIELDS = ("title", "items", "notes", "overview", "intensity", "summary", "video_kind", "combinations", "issues")


def uid() -> str:
    """生成随机十六进制 ID。"""
    return uuid4().hex


def require(db, kind, entity_id):
    """获取实体；删除的训练及执行单须先恢复，不能从旧页面继续写入。"""
    result = db.get(kind, entity_id)
    if result is None:
        raise HTTPException(404, "记录不存在")
    if kind in {"sessions", "sheets"} and result.get("deleted_at"):
        raise HTTPException(409, "训练记录已删除，请到记录的“已删除”中恢复")
    return result


def require_active_plan(db, plan_id, conn=None):
    """获取未删除的训练计划，已删除则抛出 409。"""
    plan = db.read(conn, "plans", plan_id) if conn is not None else db.get("plans", plan_id)
    if plan is None:
        raise HTTPException(404, "训练计划不存在")
    if plan.get("deleted_at"):
        raise HTTPException(409, "训练计划已删除，请到“已删除”中恢复后再操作")
    return plan


def draft_fields(data):
    """克隆与采纳建议时保留完整草稿字段（含旧版计划）。"""
    return {key: deepcopy(data[key]) for key in DRAFT_FIELDS if key in data}


def validate_evidence(ev, db, source=None):
    """校验证据的时间范围与来源，并标记需复核。"""
    ev_source = source if source and ev.get("source_id") in (None, source["id"]) else None
    if ev.get("source_id") and ev_source is None:
        ev_source = require(db, "sources", ev["source_id"])
    if ev_source:
        ev["source_id"] = ev_source["id"]
        duration = ev_source.get("duration_seconds")
        for key in ("start_seconds", "end_seconds"):
            if duration is not None and ev.get(key) is not None and ev[key] > duration + 0.5:
                raise HTTPException(422, "证据时间点超出原视频范围")
    if not ev.get("reviewed") and ev["kind"] in ("explicit", "observed") and (
        not ev.get("source_id") or ev.get("start_seconds") is None
    ):
        ev["needs_review"] = True


def apply_user_evidence(ev, previous):
    """逐条确认保留原句与类型；修改实际内容仍标本人填写，不能升级成博主原话。"""
    candidates = previous if isinstance(previous, list) else [previous] if previous else []
    comparable = {key: value for key, value in ev.items() if key not in ("reviewed", "needs_review", "semantic_review")}
    matched = None
    for candidate in candidates:
        old = Evidence.model_validate(candidate).model_dump()
        if comparable == {key: value for key, value in old.items() if key not in ("reviewed", "needs_review", "semantic_review")}:
            matched = old
            break
    ev["semantic_review"] = deepcopy(matched.get("semantic_review")) if matched else None
    if matched is not None and ev.get("reviewed"):
        ev["needs_review"] = False
    elif matched is None or ev != matched:
        ev.update(kind="user", needs_review=False, quote=None, reviewed=False)
        ev["semantic_review"] = None


def normalize_draft(draft, db, source=None, original=None, user_edit=False):
    """规范化草稿：校验动作与证据、分配 ID，并清理未明确给出的处方。"""
    data = Draft.model_validate(draft).model_dump()
    if user_edit and original:
        from .jev_review import entries

        original = deepcopy(original)
        old_entries, new_entries = list(entries(original)), list(entries(data))
        # 只撤销内容或上下文改变的条目；移除另一条疑点不会让已核对项重新排队。
        for current, others in ((new_entries, old_entries), (old_entries, new_entries)):
            for ev, context in current:
                if ev.get("semantic_review") and not any(context == other_context and
                    evidence_hash(ev) == evidence_hash(other) for other, other_context in others):
                    ev["semantic_review"] = None
                    if not ev.get("reviewed"):
                        ev["needs_review"] = True
    old_items = {item["id"]: WorkoutItem.model_validate(item).model_dump()
                 for item in (original or {}).get("items", [])}
    for field in ("overview", "intensity", "issues"):
        old_evidence = (original or {}).get(field, [])
        for ev in data[field]:
            if user_edit:
                apply_user_evidence(ev, old_evidence)
            validate_evidence(ev, db, source)
    seen = set()
    for item in data["items"]:
        if not item["id"]:
            item["id"] = uid()
        if item["id"] in seen:
            raise HTTPException(422, "每个训练动作需要独立编号")
        seen.add(item["id"])
        old_item = old_items.get(item["id"], {})
        if item["exercise_id"]:
            exercise = require(db, "exercises", item["exercise_id"])
            unchanged_reference = (
                item["exercise_id"] == old_item.get("exercise_id")
                and (item["name"], item["variant"]) == (old_item.get("name"), old_item.get("variant"))
            )
            known_name = item["name"] in [exercise["name"], *exercise.get("aliases", [])]
            same_variant = item["variant"] == exercise.get("variant", "")
            if not unchanged_reference and not (known_name and same_variant):
                # A changed name/variant is a separate movement, never silently merge it into the old Wiki.
                item["exercise_id"] = None
        item_source = source
        if source:
            item["source_id"] = source["id"]
        elif item.get("source_id"):
            item_source = require(db, "sources", item["source_id"])
        if not old_item and item["exercise_id"]:
            old_item = {"cues": exercise.get("evidence", [])}
        for key in EVIDENCE_FIELDS:
            evidence = item.get(key)
            if evidence and user_edit:
                apply_user_evidence(evidence, old_item.get(key))
        if user_edit:
            old_cues = old_item.get("cues", [])
            for cue in item["cues"]:
                apply_user_evidence(cue, old_cues)
        if user_edit:
            for note in item["source_notes"]:
                apply_user_evidence(note, old_item.get("source_notes", []))
        evidences = item["cues"] + item["source_notes"] + [item[k] for k in EVIDENCE_FIELDS if item.get(k)]
        if item_source:
            duration = item_source.get("duration_seconds")
            if duration is not None:
                for key in ("start_seconds", "end_seconds"):
                    if item.get(key) is not None and item[key] > duration + 0.5:
                        raise HTTPException(422, "动作时间点超出原视频范围")
        for ev in evidences:
            validate_evidence(ev, db, item_source)
        for clip in item["demonstrations"]:
            if item_source:
                clip["source_id"] = item_source["id"]
                if item_source.get("duration_seconds") is not None and any(
                    clip.get(key) is not None and clip[key] > item_source["duration_seconds"] + .5
                    for key in ("start_seconds", "end_seconds")):
                    raise HTTPException(422, "示范片段超出原视频范围")
        if source:
            for key in PRESCRIPTION_FIELDS:
                if item.get(key) and item[key]["kind"] in ("observed", "inferred"):
                    item[key] = None
                    note = f"{item['name']}：{key} 未由原视频明确给出，已保留为空。"
                    if note not in data["notes"]:
                        data["notes"].append(note)
    validate_alternatives(data["items"])
    previous_groups = {g["id"]: g for g in (original or {}).get("combinations", [])}
    for group in data["combinations"]:
        for field in ("sets", "evidence"):
            ev = group.get(field)
            if ev:
                prior = previous_groups.get(group["id"], {})
                changed_relationship = field == "evidence" and any(
                    group.get(key) != prior.get(key) for key in ("item_ids", "kind"))
                if user_edit:
                    apply_user_evidence(ev, None if changed_relationship else prior.get(field))
                validate_evidence(ev, db, source)
    validate_combinations(data)
    return data


def validate_alternatives(items):
    """校验替代动作必须指向同一方案中的主训练动作。"""
    by_id = {item["id"]: item for item in items}
    for item in items:
        role = item.get("role", "main")
        target = item.get("alternative_to")
        if role in ("main", "reference") and target is not None:
            raise HTTPException(422, "主训练动作不能同时指向替代动作")
        if role == "alternative" and (
            target not in by_id or target == item["id"] or by_id[target].get("role", "main") != "main"
        ):
            raise HTTPException(422, "平替动作必须指向同一方案中的主训练动作")


def validate_combinations(plan):
    """组合只能引用互不重叠的主动作，不能引用平替、参考条目或未知编号。"""
    main = {item["id"] for item in plan["items"] if item.get("role", "main") == "main"}
    occupied, identities = set(), set()
    for group in plan.get("combinations", []):
        members = group["item_ids"]
        if group["id"] in identities or len(set(members)) != len(members) or not set(members) <= main or occupied & set(members):
            raise HTTPException(422, "组合包含重复、交叉或非主动作，请核对组合关系")
        identities.add(group["id"])
        occupied.update(members)


def resolve_session_plan(plan, choices):
    """为每个主训练槽位解析唯一动作，不修改已保存的计划。"""
    validate_alternatives(plan["items"])
    by_id = {item["id"]: item for item in plan["items"]}
    main = [item for item in plan["items"] if item.get("role", "main") == "main"]
    main_ids = {item["id"] for item in main}
    for slot, choice in choices.items():
        selected = by_id.get(choice)
        if slot not in main_ids or selected is None or (
            choice != slot and (selected.get("role") != "alternative" or selected.get("alternative_to") != slot)
        ):
            raise HTTPException(422, "平替选择不属于该主训练动作")
    if not main:
        raise HTTPException(422, "请先为方案添加主训练动作")
    snapshot = deepcopy(plan)
    snapshot["items"] = [deepcopy(by_id[choices.get(item["id"], item["id"])]) for item in main]
    for group in snapshot.get("combinations", []):
        group["item_ids"] = [choices.get(identity, identity) for identity in group["item_ids"]]
    return snapshot


def exact_prescription(ev, field):
    """仅当处方为明确确认的数字时，才作为一键训练的默认值返回。"""
    if not ev or ev.get("kind") not in ("explicit", "user") or ev.get("needs_review"):
        return None
    if ev.get("kind") != "user" and ev.get("scope") not in (None, "prescription"):
        return None
    value = ev.get("value")
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        result = int(value) if value == int(value) else None
    else:
        unit = {"sets": r"(?:组|sets?)?", "reps": r"(?:次|reps?)?", "duration_seconds": r"(?:秒|s|seconds?)?"}[field]
        match = re.fullmatch(r"\s*(\d+)\s*" + unit + r"\s*", str(value), re.IGNORECASE)
        result = int(match[1]) if match else None
    limit = {"sets": 100, "reps": 10000, "duration_seconds": 86400}[field]
    if result is None or not 1 <= result <= limit:
        return None
    # Legacy evidence can still contain a numeric value transcribed from an RM quote.
    quote = ev.get("quote") or ""
    if RM_PATTERN.search(quote):
        if field == "sets" and not SET_COUNT_PATTERN.search(quote):
            return None
        if field == "reps" and not re.search(r"(?:\d+|[一二三四五六七八九十百两]+)\s*(?:次|reps?\b)", quote,
                                             re.IGNORECASE):
            return None
    return result


def source_prescription(item):
    """保留视频或本人填写的次数与 RM 原文，既不取范围端点，也不复用上次修改。"""
    values = []
    for field in ("reps", "intensity"):
        evidence = item.get(field)
        if not evidence or evidence.get("kind") not in ("explicit", "user"):
            continue
        if evidence.get("kind") != "user" and evidence.get("scope") not in (None, "prescription"):
            continue
        value = str(evidence.get("value", "")).strip()
        if field == "intensity" and not RM_PATTERN.search(value):
            continue
        if value and value not in values:
            values.append(value)
    return " / ".join(values)


def training_setup(plan, db):
    """每次从计划带入次数 / RM 原文；重量等数值仍可参考最近完成的记录。"""
    previous = sorted((session for session in db.list("sessions") if session["plan_id"] == plan["id"]
                       and session["status"] == "completed"), key=lambda s: s["created_at"], reverse=True)
    all_sets = db.list("sets")
    result = []
    for item in plan["items"]:
        entry = {"item_id": item["id"], "sets": exact_prescription(item.get("sets"), "sets"),
                 "reps": exact_prescription(item.get("reps"), "reps"), "weight_kg": None,
                 "duration_seconds": exact_prescription(item.get("duration_seconds"), "duration_seconds"),
                 "cue_notes": "", "prescription": source_prescription(item)}
        for session in previous:
            rows = sorted((row for row in all_sets if row["session_id"] == session["id"]
                           and row["item_id"] == item["id"]), key=lambda row: row["set_index"])
            if not rows:
                continue
            working = [row for row in rows if row.get("kind", "working") == "working"]
            latest = working[-1] if working else None
            if latest is None:
                continue
            entry.update(sets=len(working), reps=latest.get("reps"), weight_kg=latest.get("weight_kg"),
                         duration_seconds=latest.get("duration_seconds"))
            saved_setup = next((x for x in session.get("setup", []) if x["item_id"] == item["id"]), None)
            if saved_setup:
                entry["cue_notes"] = saved_setup.get("cue_notes", "")
                # 逐组安排沿用上次预设，不能把最后一段递减重量当成正式重量。
                if saved_setup.get("set_targets"):
                    targets = deepcopy(saved_setup["set_targets"])
                    entry.update(sets=len(targets), set_targets=targets)
                    for index, target in enumerate(targets, 1):
                        actual = next((row for row in rows if row["set_index"] == index), None)
                        # 递减链保持原来的重量关系，避免上次临场修改造成非法链。
                        linked = target["kind"] == "drop" or any(t.get("drop_parent") == index for t in targets)
                        if actual and not linked:
                            target["weight_kg"] = actual.get("weight_kg")
            break
        if entry["prescription"]:
            entry["reps"] = exact_prescription(item.get("reps"), "reps")
        result.append(entry)
    return {"setup": result, "choices": {}}


def next_training_index(plan, session, completed):
    """普通动作做完再推进；超级组按轮交替，递减段紧接母组，跳过项不伪造完成。"""
    items = plan["items"]
    index = session.get("active_index", 0)
    setup = {row["item_id"]: row for row in session["setup"]}
    skipped = set(session.get("skipped", []))

    def pending(identity):
        """返回该动作尚未记录的真实预设组索引。"""
        if identity in skipped:
            return []
        return [n for n in range(1, setup[identity]["sets"] + 1) if (identity, n) not in completed]

    current = items[index]["id"]
    group = next((g for g in plan.get("combinations", []) if current in g["item_ids"]), None)
    if group and group["kind"] in ("superset", "circuit"):
        remaining = pending(current)
        targets = setup[current].get("set_targets", [])
        if remaining and targets and targets[remaining[0] - 1]["kind"] == "drop":
            return index
        options = []
        for order, identity in enumerate(group["item_ids"]):
            remaining = pending(identity)
            if remaining:
                targets = setup[identity].get("set_targets", [])
                round_number = sum((not targets or targets[n - 1]["kind"] != "drop")
                                   for n in range(1, remaining[0]))
                options.append((round_number, order, identity))
        if options:
            identity = min(options)[2]
            return next(i for i, item in enumerate(items) if item["id"] == identity)
    elif pending(current):
        return index
    for offset in range(1, len(items) + 1):
        candidate = (index + offset) % len(items)
        if pending(items[candidate]["id"]):
            return candidate
    return index


def make_plan(data, kind, source_id=None, parent_plan_id=None):
    """构造计划实体：分配 ID、时间戳与来源/父计划引用。"""
    return {"id": uid(), "kind": kind, "source_id": source_id, "parent_plan_id": parent_plan_id,
            **deepcopy(data), "created_at": now(), "updated_at": now(), "deleted_at": None}


def demonstrations(item):
    """保留来源特定的演示片段（含无提示的旧条目）。"""
    result = deepcopy(item.get("demonstrations", []))
    if item.get("source_id") and item.get("start_seconds") is not None:
        clip = {key: item.get(key) for key in ("source_id", "start_seconds", "end_seconds")}
        if clip not in result:
            result.append(clip)
    return result


def persist_plan(conn, db, plan):
    """持久化计划及其动作：新建或合并动作实体与证据。"""
    for item in plan["items"]:
        if not item.get("exercise_id"):
            exercise_id = uid()
            item["exercise_id"] = exercise_id
            evidence = deepcopy(item["cues"])
            if item.get("rationale"):
                evidence.append(deepcopy(item["rationale"]))
            exercise = {
                "id": exercise_id, "name": item["name"], "variant": item["variant"],
                "equipment": item["equipment"], "aliases": item["aliases"], "notes": "",
                "verified": False, "evidence": evidence, "source_id": item.get("source_id") or plan.get("source_id"),
                "start_seconds": item.get("start_seconds"), "end_seconds": item.get("end_seconds"),
                "demonstrations": demonstrations(item),
                "created_at": now(),
            }
            db.write(conn, "exercises", exercise_id, exercise)
        else:
            exercise = db.read(conn, "exercises", item["exercise_id"])
            clips = demonstrations(exercise)
            for clip in demonstrations(item):
                if clip not in clips:
                    clips.append(clip)
                    exercise["verified"] = False
            exercise["demonstrations"] = clips
            new_evidence = deepcopy(item["cues"])
            if item.get("rationale"):
                new_evidence.append(deepcopy(item["rationale"]))
            for ev in new_evidence:
                if ev not in exercise["evidence"]:
                    exercise["evidence"].append(ev)
                    exercise["verified"] = False
            db.write(conn, "exercises", exercise["id"], exercise)
    db.write(conn, "plans", plan["id"], plan)
    return plan
