"""外部实际组的通用导入桥；未验证训记原生导出格式，先预览再由用户确认。"""
import csv
import hashlib
import io
import json
import math
import re
from collections import Counter, defaultdict
from datetime import date, datetime
from typing import Literal

from fastapi import HTTPException
from pydantic import Field, field_validator

from .db import now
from .drop_sets import set_volume
from .models import StrictModel

FIELDS = ("date", "exercise", "weight", "reps", "unit", "session")
ALIASES = {
    "date": ("date", "training_date", "日期", "训练日期", "训练时间", "开始时间", "时间"),
    "exercise": ("exercise", "exercise_name", "动作", "动作名称", "训练动作", "名称"),
    "weight": ("weight", "weight_kg", "weight_lb", "重量", "负重", "实际重量", "重量(kg)", "重量(lb)"),
    "reps": ("reps", "repetitions", "次数", "重复次数", "实际次数", "完成次数"),
    "unit": ("unit", "weight_unit", "单位", "重量单位"),
    "session": ("session", "session_id", "session_name", "workout", "workout_name", "训练名称", "训练名", "训练标题", "训练编号"),
}
NOTICE = "通用 CSV / JSON 实际组导入；尚未验证训记原生导出格式。每行只代表一组实际记录，计划组数不展开。"
LB_TO_KG = 0.45359237
MAX_ROWS = 10000


class ExternalRecordsPreview(StrictModel):
    """原文件文本与可选字段映射；解析结果未确认前不进入实际训练历史。"""
    source_name: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=2_000_000)
    format: Literal["csv", "json"] | None = None
    mapping: dict[Literal["date", "exercise", "weight", "reps", "unit", "session"], str] = Field(default_factory=dict)


class ExternalRecordEdit(StrictModel):
    """只修改选中来源行的业务字段；原行与行身份保持不变。"""
    row_id: str = Field(min_length=1, max_length=150)
    date: str | None = Field(default=None, max_length=100)
    exercise: str | None = Field(default=None, max_length=150)
    weight: str | float | int | None = None
    reps: str | float | int | None = None
    unit: str | None = Field(default=None, max_length=30)
    session: str | None = Field(default=None, max_length=200)
    weight_basis: Literal["total_including_bar", "per_hand", "per_side", "machine_display", "added_load"] | None = None

    @field_validator("weight", "reps", mode="before")
    @classmethod
    def reject_boolean(cls, value):
        """布尔值不能在 Pydantic 数字转换中变成一公斤或一次。"""
        if isinstance(value, bool):
            raise ValueError("实际重量和次数不能是布尔值")  # noqa: TRY004 -- Pydantic 以 ValueError 返回 422。
        return value


class ExternalRecordsConfirm(StrictModel):
    """显式选择实际组，并确认无单位重量的 kg 默认值；不静默略过坏行。"""
    preview_id: str = Field(min_length=1, max_length=150)
    accepted_row_ids: list[str] = Field(min_length=1, max_length=MAX_ROWS)
    default_unit_confirmed: bool = False
    edits: list[ExternalRecordEdit] = Field(default_factory=list, max_length=MAX_ROWS)


class ExternalRecordCorrection(ExternalRecordEdit):
    """已导入实际组的更正必须绑定当前版本；原始文件和旧版本仍保留。"""
    revision: int = Field(ge=1, strict=True)
    reason: str = Field(default="", max_length=500)


def _field_key(value):
    """统一表头的空格、大小写和中文括号，仅识别字段，不合并动作别名。"""
    return re.sub(r"[\s_-]", "", str(value).casefold().replace("（", "(").replace("）", ")"))


def _json_number(value):
    """拒绝指数溢出的 JSON 数字，原始未知字段也不能向数据库写入 Infinity。"""
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("数值超出有限范围")
    return number


