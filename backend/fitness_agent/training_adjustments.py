"""本次训练的开放式调整：模型提出参数，本地生成差异，用户确认后应用。"""
from contextlib import nullcontext
from copy import deepcopy
from typing import Literal

from fastapi import HTTPException
from pydantic import Field

from .db import now
from .domain import next_training_index, require, require_active_plan
from .models import SetTarget, StrictModel, validate_set_targets
from .training_sheets import DraftRow, clean_setup, decorate, readiness, selected


class TrainingUpdate(StrictModel):
    """部分字段变更可组合使用，范围始终是一个训练单或活动会话。"""
    target: Literal["sheet", "session"]
    id: str = Field(min_length=1, max_length=128)
    revision: int = Field(ge=1)
    based_on: str | None = Field(default=None, max_length=128)
    changes: list[DraftRow] = Field(default_factory=list, max_length=100,
        description="只传修改字段。已有逐组安排时，改重量/次数/组数须传完整 set_targets；保留已完成组原值和热身/递减关系")
    excluded: list[str] | None = Field(default=None, max_length=100,
        description="本次略过的完整编号列表；训练单用主槽位编号，会话用实际动作编号，包含先前已略过项")
    choices: dict[str, str] | None = Field(default=None, max_length=100)
    order: list[str] | None = Field(default=None, max_length=100)
    dissolved_group_ids: list[str] | None = Field(default=None, max_length=100)
    reason: str = Field(min_length=1, max_length=1500)
    fallback: str = Field(default="", max_length=1000, description="退阶/停止方案；续改要求保留时省略或留空，代码原样继承前继，不重写其数字")


def target_state(db, target, identity, conn=None):
    """读取可调整对象，已经开始的训练单及结束会话只允许查看。"""
    kind = "sheets" if target == "sheet" else "sessions"
    value = db.read(conn, kind, identity) if conn else require(db, kind, identity)
    if not value:
        raise HTTPException(404, "本次训练不存在")
    allowed = ("draft", "ready") if target == "sheet" else ("active",)
    if value["status"] not in allowed:
        raise HTTPException(409, "训练状态已变化，请重新读取；已完成训练不能调整")
    if target == "sheet":
        require_active_plan(db, value["plan_id"], conn)
    return value


def pending_update(db, target, identity, conn=None):
    """每个对象只保留一个当前候选，连续追问可从该候选继续修改。"""
    head = db.read(conn, "adjustment_heads", target + ":" + identity) if conn else db.get("adjustment_heads", target + ":" + identity)
    proposal = (db.read(conn, "proposals", head["id"]) if conn else db.get("proposals", head["id"])) if head else None
    return proposal if proposal and proposal_status(db, proposal, conn) == "pending" else None


def proposal_status(db, proposal, conn=None):
    """状态及版本都由本地数据判断，过期候选不能通过重试复活。"""
    if proposal["status"] != "pending":
        return proposal["status"]
    target, identity = proposal["target"], proposal["target_id"]
    kind = "sheets" if target == "sheet" else "sessions"
    value = db.read(conn, kind, identity) if conn else db.get(kind, identity)
    allowed = ("draft", "ready") if target == "sheet" else ("active",)
    if not value or value.get('deleted_at') or value["status"] not in allowed or value.get("revision", 1) != proposal["revision"]:
        return "expired"
    if target == "sheet":
        plan = db.read(conn, "plans", value["plan_id"]) if conn else db.get("plans", value["plan_id"])
        if not plan or plan.get("deleted_at"):
            return "expired"
    from .training_progression import load_inventory_version

    if proposal.get("load_inventory_version") != load_inventory_version(db, proposal.get("after") or value, target, conn):
        return "expired"
    if proposal.get("progression"):
        from .training_progression import progression_is_current

        if not progression_is_current(db, proposal, conn):
            return "expired"
    return "pending"


