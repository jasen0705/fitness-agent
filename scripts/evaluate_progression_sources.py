"""无模型费用的训练来源读取对照；旧版仅来自显式传入的可信本项目源码。"""
import argparse
import hashlib
import importlib.util
import inspect
import json
import statistics
import sys
import time
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from uuid import uuid4

from fitness_agent.config import PROJECT_ROOT
from fitness_agent.context_management import fingerprint
from fitness_agent.db import Database
from fitness_agent.training_progression import source_groups


class CountedDatabase(Database):
    """只计实体单点读取，不把它当所有SQL、文件IO、token或端到端耗时。"""

    def __init__(self, path):
        """固定隔离库，计数不会改变原读取与事务行为。"""
        super().__init__(path)
        self.point_reads = Counter()

    def read(self, conn, kind, identity):
        """相同计数开销作用于两臂，仍由项目原实现读取原值。"""
        self.point_reads[kind] += 1
        return Database.read(conn, kind, identity)


def seed_sources(db, groups=365):
    """每个合成日期六组，固定日期/动作/原值；不读取本人库或暗造个人训练方案。"""
    rows = []
    item = {"id": "synthetic-squat", "name": "合成深蹲", "variant": "同一变式", "equipment": "合成器械"}
    with db.transaction() as conn:
        for number in range(groups):
            identity = f"source-{number:03}"
            day = (date(2026, 10, 18)-timedelta(days=number)).isoformat()
            setup = {"item_id": item["id"], "sets": 6, "weight_kg": 80, "reps": 12}
            db.write(conn, "sessions", identity, {"id": identity, "status": "completed", "created_at": day+"T08:00:00Z", "setup": [setup]})
            for index in range(1, 7):
                record_id = f"{identity}:{index}"
                db.write(conn, "sets", record_id, {"id": record_id, "session_id": identity, "item_id": item["id"],
                    "set_index": index, "kind": "working", "weight_kg": 80, "reps": 12})
                rows.append({"id": record_id, "origin": "local", "session_id": identity, "exercise": item["name"],
                    "variant": item["variant"], "equipment": item["equipment"], "date": day, "kind": "working",
                    "weight_kg": 80, "reps": 12, "source_name": "合成记录"})
    return item, rows


def baseline_function(path):
    """仅执行明确选择的本项目旧源码；相对导入仍使用当前已安装项目，不下载代码。"""
    spec = importlib.util.spec_from_file_location("fitness_agent._progression_source_baseline", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.source_groups


def main():
    """冻结语料后交替测量两臂，保留每次读取和耗时，不报告模型效果提升。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-source", type=Path, help="可信本项目旧training_progression.py；未提供时只测当前实现")
    parser.add_argument("--output", type=Path)
    options = parser.parse_args()
    if options.baseline_source and not options.baseline_source.is_file():
        parser.error("旧源码文件不存在")
    directory = PROJECT_ROOT/".cache/progression-source-evaluations"/uuid4().hex
    output = options.output or directory/"report.json"
    if output.exists():
        parser.error("已有报告不得覆盖，请使用新路径")
    db = CountedDatabase(directory/"app.sqlite3")
    item, rows = seed_sources(db)
    before = fingerprint([db.list("sessions"), db.list("sets")])
    arms = {"current": source_groups}
    if options.baseline_source:
        arms["baseline"] = baseline_function(options.baseline_source)
    report = {"dataset": "progression-source-365x6-v1", "anchor_date": "2026-10-18", "groups": 365, "sets": len(rows),
        "dataset_sha256": fingerprint([item, rows]), "model_calls": 0, "model_quality": "unverified", "cost_cny": 0,
        "source_sha256": {name: hashlib.sha256((PROJECT_ROOT/name).read_bytes()).hexdigest() for name in (
            "backend/fitness_agent/training_progression.py", "backend/fitness_agent/db.py", "scripts/evaluate_progression_sources.py")},
        "functions": {name: {"sha256": hashlib.sha256(inspect.getsource(function).encode()).hexdigest(),
            "source": inspect.getsource(function)} for name, function in arms.items()}, "runs": [],
        "limits": ["开发者固定单动作语料与点读计数，不是完整数据库规模或独立真实用户实验",
            "只测source_groups；不包含window_records归一化、完整进阶核对、模型、网络和界面",
            "耗时含计数开销，数据库/操作系统缓存可能温暖，交替顺序不代表生产延迟分布",
            "此正常语料两臂原值须相同；截断外同日歧义与事务修复由独立回归验证，不混成速度收益"]}
    if options.baseline_source:
        report["baseline_file_sha256"] = hashlib.sha256(options.baseline_source.read_bytes()).hexdigest()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    signatures = set()
    with db.connect() as conn:
        conn.execute("BEGIN")
        for repeat in range(8):
            names = sorted(arms, reverse=bool(repeat % 2))
            for name in names:
                db.point_reads = Counter()
                started = time.perf_counter()
                result = arms[name](db, conn, item, "local", rows)
                elapsed = round((time.perf_counter()-started)*1000, 4)
                assert [value["session_id"] for value in result] == [f"source-{index:03}" for index in range(3)]
                assert all(len(value["records"]) == 6 and all(row["weight_kg"] == 80 and row["reps"] == 12 for row in value["records"]) for value in result)
                common = [{key: value for key, value in source.items() if key != "same_date_group_count"} for source in result]
                signatures.add(fingerprint(common))
                if repeat:
                    report["runs"].append({"arm": name, "iteration": repeat, "entity_point_reads": dict(db.point_reads), "elapsed_ms": elapsed})
    assert len(signatures) == 1 and fingerprint([db.list("sessions"), db.list("sets")]) == before
    report.update(common_source_values_sha256=next(iter(signatures)), synthetic_data_unchanged=True,
        summary={name: {"runs": 7, "entity_point_reads": next(row["entity_point_reads"] for row in report["runs"] if row["arm"] == name),
            "median_ms": statistics.median(row["elapsed_ms"] for row in report["runs"] if row["arm"] == name)} for name in arms})
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)+"\n", encoding="utf-8")
    print(json.dumps({"report": str(output), "same_original_values": True, "summary": report["summary"], "model_calls": 0}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
