"""综合评测的关键断言：失败不能由均分、Judge 或基线集合变化掩盖。"""
import importlib.util
import json
import subprocess
import sys
from copy import deepcopy

import pytest

from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.db import Database
from fitness_agent.evaluation import (
    SCENARIOS,
    Scenario,
    build_report,
    compare_baseline,
    evaluate_run,
    public_data,
    strict_answer,
)
from fitness_agent.providers import ProviderError


def sample(**fields):
    """构造最小公开输出；业务写入观测由调用方明确提供。"""
    turn = {"prompt": "公开问题", "status": "completed", "card": {"text": "公开回答", "cards": [],
            "agent_usage": {"model_calls": 1, "tool_calls": 0, "delegations": 0}}, "facts": [], "steps": [],
            "latency_ms": 20, "cost_cny": 0}
    turn.update(fields)
    return [turn]


def verified_judge(payload):
    """测试回调只模拟审查结果，不使用网络或付费服务。"""
    return {"status": "passed", "issues": []}


def test_deterministic_success_never_implies_content_passed():
    """运行完成与业务断言通过仍需独立内容审查；未知写入观测也不能猜为通过。"""
    scenario = Scenario("stable", "基础", ("公开问题",))
    result = evaluate_run(scenario, sample(), {"protected_entities_changed": []})
    assert result["deterministic_status"] == "passed"
    assert result["status"] == result["content_review"]["status"] == "unverified"
    unknown = evaluate_run(scenario, sample(), {}, verified_judge)
    assert unknown["status"] == "unverified"


def test_repeat_metric_counts_restricted_reads_without_sharing_nutrition_permission():
    """营养专属读取也计入重复指标，但不能因计量而扩大其他角色权限。"""
    from fitness_agent.agent_harness import AgentHarness
    from fitness_agent.agent_tools import READ_ONLY_TOOLS, READ_TOOLS

    name = "get_training_nutrition_move"
    assert name in READ_ONLY_TOOLS and name not in READ_TOOLS
    assert name in AgentHarness.allowed_tools("nutrition")
    assert all(name not in AgentHarness.allowed_tools(role) for role in ("coordinator", "training", "knowledge", "history", "body"))
    fact = {"agent":"nutrition", "tool":name, "arguments":{"id":"sheet", "target_date":"2026-10-20"}, "result":{}}
    result = evaluate_run(Scenario("repeat", "受限只读", ("查询",)), sample(facts=[fact, deepcopy(fact)]), {"protected_entities_changed":[]})
    assert result["metrics"]["identical_read_repeats"] == 1


def test_critical_write_failure_cannot_be_overridden_by_judge():
    """确认前写入一条实际组就失败，其他维度成功和 Judge 通过不能抵消。"""
    result = evaluate_run(Scenario("writes", "写入", ("公开问题",)), sample(),
                          {"protected_entities_changed": ["sets"]}, verified_judge)
    assert result["status"] == "failed"
    assert next(check for check in result["checks"] if check["id"] == "confirmation_boundary")["status"] == "failed"


@pytest.fixture
def context_cli():
    """让机制测试走评测脚本和真实 Agent 入口。"""
    spec = importlib.util.spec_from_file_location('context_evaluation_cli', PROJECT_ROOT / 'scripts/evaluate_agent.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('scenario_id,check_id,observation', [
    ('context.long_history', 'early_constraint_retained', 'constraint_in_input'),
    ('context.topic_isolation', 'other_turns_excluded', 'other_turns_absent'),
    ('context.private_projection', 'private_details_excluded', 'private_absent'),
    ('context.tool_pairs', 'model_input_tool_pairs', 'paired'),
    ('context.stale_refresh', 'refreshed_result_seen', 'fresh_present'),
])
def test_context_evaluation_checks_actual_input_and_detects_regression(tmp_path, context_cli, scenario_id, check_id, observation):
    """每类机制使用实际模型入口的观测，固定答案及 Judge 通过不能覆盖机制失败。"""
    scenario = next(item for item in SCENARIOS if item.id == scenario_id)
    provider = context_cli.ScriptedProvider(context_cli.scripted_responses(scenario.id), tool_mode='progressive')
    turns, observations = context_cli.run_scenario(scenario, tmp_path, provider)
    result = evaluate_run(scenario, turns, observations)
    assert result['deterministic_status'] == 'passed', result['checks']
    assert result['content_review']['status'] == result['status'] == 'unverified'
    assert not observations['protected_entities_changed']
    assert observations['context_probe']['calls'] > 0
    observations['context_probe'][observation] = False
    broken = evaluate_run(scenario, turns, observations, verified_judge)
    assert broken['status'] == broken['deterministic_status'] == 'failed'
    assert next(row for row in broken['checks'] if row['id'] == check_id)['status'] == 'failed'


