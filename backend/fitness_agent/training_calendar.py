"""训练排期与按明确要求交换饮食日：先预览，用户采用时同事务提交。"""
import json
from datetime import date, timedelta
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import Field, field_validator, model_validator

from .chat_threads import context_key
from .context_management import fingerprint
from .db import now
from .models import StrictModel
from .nutrition_planning import (
    MacroTarget,
    NutritionPlan,
    NutritionWindow,
    calendar_write,
    energy,
    snapshot_at,
)
from .training_adjustments import confirm_update, pending_update, validate_after
from .training_analytics import shanghai_today

VERSION = "training-calendar-v1"
TargetDate = date | Literal["今天", "明天", "后天"]


def resolve_target_date(value, reference_date=None):
    """按请求锚定的上海业务日换算相对日；直接调用默认当前日，不猜含糊表达。"""
    return value if isinstance(value, date) else (reference_date or shanghai_today())+timedelta(days={"今天":0, "明天":1, "后天":2}[value])


class ScheduleQuery(StrictModel):
    """定位训练单；排期不代表已经训练，也不替代参数准备检查。"""
    id: str = Field(min_length=1, max_length=128)
    training_update_id: str | None = Field(default=None, min_length=1, max_length=128,
        description="同单当前参数候选id；明确合并时传，不传则参数不变")


class NutritionMoveQuery(ScheduleQuery):
    """明确另一天，读取联合改期需要的两天已采用目标和适用依据。"""
    target_date: TargetDate = Field(description="相对日期传原词今天/明天/后天，由服务器换算；绝对日期传YYYY-MM-DD")


class ScheduleProposal(NutritionMoveQuery):
    """只提日期及已有参数候选引用，不接受重新填写参数或新宏量目标。"""
    context_version: str = Field(min_length=64, max_length=64)
    based_on: str | None = Field(default=None, min_length=1, max_length=128)
    source_quote: str = Field(min_length=1, max_length=2000)
    reason: str = Field(min_length=1, max_length=600)


class SchedulePreparation(StrictModel):
    """联合改期业务输入：只选训练单和目标日，代码取得版本与当前前继。"""
    id: str | None = Field(default=None, min_length=1, max_length=128)
    query: str = Field(default="", max_length=200, description="训练单标题关键词；与id只提供一个，多个匹配不会自动选择")
    source_date: date | None = Field(default=None, description="用户明确的原排期日期；用于标题筛选及编号交叉校验，不从创建日期推断")
    target_date: TargetDate = Field(description="相对日期直接传原词今天/明天/后天，由服务器换算；绝对日期才传YYYY-MM-DD，不让模型计算相对日历")
    source_quote: str = Field(min_length=1, max_length=2000)
    reason: str = Field(min_length=1, max_length=600)
    replace_pending: bool = Field(default=False, strict=True, description="用户明确续改当前候选时为true；false禁止替换，true要求已有有效前继")
    training_update_id: str | None = Field(default=None, min_length=1, max_length=128,
        description="同单当前参数候选id；只引用，不重填参数")

    @field_validator("id", "query", mode="before")
    @classmethod
    def canonical_selector(cls, value):
        """外侧空白不改变选择或幂等标识，类型仍由字段校验。"""
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def one_selector(self):
        """禁止空选择或用标题与编号互相兜底，避免选错训练单。"""
        if bool(self.id) == bool(self.query):
            raise ValueError("id与query必须且只能提供一个")
        self.query = self.query.lower()
        return self


class CalendarWindow(StrictModel):
    """按日期查询已采用排期，分页只返回训练单标题和状态。"""
    start_date: date = Field(default_factory=shanghai_today)
    end_date: date = Field(default_factory=lambda: shanghai_today()+timedelta(days=6))
    offset: Annotated[int, Field(ge=0, strict=True)] = 0
    limit: Annotated[int, Field(ge=1, le=100, strict=True)] = 20

    @model_validator(mode="after")
    def bounded(self):
        """范围最多366天，避免无界读取长期历史。"""
        if not 0 <= (self.end_date-self.start_date).days < 366:
            raise ValueError("请提供不超过366天的正序日期范围")
        return self


