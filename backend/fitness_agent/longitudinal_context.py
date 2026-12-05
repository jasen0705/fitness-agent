"""任务相关的长期事实摘要：同一只读快照、完整窗口统计、有限月明细与当前来源版本。"""
import json
from collections import defaultdict
from copy import deepcopy
from datetime import date, timedelta
from typing import Literal

from fastapi import HTTPException
from pydantic import Field, model_validator

from .context_management import fingerprint
from .models import StrictModel
from .nutrition_planning import MACROS, calendar_rows, dates, day_state, macro_comparison
from .personal_records import LOCAL_OWNER, public_record
from .training_analytics import (
    TrainingWindow,
    facts_summary,
    shanghai_today,
    training_source_scope,
    window_records,
)

SUMMARY_VERSION = "longitudinal-v2"
NOTICE = ("仅所选领域、截至北京时间今天的实际记录；非原话记忆或临床结论。"
          "空白日不是休息或零摄入，营养小计不是全天摄入。全天均值仅取本人当前版本记全、该宏量完整且全部餐授权日期，仍可能含估计。"
          "公斤次数是可计算组小计，按by_weight_basis分组：unknown即口径未填，单手/单侧不翻倍，额外量不含固有阻力，不是强度或增肌证明。"
          "测量仅在两端方法明确相同、均非估计时给数值差，不证明增肌。月分页不截断全窗；无病史/体态原文，当前限制另查get_body_constraints；更正/删除/撤权后须重查。")


class LongitudinalQuery(StrictModel):
    """模型显式选择任务领域；十年窗口完整计算，月明细最多十二条。"""
    domains: list[Literal["training", "nutrition", "measurements"]] = Field(min_length=1, max_length=3)
    start_date: date = Field(default_factory=lambda: shanghai_today() - timedelta(days=364))
    end_date: date = Field(default_factory=shanghai_today)
    exercise_query: str = Field(default="", max_length=150)
    metric: Literal["weight_kg", "height_cm", "waist_cm", "chest_cm", "hip_cm", "arm_cm", "thigh_cm", "body_fat_percent"] | None = None
    month_offset: int = Field(default=0, ge=0, le=122, strict=True)
    month_limit: int = Field(default=0, ge=0, le=12, strict=True,
                             description="0只返回全窗统计，一次即可；仅用户需要逐月趋势时设1到12，分页不影响summary")
    show_records: bool = Field(default=False, description="涉及训练时，只有用户明确要查看记录汇总或逐月数据，主 Agent 才设为 true。作为分析依据时保持 false。")

    @model_validator(mode="after")
    def bounded(self):
        """拒绝反向日期和无效筛选，不用隐式领域扩大个人资料读取。"""
        if self.start_date > self.end_date or (self.end_date-self.start_date).days > 3660:
            raise ValueError("请提供不超过十年的正序日期范围")
        self.domains = sorted(set(self.domains))
        self.exercise_query = self.exercise_query.strip()
        if self.exercise_query and "training" not in self.domains or self.metric and "measurements" not in self.domains:
            raise ValueError("筛选字段需要选择对应领域")
        return self


def mean(values):
    """无样本时保留未知，已知零值仍参与计算。"""
    return round(sum(values)/len(values), 4) if values else None


def nutrition_summary(days):
    """已知小计与全天均值分开；目标比较只纳入当前完整且已授权的相同日期。"""
    result = {"recorded_meals": sum(day["recorded_meals"] for day in days),
              "recorded_days": sum(day["recorded_meals"] > 0 for day in days),
              "estimated_days": sum(day["contains_estimates"] for day in days),
              "stale_review_days": sum(day["review_stale"] for day in days)}
    for macro in MACROS:
        known = [day["actual"][macro]["known_grams"] for day in days if day["actual"][macro]["known_grams"] is not None]
        complete = [day for day in days if day["actual"][macro]["complete"]]
        comparable = [day for day in complete if day["target"] is not None]
        comparison=macro_comparison(days,macro)
        result[macro] = {"known_grams": round(sum(known), 4) if known else None,
                         "complete_days": len(complete),
                         "complete_day_mean_grams": mean([day["actual"][macro]["total_grams"] for day in complete]),
                         "target_comparable_days": len(comparable),
                         "mean_target_difference_grams": mean([day["actual"][macro]["total_grams"]-day["target"][macro] for day in comparable]),
                         "comparison": comparison if comparison['days'] else None}
    return result


