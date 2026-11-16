"""来源读取评测与规模边界；不把单点读取数当成端到端Agent速度。"""
import importlib.util
import json
import subprocess
import sys

from fitness_agent.config import PROJECT_ROOT
from fitness_agent.training_progression import source_groups


def evaluator():
    """只加载本项目无网络的合成语料与计数器，不运行主模型。"""
    spec = importlib.util.spec_from_file_location("source_evaluation", PROJECT_ROOT/"scripts/evaluate_progression_sources.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_only_selected_raw_groups_are_hydrated_but_all_dates_are_counted(tmp_path):
    """扩大旧历史不能使原始组全量展开；同日分组仍需在Top3前统计。"""
    module = evaluator()
    db = module.CountedDatabase(tmp_path/'app.sqlite3')
    item, rows = module.seed_sources(db, groups=20)
    with db.connect() as conn:
        conn.execute("BEGIN")
        result = source_groups(db, conn, item, "local", rows)
    assert len(result) == 3 and db.point_reads["sets"] == 18 and db.point_reads["sessions"] == 20
    assert all(row["same_date_group_count"] == 1 for row in result)


def test_cli_without_old_source_never_fabricates_baseline_or_fee(tmp_path):
    """没有旧源码时只报告当前路径，保留数据金标、逐次读数，拒绝覆盖旧结果。"""
    output = tmp_path/'report.json'
    command = [sys.executable, str(PROJECT_ROOT/"scripts/evaluate_progression_sources.py"), "--output", str(output)]
    result = subprocess.run(command, cwd=PROJECT_ROOT, text=True, encoding="utf-8", capture_output=True, check=False)
    assert result.returncode == 0, result.stdout+result.stderr
    value = json.loads(output.read_text(encoding="utf-8"))
    assert set(value["summary"]) == {"current"} and value["model_calls"] == value["cost_cny"] == 0
    assert value["synthetic_data_unchanged"] and value["summary"]["current"]["entity_point_reads"] == {"sessions": 365, "sets": 18}
    saved = output.read_bytes()
    assert subprocess.run(command, cwd=PROJECT_ROOT, capture_output=True, check=False).returncode != 0
    assert output.read_bytes() == saved