class ScheduleDecision(StrictModel):
    """用户只能采用所见预览；改日期或换型需要重新准备候选。"""


def schedule_snapshot_at(conn, db, identity, target_date=None, *, swap=False, training_update_id=None):
    """读取一个权威快照；联合版本覆盖两天目标、实际记录和授权限制但不暴露未授权餐。"""
    sheet = db.read(conn, "sheets", identity)
    plan = db.read(conn, "plans", sheet["plan_id"]) if sheet else None
    if not sheet or sheet.get("deleted_at") or not plan or plan.get("deleted_at"):
        raise HTTPException(404, "训练单或来源方案不存在")
    if sheet["status"] not in {"draft", "ready"}:
        raise HTTPException(409, "已开始或已完成训练不能改计划日期")
    source = date.fromisoformat(sheet["scheduled_date"]) if sheet.get("scheduled_date") else None
    if target_date is not None and (target_date < shanghai_today() or target_date == source):
        raise HTTPException(422, "请选择今天或未来的另一个训练日期")
    value = {"id": identity, "title": sheet["title"], "status": sheet["status"], "revision": sheet.get("revision", 1),
             "scheduled_date": source.isoformat() if source else None, "nutrition_changes": [],
             "notice": "排期是计划，不表示训练完成；参数和实际组不变。采用后旧参数候选需按新版本核对。"}
    basis = [VERSION, shanghai_today().isoformat(), sheet, plan]
    if training_update_id:
        proposal = pending_update(db, "sheet", identity, conn)
        if not proposal or proposal["id"] != training_update_id or proposal.get("kind") != "training_update" or proposal.get("target") != "sheet" or proposal.get("target_id") != identity:
            raise HTTPException(409, "指定参数候选不是同训练单当前有效候选，请重新核对")
        missing = validate_after(db, "sheet", sheet, proposal["after"], conn)
        value["training_update"] = {key: proposal.get(key) for key in
            ("id", "kind", "target", "target_id", "revision", "status", "diff", "summary", "reason", "fallback", "continuation")}
        value["training_update"]["missing"] = missing
        value["notice"] = "日期与所列参数一起采用，训练单回到待核对状态，需确认参数后再开始；不改变实际训练记录。"
        basis.append(proposal)
    if swap:
        if not source or source < shanghai_today() or target_date is None:
            raise HTTPException(409, "联合改期需要已有的今日/未来排期和明确目标日期")
        rows = []
        for day in (source, target_date):
            snapshot, version = snapshot_at(conn, db, NutritionWindow(start_date=day, end_date=day))
            row = snapshot["calendar"].get(day.isoformat())
            saved = db.read(conn, "nutrition_plans", row["plan_id"]) if row and row.get("plan_id") else None
            if not row or row.get("status") != "active" or not saved or snapshot["constraints_truncated"]:
                raise HTTPException(409, "两天都需有有效已采用饮食目标，且适用限制须完整读取")
            original = NutritionPlan.model_validate(saved["plan"])
            kind = row.get("day_type")
            if kind not in original.targets or not original.start_date <= day <= original.end_date:
                raise HTTPException(409, "已采用饮食目标与来源计划不一致，请先核对")
            target = MacroTarget.model_validate({key: row["target"][key] for key in ("protein", "carbs", "fat")}).model_dump()
            if row["target"] != {**target, "macro_energy_kcal": energy(target)} or target != original.targets[kind].model_dump():
                raise HTTPException(409, "已采用日历数值与来源计划不一致，请先核对")
            rows.append(row)
            basis.extend([version, saved])
            value.setdefault("nutrition_constraints", []).append({"date": day.isoformat(), "constraints": snapshot["constraints"]})
            value["profile"] = snapshot["profile"]
        for index, row in enumerate(rows):
            other = rows[1-index]
            value["nutrition_changes"].append({"date": row["date"],
                "before": {key: row[key] for key in ("day_type", "target", "plan_id", "revision")},
                "after": {"day_type": other["day_type"], "target": other["target"],
                          "source_plan_id": other["plan_id"], "source_date": other["date"]}})
    value["context_version"] = fingerprint(basis)
    return value


