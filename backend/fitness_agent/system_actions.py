"""Agent 的系统业务权限：复用网页业务入口及其事务、修订和恢复规则。"""
import hashlib
import inspect
import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi.encoders import jsonable_encoder
from fastapi.routing import APIRoute
from pydantic import Field, TypeAdapter, model_validator
from starlette.routing import Match

from .context_management import fingerprint
from .db import now
from .models import StrictModel

SYSTEM_TOOLS = frozenset({"system_action"})
RECEIPT_TOOLS = SYSTEM_TOOLS | {"record_meal", "apply_carb_cycle"}
BUSINESS_ROOTS = frozenset({
    "plans", "suggestions", "sheets", "sessions", "proposals", "exercises", "profile", "memories",
    "nutrition", "personal-records", "personal-record-proposals", "personal-training", "training-calendar",
    "training-schedule-proposals", "training-programs", "training-program-proposals", "training-program-records",
    "training-readiness", "external-records", "knowledge", "xunji",
})
DATA_PREFIXES = ("plan", "suggestion", "sheet", "session", "set", "proposal", "exercise", "profile", "memor",
                 "nutrition", "personal", "training", "external", "knowledge", "readiness")


class SystemAction(StrictModel):
    """发现参数或直接执行当前系统的业务接口。"""
    action: str = Field(min_length=1, max_length=200, description="如nutrition列目录；用已知的METHOD /api/路径执行，带编号的路径也可匹配")
    mode: Literal["describe", "execute"] = "describe"
    parameters: dict = Field(default_factory=dict, description="execute时提供path、query、body三个对象，以describe结果为准")
    source_quote: str = Field(default="", max_length=2000, description="写入时逐字复制本轮用户消息中的短片段或全文，保留错字和标点")

    @model_validator(mode="after")
    def meal_envelope(self):
        """同一新增餐次的两种外层写法都交给正式模型校验，冲突或未知字段保留报错。"""
        if self.action != "POST /api/personal-records" or self.mode != "execute":
            return self
        params = dict(self.parameters)
        body = params.get("body")
        if not isinstance(body, dict):
            return self
        record = body.get("record", body)
        if not isinstance(record, dict) or record.get("kind") != "meal":
            return self
        body = dict(body)
        if "record" not in body:
            envelope = {key: body.pop(key) for key in ("source_text", "request_id") if key in body}
            body = {**envelope, "record": body}
        if "source_text" in params:
            if "source_text" in body and body["source_text"] != params["source_text"]:
                raise ValueError("同一餐的来源文字不一致")
            body["source_text"] = params.pop("source_text")
        if params.get("path") == "/api/personal-records":
            del params["path"]
        self.parameters = {**params, "body": body}
        return self


def is_write_action(action):
    """POST计算入口没有持久化副作用，不能被标成已写入。"""
    return not action.startswith('GET ') and action != 'POST /api/nutrition/carb-cycling/calculate'


def bind_system_actions(app, db):
    """绑定本工作空间现有业务函数，不创建网络入口或复制业务实现。"""
    routes = {}
    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.path.startswith("/api/"):
            continue
        if route.path.split("/", 3)[2] not in BUSINESS_ROOTS or route.dependant.dependencies:
            continue
        if len(route.dependant.body_params) > 1 or inspect.iscoroutinefunction(route.endpoint):
            continue
        if route.body_field and route.body_field.field_info.media_type != "application/json":
            continue
        for method in sorted(route.methods & {"GET", "POST", "PUT", "DELETE", "PATCH"}):
            routes[f"{method} {route.path}"] = route
    db.system_actions = routes


