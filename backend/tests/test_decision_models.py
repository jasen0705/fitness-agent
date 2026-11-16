"""多后端协议与真实运行图测试，网络固定替身不作为模型准确率证据。"""
import json
from datetime import date

import httpx
import pytest
from test_agents import ScriptedProvider, call, run
from test_agents import app as conversation_app

from fitness_agent.config import Settings
from fitness_agent.db import Database
from fitness_agent.decision_client import DecisionClient
from fitness_agent.jev_intents import INTENTS, IntentAnalyzer
from fitness_agent.query_review import QueryReviewBlocked, require_query_review

app = conversation_app


def intercept(monkeypatch, *, selected=(), failure=False, truncated=False):
    """按实际请求schema返回固定概率，捕获地址/原话及请求数，禁止真实网络。"""
    original, requests = httpx.Client, []

    def handle(request):
        """保留Jev兼容协议，故障仅在指定网络边界发生。"""
        requests.append(request)
        if failure:
            raise httpx.ReadTimeout('synthetic unavailable', request=request)
        body = json.loads(request.content)
        return httpx.Response(200, json={'model': 'synthetic-' + body['model'], 'answers': {
            name: {'type': 'noul', 'noul': .98 if name in selected else .02}
            for name in body['questions']}, 'usage': {'truncated': truncated}})

    monkeypatch.setattr(httpx, 'Client', lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs))
    return requests


def test_laya_uses_independent_key_cost_and_expired_jev_does_not_block(tmp_path, monkeypatch):
    """切换后端不绕过Jev期限，也不让Jev过期污染本地模型连接。"""
    settings = Settings(_env_file=None, data_dir=tmp_path, jev_trial_until=date(2000, 1, 1),
                        jev_api_key='jev-secret', jev_cost_per_call=.1)
    db = Database(settings.db_path)
    requests = intercept(monkeypatch, selected=['training', 'record'])
    body = {'message': '把这次实际训练存上', 'attachment_kind': 'training_record'}
    result = IntentAnalyzer(settings, db).analyze(body)
    assert result['selected'] == ['training', 'record'] and result['provider'] == 'laya'
    assert requests[0].url.host == '127.0.0.1' and 'authorization' not in requests[0].headers
    assert 'jev-secret' not in requests[0].content.decode()
    assert db.budget_summary()['spent'] == 0
    assert IntentAnalyzer(settings, db).analyze(body)['cache_hit'] is True and len(requests) == 1
    assert IntentAnalyzer(settings, db, 'jev').analyze(body)['status'] == 'unavailable'
    assert len(requests) == 1
    assert not any(db.list(kind) for kind in ('external_sets', 'sets', 'memories', 'sheets'))


def test_models_and_inputs_have_distinct_caches(tmp_path, monkeypatch):
    """同一调用方编号也不能跨模型/输入命中，阈值改变仍可复用原始概率。"""
    settings = Settings(_env_file=None, data_dir=tmp_path)
    db = Database(settings.db_path)
    requests = intercept(monkeypatch, selected=['training'])
    client = DecisionClient(settings, db)
    questions = {'training': {'type': 'noul', 'instructions': '是否询问训练？'}}
    client.request('询问卧推', questions, 'same-caller-key', 'test')
    client.request('询问卧推', questions, 'same-caller-key', 'test')
    assert len(requests) == 1 and client.cache_hit
    client.request('询问饮食', questions, 'same-caller-key', 'test')
    other = DecisionClient(settings.model_copy(update={'laya_model': 'other-checkpoint'}), db)
    other.request('询问卧推', questions, 'same-caller-key', 'test')
    assert len(requests) == 3


@pytest.mark.parametrize('failure,truncated', [(True, False), (False, True)])
def test_unavailable_or_truncated_decision_has_no_fake_labels(tmp_path, monkeypatch, failure, truncated):
    """截断否定与网络故障保留不可用，不用关键词补出看似成功的分类。"""
    settings = Settings(_env_file=None, data_dir=tmp_path)
    db = Database(settings.db_path)
    requests = intercept(monkeypatch, selected=INTENTS, failure=failure, truncated=truncated)
    result = IntentAnalyzer(settings, db).analyze({'message': '不保存，只看看'})
    assert result['status'] == 'unavailable' and not result['selected']
    assert result['execution_authorized'] is False and len(requests) == 1


def test_real_agent_preloads_history_without_an_extra_loader_round(app, monkeypatch):
    """真实LangGraph首轮已有所选工具；判断不直接查询或写入业务。"""
    requests = intercept(monkeypatch, selected=['training', 'history'])

    def first(messages, tools):
        """检查实际首轮可见工具和当前原话，未被分类结果改写。"""
        assert {'get_history', 'get_training_summary', 'search_evidence'} <= {item['function']['name'] for item in tools}
        assert messages[-1]['content'] == '查一下以前的卧推记录'
        return call('get_history', {'query': '卧推'})

    provider = ScriptedProvider([first, {'role': 'assistant', 'content': '本次没有匹配到卧推历史。'}])
    provider.settings = provider.settings.model_copy(update={'chat_decision_enabled': True, 'chat_tool_mode': 'progressive'})
    card, _, _ = run(app.state.db, provider, '查一下以前的卧推记录')
    assert card['agent_usage']['model_calls'] == 2
    assert not any(row['tool'] == 'load_tools' for row in card['trace'])
    assert any(row['tool'] == 'decision_route' and row['decision']['provider'] == 'laya' for row in card['trace'])
    assert len(requests) == 1 and not app.state.db.list('external_sets')


def test_real_agent_continues_normal_answer_when_local_model_is_down(app, monkeypatch):
    """辅助判断失败不阻断下一轮，也不强制用户为模型未知状态回答问题。"""
    requests = intercept(monkeypatch, failure=True)
    provider = ScriptedProvider([{'role': 'assistant', 'content': '你好，继续聊。'}])
    provider.settings.chat_decision_enabled = True
    card, _, _ = run(app.state.db, provider, '你好')
    assert card['text'] == '你好，继续聊。' and len(requests) == 1
    assert any(row['tool'] == 'decision_route' and not row['success'] for row in card['trace'])


def test_search_review_can_select_laya_and_preserves_jev_legacy_gate(tmp_path, monkeypatch):
    """选中Laya核对真实检索参数；旧jev开关仍受自己的到期限制。"""
    settings = Settings(_env_file=None, data_dir=tmp_path, chat_query_review='decision', jev_trial_until=date(2000, 1, 1))
    db = Database(settings.db_path)
    requests = intercept(monkeypatch, selected=['q0_meaning', 'q0_details', 'q0_scope', 'q0_reference'])
    result = require_query_review(settings, db, '查询卧推', {'query': '卧推'})
    assert result['status'] == 'approved' and len(requests) == 1
    settings.chat_query_review = 'jev'
    with pytest.raises(QueryReviewBlocked):
        require_query_review(settings, db, '查询卧推', {'query': '卧推'})
    assert len(requests) == 1