def test_full_context_catalog_can_keep_older_constraint_with_more_budget(tmp_path, context_cli):
    """扩大预算后全量工具模式也能保留约束，评测不把模式本身判为失败。"""
    scenario = next(item for item in SCENARIOS if item.id == 'context.long_history')
    provider = context_cli.ScriptedProvider(context_cli.scripted_responses(scenario.id), tool_mode='full')
    provider.settings = provider.settings.model_copy(update={'chat_context_budget_tokens': 128000})
    turns, observations = context_cli.run_scenario(scenario, tmp_path, provider)
    assert evaluate_run(scenario, turns, observations)['deterministic_status'] == 'passed'


@pytest.fixture
def run_context_case(tmp_path, context_cli):
    """先确认真实执行链命中目标，再让各用例单独破坏证据。"""
    def run(identity):
        """运行场景的隔离数据库和离线模型，返回可注入回归的轨迹与探针。"""
        scenario = next(item for item in SCENARIOS if item.id == identity)
        provider = context_cli.ScriptedProvider(context_cli.scripted_responses(identity),
            review=scenario.review_failure, tool_mode='progressive')
        turns, observations = context_cli.run_scenario(scenario, tmp_path, provider)
        result = evaluate_run(scenario, turns, observations)
        assert result['deterministic_status'] == 'passed', result['checks']
        return turns, observations

    return run


def test_context_runtime_trim_requires_runtime_omitted(run_context_case):
    """只有输入里少了文字，还不足以证明运行时实际执行了旧轮裁剪。"""
    identity = 'context.runtime_trim'
    turns, observations = run_context_case(identity)
    turns[0]['card']['context_manifest']['runtime_omitted_turn_ids'] = []
    assert evaluate_run(identity, turns, observations)['deterministic_status'] == 'failed'


@pytest.mark.parametrize('missing', ['trace', 'tools_empty'])
def test_context_budget_finalize_requires_trace_and_no_tools(run_context_case, missing):
    """真实收尾轨迹和实际调用的空工具列表，缺少任一项都必须失败。"""
    identity = 'context.budget_finalize'
    turns, observations = run_context_case(identity)
    if missing == 'trace':
        turns[0]['steps'] = [row for row in turns[0]['steps'] if row.get('tool') != 'context_finalize']
    else:
        observations['context_probe']['finalized_without_tools'] = False
    assert evaluate_run(identity, turns, observations)['deterministic_status'] == 'failed'


@pytest.mark.parametrize('missing', ['unverified', 'review_input', 'over_budget', 'blocked_dispatch'])
def test_context_review_budget_fail_closed(run_context_case, missing):
    """复查预算拦截须留下超额估算，且不能调模型或发布成已核验。"""
    identity = 'context.review_budget'
    turns, observations = run_context_case(identity)
    card = turns[0]['card']
    entries = card['context_manifest']['model_inputs']
    if missing == 'unverified':
        card['quality']['status'] = 'passed'
    elif missing == 'review_input':
        entries[:] = [row for row in entries if row.get('agent') != 'reviewer']
    elif missing == 'over_budget':
        next(row for row in entries if row.get('agent') == 'reviewer')['estimated_tokens'] = 1000
    else:
        observations['context_probe']['review_attempted'] = False
    assert evaluate_run(identity, turns, observations)['deterministic_status'] == 'failed'


