"""语义核对评测的分母、失败与计费边界；不以固定概率充当真实模型成绩。"""
import importlib.util
import json
import subprocess
import sys

import pytest

from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.query_review import QueryReviewInput, interpret_review, review_questions


def evaluator(monkeypatch):
    """加载现有CLI的冻结题与计分函数，不运行真实连接。"""
    monkeypatch.syspath_prepend(str(PROJECT_ROOT/"scripts"))
    spec = importlib.util.spec_from_file_location("query_review_evaluation", PROJECT_ROOT/"scripts/evaluate_query_review.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_unavailable_or_all_rejected_cannot_look_like_quality_success(monkeypatch):
    """关闭服务不能靠拒绝所有漂移题拿满分，正确问法可用性与不可用另列。"""
    module = evaluator(monkeypatch)
    rows = module.cases()
    assert len(rows) == 8 and sum(sum(row["expected"].values()) for row in rows) == 13
    unavailable = [{"id": row["id"], "result": {"status": "unavailable", "queries": []}} for row in rows]
    result = module.score(rows, unavailable)
    assert result["unavailable_groups"] == 8 and result["candidates"] == 24
    assert result["correct_candidate_decisions"] == result["group_decisions_correct"] == result["faithful_approved"] == 0
    assert result["faithful_blocked"] == 13
    rejected = []
    for row in rows:
        state = QueryReviewInput.model_validate(row["input"]).state()
        raw = {"model": "fixture", "answers": {key: {"type": "noul", "noul": 0.0} for key in review_questions(len(state["queries"]))}}
        rejected.append({"id": row["id"], "result": interpret_review(raw, 3)})
    result = module.score(rows, rejected)
    assert result["faithful_acceptance"] == 0 and result["unsafe_acceptance"] == 0 and result["correct_candidate_decisions"] == 11
    with pytest.raises(ValueError):
        module.score(rows, rejected[:-1])


def test_judge_records_do_not_destroy_actual_chat_token_measurements(tmp_path, monkeypatch):
    """JEV无服务商token，独立记录估算额；混合调用仍保留真实聊天token。"""
    module = evaluator(monkeypatch)
    billing = module.LimitedBilling(Settings(_env_file=None, data_dir=tmp_path), .1)
    billing.reserve_cost("chat", .01)
    billing.settle_cost("chat", .001, {"kind": "conversation", "estimated": False, "prompt_tokens": 10, "completion_tokens": 20})
    billing.reserve_cost("jev", .01)
    billing.settle_cost("jev", .01, {"kind": "jev_query_review", "estimated": True})
    result = module.usage_summary(billing)
    assert result["reported_prompt_tokens"] == 10 and result["reported_completion_tokens"] == 20
    assert result["paid_records"] == 2 and result["jev_query_review_records"] == 1 and result["jev_query_review_estimated_cny"] == .01
    assert result["usage_errors"] == 0 and billing.spent == .011


def test_offline_cli_is_free_refuses_overwrite_and_live_only_gate(tmp_path):
    """离线只验证契约，无模型质量分数；统一Agent入口也禁止离线开启收费审查。"""
    output = tmp_path/"offline.json"
    command = [sys.executable, str(PROJECT_ROOT/"scripts/evaluate_query_review.py"), "--split", "all", "--limit", "8", "--output", str(output)]
    result = subprocess.run(command, cwd=PROJECT_ROOT, text=True, encoding="utf-8", capture_output=True, check=False)
    assert result.returncode == 0, result.stdout+result.stderr
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["model_quality"] == "unverified" and report["cost_cny"] == 0
    assert report["candidates_checked"] == 24 and "metrics" not in report and not report["predictions"]
    saved = output.read_bytes()
    assert subprocess.run(command, cwd=PROJECT_ROOT, capture_output=True, check=False).returncode != 0
    assert output.read_bytes() == saved
    result = subprocess.run([sys.executable, str(PROJECT_ROOT/"scripts/evaluate_agent.py"), "--query-review", "jev"],
        cwd=PROJECT_ROOT, text=True, encoding="utf-8", capture_output=True, check=False)
    assert result.returncode != 0 and "离线不发送JEV请求" in result.stderr