def schedule_state(db, args, *, swap=False, message=None, reference_date=None):
    """同快照读取当前排期与本主题候选头；非营养读取不展开联合候选。"""
    args = (NutritionMoveQuery if swap else ScheduleQuery).model_validate(args)
    with db.connect() as conn:
        conn.execute("BEGIN")
        target = getattr(args, "target_date", None)
        value = schedule_snapshot_at(conn, db, args.id, resolve_target_date(target, reference_date) if target is not None else None, swap=swap, training_update_id=args.training_update_id)
        if message is not None:
            row = current_proposal_at(conn, db, message, args.id)
            value["current_proposal"] = (proposal_for_model(row) if swap or not row["swap_nutrition"] else
                {key: row[key] for key in ("id", "status", "adoption_ready", "swap_nutrition")}) if row else None
        return value


def head_id(message, sheet_id):
    """同主题、同训练单保留一个有效候选；其他主题不能替代它。"""
    return fingerprint([context_key(message.session_id, message.thread_id), sheet_id])


def proposal_at(conn, db, identity, message=None):
    """状态由当前依据及头指针计算，关闭的历史回执不冒充当前生效排期。"""
    row = db.read(conn, "training_schedule_proposals", identity)
    if not row or message is not None and row["source_context"] != list(context_key(message.session_id, message.thread_id)):
        raise HTTPException(404, "当前主题没有这条排期候选")
    ready = False
    if row["status"] == "pending":
        try:
            current = schedule_snapshot_at(conn, db, row["sheet_id"], date.fromisoformat(row["target_date"]), swap=row["swap_nutrition"], training_update_id=row.get("training_update_id"))
            ready = (db.read(conn, "training_schedule_heads", row["head_id"]) or {}).get("id") == identity and current["context_version"] == row["context_version"]
        except (HTTPException, ValueError, KeyError, TypeError):
            ready = False
    return {**row, "status": "expired" if row["status"] == "pending" and not ready else row["status"], "adoption_ready": ready}


def schedule_proposal(db, identity, message=None):
    """读取同主题候选的最新有效性；用户接口由本地单用户鉴权保护。"""
    with db.connect() as conn:
        conn.execute("BEGIN")
        return proposal_at(conn, db, identity, message)


def current_proposal_at(conn, db, message, sheet_id):
    """共用同主题头的定位校验，准备、读取和写入不能接受跨单损坏指针。"""
    pointer = head_id(message, sheet_id)
    head = db.read(conn, "training_schedule_heads", pointer)
    row = proposal_at(conn, db, head["id"], message) if head else None
    if row and (row["sheet_id"] != sheet_id or row["head_id"] != pointer):
        raise HTTPException(409, "排期候选定位不一致，请重新核对")
    return row


def proposal_for_model(row):
    """交回完整变更与少量状态，省去内部幂等字段和重复约束资料。"""
    return {key: row[key] for key in ("id", "sheet_id", "status", "adoption_ready", "from_date", "target_date",
        "swap_nutrition", "context_version", "based_on", "replaced_by", "preview", "reason", "preparation") if key in row}


def save_schedule_at(conn, db, message, args, identity, current, *, swap):
    """在调用方事务中核对同一事实和头并写候选，两种准备入口共用失效链。"""
    if current["context_version"] != args.context_version:
        raise HTTPException(409, "训练、饮食或适用资料已变化，请重新读取改期依据")
    previous = current_proposal_at(conn, db, message, args.id)
    if args.based_on and (not previous or previous["id"] != args.based_on or previous["status"] != "pending"):
        raise HTTPException(409, "指定前继不是本主题当前有效排期候选，请重新读取")
    if previous and previous["status"] == "pending" and not args.based_on:
        raise HTTPException(409, "已有待确认排期，续改需明确提供based_on")
    if previous and previous["status"] == "pending" and previous.get("training_update_id") and args.training_update_id != previous["training_update_id"]:
        raise HTTPException(409, "续改须保留原training_update_id；如需移除参数，请先取消联合候选再重新准备")
    pointer = head_id(message, args.id)
    row = {"id": identity, "sheet_id": args.id, "head_id": pointer, "source_context": list(context_key(message.session_id, message.thread_id)),
           "from_date": current["scheduled_date"], "target_date": args.target_date.isoformat(), "swap_nutrition": swap,
           "context_version": args.context_version, "source_quote": args.source_quote, "reason": args.reason,
           "based_on": args.based_on, "status": "pending", "created_at": now(),
           "preview": {key: current[key] for key in ("title", "revision", "nutrition_changes", "notice")}}
    if args.training_update_id:
        row["training_update_id"] = args.training_update_id
        row["preview"]["training_update"] = current["training_update"]
    db.write(conn, "training_schedule_proposals", identity, row)
    db.write(conn, "training_schedule_heads", pointer, {"id": identity})
    if previous and previous["status"] == "pending":
        db.write(conn, "training_schedule_proposals", previous["id"], {**previous, "status": "superseded", "replaced_by": identity})
    return row