def update_context(db, target, identity):
    """供模型读取可复用参数、已完成索引和候选条件；展示来源标签不混入执行参数。"""
    value = target_state(db, target, identity)
    plan = value["plan"] if target == "sheet" else require(db, "session_plans", identity)
    records = [r for r in db.list("sets") if r["session_id"] == identity] if target == "session" else []
    candidate = pending_update(db, target, identity)
    return {"target": target, "id": identity, "revision": value.get("revision", 1), "status": value["status"],
            "scope": "仅本次训练", "items": [{k: i.get(k) for k in
                ("id", "name", "variant", "equipment", "role", "alternative_to", "stage")} for i in plan["items"]],
            "combinations": plan.get("combinations", []), "setup": [clean_setup(row) for row in value["setup"]],
            "choices": value.get("choices", {}), "order": value.get("order"),
            "excluded": value.get("excluded", []) if target == "sheet" else value.get("skipped", []),
            "dissolved_group_ids": value.get("dissolved_group_ids", []),
            "recorded": [{k: r.get(k) for k in ("item_id", "set_index", "kind", "weight_kg", "reps", "effort")} for r in records],
            "summary": training_summary(value, plan, target),
            "pending": {"id": candidate["id"], "changes": candidate["diff"], "summary": candidate.get("summary"),
                "reason": candidate.get("reason"), "fallback": candidate.get("fallback"),
                "continuation": candidate.get("continuation"),
                "candidate": {**{k: candidate["after"].get(k) for k in ("choices", "order", "excluded", "skipped", "dissolved_group_ids")},
                    "setup": [clean_setup(row) for row in candidate["after"]["setup"]]}} if candidate else None}


def training_summary(value, plan, target):
    """统计本次选定的目标组，缺项不按零计算，组数和公斤次数分别保留。"""
    items = selected(value)["items"] if target == "sheet" else [i for i in plan["items"] if i["id"] not in value.get("skipped", [])]
    counts = dict.fromkeys(("warmup", "working", "drop", "unknown"), 0)
    results = []
    for item in items:
        row = next(r for r in value["setup"] if r["item_id"] == item["id"])
        targets = row.get("set_targets") or [{"kind": "warmup" if item.get("stage") == "warmup" else "working",
            "weight_kg": row.get("weight_kg"), "reps": row.get("reps")} for _ in range(row.get("sets") or 0)]
        volume, complete = 0, bool(row.get("sets"))
        for t in targets:
            kind = t.get("kind") if t.get("kind") in counts else "unknown"
            counts[kind] += 1
            reps = t.get("reps") if kind == "warmup" else t.get("reps") or row.get("reps")
            if t.get("weight_kg") is None or reps is None:
                complete = False
            else:
                volume += t["weight_kg"] * reps
        results.append({"item_id": item["id"], "name": item["name"], "variant": item.get("variant", ""),
            "equipment": item.get("equipment", ""), "planned_sets_count": len(targets) if row.get("sets") else None,
            "planned_volume_kg_reps": round(volume, 3) if complete else None})
    return {"planned_sets_count": sum(r["planned_sets_count"] for r in results) if all(r["planned_sets_count"] is not None for r in results) else None,
            "planned_set_kinds": counts, "planned_volume_kg_reps": round(sum(r["planned_volume_kg_reps"] for r in results), 3)
            if all(r["planned_volume_kg_reps"] is not None for r in results) else None, "items": results,
            "notice": "目标安排的算术汇总，不是实际完成量。组数变化不等于容量变化；跨动作/器械的公斤次数不能直接比较刺激、疲劳或强度。活动会话包含已完成组原预设。"}


def comparison_summary(before, after, plan, target):
    """分别计算组数及公斤次数变化，基数未知或为零时不生成百分比。"""
    left, right = training_summary(before, plan, target), training_summary(after, plan, target)
    changes = {}
    for field in ("planned_sets_count", "planned_volume_kg_reps"):
        a, b = left[field], right[field]
        changes[field] = {"difference": round(b - a, 3) if a is not None and b is not None else None,
                          "percent": round((b - a) / a * 100, 1) if a and b is not None else None}
    return {"before": left, "after": right, "changes": changes}


