"""消融报告的指标与来源分组边界，防止把重复分块或负例误记成收益。"""
import importlib.util

import pytest

from fitness_agent.config import PROJECT_ROOT

spec = importlib.util.spec_from_file_location("semantic_eval", PROJECT_ROOT/"scripts"/"evaluate_semantic_retrieval.py")
evaluation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluation)


def test_group_split_and_frozen_cases():
    """同一来源的两个转述只能出现在一个集合，确保任务版本可重复。"""
    frozen = evaluation.dataset()
    sources = {row["id"] for row in frozen["sources"]}
    groups = {}
    for question in frozen["queries"]:
        assert set(question["expected"]) <= sources
        for identity in question["expected"]:
            groups.setdefault(identity, set()).add(question["split"])
    assert len(frozen["queries"]) == 28 and len(groups) == 12
    assert all(len(splits) == 1 for splits in groups.values())
    assert frozen == evaluation.dataset()


def test_metrics_do_not_count_duplicate_source_twice_or_grade_no_answer():
    """相同出处多块不能使 nDCG 超过一，无答案只报告返回量，不能算正确拒答。"""
    metrics = evaluation.metrics(["wrong", "right", "right"], ["right"])
    assert metrics["recall_at_3"] == 1 and metrics["mrr_at_10"] == .5
    assert metrics["ndcg_at_3"] == pytest.approx(1/1.584962500721156)
    negative = evaluation.metrics(["unrelated"], [])
    assert negative["recall_at_3"] is None and negative["ndcg_at_3"] is None and negative["returned_count"] == 1


def test_aggregate_reports_absolute_percentage_points():
    """0.5 到 1 是增加五十个百分点，不能误标为只增百分之五十。"""
    methods = {name: {"metrics": evaluation.metrics(ids, ["expected"])} for name, ids in
               [("fts", ["wrong"]), ("dense", ["expected"]), ("hybrid", ["expected"]), ("reranked", ["expected"]) ]}
    report = evaluation.aggregate([{"split": "test", "expected": ["expected"], "methods": methods}])
    assert report["test"]["dense"]["delta_recall_at_3_percentage_points_vs_fts"] == 100
    assert report["dev"]["dense"]["samples"] == 0