def business_version(db):
    """流式摘要业务数据，恢复时区分自己完成的写入与其后的外部变更。"""
    digest = hashlib.sha256(datetime.now(timezone(timedelta(hours=8))).date().isoformat().encode())
    with db.connect() as conn:
        for row in conn.execute("SELECT kind,id,data FROM entities ORDER BY kind,id"):
            if row["kind"].startswith(DATA_PREFIXES):
                digest.update(json.dumps(list(row), ensure_ascii=False, separators=(",", ":")).encode())
        for row in conn.execute("SELECT * FROM personal_records ORDER BY id"):
            digest.update(json.dumps(dict(row), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
    return digest.hexdigest()


def describe_action(route):
    """从正式 FastAPI 参数模型生成说明，不另维护一套字段规范。"""
    def fields_schema(fields):
        """路径和查询保留必填性及当前默认值。"""
        return {field.name: {"schema": TypeAdapter(field.field_info.annotation).json_schema(), "required": field.field_info.is_required(),
            **({"default": jsonable_encoder(field.default)} if not field.field_info.is_required() else {})} for field in fields}

    fields = route.dependant.body_params
    return {"description": inspect.getdoc(route.endpoint) or route.summary or route.name,
        "path": fields_schema(route.dependant.path_params), "query": fields_schema(route.dependant.query_params),
        "body": TypeAdapter(fields[0].field_info.annotation).json_schema() if fields else None}


def resolve_action(routes, action, parameters):
    """将已登记的具体路径还原为模板与路径参数，两种写法共用同一执行回执。"""
    if action in routes:
        return action, parameters
    method, _, path = action.partition(" ")
    if path.startswith("/api/") and not any(char in path for char in "?#{}"):
        for name, route in routes.items():
            if not name.startswith(method + " "):
                continue
            match, scope = route.matches({"type": "http", "method": method, "path": path})
            if match != Match.FULL:
                continue
            actual = scope["path_params"]
            supplied = parameters.get("path", {})
            if not isinstance(supplied, dict) or any(actual.get(key) != value or key not in actual
                                                     for key, value in supplied.items()):
                raise ValueError("地址中的编号与parameters.path不一致，请使用同一条记录的编号")
            return name, {**parameters, "path": actual}
    raise ValueError("业务入口不存在，请使用已登记的action及对应parameters.path")


def invoke_action(db, message, route, parameters, request_key, source_quote):
    """经正式参数校验调用同一领域函数，版本冲突与事务行为保持原义。"""
    if set(parameters)-{"path", "query", "body"}:
        raise ValueError("parameters仅支持path、query和body")
    values = {}
    for location, fields in (("path", route.dependant.path_params), ("query", route.dependant.query_params)):
        supplied = parameters.get(location, {})
        if not isinstance(supplied, dict) or set(supplied)-{field.name for field in fields}:
            raise ValueError(f"{location}包含未知参数，请先查看接口说明")
        for field in fields:
            if field.name not in supplied and field.field_info.is_required():
                raise ValueError(f"缺少{location}.{field.name}")
            value, errors = field.validate(supplied.get(field.name, deepcopy(field.default)), values, loc=(location, field.name))
            if errors:
                raise ValueError(f"{location}.{field.name}格式无效")
            values[field.name] = value
    fields = route.dependant.body_params
    body = deepcopy(parameters.get("body", {}))
    if fields:
        model_fields = getattr(fields[0].field_info.annotation, "model_fields", {})
        if isinstance(body, dict):
            for name in ("request_id", "idempotency_key"):
                if name in model_fields and name not in body:
                    body[name] = request_key
            if 'source_text' in model_fields and 'source_text' not in body:
                body['source_text'] = source_quote
        value, errors = fields[0].validate(body, values, loc=("body",))
        if errors:
            details = [f"{'.'.join(map(str, error['loc']))}: {error['msg'].removeprefix('Value error, ')}"
                       for error in errors[:5]]
            raise ValueError("业务参数格式无效：" + "；".join(details) + "。请修正原请求，不要用测试条目试写。")
        if route.path == "/api/personal-records" and value.record.kind == "meal":
            from .personal_foods import prefer_meal_library

            record = value.record.model_dump(mode="json")
            record["items"] = prefer_meal_library(db, record["items"], message.text)
            value.record = type(value.record).model_validate(record)
        values[fields[0].name] = value
    elif body:
        raise ValueError("此业务入口不接受body")
    return jsonable_encoder(route.endpoint(**values))


def system_action(db, message, args):
    """按当前任务直接执行业务读写；成功回执持久化，相同请求重试不重复执行。"""
    args = SystemAction.model_validate(args)
    routes = getattr(db, "system_actions", {})
    if not routes:
        raise ValueError("系统业务入口未初始化")
    if args.mode == "describe":
        if args.action in routes:
            return {"action": args.action, **describe_action(routes[args.action])}
        matches = [(name, route) for name, route in sorted(routes.items())
            if args.action.lower() in name.lower() or args.action in (inspect.getdoc(route.endpoint) or "")]
        return {"actions": [{"action": name, "description": (inspect.getdoc(route.endpoint) or route.name).splitlines()[0]}
            for name, route in matches[:100]], "total": len(matches), "truncated": len(matches) > 100,
            "notice": "完整action可读参数；execute直接执行。要求保存须执行到正式回执，草稿/预览不等于已保存。"}
    action, parameters = resolve_action(routes, args.action, args.parameters)
    write = is_write_action(action)
    if write and (not args.source_quote.strip() or args.source_quote not in message.text):
        raise ValueError("写入须引用本轮用户要求，请逐字复制本轮原文，保留错字和标点后重试")
    identity = "system-action:"+fingerprint([message.request_id, action, parameters])[:40]
    previous = db.get("agent_system_actions", identity) if write else None
    if previous:
        if previous["business_version"] != business_version(db):
            raise ValueError("该操作已经执行，之后数据已有变化；请查询当前状态，不重复写入")
        return previous
    if write:
        from .chat_meals import validate_meal_position

        validate_meal_position(db, message, action, parameters, args.source_quote)
    request_key = identity
    if action == "POST /api/personal-records" and isinstance(parameters.get("body"), dict):
        record = parameters["body"].get("record")
        if isinstance(record, dict) and record.get("kind") == "meal":
            # 同一条消息的同日同餐共用入账编号，重试改了估值也不会重复累计。
            request_key = "meal:" + fingerprint([message.request_id, record.get("event_date"), record.get("meal", "other")])
    result = invoke_action(db, message, routes[action], parameters, request_key, args.source_quote)
    receipt = {"action": action, "status": "succeeded", "write": write, "result": result}
    if write:
        receipt.update(id=identity, source_quote=args.source_quote, executed_at=now(), business_version=business_version(db))
        db.put("agent_system_actions", identity, receipt)
    return receipt


def result_for_model(receipt, max_chars=9000):
    """大对象写入仍保留成功状态及对象编号，避免截断后被误认为执行失败而重复提交。"""
    if not receipt.get('write') or len(json.dumps(receipt, ensure_ascii=False)) <= max_chars:
        return receipt
    keys = ('id', 'status', 'revision', 'saved_plan_id', 'saved_program_id', 'sheet_id', 'session_id', 'record_id')
    raw = receipt.get('result', {})
    summary = {key: raw[key] for key in keys if isinstance(raw, dict) and key in raw}
    for field in ('saved_record', 'plan', 'sheet', 'session', 'proposal'):
        if isinstance(raw, dict) and isinstance(raw.get(field), dict):
            summary[field] = {key: raw[field][key] for key in keys if key in raw[field]}
    return {**{key: receipt[key] for key in ('id', 'action', 'status', 'write', 'business_version') if key in receipt},
        'result': summary, 'details_omitted': True, 'notice': '操作已执行，完整回执已保存；此处仅省略大段明细，可按对象编号查询，不重复提交。'}