def proposal_for_model(result):
    """候选保留完整差异与总统计，逐动作统计明细留在原卡和可重读训练单中。"""
    if result.get("kind") != "training_update" or not isinstance(result.get("summary"), dict):
        return result
    summary = dict(result["summary"])
    for side in ("before", "after"):
        if isinstance(summary.get(side), dict) and isinstance(summary[side].get("items"), list):
            summary[side] = {key: value for key, value in summary[side].items() if key != "items"} | {
                "item_details_omitted": len(summary[side]["items"])}
    return {**result, "summary": summary, "summary_detail_notice":
        "逐动作目标统计明细留在待确认卡，可用get_training_sheet重读；差异及总统计仍完整，不将目标当实际。"}


def validate_after(db, target, before, after, conn=None):
    """复用训练单校验；现场调整锁定已完成组，只检查仍会执行的组。"""
    plan = before["plan"] if target == "sheet" else db.read(conn, "session_plans", before["id"]) if conn else require(db, "session_plans", before["id"])
    for row in after["setup"]:
        item = next(i for i in plan["items"] if i["id"] == row["item_id"])
        try:
            checked = DraftRow.model_validate(clean_setup(row))
            validate_set_targets(checked.sets, checked.set_targets, item.get("stage") == "warmup")
        except ValueError as error:
            raise HTTPException(422, f"{item['name']}：{error}") from error
    from .training_progression import validate_load_inventories

    validate_load_inventories(db, after, target, conn)
    if target == "sheet":
        return readiness(after)["missing"]
    rows = {r["item_id"]: r for r in after["setup"]}
    for original in before["setup"]:
        row = rows[original["item_id"]]
        for index, old_target in enumerate(original["set_targets"], 1):
            key = f"{before['id']}:{original['item_id']}:{index}"
            record = db.read(conn, "sets", key) if conn else db.get("sets", key)
            if record:
                new_target = row["set_targets"][index - 1] if index <= len(row["set_targets"]) else None
                old_effective = {**canonical_target(old_target), "reps": old_target.get("reps") or original.get("reps")}
                new_effective = {**canonical_target(new_target), "reps": new_target.get("reps") or row.get("reps")} if new_target else None
                if old_effective != new_effective or row.get("duration_seconds") != original.get("duration_seconds"):
                    raise HTTPException(422, "只能调整未完成组；不能删除、重排或改变已完成组的预设")
    mock = {"plan": plan, "choices": {}, "order": [i["id"] for i in plan["items"]],
            "excluded": after.get("skipped", []), "dissolved_group_ids": after.get("dissolved_group_ids", []), "setup": after["setup"]}
    # 现场平替会留下旧动作供历史回溯；此处将快照里的执行动作视为独立槽位。
    mock["plan"] = deepcopy(plan)
    for item in mock["plan"]["items"]:
        item.update(role="main", alternative_to=None)
    missing = readiness(mock)["missing"]
    if missing:
        raise HTTPException(422, "；".join(missing))
    return []


def canonical_target(target):
    """补齐默认空字段再比较，来源标签和旧数据缺省值不构成训练改动。"""
    return SetTarget.model_validate({k: v for k, v in target.items() if k != "sources"}).model_dump()


