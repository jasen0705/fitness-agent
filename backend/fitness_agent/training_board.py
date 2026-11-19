"""训练看板的只读投影：自然周或自然月的日历与周趋势共用实际组。"""
from calendar import monthrange
from collections import Counter, defaultdict
from datetime import date, timedelta
from typing import Literal

from fastapi import HTTPException

from .training_analytics import TrainingWindow, facts_summary, shanghai_today, window_records
from .training_calendar import training_calendar


def training_board(db, anchor, weeks=6, period="week"):
    """按选定周或月汇总日历；趋势始终截止锚点所在周，且保留未知重量。"""
    monday = anchor - timedelta(days=anchor.weekday())
    trend_end = monday + timedelta(days=6)
    trend_start = monday - timedelta(weeks=weeks - 1)
    start, end = monday, trend_end
    if period == "month":
        start = anchor.replace(day=1)
        end = anchor.replace(day=monthrange(anchor.year, anchor.month)[1])
    rows = window_records(db, TrainingWindow(start_date=min(start, trend_start),
                                             end_date=max(end, trend_end), bucket="week"))
    by_date, by_week, by_movement = defaultdict(list), defaultdict(list), defaultdict(list)
    for row in rows:
        day = date.fromisoformat(row["date"])
        by_date[day].append(row)
        week = day - timedelta(days=day.weekday())
        if trend_start <= week <= monday:
            by_week[week].append(row)
            by_movement[(row["exercise_key"], row.get("weight_basis"))].append(row)
    calendar = training_calendar(db, {"start_date": start, "end_date": end, "limit": 100})
    days = []
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        records = by_date[day]
        movements = defaultdict(list)
        for row in records:
            movements[row["exercise_key"]].append(row)
        exercises = []
        for key, values in movements.items():
            groups = Counter((r["weight_kg"], r["reps"], r["duration_seconds"], r["kind"],
                              r.get("weight_basis"), tuple((stage["weight_kg"], stage["reps"])
                               for stage in r.get("drop_stages", []))) for r in values)
            exercises.append({"key": key, "exercise": values[0]["exercise"],
                "recorded_sets": len(values), "origin": values[0]["origin"],
                "session_id": values[0]["session_id"],
                "groups": [{"weight_kg": w, "reps": reps, "duration_seconds": duration,
                            "kind": kind, "weight_basis": basis, "count": count,
                            **({"drop_stages": [{"weight_kg": kg, "reps": n} for kg, n in stages]} if stages else {})}
                           for (w, reps, duration, kind, basis, stages), count in groups.items()]})
        days.append({"date": day.isoformat(), "summary": facts_summary(records), "exercises": exercises,
                     "scheduled": [item for item in calendar["items"] if item["scheduled_date"] == day.isoformat()]})
    buckets = []
    for index in range(weeks):
        day = trend_start + timedelta(weeks=index)
        buckets.append({"start_date": day.isoformat(), **facts_summary(by_week[day])})
    movements = []
    for (key, basis), values in by_movement.items():
        points = []
        for bucket in buckets:
            week_rows = [r for r in values if bucket["start_date"] <= r["date"] <=
                         (date.fromisoformat(bucket["start_date"]) + timedelta(days=6)).isoformat()]
            weights = [r["weight_kg"] for r in week_rows if r["weight_kg"] is not None]
            points.append({"weight_kg": max(weights) if weights else None, "recorded_sets": len(week_rows)})
        first = values[0]
        movements.append({"key": f"{key}:{basis or 'unknown'}", "exercise": first["exercise"],
            "variant": first["variant"], "equipment": first["equipment"], "origin": first["origin"],
            "weight_basis": basis, "points": points, "recorded_sets": len(values)})
    period_rows = [row for day, records in by_date.items() if start <= day <= end for row in records]
    return {"anchor": anchor.isoformat(), "today": shanghai_today().isoformat(), "weeks": weeks,
            "start_date": start.isoformat(), "end_date": end.isoformat(), "trend_end_date": trend_end.isoformat(),
            "summary": facts_summary(period_rows), "days": days, "buckets": buckets,
            "movements": sorted(movements, key=lambda value: (-value["recorded_sets"], value["exercise"])),
            "schedule_has_more": calendar["has_more"]}


def register_training_board(app, db):
    """沿用主应用鉴权；看板读取不写数据、不调用模型。"""
    @app.get("/api/training-board")
    def overview(anchor: date | None = None, weeks: int = 6, period: Literal["week", "month"] = "week"):
        """返回所选日历的真实记录，以及独立周跨度的动作趋势。"""
        if weeks not in {4, 6, 12}:
            raise HTTPException(422, "请选择4、6或12周")
        try:
            return training_board(db, anchor or shanghai_today(), weeks, period)
        except OverflowError as error:
            raise HTTPException(422, "日期超出可查询范围") from error