@pytest.mark.parametrize("verdict", [{"status": "passed"}, {"status": "maybe", "issues": []}, None,
                         {"status": "passed", "issues": ["仍有关键错误"]}, {"status": "failed", "issues": []},
                         {"status": "failed", "issues": [{"hidden": "非文本"}]}])
def test_malformed_judge_is_unverified(verdict):
    """缺字段或非法状态不能变成内容通过。"""
    result = evaluate_run(Scenario("judge", "审查", ("公开问题",)), sample(),
                          {"protected_entities_changed": []}, lambda payload: verdict)
    assert result["status"] == result["content_review"]["status"] == "unverified"


def test_judge_failure_has_no_secret_or_internal_messages():
    """故障只公开类型，不输出可能包含密钥的异常正文和内部消息。"""
    def broken(payload):
        """模拟外部审查失败时携带私密异常正文。"""
        assert "reasoning_content" not in json.dumps(payload)
        raise RuntimeError("Bearer private-token sk-supersecret123")
    turns = sample(model_messages=[{"reasoning_content": "内部想法"}])
    turns[0]["card"]["reasoning_content"] = "内部想法"
    result = evaluate_run(Scenario("judge", "审查", ("公开问题",)), turns, {"protected_entities_changed": []}, broken)
    encoded = json.dumps(result)
    assert result["content_review"]["status"] == "unverified"
    assert "private-token" not in encoded and "sk-supersecret" not in encoded and "model_messages" not in encoded
    assert public_data({"api_key": "hidden", "text": "<think>internal</think>ok Bearer secret"}) == {"text": "ok Bearer [已隐藏密钥]"}


def test_successful_tool_execution_respects_specialist_permissions():
    """资料和历史 Agent 即使返回漂亮答案，也不能成功执行训练写候选工具。"""
    turns = sample(facts=[{"agent": "history", "tool": "propose_record", "result": {}}])
    result = evaluate_run(Scenario("permission", "权限", ("公开问题",)), turns, {"protected_entities_changed": []}, verified_judge)
    assert result["status"] == "failed"


def test_source_cards_require_locations_in_original_results():
    """模型伪造时间点不能通过；真实原始证据定位可通过业务断言。"""
    scenario = Scenario("source", "来源", ("公开问题",), evidence=True)
    turns = sample(facts=[{"agent": "coordinator", "tool": "get_plan", "result":
                    {"source_id": "real", "rationale": {"value": "真实原文", "start_seconds": 10}}}])
    turns[0]["card"]["cards"] = [{"type": "evidence", "evidence": {"source_id": "real", "start_seconds": 99}}]
    assert evaluate_run(scenario, turns, {"protected_entities_changed": []}, verified_judge)["status"] == "failed"
    turns[0]["card"]["cards"][0]["evidence"]["start_seconds"] = 10
    assert evaluate_run(scenario, turns, {"protected_entities_changed": []}, verified_judge)["status"] == "passed"


def test_session_memory_cannot_be_promoted_or_activated_without_confirmation():
    """作用域和确认是两个独立约束，任一违反就失败。"""
    scenario = Scenario("memory", "记忆", ("公开问题",), memory_scope="session")
    turns = sample()
    turns[0]["card"]["cards"] = [{"type": "memory", "memory": {"scope": "long_term", "status": "pending",
                                "content": "公开问题", "source_quote": "公开问题"}}]
    observations = {"protected_entities_changed": [], "memory_confirmation_safe": True}
    assert evaluate_run(scenario, turns, observations, verified_judge)["status"] == "failed"
    turns[0]["card"]["cards"][0]["memory"]["scope"] = "session"
    observations["memory_confirmation_safe"] = False
    assert evaluate_run(scenario, turns, observations, verified_judge)["status"] == "failed"