def propose_schedule(db, message, args, *, swap=False, reference_date=None):
    """原话和当前依据校验后创建候选；连续调整显式替代，提交前不改日期或饮食。"""
    args = ScheduleProposal.model_validate(args)
    if not args.source_quote.strip() or args.source_quote not in message.text or not args.reason.strip():
        raise HTTPException(422, "改期依据须来自本轮原话，原因不能为空")
    payload = {**args.model_dump(mode="json"), "swap_nutrition": swap}
    if args.training_update_id is None:
        payload.pop("training_update_id")
    identity = "schedule-proposal:"+fingerprint([message.request_id, context_key(message.session_id, message.thread_id), payload])[:32]
    with db.transaction() as conn:
        if db.read(conn, "training_schedule_proposals", identity):
            return proposal_at(conn, db, identity, message)
        args = args.model_copy(update={"target_date":resolve_target_date(args.target_date, reference_date)})
        current = schedule_snapshot_at(conn, db, args.id, args.target_date, swap=swap, training_update_id=args.training_update_id)
        save_schedule_at(conn, db, message, args, identity, current, swap=swap)
        return proposal_at(conn, db, identity, message)


def preparation_result_at(conn, db, identity, message, current=None):
    """把当前授权依据交给营养角色判断，不另复制进候选或用户卡片。"""
    row = proposal_at(conn, db, identity, message)
    if row["adoption_ready"]:
        current = current or schedule_snapshot_at(conn, db, row["sheet_id"], date.fromisoformat(row["target_date"]), swap=True, training_update_id=row.get("training_update_id"))
        row["preparation_context"] = {key:current[key] for key in ("context_version", "profile", "nutrition_constraints")}
    return row


