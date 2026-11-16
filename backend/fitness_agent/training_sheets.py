"""训练单及现场操作：准备快照与执行快照分离，所有确认通过专用接口提交。"""
from copy import deepcopy

from fastapi import HTTPException
from pydantic import Field, ValidationError

from .db import now
from .domain import (
    exact_prescription,
    require,
    require_active_plan,
    resolve_session_plan,
    source_prescription,
    uid,
)
from .models import SessionSetup, SetTarget, StrictModel, TrainingSet


class DraftRow(StrictModel):
    """允许未填齐的训练草稿，来源由服务端计算而非相信客户端标记。"""
    item_id: str
    sets: int | None = Field(default=None, ge=1, le=100, description="本次总组数，包含热身、正式和递减；有 set_targets 时必须等于其长度")
    reps: int | None = Field(default=None, ge=1, le=10000)
    weight_kg: float | None = Field(default=None, ge=0, le=1000)
    duration_seconds: int | None = Field(default=None, ge=1, le=86400)
    rest_seconds: int | None = Field(default=None, ge=0, le=3600)
    cue_notes: str = Field(default="", max_length=2000)
    prescription: str = Field(default="", max_length=200)
    set_targets: list[SetTarget] = Field(default_factory=list, max_length=100)


class SheetEdit(StrictModel):
    """草稿编辑带版本号，防止多页面互相覆盖。"""
    revision: int = Field(ge=1)
    order: list[str] = Field(max_length=100)
    choices: dict[str, str]
    setup: list[DraftRow] = Field(max_length=100)
    excluded: list[str] | None = Field(default=None, max_length=100)
    dissolved_group_ids: list[str] | None = Field(default=None, max_length=100)


class Revision(StrictModel):
    """用户确认的对象版本。"""
    revision: int = Field(ge=1)


class Prepare(StrictModel):
    """按钮或 agent 工具仅创建草稿，幂等键用于重试复用。"""
    plan_id: str
    request_id: str = Field(min_length=8, max_length=128)


def sheet_catalog(db, query="", status=None, offset=0, limit=20):
    """同一只读快照内筛选、计数和分页，只投影目录字段，不展开训练参数及视频证据。"""
    clauses = ["kind='sheets'", "coalesce(json_extract(data,'$.deleted_at'),'') IN ('',0)",
        ("NOT EXISTS(SELECT 1 FROM entities p WHERE p.kind='plans' AND p.id=json_extract(entities.data,'$.plan_id') "
         "AND coalesce(json_extract(p.data,'$.deleted_at'),'') NOT IN ('',0))")]
    params = []
    if query:
        clauses.append("instr(lower(coalesce(json_extract(data,'$.title'),'')),lower(?))>0")
        params.append(query)
    if status:
        clauses.append("json_extract(data,'$.status')=?")
        params.append(status)
    where = ' AND '.join(clauses)
    columns = ','.join(f"json_extract(data,'$.{name}') AS {name}" for name in ('id', 'title', 'status', 'session_id', 'plan_id', 'created_at'))
    with db.connect() as conn:
        conn.execute('BEGIN')
        total = conn.execute('SELECT count(*) FROM entities WHERE '+where, params).fetchone()[0]
        rows = [dict(row) for row in conn.execute('SELECT '+columns+' FROM entities WHERE '+where+' ORDER BY rowid DESC LIMIT ? OFFSET ?',
            [*params, limit, offset])]
    has_more = offset+len(rows) < total
    return {'sheets': rows, 'sheets_filter': {'query': query, 'status': status},
        'sheets_page': {'total': total, 'offset': offset, 'limit': limit, 'returned': len(rows),
            'has_more': has_more, 'next_offset': offset+len(rows) if has_more else None}}


