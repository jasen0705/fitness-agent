"""按上海训练日期汇总真实记录；SQL 限定时间，面板和 Agent 共用一份统计。"""
import hashlib
import json
from collections import defaultdict
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from fastapi import HTTPException
from pydantic import Field, model_validator

from .drop_sets import set_volume

from .models import StrictModel

NOTICE = ("仅统计实际已记组；空白日不等于休息，外部来源分组可能重复。"
          "volume_kg_reps仅已知重量×次数小计；by_weight_basis按记录口径分组，unknown即口径未填。"
          "单手/单侧不自动翻倍；added_load仅额外量，0不含身体负荷或器械固有阻力。"
          "混合口径不可当总阻力或强度趋势；同口径仍需核对动作、器械、组别和余力，不证明增肌或加重资格。")


def shanghai_today():
    """默认时间范围使用北京时间，与主机时区无关。"""
    return datetime.now(timezone(timedelta(hours=8))).date()


class TrainingWindow(StrictModel):
    """明确查询窗口与返回上限；长期统计不依赖最近几个会话的截断结果。"""
    start_date: date = Field(default_factory=lambda: shanghai_today() - timedelta(days=364))
    end_date: date = Field(default_factory=shanghai_today)
    bucket: Literal["day", "week", "month"] = "month"
    query: str = Field(default="", max_length=150)
    limit: int = Field(default=50, ge=1, le=200)

    @model_validator(mode="after")
    def valid_range(self):
        """单次允许十年数据，拒绝反向或无界范围。"""
        if self.start_date > self.end_date or (self.end_date - self.start_date).days > 3660:
            raise ValueError("请使用正序且不超过十年的训练日期范围")
        return self


def bucket_start(day, unit):
    """周按周一开始，月份按自然月，统计边界仍裁剪到所选范围。"""
    if unit == "week":
        return day - timedelta(days=day.weekday())
    return day.replace(day=1) if unit == "month" else day


def window_records(db, args, *, connection=None):
    """从权威实体连接实际组；组合摘要可传入同一只读事务，避免跨领域读取不同快照。"""
    start, end = args.start_date.isoformat(), args.end_date.isoformat()
    with (nullcontext(connection) if connection is not None else db.connect()) as conn:
        if connection is None:
            conn.execute("BEGIN")
        local = conn.execute("""
            SELECT r.id, r.data, s.id AS session_id,
                   date(json_extract(s.data,'$.created_at'),'+8 hours') AS training_date,
                   json_extract(item.value,'$.name') AS name,
                   json_extract(item.value,'$.variant') AS variant,
                   json_extract(item.value,'$.equipment') AS equipment,
                   json_extract(p.data,'$.title') AS source_name
            FROM entities s
            JOIN entities r ON r.kind='sets' AND json_extract(r.data,'$.session_id')=s.id
            LEFT JOIN entities p ON p.kind='session_plans' AND p.id=s.id
            LEFT JOIN json_each(p.data,'$.items') item ON json_extract(item.value,'$.id')=json_extract(r.data,'$.item_id')
            WHERE s.kind='sessions' AND json_extract(s.data,'$.status') IN ('active','completed')
              AND json_extract(s.data,'$.deleted_at') IS NULL
              AND date(json_extract(s.data,'$.created_at'),'+8 hours') BETWEEN ? AND ?
            LIMIT 100001
        """, (start, end)).fetchall()
        external = conn.execute("""
            SELECT r.id,r.data,json_extract(r.data,'$.date') AS training_date
            FROM entities r JOIN entities s
              ON s.kind='external_sessions' AND s.id=json_extract(r.data,'$.session_id')
            WHERE r.kind='external_sets' AND json_extract(r.data,'$.date') BETWEEN ? AND ?
              AND json_extract(s.data,'$.deleted_at') IS NULL
            LIMIT 100001
        """, (start, end)).fetchall()
    if len(local) + len(external) > 100000:
        raise HTTPException(413, "当前窗口超过十万组，请缩小日期范围；没有返回截断的统计")
    result = []
    for origin, rows in (("local", local), ("external", external)):
        for row in rows:
            raw = json.loads(row["data"])
            name = row["name"] if origin == "local" else raw["exercise"]
            variant = row["variant"] if origin == "local" else None
            equipment = row["equipment"] if origin == "local" else None
            if args.query.casefold() not in " ".join(str(x or "") for x in (name, variant, equipment)).casefold():
                continue
            identity = hashlib.sha256(json.dumps([origin, name, variant, equipment], ensure_ascii=False).encode()).hexdigest()[:24]
            result.append({"id": row["id"], "session_id": raw["session_id"], "date": row["training_date"],
                           "exercise_key": identity, "exercise": name or "未找到原动作快照", "variant": variant,
                           "equipment": equipment, "origin": origin, "kind": raw.get("kind") or "unknown",
                           "weight_kg": raw.get("weight_kg"), "reps": raw.get("reps"),
                           "duration_seconds": raw.get("duration_seconds"), "weight_basis": raw.get("weight_basis"),
                           **({"drop_stages": raw["drop_stages"]} if raw.get("drop_stages") else {}),
                           "source_name": row["source_name"] if origin == "local" else raw["source"]["name"],
                           "source_row": raw.get("source_row"), "revision": raw.get("revision", 1),
                           "original_weight": raw.get("weight") if origin == "external" else raw.get("weight_kg"),
                           "original_unit": raw.get("unit") if origin == "external" else "kg"})
    return sorted(result, key=lambda row: (row["date"], row["id"]), reverse=True)