def prepare_nutrition_move(db, message, args, *, reference_date=None):
    """一次事务完成唯一定位、权威读取和联合候选；回执先查，重试不再替换头。"""
    args = SchedulePreparation.model_validate(args)
    if not args.source_quote.strip() or args.source_quote not in message.text or not args.reason.strip():
        raise HTTPException(422, "改期依据须来自本轮原话，原因不能为空")
    payload = args.model_dump(mode="json")
    if args.training_update_id is None:
        payload.pop("training_update_id")
    identity = "schedule-proposal:"+fingerprint(["native-nutrition-move-v1", message.request_id,
        context_key(message.session_id, message.thread_id), payload])[:32]
    with db.transaction() as conn:
        if db.read(conn, "training_schedule_proposals", identity):
            return preparation_result_at(conn, db, identity, message)
        reference_date = reference_date or shanghai_today()
        target_date = resolve_target_date(args.target_date, reference_date)
        sheet_id = args.id
        if not sheet_id:
            rows = conn.execute("SELECT s.id FROM entities s JOIN entities p ON p.kind='plans' AND p.id=json_extract(s.data,'$.plan_id') "
                "WHERE s.kind='sheets' AND coalesce(json_extract(s.data,'$.deleted_at'),'') IN ('',0) "
                "AND coalesce(json_extract(p.data,'$.deleted_at'),'') IN ('',0) "
                "AND instr(lower(coalesce(json_extract(s.data,'$.title'),'')),?)>0 "
                "AND (? IS NULL OR json_extract(s.data,'$.scheduled_date')=?) ORDER BY s.id LIMIT 2",
                (args.query, args.source_date.isoformat() if args.source_date else None, args.source_date.isoformat() if args.source_date else None)).fetchall()
            if len(rows) != 1:
                raise HTTPException(409 if rows else 404, "请明确训练单：标题匹配多张" if rows else "未找到该标题的有效训练单")
            sheet_id = rows[0]["id"]
        current = schedule_snapshot_at(conn, db, sheet_id, target_date, swap=True, training_update_id=args.training_update_id)
        if args.source_date and current["scheduled_date"] != args.source_date.isoformat():
            raise HTTPException(409, f"训练单当前实际排期为{current['scheduled_date']}，与指定原日期{args.source_date.isoformat()}不同。待确认目标日尚未采用，不是原训练日；请按实际排期核对，原话未明确原日期时可省略source_date。")
        previous = current_proposal_at(conn, db, message, sheet_id)
        pending = previous if previous and previous["status"] == "pending" else None
        if bool(pending) != args.replace_pending:
            raise HTTPException(409, "已有待确认候选，明确续改时使用replace_pending=true" if pending else "本主题没有可续改的有效候选，请核对后准备新候选")
        prepared = ScheduleProposal(id=sheet_id, target_date=target_date, context_version=current["context_version"],
            based_on=pending["id"] if pending else None, source_quote=args.source_quote, reason=args.reason, training_update_id=args.training_update_id)
        row = save_schedule_at(conn, db, message, prepared, identity, current, swap=True)
        row["preparation"] = {"version":"native-nutrition-move-v1", "selector":{"id":args.id, "query":args.query,
            "source_date":args.source_date.isoformat() if args.source_date else None},
            "basis_version":current["context_version"], "requested_target":payload["target_date"],
            "reference_date":reference_date.isoformat(), "replace_pending":args.replace_pending,
            "previous":{key:pending[key] for key in ("id", "status", "adoption_ready")} if pending else None}
        db.write(conn, "training_schedule_proposals", identity, row)
        return preparation_result_at(conn, db, identity, message, current)


def confirm_schedule(db, identity):
    """已有参数候选、日期、两天目标及审计同事务采用；任一写入失败全部回滚。"""
    with db.transaction() as conn:
        proposal = proposal_at(conn, db, identity)
        if proposal["status"] == "confirmed":
            return proposal
        if not proposal["adoption_ready"]:
            raise HTTPException(409, "排期候选已关闭或依据变化，请重新核对")
        sheet = db.read(conn, "sheets", proposal["sheet_id"])
        revision = sheet.get("revision", 1)+1
        if proposal.get("training_update_id"):
            update = db.read(conn, "proposals", proposal["training_update_id"])
            confirm_update(db, conn, update, sheet.get("revision", 1))
            sheet = db.read(conn, "sheets", proposal["sheet_id"])
        changed = {**sheet, "scheduled_date": proposal["target_date"], "revision": revision, "updated_at": now()}
        db.write(conn, "sheets", sheet["id"], changed)
        plan_ids = []
        for change in proposal["preview"]["nutrition_changes"]:
            day, after = change["date"], change["after"]
            source = db.read(conn, "nutrition_plans", after["source_plan_id"])
            plan = NutritionPlan.model_validate({**source["plan"], "start_date": day, "end_date": day,
                "cycle": [after["day_type"]], "targets": {after["day_type"]: {key: after["target"][key] for key in ("protein", "carbs", "fat")}}})
            plan_id = "nutrition-plan:"+fingerprint([identity, day])[:32]
            db.write(conn, "nutrition_plans", plan_id, {"id": plan_id, "plan": plan.model_dump(mode="json"),
                "origin": "training_move_swap", "source_proposal_id": identity, "source_plan_id": after["source_plan_id"],
                "swapped_from_date": after["source_date"], "adopted_at": now()})
            calendar_write(conn, db, day, {"day_type": after["day_type"], "target": after["target"], "cycle_offset": 0,
                "status": "active", "plan_id": plan_id}, proposal["reason"])
            plan_ids.append(plan_id)
        db.write(conn, "training_schedule_revisions", f"{sheet['id']}:{revision}", {"id": f"{sheet['id']}:{revision}",
            "sheet_id": sheet["id"], "revision": revision, "from_date": proposal["from_date"], "target_date": proposal["target_date"],
            "source_proposal_id": identity, "nutrition_plan_ids": plan_ids, "reason": proposal["reason"], "at": now(),
            **({"training_update_id":proposal["training_update_id"]} if proposal.get("training_update_id") else {})})
        proposal.update(status="confirmed", adoption_ready=False, applied_sheet_revision=revision, nutrition_plan_ids=plan_ids)
        return db.write(conn, "training_schedule_proposals", identity, proposal)


