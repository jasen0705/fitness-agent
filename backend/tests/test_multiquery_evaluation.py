"""改写评测只暴露原问题，冻结数据复用不能偷偷增加题目或伪造真实调用。"""
import importlib.util
import json
import subprocess
import sys

import pytest
from pydantic import ValidationError

from fitness_agent.config import PROJECT_ROOT


def evaluator():
    """直接加载CLI的输入边界，测试不使用网络或正式数据库。"""
    spec = importlib.util.spec_from_file_location("multiquery_evaluation", PROJECT_ROOT/"scripts/evaluate_multiquery.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_generator_never_receives_descriptive_ids_sources_or_gold():
    """即使语料行带金标和私有字段，改写器也只收到无含义编号及问题。"""
    module = evaluator()
    questions = [{"id": "sleep", "query": "为什么没加重？", "expected": ["sleep"], "quote": "不应发送"}]
    assert module.generation_input(questions) == [{"id": "q000", "query": "为什么没加重？"}]
    assert module.validate_generated({"q000": ["没加重 原因", "没加重 原因"]}, questions) == {"sleep": ["没加重 原因"]}
    for invalid in ({}, {"q000": [], "extra": []}, {"q000": "猜测"}, {"q000": [" "]}, {"q000": ["a", "b", "c"]}):
        with pytest.raises((ValueError, ValidationError)):
            module.validate_generated(invalid, questions)


def test_offline_comparison_and_frozen_reuse_make_no_paid_claim(tmp_path):
    """离线两臂与冻结空改写三臂必须同题，复用不产生调用或覆盖原报告。"""
    module = evaluator()
    frozen = module.module_from_file("multiquery_test_dataset", "scripts/evaluate_semantic_retrieval.py").dataset()
    output = tmp_path/"offline.json"
    command = [sys.executable, str(PROJECT_ROOT/"scripts/evaluate_multiquery.py"), "--output", str(output)]
    run = subprocess.run(command, cwd=PROJECT_ROOT, capture_output=True, text=True, encoding="utf-8", check=False)
    assert run.returncode == 0, run.stdout+run.stderr
    first = json.loads(output.read_text(encoding="utf-8"))
    assert first["generation"] == {"status": "not_run", "cost_cny": 0}
    assert all(set(row["methods"]) == {"raw_fts", "deduplicated_fts"} for row in first["runs"])
    variants = tmp_path/"variants.json"
    variants.write_text(json.dumps({"dataset_sha256": first["dataset_sha256"],
        "variants": {row["id"]: [] for row in frozen["queries"]}}), encoding="utf-8")
    reused = tmp_path/"reused.json"
    run = subprocess.run([*command[:-1], str(reused), "--variants-file", str(variants)], cwd=PROJECT_ROOT,
        capture_output=True, text=True, encoding="utf-8", check=False)
    assert run.returncode == 0, run.stdout+run.stderr
    second = json.loads(reused.read_text(encoding="utf-8"))
    assert second["generation"]["status"] == "reused" and second["generation"]["cost_cny"] == 0
    assert second["retrieval_remote_calls"] == 0
    assert second["summary"]["test"]["deduplicated_fts"] == second["summary"]["test"]["query_variants"]
    saved = reused.read_bytes()
    run = subprocess.run([*command[:-1], str(reused)], cwd=PROJECT_ROOT, capture_output=True, check=False)
    assert run.returncode != 0 and reused.read_bytes() == saved