def training_source_scope():
    """明确本地统计的来源边界；手动导入可来自训记导出，但不是训记API同步结果。"""
    return {'included': ['app_sessions', 'confirmed_imports'], 'excluded': ['xunji_api', 'apple_health'],
            'local_sets': '应用内记组', 'external_sets': '已确认的截图/文件导入，不是API同步'}


def facts_summary(rows):
    """全窗算术合计与逐口径小计分开；未知不补零，单手/单侧不自动换算。"""
    known = [volume for row in rows if (volume := set_volume(row)) is not None]
    groups, by_basis = defaultdict(list), {}
    for row in rows:
        groups[row.get('weight_basis') or 'unknown'].append(row)
    for basis, values in sorted(groups.items()):
        calculable = [volume for row in values if (volume := set_volume(row)) is not None]
        by_basis[basis] = {'recorded_sets': len(values), 'calculable_sets': len(calculable),
            'volume_kg_reps': round(sum(calculable), 6) if calculable else None}
    return {"recorded_sets": len(rows), "training_days": len({r["date"] for r in rows}),
            "record_groups": len({(r["origin"], r["session_id"]) for r in rows}),
            "calculable_sets": len(known), "missing_weight_sets": sum(r["weight_kg"] is None for r in rows),
            "volume_kg_reps": round(sum(known), 6) if known else None,
            "by_weight_basis": by_basis,
            "local_sets": sum(r["origin"] == "local" for r in rows),
            "external_sets": sum(r["origin"] == "external" for r in rows),
            "set_kinds": {kind: sum(r["kind"] == kind for r in rows) for kind in ("warmup", "working", "drop", "unknown")}}


def training_analytics(db, args):
    """完整窗口计算汇总，只对返回明细分页裁剪，不让 Agent 从局部记录猜年度结论。"""
    args = TrainingWindow.model_validate(args)
    rows = window_records(db, args)
    by_bucket, by_exercise = defaultdict(list), defaultdict(list)
    for row in rows:
        by_bucket[bucket_start(date.fromisoformat(row["date"]), args.bucket)].append(row)
        by_exercise[row["exercise_key"]].append(row)
    buckets = []
    cursor = args.start_date
    while cursor <= args.end_date:
        key = bucket_start(cursor, args.bucket)
        next_key = (key + timedelta(days=32)).replace(day=1) if args.bucket == "month" else key + timedelta(days=7 if args.bucket == "week" else 1)
        buckets.append({"start_date": max(key, args.start_date).isoformat(),
                        "end_date": min(next_key - timedelta(days=1), args.end_date).isoformat(),
                        **facts_summary(by_bucket[key])})
        cursor = next_key
    exercises = [{"key": key, **{k: values[0][k] for k in ("exercise", "variant", "equipment", "origin")},
                  **facts_summary(values)} for key, values in by_exercise.items()]
    return {"range": args.model_dump(mode="json"), "timezone": "Asia/Shanghai", "summary": facts_summary(rows),
            "source_scope": training_source_scope(),
            "buckets": buckets, "exercises": sorted(exercises, key=lambda r: (-r["recorded_sets"], r["exercise"])),
            "records": rows[:args.limit], "records_total": len(rows), "records_truncated": len(rows) > args.limit,
            "notice": NOTICE}


def register_training_analytics(app, db):
    """与应用访问码共用鉴权；日期统计只读，不调用模型。"""
    @app.get("/api/training-analytics")
    def overview(start_date: date | None = None, end_date: date | None = None,
                 bucket: Literal["day", "week", "month"] = "month", query: str = "", limit: int = 50):
        """按显式时间查询，校验错误转换为 422，不发送内部异常。"""
        from pydantic import ValidationError

        values = {"bucket": bucket, "query": query, "limit": limit}
        if start_date is not None:
            values["start_date"] = start_date
        if end_date is not None:
            values["end_date"] = end_date
        try:
            args = TrainingWindow.model_validate(values)
        except ValidationError as error:
            raise HTTPException(422, "请检查日期范围、查询长度和明细上限") from error
        return training_analytics(db, args)