def apply_patch(before, args):
    """在快照上做部分编辑，不隐式拉平热身或递减链，不产生任何实际记录。"""
    after = deepcopy(before)
    ids = {row["item_id"] for row in before["setup"]}
    change_ids = [row.item_id for row in args.changes]
    if not set(change_ids) <= ids or len(set(change_ids)) != len(change_ids):
        raise HTTPException(422, "调整包含未知或重复动作编号")
    for patch in args.changes:
        row = next(r for r in after["setup"] if r["item_id"] == patch.item_id)
        fields = patch.model_dump(exclude_unset=True, exclude={"item_id"})
        if row.get("set_targets") and {"sets", "reps", "weight_kg"} & fields.keys() and "set_targets" not in fields:
            raise HTTPException(422, "已有逐组安排，请提供完整 set_targets，保留热身、正式和递减关系")
        if args.target == "session" and "set_targets" in fields and not fields["set_targets"]:
            raise HTTPException(422, "活动会话必须保留明确的逐组安排")
        row.update(fields)
        if "set_targets" in fields and fields["set_targets"] and "sets" not in fields:
            row["sets"] = len(fields["set_targets"])
            fields["sets"] = row["sets"]
        checked = DraftRow.model_validate(clean_setup(row)).model_dump()
        row.update(checked)
        sources = row.setdefault("sources", {})
        for field in fields:
            sources[field] = "missing" if row.get(field) in (None, "") else "suggested"
        for index, item in enumerate(row.get("set_targets", [])):
            original = next(r for r in before["setup"] if r["item_id"] == patch.item_id)
            previous = original.get("set_targets", [])[index] if index < len(original.get("set_targets", [])) else {}
            item["sources"] = {field: previous.get("sources", {}).get(field, "user") if item.get(field) == previous.get(field)
                               else "missing" if item.get(field) is None else "suggested" for field in ("weight_kg", "reps")}
    for field in ("choices", "order", "excluded", "dissolved_group_ids"):
        value = getattr(args, field)
        if value is not None:
            if args.target == "session" and field in ("choices", "order"):
                raise HTTPException(422, "活动会话不能重排动作或改训练前平替；使用现场平替工具")
            after["skipped" if args.target == "session" and field == "excluded" else field] = value
    return after


def differences(before, after, plan, target):
    """直接比较本地值，卡片的前后改动不依赖模型自己描述。"""
    names = {i["id"]: i["name"] + (" · " + i.get("variant", "") if i.get("variant") else "") for i in plan["items"]}
    labels = {"sets": "组数", "reps": "默认完成次数", "weight_kg": "默认重量 kg", "duration_seconds": "每组秒数",
              "rest_seconds": "组间休息秒", "prescription": "每组次数 / RM", "cue_notes": "训练要点", "set_targets": "逐组安排"}
    diff = []
    for row in after["setup"]:
        old = next(r for r in before["setup"] if r["item_id"] == row["item_id"])
        for field, label in labels.items():
            left, right = old.get(field), row.get(field)
            if field == "set_targets":
                left = [canonical_target(t) for t in (left or [])]
                right = [canonical_target(t) for t in (right or [])]
            if left != right:
                diff.append({"item_id": row["item_id"], "name": names[row["item_id"]], "field": field, "label": label, "before": left, "after": right})
    skip = "excluded" if target == "sheet" else "skipped"
    for identity in set(before.get(skip, [])) ^ set(after.get(skip, [])):
        diff.append({"name": names[identity], "field": "excluded", "label": "本次执行", "before": "略过" if identity in before.get(skip, []) else "保留", "after": "略过" if identity in after.get(skip, []) else "保留"})
    for field, label in (("choices", "平替选择"), ("order", "动作顺序"), ("dissolved_group_ids", "解除组合")):
        if before.get(field, {} if field == "choices" else []) != after.get(field, {} if field == "choices" else []):
            left, right = before.get(field), after.get(field)
            if field == "choices":
                left = [names[i] for i in (left or {}).values()]
                right = [names[i] for i in (right or {}).values()]
            else:
                labels_by_id = {g["id"]: g["title"] for g in plan.get("combinations", [])} if field == "dissolved_group_ids" else names
                left = [labels_by_id[i] for i in left or []]
                right = [labels_by_id[i] for i in right or []]
            diff.append({"name": "本次训练", "field": field, "label": label, "before": left, "after": right})
    return diff


