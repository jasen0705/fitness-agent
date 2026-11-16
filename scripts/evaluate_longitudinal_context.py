"""700天开发者合成金标：比较完整原记录与任务摘要的上下文大小，不调用模型。"""
import argparse
import hashlib
import json
from datetime import date, timedelta
from pathlib import Path
from uuid import uuid4

from fitness_agent.config import PROJECT_ROOT
from fitness_agent.context_management import estimate_tokens
from fitness_agent.db import Database, encode
from fitness_agent.longitudinal_context import (
    SUMMARY_VERSION,
    longitudinal_context,
    personal_rows,
)
from fitness_agent.nutrition_planning import meal_version
from fitness_agent.personal_records import NewPersonalRecord, _create
from fitness_agent.training_analytics import TrainingWindow, window_records

DATASET_VERSION = "longitudinal-developer-700-days-v1"
START = date(2024, 11, 1)
END = START+timedelta(days=699)
WINDOW = {"start_date": START.isoformat(), "end_date": END.isoformat()}
GOLD = {"training_sets": 1400, "training_days": 700, "calculable_sets": 1300, "missing_weight_sets": 100,
        "volume_kg_reps": 344000, "recorded_meals": 700, "protein_known_grams": 12000,
        "carbs_known_grams": 18000, "fat_known_grams": 0, "complete_days_per_macro": 120,
        "protein_complete_day_mean": 20, "protein_target_difference": -5, "measurement_count": 25,
        "measurement_endpoint_difference": None}


def seed(db):
    """隔离空库内一次提交已校验的合成实际记录；不使用环境密钥或私人数据。"""
    with db.transaction() as conn:
        assert not conn.execute("SELECT 1 FROM entities UNION ALL SELECT 1 FROM personal_records LIMIT 1").fetchone(), "评测必须使用空库"
        for index in range(700):
            day = (START+timedelta(days=index)).isoformat()
            db.write(conn, "external_sessions", f"s{index}", {"id": f"s{index}", "date": day})
            for suffix, weight, reps in (("a", 40, 8), ("b", None if index % 7 == 0 else 20, 10)):
                identity = f"r{index}{suffix}"
                db.write(conn, "external_sets", identity, {"id": identity, "session_id": f"s{index}", "date": day,
                    "exercise": "卧推" if suffix == "a" else "划船", "weight_kg": weight, "reps": reps,
                    "source": {"name": "开发者合成训练文件"}, "revision": 1})
            meal = _create(conn, NewPersonalRecord.model_validate({"request_id": f"synthetic-meal-{index}", "record": {
                "kind": "meal", "event_date": day, "meal": "lunch", "notes": "仅用于统计回放的合成标签餐，不代表真实饮食",
                "items": [{"name": "合成标签食物", "grams": None if index % 7 == 0 else 100,
                    "protein_per_100g": 20, "carbs_per_100g": 30, "fat_per_100g": 0,
                    "estimated": index % 2 == 0, "nutrition_source": "开发者合成算术标签"}]}}))
            if index % 5 == 0:
                db.write(conn, "nutrition_day_reviews", day, {"complete": True, "revision": 1, "meals_version": meal_version([meal])})
                db.write(conn, "nutrition_calendar", day, {"status": "active", "target": {"protein": 25, "carbs": 50, "fat": 10, "macro_energy_kcal": 390}})
            if index % 28 == 0:
                _create(conn, NewPersonalRecord.model_validate({"request_id": f"synthetic-measurement-{index}", "record": {
                    "kind": "measurement", "event_date": day, "metric": "weight_kg", "value": 70+index/1000,
                    "method": "合成方法A" if index < 672 else "不同方法B", "estimated": False}}))