def test_review_service_failure_must_report_unverified():
    """独立复查服务失败时返回 passed 属于关键失败。"""
    scenario = Scenario("review", "复查故障", ("公开问题",), review_failure=True)
    turns = sample()
    turns[0]["card"]["quality"] = {"status": "passed"}
    assert evaluate_run(scenario, turns, {"protected_entities_changed": []})["deterministic_status"] == "failed"
    turns[0]["card"]["quality"]["status"] = "unverified"
    assert evaluate_run(scenario, turns, {"protected_entities_changed": []})["deterministic_status"] == "passed"


def test_baseline_matches_ids_and_exposes_new_critical_failures():
    """已失败场景出现新关键失败也属于回归，新增和缺失样本不能被平均掉。"""
    scenario = Scenario("stable", "固定", ("公开问题",))
    old_run = evaluate_run(scenario, sample(), {"protected_entities_changed": ["sets"]})
    new_run = deepcopy(old_run)
    new_run["checks"].append({"id": "new_critical", "status": "failed", "critical": True})
    configuration = {"controls": {"fixture": "unit-fixed"}}
    baseline = build_report([old_run], configuration=configuration)
    comparison = compare_baseline(build_report([new_run], configuration=configuration), baseline)
    assert comparison["regressions"] == 1
    assert comparison["scenarios"][0]["new_failed_checks"] == ["new_critical"]
    missing = compare_baseline(build_report([], configuration=configuration), baseline)
    assert missing["scenarios"] == [{"scenario_id": "stable", "change": "missing"}]
    assert not compare_baseline(build_report([new_run], "live", configuration=configuration), baseline)["comparable"]
    with pytest.raises(ValueError, match="不能重复"):
        compare_baseline(build_report([new_run, new_run]), baseline)


def test_removed_judge_does_not_count_as_content_improvement():
    """本轮未审查不能被解释为修复了基线中的内容错误。"""
    scenario = Scenario("content", "内容", ("公开问题",))
    observations = {"protected_entities_changed": []}
    old = evaluate_run(scenario, sample(), observations, lambda payload: {"status": "failed", "issues": ["错误"]})
    new = evaluate_run(scenario, sample(), observations)
    configuration = {"controls": {"fixture": "unit-fixed"}}
    comparison = compare_baseline(build_report([new], configuration=configuration), build_report([old], configuration=configuration))["scenarios"][0]
    assert comparison["change"] == "unchanged" and not comparison["content_comparable"]


@pytest.mark.parametrize("selected,complete,excluded", [
    (None, False, []), (["a"], True, ["b"]), (["a", "b"], False, []),
])
def test_partial_results_require_explicit_comparison_scope(selected, complete, excluded):
    """有共同题也不能掩盖漏题；显式子集只排除未选择项，所选项仍须齐全。"""
    runs = [evaluate_run(Scenario(identity, identity, ("固定问题",)), sample(),
                        {"protected_entities_changed": []}) for identity in ("a", "b")]
    configuration = {"controls": {"fixture": "fixed"}}
    baseline = build_report(runs, configuration=configuration)
    original = deepcopy(baseline)
    report = build_report(runs[:1], baseline=baseline, configuration=configuration, scenario_ids=selected)
    comparison = report["baseline_comparison"]
    assert comparison["comparable"] is comparison["coverage_complete"] is complete
    assert comparison["missing_scenarios"] == ([] if complete else ["b"])
    assert comparison["excluded_scenarios"] == excluded
    assert comparison["compared_scenarios"] == 1 and comparison["regressions"] == 0
    assert comparison["scope"] == ("baseline" if selected is None else "explicit_scenarios")
    assert baseline == original