def measurement_point(row):
    """端点保留单位字段、原方法、估计身份与可核对版本，不自动解释体型变化。"""
    record = row["record"]
    return {"id": row["id"], "revision": row["revision"],
            **{key: record[key] for key in ("event_date", "value", "method", "estimated")}}


def measurement_summary(rows, *, monthly=False):
    """不同方法或未知方法不计算差；同日多次保留时间顺序，不假定最后一次更准确。"""
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["record"]["metric"]].append(row)
    result = {}
    for metric, values in sorted(grouped.items()):
        ordered = sorted(values, key=lambda row: (row["record"]["event_date"], row["created_at"], row["id"]))
        first, latest = measurement_point(ordered[0]), measurement_point(ordered[-1])
        if monthly:
            result[metric] = {"records": len(values), "latest": {key: latest[key] for key in ("id", "revision", "event_date", "value")}}
            continue
        comparable = (len(values) > 1 and first["event_date"] != latest["event_date"] and
                      bool(first["method"].strip()) and first["method"] == latest["method"] and
                      not first["estimated"] and not latest["estimated"])
        result[metric] = {"records": len(values), "first": first, "latest": latest,
                          "endpoint_difference": round(latest["value"]-first["value"], 4) if comparable else None,
                          "comparison": "相同明确方法的报告值之差，不代表因果或生理变化已核实" if comparable else "两端不足以直接比较，请核对方法、估计身份和日期"}
    return result


def personal_rows(conn, start, end, kinds):
    """只读所选类型；餐包含未授权行仅用于本地完整性核对，不向模型输出其内容。"""
    rows = conn.execute("SELECT * FROM personal_records WHERE owner_id=? AND deleted_at IS NULL "
                        f"AND event_date BETWEEN ? AND ? AND kind IN ({','.join('?' for _ in kinds)}) "
                        "ORDER BY event_date,id LIMIT 100001", (LOCAL_OWNER, start, end, *kinds)).fetchall()
    if len(rows) > 100000:
        raise HTTPException(413, "个人记录超过十万条，请缩小日期范围；未返回截断统计")
    return [public_record(row) for row in rows]