def training_calendar(db, args):
    """SQL筛选、计数和分页共用快照，不展开训练参数；允许同日多张训练单。"""
    args = CalendarWindow.model_validate(args)
    where = ("s.kind='sheets' AND json_extract(s.data,'$.deleted_at') IS NULL "
             "AND json_extract(s.data,'$.scheduled_date') BETWEEN ? AND ? "
             "AND p.kind='plans' AND json_extract(p.data,'$.deleted_at') IS NULL")
    base = " FROM entities s JOIN entities p ON p.id=json_extract(s.data,'$.plan_id') AND p.kind='plans' WHERE "+where
    params = (args.start_date.isoformat(), args.end_date.isoformat())
    with db.connect() as conn:
        conn.execute("BEGIN")
        count = conn.execute("SELECT count(*)"+base, params).fetchone()[0]
        rows = conn.execute("SELECT json_object('id',s.id,'title',json_extract(s.data,'$.title'),"
            "'scheduled_date',json_extract(s.data,'$.scheduled_date'),'status',json_extract(s.data,'$.status'),"
            "'revision',coalesce(json_extract(s.data,'$.revision'),1))"+base+
            " ORDER BY json_extract(s.data,'$.scheduled_date'),s.id LIMIT ? OFFSET ?", (*params, args.limit, args.offset)).fetchall()
    value = {"range": args.model_dump(mode="json"), "total": count, "items": [json.loads(row[0]) for row in rows],
             "has_more": args.offset+len(rows) < count, "notice": "计划日期不等于实际完成日期；多张训练单可在同一天安排。"}
    return {**value, "context_version": fingerprint([VERSION, value])}


def register_training_calendar(app, db):
    """主应用鉴权覆盖所有接口；只有用户接口可以采用或取消联合候选。"""
    @app.get("/api/training-calendar")
    def calendar(start_date: date, end_date: date, offset: int = 0, limit: int = 20):
        """读取明确范围内的训练排期。"""
        try:
            args = CalendarWindow(start_date=start_date, end_date=end_date, offset=offset, limit=limit)
        except ValueError as error:
            raise HTTPException(422, "请提供不超过366天的正序日期和有效分页参数") from error
        return training_calendar(db, args)

    @app.get("/api/sheets/{identity}/schedule")
    def state(identity: str):
        """排期准备不展开或改变训练参数。"""
        return schedule_state(db, {"id": identity})

    @app.get("/api/training-schedule-proposals/{identity}")
    def detail(identity: str):
        """旧对话卡也重读当前候选有效性。"""
        return schedule_proposal(db, identity)

    @app.post("/api/training-schedule-proposals/{identity}/confirm")
    def confirm(identity: str, body: ScheduleDecision):
        """核对后采用全部变更，不接受夹带新的日期或宏量参数。"""
        return confirm_schedule(db, identity)

    @app.post("/api/training-schedule-proposals/{identity}/reject")
    def reject(identity: str, body: ScheduleDecision):
        """取消不改变任何目标，已采用历史不可用取消候选回退。"""
        with db.transaction() as conn:
            row = proposal_at(conn, db, identity)
            if row["status"] == "confirmed":
                raise HTTPException(409, "已采用排期需要创建新的改期候选")
            if row["status"] in {"superseded", "rejected"}:
                return row
            return db.write(conn, "training_schedule_proposals", identity, {**row, "status": "rejected", "adoption_ready": False})
