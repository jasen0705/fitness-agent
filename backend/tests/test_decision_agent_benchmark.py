"""整轮对照CLI的机制检查；全部模型为固定替身，结果不作为收益证据。"""
import importlib.util
import json

import pytest
from test_agents import call

from fitness_agent.config import PROJECT_ROOT, Settings


@pytest.fixture
def evaluator(monkeypatch):
    """加载实际评测入口，复用项目脚本依赖，禁止隐式执行。"""
    monkeypatch.syspath_prepend(str(PROJECT_ROOT / 'scripts'))
    spec = importlib.util.spec_from_file_location('decision_agent_benchmark', PROJECT_ROOT / 'scripts/evaluate_decision_agent.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_description_does_not_load_config_or_call_models(evaluator, monkeypatch, capsys):
    """默认命令只展示冻结案例；不联网、不读取真实密钥或制造模型分数。"""
    def forbidden():
        """任何真实配置读取都说明默认路径越界。"""
        raise AssertionError('No external execution is allowed')
    monkeypatch.setattr(evaluator, 'Settings', forbidden)
    assert evaluator.main([]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['paired_live_turns'] == 48 and report['warmup_live_turns'] == 2
    assert report['benefit'] == 'unverified' and report['new_media_transmissions'] == 0


def test_budget_refusal_stops_run_and_keeps_incomplete_evidence(evaluator, tmp_path, monkeypatch):
    """业务层吞掉费用异常时，真实账本拒绝仍终止后续场景，不能补零生成性能样本。"""
    monkeypatch.setattr(evaluator, 'Settings', lambda: Settings(_env_file=None))
    calls = []

    class Decision:
        """本地预热不联网，只让测试到达预算边界。"""
        def __init__(self, *_):
            """无需实际连接。"""

        def analyze(self, *_):
            """控制流替身不提供模型质量证据。"""
            return {'status': 'classified'}

    def rejected_trial(settings, billing, *_):
        """使用真实费用预留拒绝，再模拟业务回退返回。"""
        calls.append(True)
        with pytest.raises(evaluator.ProviderError):
            billing.reserve_cost('too-expensive', .02)
        assert billing.budget_rejections == 1 and billing.spent == 0
        return {'cost_limit_reached': True}

    monkeypatch.setattr('fitness_agent.jev_intents.IntentAnalyzer', Decision)
    monkeypatch.setattr(evaluator, 'trial', rejected_trial)
    output = tmp_path / 'limited'
    assert evaluator.main(['--live', '--max-cost-cny', '.01', '--output', str(output)]) == 2
    result = json.loads((output / 'report.json').read_text(encoding='utf-8'))
    assert len(calls) == 1 and result['status'] == 'budget_limited'
    assert not result['baseline']['rows'] and not result['candidate']['rows']
    assert result['comparison']['status'] == 'insufficient_evidence'


def test_cli_runs_both_branches_and_special_fixtures_without_formal_data(evaluator, tmp_path, monkeypatch):
    """实际API、旧图、去重、缺项和账本均运行，只隔离模型；固定替身不证明语义效果。"""
    settings = Settings(_env_file=None, api_key='synthetic', vision_input_per_million=1,
                        vision_output_per_million=1, asr_per_minute=.1, chat_max_output_tokens=2400)
    monkeypatch.setattr(evaluator, 'Settings', lambda: settings)
    cases = json.loads(evaluator.DATASET.read_text(encoding='utf-8'))['cases']

    class Model:
        """按场景脚本选择实际工具，不把预置决定当模型识别。"""
        def __init__(self, settings, db):
            """沿用真正账本和当前分支配置。"""
            self.settings, self.db, self.called = settings, db, set()

        def complete(self, messages, tools, request_key):
            """核验请求返回固定通过，业务请求仍经真实工具产生保存结果。"""
            if ':review:' in request_key:
                return {'role': 'assistant', 'content': '{"status":"pass","issues":[]}'}
            current = next(case for case in cases if any(message['role'] == 'user' and message['content'] == case['text'] for message in messages))
            names = [name for name in current['required_tools'] if name not in self.called]
            visible = {item['function']['name'] for item in tools}
            if names and not set(names) <= visible:
                return call('load_tools', {'names': names})
            if names:
                name = names[0]
                self.called.add(name)
                args = {'source_quote': current['text']} if name == 'record_training_attachment' else {'query': '卧推'}
                if current.get('followup'):
                    packet = next(json.loads(message['content']) for message in messages
                                  if message['role'] == 'user' and 'current_state' in message['content'])
                    args['turn_id'] = packet['current_state']['attachment_refs'][-1]['turn_id']
                return call(name, args)
            return {'role': 'assistant', 'content': '合成脚本结果，实际保存状态以工具回执为准。'}

        def close(self):
            """没有网络连接。"""

    class Decision:
        """固定故意过宽的标签也不能自动执行业务或把否定转成保存。"""
        def __init__(self, *_):
            """保持实际决策入口签名。"""

        def analyze(self, *_):
            """只提供脚本控制信号，语义性能未测。"""
            return {'provider': 'laya', 'model': 'fixture', 'status': 'classified', 'selected': ['training', 'record', 'history'],
                    'execution_authorized': False, 'cache_hit': False}

    import fitness_agent.decision_routing as routing

    monkeypatch.setattr(evaluator, 'ChatProvider', Model)
    monkeypatch.setattr(routing, 'IntentAnalyzer', Decision)
    monkeypatch.setattr('fitness_agent.jev_intents.IntentAnalyzer', Decision)
    output = tmp_path / 'experiment'
    assert evaluator.main(['--live', '--max-cost-cny', '1', '--output', str(output)]) == 0
    report = json.loads((output / 'report.json').read_text(encoding='utf-8'))
    assert report['status'] == 'completed' and report['spent_cny'] == 0
    assert len(report['baseline']['rows']) == len(report['candidate']['rows']) == 24
    assert all(row['success'] for branch in ('baseline', 'candidate') for row in report[branch]['rows'])
    assert report['billing_business_integrity'] == 'unchanged' and len(report['warmups']) == 2
    assert all(row['warmup'] for row in report['warmups'])
    with pytest.raises(FileExistsError):
        evaluator.main(['--live', '--max-cost-cny', '1', '--output', str(output)])