def create_update(db, args, request_id, user_request, transaction=None, allow_noop=False):
    """原子生成单一候选；请求原文由调用端绑定，连续修改必须引用最新候选。"""
    with nullcontext(transaction) if transaction is not None else db.transaction() as conn:
        request = args.model_dump(exclude_unset=True)
        existing = db.read(conn, "proposals", request_id)
        if existing:
            if existing.get("request") != request:
                raise HTTPException(409, "此请求编号已用于不同调整")
            return existing
        original = target_state(db, args.target, args.id, conn)
        if original.get("revision", 1) != args.revision:
            raise HTTPException(409, "训练已变化，请重新读取")
        prior = pending_update(db, args.target, args.id, conn)
        if (prior["id"] if prior else None) != args.based_on:
            raise HTTPException(409, "请读取并引用最新 pending.id 后继续修改候选")
        before = prior["after"] if prior else original
        after = apply_patch(before, args)
        missing = validate_after(db, args.target, original, after, conn)
        plan = original["plan"] if args.target == "sheet" else db.read(conn, "session_plans", args.id)
        diff = differences(original, after, plan, args.target)
        if not diff and not allow_noop:
            raise HTTPException(422, "候选与当前训练相同，无需确认调整")
        # 后续对话仍能知道原先提出的退阶条件，不因只改一项而丢失。
        fallback = args.fallback or (prior.get("fallback", "") if prior else "")
        proposal = {"id": request_id, "kind": "training_update", "payload": {}, "target": args.target, "target_id": args.id,
                    "session_id": args.id if args.target == "session" else None, "revision": args.revision,
                    "status": "pending", "scope": "仅本次训练", "title": original.get("title") or original.get("plan_title"),
                    "reason": args.reason, "fallback": fallback, "missing": missing, "diff": diff,
                    "summary": comparison_summary(original, after, plan, args.target),
                    "after": after, "request": request, "user_request": user_request, "created_at": now()}
        from .training_progression import load_inventory_version

        inventory_version = load_inventory_version(db, after, args.target, conn)
        if inventory_version:
            proposal["load_inventory_version"] = inventory_version
        if prior and prior.get("progression"):
            proposal["progression"] = deepcopy(prior["progression"])
        if prior:
            proposal["continuation"] = {"based_on": prior["id"], "status_at_edit": prior["status"],
                "diff": differences(before, after, plan, args.target),
                "fallback_before": prior.get("fallback", ""), "fallback_preserved": fallback == prior.get("fallback", "")}
            prior.update(status="superseded", replaced_by=request_id)
            db.write(conn, "proposals", prior["id"], prior)
        db.write(conn, "proposals", request_id, proposal)
        db.write(conn, "adjustment_heads", args.target + ":" + args.id, {"id": request_id})
        return proposal


def confirm_update(db, conn, proposal, revision):
    """确认时重新校验版本与未完成组，重复确认不重复应用或写实际记录。"""
    kind = "sheets" if proposal["target"] == "sheet" else "sessions"
    if proposal["status"] == "confirmed":
        value = db.read(conn, kind, proposal["target_id"])
        return decorate(value) if proposal["target"] == "sheet" else value
    if proposal_status(db, proposal, conn) != "pending" or revision != proposal["revision"]:
        raise HTTPException(409, "此调整已失效、被替代或取消，请读取最新状态")
    before = target_state(db, proposal["target"], proposal["target_id"], conn)
    after = deepcopy(proposal["after"])
    validate_after(db, proposal["target"], before, after, conn)
    after["revision"] = before.get("revision", 1) + 1
    if proposal["target"] == "sheet":
        after["status"] = "draft"
    else:
        after["setup"] = [clean_setup(row) for row in after["setup"]]
        plan = db.read(conn, "session_plans", after["id"])
        plan["combinations"] = [g for g in plan.get("combinations", []) if g["id"] not in after.get("dissolved_group_ids", [])]
        after["dissolved_group_ids"] = []
        completed = {(row["item_id"], n) for row in after["setup"] for n in range(1, row["sets"] + 1)
                     if db.read(conn, "sets", f"{after['id']}:{row['item_id']}:{n}")}
        after["active_index"] = next_training_index(plan, after, completed)
        db.write(conn, "session_plans", after["id"], plan)
    audit = {"proposal_id": proposal["id"], "reason": proposal["reason"], "diff": proposal["diff"], "fallback": proposal["fallback"], "confirmed_at": now()}
    if proposal.get("progression"):
        audit["progression"] = deepcopy(proposal["progression"])
    after.setdefault("adjustments", []).append(audit)
    db.write(conn, kind, after["id"], after)
    proposal["status"] = "confirmed"
    db.write(conn, "proposals", proposal["id"], proposal)
    return decorate(after) if proposal["target"] == "sheet" else after