def selected(sheet):
    """解析本次顺序、平替和略过；部分删减组合必须明确解除关系。"""
    plan = resolve_session_plan(sheet["plan"], sheet["choices"])
    main = [item for item in sheet["plan"]["items"] if item.get("role", "main") == "main"]
    if len(sheet["order"]) != len(main) or set(sheet["order"]) != {item["id"] for item in main}:
        raise HTTPException(422, "动作顺序必须包含每个训练环节且不能重复")
    resolved = {item["id"]: value for item, value in zip(main, plan["items"], strict=True)}
    excluded = sheet.get("excluded", [])
    dissolved = sheet.get("dissolved_group_ids", [])
    if len(set(excluded)) != len(excluded) or not set(excluded) <= set(resolved):
        raise HTTPException(422, "略过动作必须来自本次主训练环节且不能重复")
    groups = sheet["plan"].get("combinations", [])
    if len(set(dissolved)) != len(dissolved) or not set(dissolved) <= {g["id"] for g in groups}:
        raise HTTPException(422, "解除的组合必须来自原方案且不能重复")
    plan["items"] = [resolved[item_id] for item_id in sheet["order"] if item_id not in excluded]
    if not plan["items"]:
        raise HTTPException(422, "至少保留一个训练动作；不训练时无需开始训练单")
    remaining = {item["id"] for item in plan["items"]}
    kept_groups = []
    for group in plan.get("combinations", []):
        members = set(group["item_ids"])
        if group["id"] in dissolved or not members & remaining:
            continue
        if not members <= remaining:
            raise HTTPException(422, f"{group['title']}：略过部分组件时请明确解除组合")
        kept_groups.append(group)
    plan["combinations"] = kept_groups
    return plan


def readiness(sheet):
    """逐组检查就绪条件，并提供注明假设的训练时长估算。"""
    plan = selected(sheet)
    missing, seconds, unknown_rest = [], 0, False
    positions = {item["id"]: i for i, item in enumerate(plan["items"])}
    for group in plan.get("combinations", []):
        places = [positions[identity] for identity in group["item_ids"]]
        if places != list(range(min(places), min(places) + len(places))):
            missing.append(f"{group['title']}：组合动作应按原步骤连续排列")
        if group["kind"] in ("superset", "circuit"):
            rounds = []
            for identity in group["item_ids"]:
                row = next(r for r in sheet["setup"] if r["item_id"] == identity)
                rounds.append(sum(t["kind"] != "drop" for t in row.get("set_targets", []))
                              if row.get("set_targets") else row.get("sets"))
            if len(set(rounds)) > 1:
                missing.append(f"{group['title']}：各组件的基础轮次数需要一致，递减段不额外计轮")
    for item in plan["items"]:
        row = next((row for row in sheet["setup"] if row["item_id"] == item["id"]), {})
        name = item["name"]
        if not row.get("sets"):
            missing.append(f"{name}：组数待填写")
            continue
        targets = row.get("set_targets") or [{"kind": "working", "weight_kg": row.get("weight_kg"), "reps": row.get("reps")} for _ in range(row["sets"])]
        for index, target in enumerate(targets, 1):
            if target.get("weight_kg") is None:
                missing.append(f"{name}第 {index} 组：重量待填写（徒手可填 0）")
            reps = target.get("reps") if target.get("kind") == "warmup" else target.get("reps") or row.get("reps")
            if not reps and not row.get("duration_seconds"):
                missing.append(f"{name}第 {index} 组：次数待填写，RM 不代替次数")
            seconds += row.get("duration_seconds") or (reps or 0) * 3
            if index < len(targets) and targets[index].get("kind") != "drop":
                seconds += row.get("rest_seconds") or 0
                unknown_rest |= row.get("rest_seconds") is None
        try:
            SessionSetup.model_validate({key: value for key, value in clean_setup(row).items() if key != "rest_seconds"},
                                        context={"allow_warmup": item.get("stage") == "warmup"})
        except ValidationError as error:
            missing.extend(f"{name}：{entry['msg']}" for entry in error.errors(include_input=False, include_url=False))
    return {"missing": list(dict.fromkeys(missing)), "estimated_seconds": seconds,
            "estimate_note": "按每次动作约 3 秒估算，不含器械切换" + ("；未设休息未计入" if unknown_rest else "")}


def decorate(sheet):
    """读取时计算缺项，避免持久化的就绪结果过期。"""
    return {**sheet, **readiness(sheet)}


def default_origin(plan, item, field):
    """按保留的证据判断来源，复制成个人方案不把视频原话改标为本人填写。"""
    evidence = [item.get("reps"), item.get("intensity")] if field == "prescription" else [item.get(field)]
    evidence = [row for row in evidence if row]
    if any(row.get("kind") == "user" for row in evidence):
        return "user"
    if plan["kind"] == "original" or evidence and all(row.get("source_id") and row.get("kind") in ("explicit", "observed") for row in evidence):
        return "planned"
    return "user"