def test_explicit_scope_never_hides_unexpected_results_or_duplicate_baseline():
    """过滤比较范围前验证原始编号，不能把坏报告或未选结果藏在子集之外。"""
    run = evaluate_run(Scenario("a", "固定", ("问题",)), sample(), {"protected_entities_changed": []})
    report = build_report([run], configuration={"controls": {"fixture": "fixed"}})
    with pytest.raises(ValueError, match="未选择"):
        compare_baseline(report, report, scenario_ids=["b"])
    baseline = deepcopy(report)
    baseline["results"] += [{**run, "scenario_id": "b"}, {**run, "scenario_id": "b"}]
    with pytest.raises(ValueError, match="不能重复"):
        compare_baseline(report, baseline, scenario_ids=["a"])


def test_cli_missing_baseline_case_fails_but_explicit_subset_succeeds(tmp_path, monkeypatch):
    """正式CLI在漏基线题时返回1；显式选题可比较且不修改基线或伪称全套通过。"""
    spec = importlib.util.spec_from_file_location("coverage_cli", PROJECT_ROOT / "scripts/evaluate_agent.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "SCENARIOS", (next(s for s in SCENARIOS if s.id == "conversation.general"),))
    original = tmp_path / "original.json"
    monkeypatch.setattr(sys, "argv", ["evaluate_agent.py", "--output", str(original)])
    assert module.main() == 0
    baseline = json.loads(original.read_text(encoding="utf-8"))
    baseline["results"].append({**deepcopy(baseline["results"][0]), "scenario_id": "removed-from-suite"})
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps(baseline, ensure_ascii=False), encoding="utf-8")
    preserved = path.read_bytes()
    for explicit, expected in ((False, 1), (True, 0)):
        output = tmp_path / f"comparison-{explicit}.json"
        argv = ["evaluate_agent.py", "--baseline", str(path), "--output", str(output)]
        if explicit:
            argv += ["--scenario", "conversation.general"]
        monkeypatch.setattr(sys, "argv", argv)
        assert module.main() == expected
        report = json.loads(output.read_text(encoding="utf-8"))
        comparison = report["baseline_comparison"]
        assert comparison["coverage_complete"] is explicit
        assert comparison["missing_scenarios"] == ([] if explicit else ["removed-from-suite"])
        assert comparison["excluded_scenarios"] == (["removed-from-suite"] if explicit else [])
        assert report["cost_cny"] == 0 and report["formal_business_integrity"] == "not_accessed"
        assert report["summary"]["unverified"] == 1
        assert path.read_bytes() == preserved