def _parse_rows(content, format):
    """CSV 保留跨行引号的原文及物理行号；JSON 必须为每组一项的对象数组。"""
    text = content.lstrip("\ufeff")
    if format == "json":
        try:
            values = json.loads(text, parse_float=_json_number,
                                parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, "JSON 无法解析；请使用标准 JSON，数值不能含 NaN / Infinity") from exc
        if not isinstance(values, list) or not values:
            raise HTTPException(422, "JSON 必须是非空数组，每项是一组实际训练记录")
        if len(values) > MAX_ROWS:
            raise HTTPException(422, f"一次最多导入 {MAX_ROWS} 组")
        fields = list(dict.fromkeys(key for value in values if isinstance(value, dict) for key in value))
        rows = [{"raw": value if isinstance(value, dict) else {"_value": value},
                 "raw_text": json.dumps(value, ensure_ascii=False), "source_row": i, "row_index": i,
                 "parse_errors": [] if isinstance(value, dict) else ["每项必须是实际组对象"]}
                for i, value in enumerate(values, 1)]
        return fields, rows
    lines = io.StringIO(text, newline="").readlines()
    # ponytail: 只识别逗号、分号和制表符；新的导出分隔符到真实样本出现时再支持。
    try:
        dialect = csv.Sniffer().sniff(text[:65536], delimiters=",;\t")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = ","
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
    try:
        headers = next(reader)
        if not headers or any(not header.strip() for header in headers) or len(set(headers)) != len(headers):
            raise HTTPException(422, "CSV 表头不能为空或重复；请修正后重新预览")
        rows = []
        previous_line = reader.line_num
        for values in reader:
            first_line = previous_line + 1
            raw_text = "".join(lines[previous_line:reader.line_num])
            previous_line = reader.line_num
            if not values or not any(value.strip() for value in values):
                continue
            if len(rows) >= MAX_ROWS:
                raise HTTPException(422, f"一次最多导入 {MAX_ROWS} 组")
            raw = dict(zip(headers, values))
            if len(values) > len(headers):
                raw["_extra_columns"] = values[len(headers):]
            rows.append({"raw": raw, "raw_text": raw_text, "source_row": first_line,
                         "row_index": len(rows) + 1,
                         "parse_errors": [] if len(values) == len(headers) else ["此行列数与表头不一致"]})
    except (csv.Error, StopIteration) as exc:
        raise HTTPException(422, "CSV 无法解析；请检查表头和成对引号") from exc
    if not rows:
        raise HTTPException(422, "文件中没有实际训练组")
    return headers, rows


def _resolve_mapping(fields, explicit):
    """精确映射优先；自动歧义保留候选供预览选择，不猜测也不提前隐藏表头。"""
    result, errors = {}, []
    for field in FIELDS:
        if field in explicit:
            if explicit[field] not in fields:
                raise HTTPException(422, f"字段 {field} 指定的表头不存在：{explicit[field]}")
            result[field] = explicit[field]
            continue
        aliases = {_field_key(alias) for alias in ALIASES[field]}
        candidates = [header for header in fields if _field_key(header) in aliases]
        if len(candidates) > 1:
            errors.append(f"字段 {field} 有多个候选（{'、'.join(candidates)}），请在字段映射中选择")
            continue
        if candidates:
            result[field] = candidates[0]
    if len(set(result.values())) != len(result):
        raise HTTPException(422, "两个业务字段不能映射到同一表头，请分别选择")
    return result, errors


def _text(value):
    """只接受字符串及普通数字，嵌套对象不能当作已解析的业务字段。"""
    return str(value).strip() if isinstance(value, (str, int, float)) and not isinstance(value, bool) else ""