def sheet_defaults(plan, db):
    """按相同名称、变式及器械查实际重量；逐个默认值保留真实来源。"""
    sessions = sorted((s for s in db.list("sessions") if s["status"] == "completed"), key=lambda s: s["created_at"], reverse=True)
    records = db.list("sets")
    result = []
    for item in plan["items"]:
        if item.get("role") == "reference":
            continue
        row = {"item_id": item["id"], "weight_kg": None, "cue_notes": "", "set_targets": [], "prescription": source_prescription(item)}
        sources = {"weight_kg": "missing", "prescription": "missing" if not row["prescription"] else default_origin(plan, item, "prescription")}
        for field in ("sets", "reps", "duration_seconds", "rest_seconds"):
            row[field] = exact_prescription(item.get(field), "duration_seconds" if field == "rest_seconds" else field)
            sources[field] = "missing" if row[field] is None else default_origin(plan, item, field)
        slot = item.get("alternative_to") or item["id"]
        combination = next((g for g in plan.get("combinations", []) if slot in g["item_ids"]), None)
        if combination and row["sets"] is None:
            row["sets"] = exact_prescription(combination.get("sets"), "sets")
            sources["sets"] = "missing" if row["sets"] is None else "planned"
        for session in sessions:
            previous_plan = db.get("session_plans", session["id"])
            if not previous_plan:
                continue
            previous_item = next((candidate for candidate in previous_plan["items"] if all(candidate.get(field, "") == item.get(field, "") for field in ("name", "variant", "equipment"))), None)
            if not previous_item:
                continue
            actual = [r for r in records if r["session_id"] == session["id"] and r["item_id"] == previous_item["id"]]
            working = sorted((r for r in actual if r.get("kind", "working") == "working"), key=lambda r: r["set_index"])
            if not working:
                continue
            latest = working[-1]
            row["weight_kg"] = latest.get("weight_kg")
            sources["weight_kg"] = "missing" if row["weight_kg"] is None else "last_actual"
            if row["sets"] is None:
                row["sets"], sources["sets"] = len(working), "last_actual"
            # RM 保留视频目标，不能用上次的次数冒充原计划的数字次数。
            if row["reps"] is None and not row["prescription"] and latest.get("reps"):
                row["reps"], sources["reps"] = latest["reps"], "last_actual"
            previous = next((r for r in session.get("setup", []) if r["item_id"] == previous_item["id"]), {})
            row["cue_notes"] = previous.get("cue_notes", "")
            targets = deepcopy(previous.get("set_targets", []))
            # 只有热身/递减结构需要沿用上次编排，纯正式组数以原计划为先。
            if any(t["kind"] != "working" for t in targets):
                row["sets"], sources["sets"] = len(targets), "user"
                for index, target in enumerate(targets, 1):
                    old_actual = next((r for r in actual if r["set_index"] == index), None)
                    linked = target["kind"] == "drop" or any(t.get("drop_parent") == index for t in targets)
                    origin = "user"
                    if old_actual and not linked:
                        target["weight_kg"] = old_actual.get("weight_kg")
                        origin = "last_actual"
                    target["sources"] = {"weight_kg": "missing" if target.get("weight_kg") is None else origin, "reps": "missing" if target.get("reps") is None else "user"}
                row["set_targets"] = targets
            break
        row["sources"] = sources
        result.append(row)
    return result


def prepare_sheet(db, plan_id, request_id):
    """从已保存计划和实际记录填默认值，只写草稿，不创建训练。"""
    existing = db.get("sheet_requests", request_id)
    if existing:
        if existing["plan_id"] != plan_id:
            raise HTTPException(409, "此请求编号已用于其他计划")
        return decorate(require(db, "sheets", existing["id"]))
    plan = require_active_plan(db, plan_id)
    defaults = sheet_defaults(plan, db)
    main = [item["id"] for item in plan["items"] if item.get("role", "main") == "main"]
    sheet = {"id": uid(), "plan_id": plan_id, "title": plan["title"], "plan": deepcopy(plan), "setup": defaults,
             "choices": {key: key for key in main}, "order": main, "status": "draft", "revision": 1,
             "created_at": now(), "session_id": None}
    with db.transaction() as conn:
        existing = db.read(conn, "sheet_requests", request_id)
        if existing:
            if existing["plan_id"] != plan_id:
                raise HTTPException(409, "此请求编号已用于其他计划")
            current = db.read(conn, "sheets", existing["id"])
            if current.get("deleted_at"):
                raise HTTPException(409, "训练记录已删除，请先恢复")
            return decorate(current)
        db.write(conn, "sheets", sheet["id"], sheet)
        db.write(conn, "sheet_requests", request_id, {"id": sheet["id"], "plan_id": plan_id})
    return decorate(sheet)