def evaluate(root):
    """测量实际序列化内容；所有月页都计入摘要开销，不用丢月份换取压缩率。"""
    root.mkdir(parents=True, exist_ok=False)
    db = Database(root/"synthetic.sqlite3")
    seed(db)
    rows = window_records(db, TrainingWindow.model_validate(WINDOW))
    with db.connect() as conn:
        conn.execute("BEGIN")
        personal = personal_rows(conn, WINDOW["start_date"], WINDOW["end_date"], ["meal", "measurement"])
        calendar = [json.loads(row["data"]) for row in conn.execute("SELECT data FROM entities WHERE kind='nutrition_calendar'")]
        reviews = [json.loads(row["data"]) for row in conn.execute("SELECT data FROM entities WHERE kind='nutrition_day_reviews'")]
    report = {"dataset_version": DATASET_VERSION, "summary_version": SUMMARY_VERSION, "range": WINDOW,
        "independent_test_set": False, "model_calls": 0, "cost_cny": 0, "gold": GOLD, "cases": []}
    for domains in (["training"], ["nutrition"], ["measurements"], ["training", "nutrition", "measurements"]):
        pages, offset = [], 0
        while offset is not None:
            page = longitudinal_context(db, {**WINDOW, "domains": domains, "month_offset": offset, "month_limit": 12})
            pages.append(page)
            offset = page["next_month_offset"]
        assert len({page["context_version"] for page in pages}) == 1
        assert sum(len(page["months"]) for page in pages) == pages[0]["months_total"]
        value, checks, raw = pages[0]["summary"], {}, {}
        if "training" in domains:
            current = value["training"]
            checks.update({key: current[key] == GOLD[gold] for key, gold in (
                ("recorded_sets", "training_sets"), ("training_days", "training_days"), ("calculable_sets", "calculable_sets"),
                ("missing_weight_sets", "missing_weight_sets"), ("volume_kg_reps", "volume_kg_reps"))})
            raw["training"] = rows
        if "nutrition" in domains:
            current = value["nutrition"]
            checks["recorded_meals"] = current["recorded_meals"] == GOLD["recorded_meals"]
            for macro in ("protein", "carbs", "fat"):
                checks[macro+"_known_grams"] = current[macro]["known_grams"] == GOLD[macro+"_known_grams"]
                checks[macro+"_complete_days"] = current[macro]["complete_days"] == GOLD["complete_days_per_macro"]
            checks["protein_complete_day_mean"] = current["protein"]["complete_day_mean_grams"] == GOLD["protein_complete_day_mean"]
            checks["protein_target_difference"] = current["protein"]["mean_target_difference_grams"] == GOLD["protein_target_difference"]
            raw["nutrition"] = {"meals": [row for row in personal if row["record"]["kind"] == "meal"], "calendar": calendar, "reviews": reviews}
        if "measurements" in domains:
            current = value["measurements"]["weight_kg"]
            checks["measurement_count"] = current["records"] == GOLD["measurement_count"]
            checks["incomparable_endpoint_difference"] = current["endpoint_difference"] is GOLD["measurement_endpoint_difference"]
            raw["measurements"] = [row for row in personal if row["record"]["kind"] == "measurement"]
        before = estimate_tokens([{"role": "tool", "content": encode(raw)}])
        after = estimate_tokens([{"role": "tool", "content": encode(page)} for page in pages])
        report["cases"].append({"domains": domains, "raw_record_context_estimate": before,
            "all_month_pages_context_estimate": after, "reduction_percent": round((before-after)/before*100, 2),
            "month_pages": len(pages), "months": pages[0]["months_total"], "gold_checks": checks,
            "all_gold_checks_passed": all(checks.values()), "max_tool_result_characters": max(len(json.dumps(page, ensure_ascii=False, separators=(",", ":"))) for page in pages)})
    report["limits"] = ["开发者合成金标，不是独立盲测或用户实际摄入/训练结果", "UTF-8字节保守上下文估算，不是供应商token数、费用或准确率",
        "全量基线是直接序列化本窗口全部规范化事实，现有分页/专业工具也可减少输入；不是对所有既有路径的优势证明",
        "摘要侧计算全部月页及重复的全窗统计和限制；测量小数据可能增加开销，负数保留",
        "只验证明示数值字段和缺失规则，不证明模型自动选择领域、理解答案或改善长期健身效果"]
    report["source_sha256"] = {name: hashlib.sha256((PROJECT_ROOT/name).read_bytes()).hexdigest() for name in (
        "backend/fitness_agent/longitudinal_context.py", "scripts/evaluate_longitudinal_context.py")}
    (root/"report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    return report


def main():
    """默认只产生隔离本地证据，已有目录拒绝覆盖，没有真实模型调用开关。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    root = PROJECT_ROOT/".cache"/"longitudinal-evaluations"/uuid4().hex
    report = evaluate(root)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    print(json.dumps({"report": str(args.output or root/"report.json"), "cases": report["cases"]}, ensure_ascii=False))
    return int(not all(case["all_gold_checks_passed"] for case in report["cases"]))


if __name__ == "__main__":
    raise SystemExit(main())