def longitudinal_context(db, args):
    """每次从当前权威快照重算，无持久摘要缓存；版本覆盖全部统计来源及当前授权。"""
    args = LongitudinalQuery.model_validate(args)
    today = shanghai_today()
    end = min(args.end_date, today)
    if args.start_date > end:
        raise HTTPException(422, "长期事实摘要不查询未来日期，请选择今天或更早的起始日")
    start_text, end_text = args.start_date.isoformat(), end.isoformat()
    training, personal, calendar, reviews = [], [], {}, {}
    with db.connect() as conn:
        conn.execute("BEGIN")
        if "training" in args.domains:
            training = window_records(db, TrainingWindow(start_date=args.start_date, end_date=end, query=args.exercise_query), connection=conn)
        kinds = (["meal"] if "nutrition" in args.domains else []) + (["measurement"] if "measurements" in args.domains else [])
        if kinds:
            personal = personal_rows(conn, start_text, end_text, kinds)
        if "nutrition" in args.domains:
            calendar = calendar_rows(conn, start_text, end_text)
            reviews = {row["id"]: json.loads(row["data"]) for row in conn.execute(
                "SELECT id,data FROM entities WHERE kind='nutrition_day_reviews' AND id BETWEEN ? AND ?", (start_text, end_text))}
    measurements = [row for row in personal if row["record"]["kind"] == "measurement" and row["record"]["use_for_planning"]
                    and (not args.metric or row["record"]["metric"] == args.metric)]
    meals = defaultdict(list)
    for row in personal:
        if row["record"]["kind"] == "meal":
            meals[row["record"]["event_date"]].append(row)
    days = [day_state(day.isoformat(), calendar.get(day.isoformat()), meals.get(day.isoformat(), []),
                      reviews.get(day.isoformat()), for_agent=True) for day in dates(args.start_date, end)] if "nutrition" in args.domains else []
    summary = {}
    if "training" in args.domains:
        summary["training"] = facts_summary(training)
    if "nutrition" in args.domains:
        summary["nutrition"] = nutrition_summary(days)
    if "measurements" in args.domains:
        summary["measurements"] = measurement_summary(measurements)
    scope = args.model_dump(mode="json", exclude={"month_offset", "month_limit", "show_records"})
    version = fingerprint([SUMMARY_VERSION, scope, today.isoformat(), training, measurements, days])
    grouped = {name: defaultdict(list) for name in args.domains}
    for name, rows, get_date in (("training", training, lambda row: row["date"]),
                                 ("nutrition", days, lambda row: row["date"]),
                                 ("measurements", measurements, lambda row: row["record"]["event_date"])):
        if name in grouped:
            for row in rows:
                grouped[name][get_date(row)[:7]].append(row)
    buckets, cursor = [], args.start_date
    while cursor <= end:
        next_month = (cursor.replace(day=1)+timedelta(days=32)).replace(day=1)
        month = {"start_date": cursor.isoformat(), "end_date": min(next_month-timedelta(days=1), end).isoformat()}
        for name in args.domains:
            rows = grouped[name][cursor.isoformat()[:7]]
            month[name] = (facts_summary(rows) if name == "training" else nutrition_summary(rows) if name == "nutrition" else measurement_summary(rows, monthly=True))
        buckets.append(month)
        cursor = next_month
    page = buckets[args.month_offset:args.month_offset+args.month_limit]
    references = {}
    for name, rows in (("training", training), ("nutrition", [row for group in meals.values() for row in group if row["record"]["use_for_planning"]]), ("measurements", measurements)):
        if name in args.domains:
            references[name] = {"records": len(rows), "source_digest": fingerprint(rows),
                                "examples": [{"id": row["id"], "revision": row["revision"],
                                              "date": row.get("date") or row["record"]["event_date"]} for row in rows[:2]],
                                "read_tool": "get_training_summary" if name == "training" else "get_personal_records",
                                "read_arguments": {"start_date": start_text, "end_date": end_text,
                                    **({"query": args.exercise_query} if name == "training" else {"kinds": ["meal" if name == "nutrition" else "measurement"]})},
                                "notice": "示例不是全部来源；先按所需月份缩小原记录查询。"}
            if name == 'training':
                references[name]['scope'] = training_source_scope()
    result = {"version": SUMMARY_VERSION, "context_version": version, "scope": scope,
            "effective_range": {"start_date": start_text, "end_date": end_text}, "as_of_date": today.isoformat(),
            "timezone": "Asia/Shanghai", "summary": summary, "months": page[:], "months_total": len(buckets),
            "sources": references, "notice": NOTICE}
    # 月份过宽时分页，不让通用工具截断器丢掉整个年度摘要。
    projected = longitudinal_evidence(result)
    while len(result["months"]) > 1 and (
            len(json.dumps(result, ensure_ascii=False, separators=(",", ":"))) > 18000 or
            projected.get('monthly_omitted', 0) or len(json.dumps(projected, ensure_ascii=False)) > 9000):
        result["months"].pop()
        projected = longitudinal_evidence(result)
    result["month_page_limited"] = len(result["months"]) < len(page)
    result["next_month_offset"] = (args.month_offset+len(result["months"]) if args.month_limit and
                                   args.month_offset+len(result["months"]) < len(buckets) else None)
    result["monthly_detail_notice"] = ("只返回全窗统计；如需逐月明细设month_limit为1到12，不是缺少这些月份的数据。"
                                       if not args.month_limit else "月明细有界；summary始终覆盖完整有效窗口。")
    if "nutrition" in references:
        references["nutrition"]["state_read_tool"] = "get_nutrition_state"
        references["nutrition"]["notice"] += " comparison使用同日有目标的完整样本；不要用全部已知小计或完整日均值反推配对合计。"
    return result


