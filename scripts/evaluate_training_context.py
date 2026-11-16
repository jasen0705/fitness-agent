"""训练大结果投影的离线事实覆盖对照；旧错误短消息不是有效节省，禁止冒充模型质量。"""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
from uuid import uuid4

from fitness_agent.agent_runtime import AgentRuntime
from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.context_management import estimate_tokens
from fitness_agent.db import Database
from fitness_agent.training_analytics import training_analytics
from fitness_agent.training_context import PROJECTION_VERSION, training_for_model


def contains_gold(value, gold):
    """独立金标校验完整汇总数值，不因输出为空或恰好变短就算通过。"""
    summary = value.get("summary", {})
    return all(summary.get(key) == expected for key, expected in gold.items())


def evaluate(db):
    """复用冻结七百天语料，分别测原生工具消息、复核和小结果的实际投影路径。"""
    spec = importlib.util.spec_from_file_location("training_context_dataset", PROJECT_ROOT/"scripts/evaluate_longitudinal_context.py")
    dataset = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dataset)
    dataset.seed(db)
    gold = {"recorded_sets": 1400, "training_days": 700, "calculable_sets": 1300,
            "missing_weight_sets": 100, "volume_kg_reps": 344000}
    rows = []
    for identity, bucket, limit in (("monthly-200-records", "month", 200), ("daily-200-records", "day", 200),
                                   ("monthly-one-record", "month", 1)):
        args = {"start_date": "2024-11-01", "end_date": "2026-10-01", "bucket": bucket, "limit": limit}
        raw = training_analytics(db, args)
        old_native = raw if len(json.dumps(raw, ensure_ascii=False, separators=(",", ":"))) <= 22000 else {
            "error": "结果过多，请使用关键词或分页缩小查询", "truncated": True}
        old_evidence = raw if len(json.dumps(raw, ensure_ascii=False)) <= 10000 else {"omitted": "结果过长"}
        native = training_for_model(raw)
        fact = {"id": identity, "tool": "get_training_summary", "arguments": args, "result": raw}
        evidence = AgentRuntime.evidence([fact])[0]
        rows.append({"id": identity, "arguments": args, "gold": gold,
            "raw_estimate": estimate_tokens([{"role": "tool", "content": json.dumps(raw, ensure_ascii=False)}]),
            "old_native_estimate": estimate_tokens([{"role": "tool", "content": json.dumps(old_native, ensure_ascii=False)}]),
            "new_native_estimate": estimate_tokens([{"role": "tool", "content": json.dumps(native, ensure_ascii=False)}]),
            "old_native_gold_available": contains_gold(old_native, gold), "new_native_gold_available": contains_gold(native, gold),
            "old_reviewer_gold_available": contains_gold(old_evidence, gold),
            "new_reviewer_gold_available": contains_gold(evidence.get("result", {}), gold),
            "details": native.get("model_projection", {}).get("sections", {}),
            "raw_result_sha256": hashlib.sha256(json.dumps(raw, ensure_ascii=False, sort_keys=True).encode()).hexdigest()})
    empty_args = {"start_date": "2020-01-01", "end_date": "2020-01-01", "limit": 1}
    empty = training_analytics(db, empty_args)
    projected = training_for_model(empty)
    checks = {"all_large_native_summaries_available": all(row["new_native_gold_available"] for row in rows),
        "all_large_reviewer_summaries_available": all(row["new_reviewer_gold_available"] for row in rows),
        "empty_result_unchanged": empty == projected,
        "empty_volume_still_unknown": projected["summary"]["volume_kg_reps"] is None,
        "empty_sets_still_zero": projected["summary"]["recorded_sets"] == 0,
        "wrong_total_is_rejected": not contains_gold({"summary": {**gold, "recorded_sets": 14000}}, gold)}
    return {"version": PROJECTION_VERSION, "dataset": "700-day synthetic longitudinal-v1",
        "independent_test_set": False, "model_calls": 0, "spent_cny": 0, "cases": rows, "checks": checks,
        "all_checks_passed": all(checks.values()),
        "limits": ["仅比较相同原始工具结果的输入投影和必要数值覆盖，不是模型回答准确率、费用或延迟评测",
            "旧路径可能只有错误短消息，新路径恢复必要统计会使实际输入增加，不能把原始大包缩小比例冒充旧线上省费",
            "查询、数据库读取、完整原始事实及检查点存储量不因模型投影减少",
            "只覆盖get_training_summary；其他大工具结果仍可能省略；总预算极小时连完整汇总也可能无法进入模型",
            "明确提示不必重复查询，不保证模型一定遵守，未进行新一轮付费端到端复测"]}


def main():
    """新建隔离库，不读取正式库或配置，输出可供审阅的非付费对照。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    root = PROJECT_ROOT/".cache/training-context-evaluations"/uuid4().hex
    db = Database(Settings(_env_file=None, data_dir=root).db_path)
    report = evaluate(db)
    report["source_sha256"] = {name: hashlib.sha256((PROJECT_ROOT/name).read_bytes()).hexdigest() for name in (
        "backend/fitness_agent/training_context.py", "backend/fitness_agent/agent_runtime.py",
        "scripts/evaluate_training_context.py", "scripts/evaluate_longitudinal_context.py")}
    output = args.output or root/"report.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    return int(not report["all_checks_passed"])


if __name__ == "__main__":
    raise SystemExit(main())