def _normalise_row(row, values, weight_header=""):
    """校验每组的日期、次数及重量；缺失重量保留未知，默认 kg 必须显式确认。"""
    errors = list(row.get("parse_errors", []))
    warnings = []
    raw_date = _text(values.get("date"))
    parsed_date = None
    try:
        match = re.fullmatch(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?", raw_date)
        if match:
            parsed_date = date(*map(int, match.groups())).isoformat()
        elif re.match(r"^\d{4}-\d{2}-\d{2}[T ]", raw_date):
            parsed_date = datetime.fromisoformat(raw_date).date().isoformat()
        else:
            raise ValueError
    except ValueError:
        errors.append("日期缺失或无效，请填写真实训练日期（YYYY-MM-DD）")
    exercise = _text(values.get("exercise"))
    if not exercise or len(exercise) > 150:
        errors.append("动作缺失或超过 150 字；请核对动作原名")
    reps = None
    try:
        number = float(_text(values.get("reps")))
        if not math.isfinite(number) or not number.is_integer() or not 1 <= number <= 10000:
            raise ValueError
        reps = int(number)
    except (ValueError, OverflowError):
        errors.append("次数缺失或无效；需要 1–10000 的实际整数次数，不能使用计划次数范围")
    raw_weight = values.get("weight")
    weight = None
    if raw_weight is None or isinstance(raw_weight, str) and not raw_weight.strip():
        warnings.append("重量未记录，保留未知，不按自重或 0 kg 计入容量")
    else:
        try:
            weight = float(_text(raw_weight))
            if not math.isfinite(weight) or weight < 0:
                raise ValueError
        except (ValueError, OverflowError):
            errors.append("重量无效；请填写非负数或留空")
            weight = None
    raw_unit = _text(values.get("unit")).casefold()
    header = _field_key(weight_header)
    if not raw_unit and header in {"weightkg", "重量(kg)"}:
        raw_unit = "kg"
    if not raw_unit and header in {"weightlb", "重量(lb)"}:
        raw_unit = "lb"
    unit_inferred = not raw_unit and weight is not None
    unit = {"kg": "kg", "公斤": "kg", "千克": "kg", "lb": "lb", "lbs": "lb", "磅": "lb"}.get(raw_unit)
    if unit_inferred:
        unit = "kg"
        warnings.append("单位缺失，暂按 kg 预览；必须核对默认单位后确认")
    elif raw_unit and unit is None:
        errors.append("重量单位无效；仅支持 kg / lb（公斤 / 磅）")
    weight_kg = None if weight is None or unit is None else weight * (LB_TO_KG if unit == "lb" else 1)
    if weight_kg is not None and weight_kg > 1000:
        errors.append("换算后重量超过 1000 kg，请检查单位或小数点")
    if unit == "lb" and weight is not None:
        warnings.append(f"原始 {weight:g} lb × {LB_TO_KG} = {weight_kg:g} kg；原值和单位一并保留")
    return {**row, "date": parsed_date, "exercise": exercise, "weight": weight, "reps": reps,
            "unit": unit, "weight_kg": weight_kg, "session": _text(values.get("session")),
            "unit_inferred": unit_inferred, "errors": errors, "warnings": warnings}


def summarize_external_records(records):
    """事实摘要只统计实际组；同名同次数的日期比较不推断疲劳、效果或加重能力。"""
    known = [row for row in records if row.get("weight_kg") is not None and row.get("reps") is not None]
    volumes = [value for row in records if (value := set_volume(row)) is not None]
    groups = defaultdict(list)
    for row in known:
        groups[(row["exercise"], row["reps"])].append(row)
    comparisons = []
    for (exercise, reps), rows in sorted(groups.items()):
        dates = sorted({row["date"] for row in rows})
        if len(dates) < 2:
            continue
        previous, latest = dates[-2:]
        previous_rows = [row for row in rows if row["date"] == previous]
        latest_rows = [row for row in rows if row["date"] == latest]
        before = max(row["weight_kg"] for row in previous_rows)
        after = max(row["weight_kg"] for row in latest_rows)
        comparisons.append({"exercise": exercise, "reps": reps, "previous_date": previous,
                            "latest_date": latest, "previous_weight_kg": before, "latest_weight_kg": after,
                            "delta_kg": after - before,
                            "previous_row_ids": [row["id"] for row in previous_rows if row["weight_kg"] == before],
                            "latest_row_ids": [row["id"] for row in latest_rows if row["weight_kg"] == after]})
    dates = sorted({row["date"] for row in records})
    return {"recorded_sets_count": len(records), "sessions_count": len({row["session_id"] for row in records}),
            "exercise_names": sorted({row["exercise"] for row in records}),
            "first_date": dates[0] if dates else None, "last_date": dates[-1] if dates else None,
            "known_weight_sets_count": len(known), "missing_weight_sets_count": len(records) - len(known),
            "recorded_volume_kg_reps": sum(volumes),
            "recent_comparisons": comparisons,
            "notice": "训练分组依据来源文件、日期和可选训练标识，未核实同日训练次数。同名同次数比较两次最近日期中的最高记录重量；不合并别名。重量口径、器械和余力未核对，容量和重量变化不能推断训练效果、疲劳或安全加重能力。"}


def external_performances(db, query="", variant="", equipment=""):
    """供历史工具读取已确认外部组；未提供变式和器械字段时不能猜测过滤条件。"""
    if variant or equipment:
        return []
    sessions = {row["id"]: row for row in db.list("external_sessions") if not row.get('deleted_at')}
    groups = defaultdict(list)
    for row in db.list("external_sets"):
        if row["session_id"] in sessions and (not query or query.casefold() in
                ' '.join([row['exercise'], sessions[row['session_id']].get('title') or '']).casefold()):
            groups[(row["session_id"], row["exercise"])].append(row)
    result = []
    for (session_id, exercise), records in groups.items():
        session = sessions[session_id]
        item_id = "external-item:" + hashlib.sha256((session_id + "\0" + exercise).encode()).hexdigest()
        rows = [{**row, "item_id": item_id, "set_index": index, "duration_seconds": None,
                 "notes": "", "source_name": row["source"]["name"]}
                for index, row in enumerate(sorted(records, key=lambda value: value["row_index"]), 1)]
        basis = records[0].get("weight_basis") if all(row.get("weight_basis") == records[0].get("weight_basis") for row in records) else None
        notice = ("这些组明确记录为额外负重，不含未知的身体负荷或器械固有阻力，不能当作总阻力。" if basis == "added_load" else
                  "各组口径以weight_basis原值为准；为空或混合时不能统一声称含或不含器械自重。")
        result.append({"name": exercise, "variant": "", "equipment": "", "session_id": session_id,
                       "session_title": session.get('title'), "date": session["date"], "sets": rows, "origin": "external",
                       "source_name": session["source"]["name"], "source_id": session["source"]["id"],
                       "weight_basis": basis,
                       "weight_basis_notice": notice + "组别、器械与变式不从动作名推断。",
                       "recorded_volume_kg_reps": sum(value for row in rows if (value := set_volume(row)) is not None)})
    return sorted(result, key=lambda performance: (performance['date'], performance['session_id'],
        -min(row['row_index'] for row in performance['sets'])), reverse=True)


def preview_external_records(db, body):
    """持久化可恢复的预览草稿，来源名与内容指纹保证行身份稳定。"""
    format = body.format or ("json" if body.content.lstrip("\ufeff \t\r\n").startswith(("[", "{")) else "csv")
    fields, raw_rows = _parse_rows(body.content, format)
    mapping, mapping_errors = _resolve_mapping(fields, body.mapping)
    digest = hashlib.sha256((body.source_name + "\0" + body.content.lstrip("\ufeff")).encode()).hexdigest()
    source = {"id": "external-source:" + digest, "name": body.source_name, "digest": digest,
              "format": format, "native_format_verified": False}
    preview_digest = hashlib.sha256((digest + json.dumps(mapping, sort_keys=True) + format).encode()).hexdigest()
    rows, signatures = [], {}
    with db.connect() as conn:
        for raw in raw_rows:
            raw["parse_errors"].extend(mapping_errors)
            values = {field: raw["raw"].get(header) for field, header in mapping.items()}
            row_id = "external-set:" + digest + ":" + str(raw["row_index"])
            row = _normalise_row({**raw, "row_id": row_id, "input": values}, values, mapping.get("weight", ""))
            row["already_imported"] = db.read(conn, "external_sets", row_id) is not None
            signature = json.dumps(values, sort_keys=True, ensure_ascii=False)
            if signature in signatures:
                row["warnings"].append(f"与来源第 {signatures[signature]} 行字段相同；可能是连续同重量组，请核对。不会自动合并或删除。")
            else:
                signatures[signature] = row["source_row"]
            if any(_field_key(field) in {"sets", "组数", "计划组数"} for field in fields):
                row["warnings"].append("原行包含组数字段；只将本行计为一个实际组，不展开计划组数")
            rows.append(row)
    result = {"preview_id": "external-preview:" + preview_digest, "source": source, "mapping": mapping,
              "mapping_errors": mapping_errors,
              "available_fields": fields, "rows": rows,
              "summary": {"total_rows": len(rows), "valid_rows": sum(not row["errors"] for row in rows),
                          "invalid_rows": sum(bool(row["errors"]) for row in rows),
                          "already_imported_rows": sum(row["already_imported"] for row in rows),
                          "needs_default_unit_confirmation": any(row["unit_inferred"] for row in rows)},
              "notice": NOTICE}
    db.put("external_record_previews", result["preview_id"], result)
    return result


def confirm_external_records(db, body):
    """在一个事务中校验选中原行及修改后写入外部实体；重复行身份不重复计数。"""
    selected = set(body.accepted_row_ids)
    edits = {edit.row_id: edit.model_dump(exclude_unset=True, exclude={"row_id"}) for edit in body.edits}
    if len(selected) != len(body.accepted_row_ids) or len(edits) != len(body.edits):
        raise HTTPException(422, "选择行或修改行重复")
    if not set(edits).issubset(selected):
        raise HTTPException(422, "修改只允许针对选中的来源行")
    imported, skipped = 0, 0
    records, touched_sessions = [], {}
    record_ids = set()
    with db.transaction() as conn:
        preview = db.read(conn, "external_record_previews", body.preview_id)
        if not preview:
            raise HTTPException(404, "预览不存在，请重新上传并核对")
        available = {row["row_id"]: row for row in preview["rows"]}
        if not selected.issubset(available):
            raise HTTPException(422, "选中行不属于此预览")
        prepared = []
        for row in preview["rows"]:
            if row["row_id"] not in selected:
                continue
            changed = edits.get(row["row_id"], {})
            values = {**row["input"], **changed}
            # 明确修改 unit 后不再沿用表头单位；其他修改仍保留表头已有的单位证据。
            weight_header = "" if "unit" in changed else preview["mapping"].get("weight", "")
            revised = _normalise_row(row, values, weight_header)
            if revised["errors"]:
                raise HTTPException(422, {"message": "选中记录仍有错误；未写入任何实际组", "row_id": row["row_id"],
                                          "errors": revised["errors"]})
            if revised["unit_inferred"] and not body.default_unit_confirmed:
                raise HTTPException(422, "选中行重量单位缺失，请核对 kg 默认值或明确填写单位后确认")
            prepared.append((revised, changed))
        imported_at = now()
        if preview['source'].get('kind') == 'chat_training_screenshot':
            from .chat_record_identity import matching_screenshot_records, screenshot_signature

            matched = matching_screenshot_records(conn, [row for row, _ in prepared])
            if matched:
                sessions = {row['session_id']: db.read(conn, 'external_sessions', row['session_id']) for row in matched}
                remaining = Counter(screenshot_signature([row]) for row in matched)
                superseded = []
                for row, _ in prepared:
                    key = screenshot_signature([row])
                    if remaining[key]:
                        remaining[key] -= 1
                    else:
                        superseded.append({**row['raw'], 'reason': '旧识别项未保留，已按你确认的记录版本处理'})
                return {'imported_sets': 0, 'skipped_sets': len(matched), 'sessions': list(sessions.values()),
                        'records': matched, 'summary': summarize_external_records(matched),
                        'superseded_rows': superseded,
                        'notice': '这份截图的完整训练记录已存在，本次没有重复添加。'}
        for row, changed in prepared:
            archived = db.read(conn, "external_drop_stages", row["row_id"])
            if archived:
                # 已归并的阶段继续保留其来源身份，旧预览不能把它重新导成独立组。
                parent = db.read(conn, "external_sets", archived["drop_parent_id"])
                if parent and parent["id"] not in record_ids:
                    records.append(parent)
                    record_ids.add(parent["id"])
                    touched_sessions[parent["session_id"]] = db.read(conn, "external_sessions", parent["session_id"])
                    skipped += 1
                continue
            existing = db.read(conn, "external_sets", row["row_id"])
            if existing:
                if existing["id"] in record_ids:
                    continue
                skipped += 1
                records.append(existing)
                record_ids.add(existing["id"])
                touched_sessions[existing["session_id"]] = db.read(conn, "external_sessions", existing["session_id"])
                continue
            grouping = json.dumps([preview["source"]["id"], row["date"], row["session"]], ensure_ascii=False)
            session_id = "external-session:" + hashlib.sha256(grouping.encode()).hexdigest()
            session = db.read(conn, "external_sessions", session_id) or {
                "id": session_id, "date": row["date"], "title": row["session"] or preview["source"]["name"],
                "status": "imported", "source": preview["source"], "created_at": imported_at,
                "origin": "external_import", "notice": "外部实际组的来源分组，不是本应用执行会话。"}
            record = {key: row[key] for key in ("source_row", "row_index", "date", "exercise", "weight", "reps",
                                               "unit", "weight_kg", "session", "unit_inferred", "raw", "raw_text")}
            record.update(id=row["row_id"], row_id=row["row_id"], session_id=session_id,
                          source=preview["source"], kind="unknown", origin="external_import", weight_basis=changed.get("weight_basis"),
                          edits=changed, imported_at=imported_at, default_unit_confirmed=row["unit_inferred"])
            if row.get("drop_stages"):
                record.update(kind="drop", drop_stages=row["drop_stages"])
            db.write(conn, "external_sets", record["id"], record)
            db.write(conn, "external_sessions", session_id, session)
            records.append(record)
            record_ids.add(record["id"])
            touched_sessions[session_id] = session
            imported += 1
    return {"imported_sets": imported, "skipped_sets": skipped, "sessions": list(touched_sessions.values()),
            "records": records, "summary": summarize_external_records(records),
            "notice": NOTICE + " 已导入的同来源行保留首次确认结果；重新导入不会覆盖或累加。"}


def register_external_records(app, db):
    """导入须由本人按钮或聊天明确记账指令确认；模型不能自行确认外部记录。"""
    @app.post("/api/external-records/preview")
    def preview(body: ExternalRecordsPreview):
        """解析通用导出文本并返回逐行核对结果。"""
        return preview_external_records(db, body)

    @app.post("/api/external-records/confirm")
    def confirm(body: ExternalRecordsConfirm):
        """确认明确选中的实际组，拒绝错误行或未经核对的默认单位。"""
        return confirm_external_records(db, body)

    @app.get("/api/external-records")
    def list_records():
        """按真实训练日期返回已确认来源记录与可追溯的事实摘要。"""
        records = sorted(db.list("external_sets"), key=lambda row: (row["date"], row["row_index"]), reverse=True)
        sessions = sorted(db.list("external_sessions"), key=lambda row: row["date"], reverse=True)
        return {"sessions": sessions, "records": records, "summary": summarize_external_records(records), "notice": NOTICE}

    @app.patch("/api/external-records/{row_id}")
    def correct(row_id: str, body: ExternalRecordCorrection):
        """事务内重验单位和日期，保留前后版本；重导原文件不能覆盖更正。"""
        if body.row_id != row_id:
            raise HTTPException(422, "更正编号与路径不一致")
        changed = body.model_dump(exclude_unset=True, exclude={"row_id", "revision", "reason"})
        if not changed:
            raise HTTPException(422, "请填写需要更正的字段")
        with db.transaction() as conn:
            old = db.read(conn, "external_sets", row_id)
            if not old:
                raise HTTPException(404, "导入记录不存在")
            if old.get("revision", 1) != body.revision:
                raise HTTPException(409, "记录已被更正，请刷新后再修改")
            values = {key: old.get(key) for key in FIELDS}
            values.update(changed)
            normalized = _normalise_row(old, values, "")
            if normalized["errors"] or normalized["unit_inferred"]:
                raise HTTPException(422, "请核对真实日期、动作、次数和明确的重量单位；重量可以留空")
            grouping = json.dumps([old["source"]["id"], normalized["date"], normalized["session"]], ensure_ascii=False)
            session_id = "external-session:" + hashlib.sha256(grouping.encode()).hexdigest()
            session = db.read(conn, "external_sessions", session_id) or {
                "id": session_id, "date": normalized["date"], "title": normalized["session"] or old["source"]["name"],
                "status": "imported", "source": old["source"], "created_at": now(),
                "origin": "external_import", "notice": "外部实际组的来源分组，不是本应用执行会话。"}
            updated = {**old, **{key: normalized[key] for key in (*FIELDS, "weight_kg", "unit_inferred")},
                       "weight_basis": changed.get("weight_basis", old.get("weight_basis")),
                       "session_id": session_id, "revision": body.revision + 1, "updated_at": now(),
                       "edits": {**old.get("edits", {}), **changed}}
            event_id = f"{row_id}:revision:{body.revision + 1}"
            db.write(conn, "external_record_revisions", event_id, {"id": event_id, "record_id": row_id,
                     "before": old, "after": updated, "reason": body.reason, "at": updated["updated_at"]})
            db.write(conn, "external_sets", row_id, updated)
            db.write(conn, "external_sessions", session_id, session)
            if old["session_id"] != session_id and not conn.execute(
                "SELECT 1 FROM entities WHERE kind='external_sets' AND json_extract(data,'$.session_id')=? LIMIT 1",
                (old["session_id"],),
            ).fetchone():
                conn.execute("DELETE FROM entities WHERE kind='external_sessions' AND id=?", (old["session_id"],))
        return updated

    @app.get("/api/external-records/{row_id}/revisions")
    def revisions(row_id: str):
        """返回本人记录的更正前后快照，不加入模型写入工具。"""
        if db.get("external_sets", row_id) is None:
            raise HTTPException(404, "导入记录不存在")
        with db.connect() as conn:
            rows = conn.execute("SELECT data FROM entities WHERE kind='external_record_revisions' "
                                "AND json_extract(data,'$.record_id')=? ORDER BY rowid DESC LIMIT 100", (row_id,))
            return {"record_id": row_id, "revisions": [json.loads(row[0]) for row in rows]}