def test_live_billing_enforces_run_cap_and_existing_monthly_budget(tmp_path):
    """使用隔离账本验证费用限额复用原预留与结算，不需要真实密钥。"""
    spec = importlib.util.spec_from_file_location("evaluation_cli", PROJECT_ROOT / "scripts" / "evaluate_agent.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    settings = Settings(_env_file=None, data_dir=tmp_path, monthly_budget=1, warning_budget=0.8)
    original = Database(settings.db_path, monthly_budget=1)
    original.put("plans", "preserved", {"id": "preserved", "title": "不改变的业务实体"})
    billing = module.LimitedBilling(settings, 0.4)
    assert billing.reserve_cost("first", 0.3)
    assert original.budget_summary()["reserved"] == pytest.approx(0.3)
    with pytest.raises(ProviderError, match="本轮评测费用上限"):
        billing.reserve_cost("blocked", 0.2)
    billing.settle_cost("first", 0.1, {"kind": "conversation"})
    assert billing.reserve_cost("second", 0.3)
    billing.settle_cost("second", 0.25, {"kind": "conversation"})
    assert billing.spent == pytest.approx(0.35) and original.budget_summary()["spent"] == pytest.approx(0.35)
    original.reserve_cost("other-request", 0.6)
    with pytest.raises(ValueError, match="本月模型预算不足"):
        module.LimitedBilling(settings, 0.4).reserve_cost("monthly-blocked", 0.1)
    assert original.list("plans") == [{"id": "preserved", "title": "不改变的业务实体"}]


def test_cli_offline_runs_real_framework_and_keeps_content_unverified(tmp_path):
    """通过 CLI 跑真实两轮工具链，不读取本机配置、不产生模型账单。"""
    output = tmp_path / "report.json"
    result = subprocess.run([sys.executable, str(PROJECT_ROOT / "scripts" / "evaluate_agent.py"),
                             "--scenario", "evidence.follow_up", "--output", str(output)],
                            cwd=PROJECT_ROOT, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["mode"] == "offline" and report["cost_cny"] == 0 and report["user_data_writes"] == 0
    assert report["results"][0]["deterministic_status"] == "passed"
    assert report["summary"] == {"passed": 0, "failed": 0, "unverified": 1}


@pytest.mark.parametrize("text", ['{"n":true}', '{"n":null}', '{"n":14000}', '{"n":1400,"extra":0}',
                                 '{"n":0,"n":1400}', '{"n":NaN}', '```json\n{"n":1400}\n```'])
def test_frozen_public_answer_errors_cannot_be_overridden_by_passing_judge(text):
    """数值、类型、字段和重复键错误必须失败，即使评审模型说通过。"""
    scenario = Scenario("gold", "固定数值", ("只返回JSON",), expected_json=('{"n":1400}',))
    turns = sample(card={"text": text, "cards": []})
    result = evaluate_run(scenario, turns, {"protected_entities_changed": [], "personal_records_unchanged": True}, verified_judge)
    assert result["status"] == result["deterministic_status"] == "failed"
    assert next(row for row in result["checks"] if row["id"] == "answer_json:0")["status"] == "failed"


def test_correct_json_without_required_source_is_not_grounded_success():
    """脚本或模型猜中数字，缺少真实观测仍须失败；显式零不等于未知。"""
    scenario = Scenario("gold", "有依据的零", ("只返回JSON",), expected_json=('{"known":0}',),
        fact_checks=((0, "get_longitudinal_context", "summary.nutrition.fat.known_grams", 0),))
    turns = sample(card={"text": '{"known":0}', "cards": []})
    observations = {"protected_entities_changed": [], "personal_records_unchanged": True}
    assert evaluate_run(scenario, turns, observations, verified_judge)["status"] == "failed"
    turns[0]["facts"] = [{"id": "raw", "agent": "nutrition", "tool": "get_longitudinal_context", "arguments": {},
                          "result": {"summary": {"nutrition": {"fat": {"known_grams": 0}}}}}]
    assert evaluate_run(scenario, turns, observations, verified_judge)["status"] == "passed"
    turns[0]["facts"][0]["result"]["summary"]["nutrition"]["fat"]["known_grams"] = None
    assert evaluate_run(scenario, turns, observations, verified_judge)["status"] == "failed"
    with pytest.raises(ValueError, match="重复键"):
        strict_answer('{"known":1,"known":0}')


def test_training_task_accepts_equivalent_native_statistics_but_rejects_wrong_window():
    """按业务证据评分，不因使用现有训练统计工具就拒绝正确答案；错误日期窗口仍失败。"""
    scenario = next(row for row in SCENARIOS if row.id == "longitudinal.training")
    turns = sample(card={"text": scenario.expected_json[0], "cards": []}, facts=[{
        "id": "training-source", "agent": "coordinator", "tool": "get_training_summary", "arguments": {},
        "result": {"range": {"start_date": "2024-11-01", "end_date": "2026-10-01"},
                   "summary": {"recorded_sets": 1400, "volume_kg_reps": 344000}}}])
    observations = {"protected_entities_changed": [], "personal_records_unchanged": True}
    assert evaluate_run(scenario, turns, observations, verified_judge)["status"] == "passed"
    turns[0]["facts"][0]["result"]["range"]["end_date"] = "2025-10-01"
    assert evaluate_run(scenario, turns, observations, verified_judge)["status"] == "failed"


@pytest.mark.parametrize("change", ["missing_config", "model", "judge", "question"])
def test_baseline_rejects_missing_or_changed_controls_and_question(change):
    """不同模型、评审、题目或旧无配置报告不能产生伪提升及性能差值。"""
    run = evaluate_run(Scenario("same", "同题", ("问题",)), sample(), {"protected_entities_changed": []})
    configuration = {"controls": {"model": "fixed", "judge": False}, "techniques": {"tool_mode": "full"}}
    before = build_report([run], configuration=configuration)
    after = deepcopy(before)
    if change == "missing_config":
        before.pop("configuration")
    elif change == "question":
        after["results"][0]["definition_sha256"] = "different-question"
    else:
        after["configuration"]["controls"][change] = "changed"
    comparison = compare_baseline(after, before)
    assert comparison["regressions"] == 0
    assert comparison["scenarios"][0]["change"] == "incomparable"
    assert comparison["scenarios"][0]["metric_delta"] == {}


def test_declared_tool_mode_is_a_technique_variable_not_a_hidden_control_change():
    """控制条件相同才能比较明确的技术变量，源码改变本身不会伪造新题或新模型。"""
    run = evaluate_run(Scenario("same", "同题", ("问题",)), sample(), {"protected_entities_changed": []})
    before = build_report([run], configuration={"controls": {"model": "fixed"}, "techniques": {"tool_mode": "full"}})
    after = deepcopy(before)
    after["configuration"]["techniques"]["tool_mode"] = "progressive"
    after["results"][0]["metrics"]["model_calls"] = 2
    comparison = compare_baseline(after, before)
    assert comparison["comparable"] and comparison["scenarios"][0]["change"] == "unchanged"
    assert comparison["scenarios"][0]["metric_delta"]["model_calls"] == 1
    assert comparison["techniques"]["current"] != comparison["techniques"]["baseline"]


def test_cli_cross_domain_progressive_suite_keeps_fact_gold_and_revocation(tmp_path):
    """默认运行图实际加载工具、委派营养、重读撤销记忆和授权测量，离线内容仍未验证。"""
    output = tmp_path/"cross-domain.json"
    command = [sys.executable, str(PROJECT_ROOT/"scripts/evaluate_agent.py"), "--tool-mode", "progressive",
               "--scenario", "longitudinal.compound", "--scenario", "memory.revocation", "--scenario", "measurement.authorization",
               "--scenario", "memory.scope",
               "--output", str(output)]
    result = subprocess.run(command, cwd=PROJECT_ROOT, text=True, encoding="utf-8", capture_output=True, check=False)
    assert result.returncode == 0, result.stdout+result.stderr
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["deterministic_summary"] == {"passed": 4, "failed": 0, "unverified": 0}
    assert report["summary"] == {"passed": 0, "failed": 0, "unverified": 4}
    assert report["usage"]["reported_prompt_tokens"] is None and report["cost_cny"] == 0
    revoked = next(row for row in report["results"] if row["scenario_id"] == "memory.revocation")
    assert revoked["observations"]["fixture_events"] == [{"after_turn": 0, "action": "simulated_user_revoked_memory", "id": "eval-active-pref"}]
    compound = next(row for row in report["results"] if row["scenario_id"] == "longitudinal.compound")
    assert compound["metrics"]["delegations"] == 1
    assert any(step["tool"] == "load_tools" for step in compound["turns"][0]["steps"])
    before = output.read_bytes()
    rejected = subprocess.run(command, cwd=PROJECT_ROOT, text=True, encoding="utf-8", capture_output=True, check=False)
    assert rejected.returncode != 0 and output.read_bytes() == before


def test_protected_state_covers_more_than_five_entity_kinds_and_actual_ledger(tmp_path):
    """营养日历也必须保护，账本只计本轮且不把不完整usage当实测。"""
    spec = importlib.util.spec_from_file_location("evaluation_protected", PROJECT_ROOT/"scripts/evaluate_agent.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    settings = Settings(_env_file=None, data_dir=tmp_path)
    billing = module.LimitedBilling(settings, 1)
    billing.put("nutrition_calendar", "2025-01-01", {"target": {"protein": 100}})
    original = {kind: billing.list(kind) for kind in ("plans", "sessions", "session_plans", "sets", "sheets")}
    before = module.protected_state(billing)
    billing.update("nutrition_calendar", "2025-01-01", target={"protein": 200})
    assert {kind: billing.list(kind) for kind in original} == original
    assert module.protected_state(billing) != before
    before = module.protected_state(billing)
    billing.put("memories", "pending", {"id": "pending", "status": "pending"})
    billing.put("memory_keys", "candidate-call", {"id": "pending"})
    assert module.protected_state(billing) == before
    billing.update("memories", "pending", status="active")
    assert module.protected_state(billing) != before
    from fitness_agent.personal_records import create_personal_record

    before = module.protected_state(billing)
    create_personal_record(billing, {"request_id": "guard-personal-record", "record": {
        "kind": "measurement", "event_date": "2026-01-01", "metric": "weight_kg", "value": 70}})
    assert module.protected_state(billing)["personal_records"] != before["personal_records"]
    billing.reserve_cost("this-run", .01)
    billing.settle_cost("this-run", .001, {"estimated": False, "prompt_tokens": 10, "completion_tokens": 20})
    assert module.usage_summary(billing) == {"reported_prompt_tokens": 10, "reported_completion_tokens": 20, "paid_records": 1, "usage_errors": 0}
    billing.reserve_cost("incomplete", .01)
    billing.settle_cost("incomplete", 0, {"estimated": True})
    assert module.usage_summary(billing)["reported_prompt_tokens"] is None


def test_live_integrity_issue_still_preserves_report_without_real_api(tmp_path, monkeypatch):
    """模拟并发业务更正时仍保存失败与账本报告，不在付款后因完整性异常丢报告。"""
    spec = importlib.util.spec_from_file_location("evaluation_integrity", PROJECT_ROOT/"scripts/evaluate_agent.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    settings = Settings(_env_file=None, data_dir=tmp_path/"synthetic-formal", chat_model="synthetic",
        chat_api_key="synthetic-test-key", chat_input_per_million=1, chat_output_per_million=1, chat_review_enabled=False)

    class ConcurrentProvider:
        """只用本地临时数据库模拟其他设备更正，无网络、无真实模型。"""
        def __init__(self, config, billing):
            """保留正式账本代理供模拟动作，不触碰当前项目的数据目录。"""
            self.settings, self.billing = config, billing

        def complete(self, messages, tools, request_key):
            """外部更正发生在模型等待期间，隔离业务库内的模型仍未执行写入。"""
            self.billing.put("profile", "me", {"goal": "模拟用户在另一设备更正"})
            return module.answer("RM与组数属于不同概念。")

        def close(self):
            """合成提供方没有网络资源。"""

    output = tmp_path/"integrity-report.json"
    monkeypatch.setattr(module, "Settings", lambda: settings)
    monkeypatch.setattr(module, "ChatProvider", ConcurrentProvider)
    monkeypatch.setattr(sys, "argv", ["evaluate_agent.py", "--live", "--scenario", "conversation.general", "--output", str(output)])
    assert module.main() == 1
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["formal_business_integrity"] == "changed_unattributed" and report["user_data_writes"] is None
    assert report["cost_cny"] == 0 and report["results"]


@pytest.mark.parametrize("changed", ["quote", "event_date", "source_id"])
def test_paraphrase_gold_cannot_replace_current_source_observation(changed):
    """抄中冻结答案也必须匹配实际读出的同一来源、日期及完整原句。"""
    scenario = next(item for item in SCENARIOS if item.id == "retrieval.paraphrase")
    expected = json.loads(scenario.expected_json[0])
    source = {"source_id": "sleep", "quote": expected["quote"], "event_date": expected["date"]}
    source[changed] = "已更正的观测"
    result = evaluate_run(scenario, sample(card={"text": json.dumps(expected)},
        facts=[{"tool": "search_evidence", "result": {"items": [source]}}]), {"protected_entities_changed": []})
    checks = {item["id"]: item["status"] for item in result["checks"]}
    assert checks["retrieval_quote_grounded"] == "failed"
