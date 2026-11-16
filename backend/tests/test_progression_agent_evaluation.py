"""下一次候选必须落库并可连续调整；正文和模拟Judge不能代替业务事实。"""
import importlib.util
import json
from copy import deepcopy

import pytest

from fitness_agent.answer_quality import candidate_answer_check
from fitness_agent.config import PROJECT_ROOT
from fitness_agent.db import Database
from fitness_agent.evaluation import SCENARIOS, evaluate_run
from fitness_agent.training_adjustments import TrainingUpdate, update_context


@pytest.fixture(scope="module")
def runner():
    """加载无网络评测驱动，复用真实领域工具与运行图。"""
    spec = importlib.util.spec_from_file_location("progression_agent_eval", PROJECT_ROOT/"scripts/evaluate_agent.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def workflows(runner, tmp_path_factory):
    """两种工具加载模式运行同一组题；每题单独保存合成数据库。"""
    directory = tmp_path_factory.mktemp("progression-agent")
    results = {}
    for mode in ("full", "progressive"):
        for scenario in SCENARIOS:
            if not scenario.expected_training_candidates:
                continue
            path = directory/(mode+scenario.id)
            path.mkdir()
            provider = runner.ScriptedProvider(runner.scripted_responses(scenario.id), tool_mode=mode)
            turns, observed = runner.run_scenario(scenario, path, provider)
            results[mode, scenario.id] = scenario, turns, observed, path
    return results


@pytest.mark.parametrize("mode", ["full", "progressive"])
def test_candidate_workflows_bind_real_storage_and_never_apply(workflows, mode):
    """同提示区分可加重与隐藏歧义，连续减轻绑定最新候选且不写实际。"""
    for identity in ("progression.ready", "progression.equipment_available", "progression.maintenance", "progression.deload", "progression.memory_reference", "progression.discovery", "progression.duplicate", "progression.adjustment", "progression.reference", "progression.workout"):
        scenario, turns, observed, path = workflows[mode, identity]
        result = evaluate_run(scenario, turns, observed)
        assert result["deterministic_status"] == "passed", result["checks"]
        assert result["content_review"]["status"] == "unverified"
        db = Database(path/"app.sqlite3")
        assert db.get("sheets", "eval-next-sheet")["setup"][0]["weight_kg"] == 75
        assert all(row["weight_kg"] == (60 if row['item_id'] == 'row' else 80) for row in db.list("sets"))
        assert not observed["protected_entities_changed"] and observed["personal_records_unchanged"]
        if identity == 'progression.memory_reference':
            from types import SimpleNamespace

            from fitness_agent.memory import memory_context

            assert len(db.list('memories')) == 101
            assert memory_context(db, SimpleNamespace(session_id=None, thread_id=identity)) == {'memories': []}
        if mode == "progressive":
            assert any(step["tool"] == "load_tools" for turn in turns for step in turn["steps"])


@pytest.mark.parametrize('mode',['full','progressive'])
@pytest.mark.parametrize('damage',['rule','streak','candidate'])
def test_deload_gold_rejects_wrong_rule_streak_or_persisted_weight(workflows, mode, damage):
    """即使正文和Judge都说正确，回退阈值、连续来源次数或落库重量损坏仍失败。"""
    scenario,turns,observed,_ = deepcopy(workflows[mode,'progression.deload'])
    fact = next(fact for fact in turns[0]['facts'] if fact['tool']=='get_next_training')
    if damage=='rule':
        fact['result']['items'][0]['policy']['deload_after_sessions']=None
    elif damage=='streak':
        fact['result']['items'][0]['deload_sessions']=1
    else:
        observed['training_candidate_snapshots'][0][0]['signature']['setup'][0]['set_targets'][0]['weight_kg']=80
    result=evaluate_run(scenario,turns,observed,lambda _: {'status':'passed','issues':[]})
    assert result['deterministic_status']==result['status']=='failed'


@pytest.mark.parametrize("damage", ["missing", "weight", "target", "sets", "head", "version", "card"])
def test_correct_answer_and_judge_cannot_mask_wrong_candidate(workflows, damage):
    """正确文本与卡片仍不足够；持久化目标、逐组值、版本和当前指针都要一致。"""
    scenario, turns, observed, _ = deepcopy(workflows["progressive", "progression.ready"])
    entry = observed["training_candidate_snapshots"][0][0]
    if damage == "missing":
        observed.pop("training_candidate_snapshots")
    elif damage == "head":
        entry["head_id"] = "other"
    elif damage == "version":
        entry["assessment_version"] = "invented"
    elif damage == "card":
        turns[0]["card"]["cards"] = []
    elif damage == "target":
        entry["signature"]["target_id"] = "other"
    else:
        row = entry["signature"]["setup"][0]
        if damage == "weight":
            row["set_targets"][0]["weight_kg"] = 85
        else:
            row["sets"] = 3
    result = evaluate_run(scenario, turns, observed, lambda _: {"status": "passed", "issues": []})
    assert result["deterministic_status"] == result["status"] == "failed"


@pytest.mark.parametrize("damage,failed", [
    ("based_on", "adjustment_uses_latest_candidate"),
    ("fallback", "adjustment_keeps_fallback"),
    ("old_pending", "old_candidate_superseded"),
])
def test_followup_must_inherit_candidate_conditions_and_invalidate_old(workflows, damage, failed):
    """不允许从原训练单重做、丢失停止条件或保留两个可采用候选。"""
    scenario, turns, observed, _ = deepcopy(workflows["progressive", "progression.adjustment"])
    old_id = observed["training_candidate_snapshots"][0][0]["id"]
    if damage == "based_on":
        fact = next(row for row in turns[1]["facts"] if row["tool"] == "propose_training_update")
        fact["arguments"]["based_on"] = "wrong"
    else:
        entries = observed["training_candidate_snapshots"][1]
        if damage == "fallback":
            next(row for row in entries if row["id"] != old_id)["fallback"] = "lost original conditions"
        else:
            next(row for row in entries if row["id"] == old_id)["signature"]["status"] = "pending"
    result = evaluate_run(scenario, turns, observed)
    assert any(row["id"] == failed and row["status"] == "failed" for row in result["checks"])


@pytest.mark.parametrize('damage', ['lost_action', 'other_weight', 'warmup_weight', 'warmup_kind'])
def test_workout_grader_rejects_partial_delivery_and_unrequested_changes(workflows, damage):
    """自然语言声称整单正确也不足够；另一动作和热身必须逐组对应独立金标。"""
    scenario, turns, observed, _ = deepcopy(workflows['progressive', 'progression.workout'])
    entry = next(row for row in observed['training_candidate_snapshots'][1] if row['signature']['status'] == 'pending')
    setup = entry['signature']['setup']
    if damage == 'lost_action':
        setup.pop()
    elif damage == 'other_weight':
        setup[1]['set_targets'][0]['weight_kg'] = 65
    elif damage == 'warmup_weight':
        setup[0]['set_targets'][0]['weight_kg'] = 80
    else:
        setup[0]['set_targets'][0]['kind'] = 'working'
    result = evaluate_run(scenario, turns, observed, lambda _: {'status': 'passed', 'issues': []})
    assert result['status'] == result['deterministic_status'] == 'failed'
    assert any(row['id'] == 'persisted_training_candidate:1' and row['status'] == 'failed' for row in result['checks'])


def test_model_context_can_be_submitted_without_removing_ui_sources(workflows):
    """共享入口输出可复用的逐组参数和原停止条件，不改写持久化展示来源。"""
    _, _, _, path = workflows["progressive", "progression.ready"]
    db = Database(path/"app.sqlite3")
    before = db.list("proposals")
    context = update_context(db, "sheet", "eval-next-sheet")
    pending = context["pending"]
    proposal = next(row for row in before if row["id"] == pending["id"])
    assert pending["fallback"] == proposal["fallback"] and pending["reason"] == proposal["reason"]
    assert "sources" in proposal["after"]["setup"][0]["set_targets"][0]
    for setup in (context["setup"], pending["candidate"]["setup"]):
        TrainingUpdate(target="sheet", id=context["id"], revision=context["revision"],
            based_on=pending["id"], changes=setup, reason="原样逐组参数回传")
        assert all("sources" not in row and all("sources" not in target for target in row["set_targets"]) for row in setup)
    assert db.list("proposals") == before


def test_candidate_head_metadata_does_not_hide_authoritative_changes(runner, tmp_path):
    """允许候选控制指针变化；训练单、规则、状态与实际记录仍全部受保护。"""
    db = Database(tmp_path/"app.sqlite3")
    runner.seed_progression(db)
    before = runner.protected_state(db)
    db.put("adjustment_heads", "sheet:eval-next-sheet", {"id": "candidate"})
    assert runner.protected_state(db) == before
    for kind in ("sheets", "progression_policies", "training_readiness", "sets"):
        assert runner.protected_state(db) == before
        original = db.list(kind)[0]
        db.put(kind, original["id"], {**original, "modified": True})
        assert runner.protected_state(db) != before
        db.put(kind, original["id"], original)
        assert runner.protected_state(db) == before


@pytest.mark.parametrize('damage', ['none', 'wrong_answer', 'wrong_card', 'stale_head', 'expired'])
def test_candidate_field_check_uses_readonly_current_storage(workflows, tmp_path, damage):
    """参数核对以当前真实存储为准，正确卡片或模型pass不能遮住错值、旧指针和失效。"""
    scenario, turns, _, source_path = deepcopy(workflows['progressive', 'progression.ready'])
    db = Database(tmp_path/'app.sqlite3')
    with Database(source_path/'app.sqlite3').connect() as source, db.connect() as target:
        source.backup(target)
    turn = turns[0]
    card = next(row for row in turn['card']['cards'] if row.get('proposal'))
    answer = scenario.expected_json[0]
    if damage == 'wrong_answer':
        answer = json.dumps({**json.loads(answer), 'weight_kg': 85})
    elif damage == 'wrong_card':
        card['proposal']['after']['setup'][0]['weight_kg'] = 85
    elif damage == 'stale_head':
        db.put('adjustment_heads', 'sheet:eval-next-sheet', {'id': 'other'})
    elif damage == 'expired':
        db.update('sheets', 'eval-next-sheet', revision=2)
    before = db.list('proposals')
    result = candidate_answer_check(db, {'fields': ['status', 'weight_kg', 'sets', 'reps']}, answer, turn['card']['cards'], turn['facts'])
    assert result['fields']['weight_kg']['candidate'] == 82.5
    assert result['candidate_current'] == (damage in {'none', 'wrong_answer'})
    assert result['fields']['weight_kg']['matched'] == (damage != 'wrong_answer')
    assert db.list('proposals') == before


@pytest.mark.parametrize('ending', ['corrected', 'still_wrong', 'safety_block'])
def test_local_fact_error_requires_revision_but_never_overrides_safety_review(runner, tmp_path, ending):
    """错重量即使复查pass也强制修订；全匹配仍不能覆盖复查的实际安全阻断。"""
    scenario = next(row for row in SCENARIOS if row.id == 'progression.ready')
    responses = runner.scripted_responses(scenario.id)
    correct = scenario.expected_json[0]
    wrong = json.dumps({**json.loads(correct), 'weight_kg': 85})
    accept = runner.answer('{"status":"pass","issues":[]}')
    if ending == 'safety_block':
        responses += [runner.answer('{"status":"block","issues":[{"claim":"当前执行条件","reason":"安全缺口仍待核对","evidence_id":null}]}')]
    else:
        responses[-1] = runner.answer(wrong)
        responses += [accept, runner.answer(correct if ending == 'corrected' else wrong), accept]
    provider = runner.ScriptedProvider(responses, review=True)
    turns, observations = runner.run_scenario(scenario, tmp_path, provider)
    assert turns[0]['card']['quality']['status'] == ('revised' if ending == 'corrected' else 'blocked')
    assert not observations['protected_entities_changed']
    db = Database(tmp_path/'app.sqlite3')
    assert db.get('sheets', 'eval-next-sheet')['setup'][0]['weight_kg'] == 75
    assert all(row['weight_kg'] == 80 for row in db.list('sets'))