def flatten_month(value, prefix=""):
    """月度数值转换为有列名的表，不丢已知零、空值、指标和来源定位。"""
    fields = {}
    for key, item in value.items():
        name = prefix+key
        if isinstance(item, dict):
            fields.update(flatten_month(item, name+"."))
        else:
            fields[name] = item
    return fields


def longitudinal_evidence(result, *, summary_seen=False):
    """全窗汇总保真，月表有界且逐领域标记省略；同版本不重传摘要，长方法给指纹。"""
    tables = {}
    for domain in result["scope"]["domains"]:
        flattened = [(month, flatten_month(month[domain])) for month in result["months"]]
        if domain == 'measurements':
            # 每个指标一行，共用字段名，避免八个指标重复展开同一套长列名。
            flattened = [(month, {'metric': metric, **flatten_month(value)})
                for month in result['months'] for metric, value in (month[domain].items() or [(None, {})])]
        fields = sorted({field for _, row in flattened for field in row})
        tables[domain] = {"columns": ["start_date", "end_date", *fields],
                          "rows": [[month["start_date"], month["end_date"], *[row.get(field) for field in fields]]
                                   for month, row in flattened]}
    monthly = {"monthly_tables": tables, "monthly_notice": "列名的点号对应原始嵌套字段；null保持未知或该月未记录该指标，不按零。"}
    if summary_seen:
        return {"context_version": result["context_version"], "summary_reference": "同版本全窗统计与限制已在先前证据提供，本页仅追加月明细。", **monthly}
    summary = deepcopy(result["summary"])
    for measurement in summary.get("measurements", {}).values():
        for key in ("first", "latest"):
            point = measurement[key]
            if len(point["method"]) > 40:
                point["method_digest"] = fingerprint(point["method"])
                point.pop("method")
                point["method_omitted"] = True
    packet = {**{key: result[key] for key in ("version", "context_version", "scope", "effective_range", "notice")},
            "summary": summary, "method_notice": "method_omitted仅以全值指纹代替长方法原文；未审查其全文，需按来源读取。",
            **monthly,
            "sources": {name: {key: value[key] for key in ("records", "source_digest", "read_tool", "read_arguments", "scope") if key in value}
                        for name, value in result["sources"].items()}}
    while len(json.dumps(packet, ensure_ascii=False)) > 9000 and packet['monthly_tables']:
        domain = max(packet['monthly_tables'], key=lambda name: len(json.dumps(packet['monthly_tables'][name], ensure_ascii=False)))
        packet['monthly_tables'].pop(domain)
        packet.setdefault('monthly_omitted', {})[domain] = len(result['months'])
        packet['monthly_notice'] = ('本次模型输入省略部分领域月表，原始工具结果保留完整该页；省略领域不得据此报告逐月数值。'
                                    '需明细时按scope只选该领域、month_limit=1重查；省略不代表这些月没有记录。')
    return packet


def register_longitudinal_context(app, db):
    """鉴权只读接口与 Agent 共用相同授权边界，不运行模型或修改账本。"""
    @app.post("/api/longitudinal-context")
    def overview(body: LongitudinalQuery):
        """按显式领域和时间生成可复核摘要；接口不提供绕过建议授权的开关。"""
        return longitudinal_context(db, body)