def clean_setup(row):
    """去除仅供展示的来源标签，保留执行时真正需要的预设。"""
    result = {key: deepcopy(value) for key, value in row.items() if key != "sources"}
    result["set_targets"] = [{key: value for key, value in target.items() if key != "sources"} for target in row.get("set_targets", [])]
    return result


def register_sheets(app, db):
    """注册训练单生命周期及现场确认接口；这些函数不加入模型工具注册表。"""
    @app.get("/api/sheets")
    def sheets():
        """列出可恢复的本地训练单。"""
        return [decorate(sheet) for sheet in db.list("sheets") if not sheet.get("deleted_at")]

    @app.post("/api/sheets")
    def prepare(body: Prepare):
        """用户选定计划后创建可编辑草稿。"""
        return prepare_sheet(db, body.plan_id, body.request_id)

    @app.get("/api/sheets/{sheet_id}")
    def detail(sheet_id: str):
        """加载训练单与待填写项。"""
        return decorate(require(db, "sheets", sheet_id))

    @app.put("/api/sheets/{sheet_id}")
    def edit(sheet_id: str, body: SheetEdit):
        """保存编辑后退回草稿，训练开始后锁定训练前快照。"""
        with db.transaction() as conn:
            old = db.read(conn, "sheets", sheet_id)
            if not old:
                raise HTTPException(404, "训练单不存在")
            if old["status"] not in ("draft", "ready") or body.revision != old["revision"]:
                raise HTTPException(409, "训练单已变化或已经开始，请刷新后重试")
            data = body.model_dump(exclude={"excluded", "dissolved_group_ids"})
            for field in ("excluded", "dissolved_group_ids"):
                if getattr(body, field) is not None:
                    data[field] = getattr(body, field)
            if {row["item_id"] for row in data["setup"]} != {row["item_id"] for row in old["setup"]} or len(data["setup"]) != len(old["setup"]):
                raise HTTPException(422, "请保留训练单内的完整动作设置")
            for row in data["setup"]:
                before = next(r for r in old["setup"] if r["item_id"] == row["item_id"])
                row["sources"] = {field: ("missing" if row.get(field) in (None, "") else before.get("sources", {}).get(field, "user") if row.get(field) == before.get(field) else "user") for field in ("sets", "reps", "weight_kg", "duration_seconds", "rest_seconds", "prescription")}
                for index, target in enumerate(row["set_targets"]):
                    previous = before.get("set_targets", [])[index] if index < len(before.get("set_targets", [])) else {}
                    target["sources"] = {field: ("missing" if target.get(field) is None else previous.get("sources", {}).get(field, "user") if target.get(field) == previous.get(field) else "user") for field in ("weight_kg", "reps")}
            updated = {**old, **data, "revision": old["revision"] + 1, "status": "draft"}
            selected(updated)
            db.write(conn, "sheets", sheet_id, updated)
        return decorate(updated)

    @app.post("/api/sheets/{sheet_id}/ready")
    def ready(sheet_id: str, body: Revision):
        """核对逐组参数后标记就绪，支持界面操作或 Agent 按用户要求执行。"""
        with db.transaction() as conn:
            sheet = db.read(conn, "sheets", sheet_id)
            if not sheet or sheet["revision"] != body.revision or sheet["status"] not in ("draft", "ready"):
                raise HTTPException(409, "训练单已变化，请重新打开确认")
            errors = readiness(sheet)["missing"]
            if errors:
                raise HTTPException(422, "；".join(errors))
            from .training_programs import validate_program_sheet
            from .training_progression import validate_preparation_sources

            validate_program_sheet(db, conn, sheet)
            validate_preparation_sources(db, sheet, conn)
            sheet["status"] = "ready"
            db.write(conn, "sheets", sheet_id, sheet)
        return decorate(sheet)

    @app.post("/api/sheets/{sheet_id}/start")
    def start(sheet_id: str, body: Revision):
        """确认开始原子地生成唯一执行快照，重复点击不会创建第二次训练。"""
        with db.transaction() as conn:
            sheet = db.read(conn, "sheets", sheet_id)
            if not sheet or sheet["revision"] != body.revision:
                raise HTTPException(409, "训练单已变化，请重新确认")
            if sheet.get("session_id"):
                session = db.read(conn, "sessions", sheet["session_id"])
                if session.get("deleted_at"):
                    raise HTTPException(409, "原训练记录已删除，请先恢复或重新准备训练")
                return session
            require_active_plan(db, sheet["plan_id"], conn)
            if sheet["status"] != "ready" or readiness(sheet)["missing"]:
                raise HTTPException(409, "训练单尚未就绪，请补齐参数并点击确认就绪")
            from .training_programs import validate_program_sheet
            from .training_progression import validate_preparation_sources

            validate_program_sheet(db, conn, sheet)
            validate_preparation_sources(db, sheet, conn)
            snapshot = selected(sheet)
            setup = [clean_setup(next(row for row in sheet["setup"] if row["item_id"] == item["id"])) for item in snapshot["items"]]
            for row in setup:
                if not row["set_targets"]:
                    item = next(i for i in snapshot["items"] if i["id"] == row["item_id"])
                    kind = "warmup" if item.get("stage") == "warmup" else "working"
                    row["set_targets"] = [{"kind": kind, "weight_kg": row["weight_kg"], "reps": row["reps"], "drop_parent": None} for _ in range(row["sets"])]
            session = {"id": uid(), "sheet_id": sheet_id, "plan_id": sheet["plan_id"], "plan_title": sheet["title"],
                       "status": "active", "created_at": now(), "completed_at": None, "feedback": "", "revision": 1,
                       "choices": sheet["choices"], "setup": setup, "active_index": 0, "skipped": [], "undo_stack": []}
            if sheet.get("adjustments"):
                session["preparation_adjustments"] = deepcopy(sheet["adjustments"])
            db.write(conn, "sessions", session["id"], session)
            db.write(conn, "session_plans", session["id"], snapshot)
            sheet.update(status="active", session_id=session["id"])
            db.write(conn, "sheets", sheet_id, sheet)
        return session

    @app.post("/api/sessions/{session_id}/undo")
    def undo(session_id: str, body: Revision):
        """撤销本次最后一次记组，保留审计事件并使旧建议失效。"""
        with db.transaction() as conn:
            session = db.read(conn, "sessions", session_id)
            if not session or session["status"] != "active" or session.get("revision", 1) != body.revision:
                raise HTTPException(409, "训练状态已变化，请刷新")
            stack = session.get("undo_stack", [])
            if not stack:
                raise HTTPException(409, "没有可以撤销的组")
            event = stack.pop()
            if event.get("previous"):
                db.write(conn, "sets", event["row_id"], event["previous"])
            else:
                conn.execute("DELETE FROM entities WHERE kind='sets' AND id=?", (event["row_id"],))
            session.update(revision=session.get("revision", 1) + 1, active_index=event["active_index"])
            db.write(conn, "sessions", session_id, session)
            db.write(conn, "training_events", uid(), {"type": "undo", "session_id": session_id, "event": event, "at": now()})
        return session


class SetProposal(StrictModel):
    """记录建议仅包含单组实际数据，确认另走接口。"""
    revision: int = Field(ge=1)
    request_id: str = Field(min_length=8, max_length=128)
    set: TrainingSet


def session_context(db, session_id):
    """返回当前动作、下一组及预设；历史会话不用于现场变更。"""
    session = require(db, "sessions", session_id)
    plan = require(db, "session_plans", session_id)
    index = min(session.get("active_index", 0), max(0, len(plan["items"]) - 1))
    item = plan["items"][index]
    rows = [row for row in db.list("sets") if row["session_id"] == session_id and row["item_id"] == item["id"]]
    setup = next((row for row in session.get("setup", []) if row["item_id"] == item["id"]), {})
    next_index = next((i for i in range(1, (setup.get("sets") or 0) + 1) if not any(row["set_index"] == i for row in rows)), None)
    return {"session": session, "plan": plan, "item": item, "setup": setup, "next_index": next_index, "active_index": index}
