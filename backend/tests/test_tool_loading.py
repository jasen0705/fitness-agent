"""工具参数按需加载：权限、真实调用、检查点、历史与预算边界，不模拟模型准确率。"""
import json

import pytest
from pydantic import ValidationError
from test_agents import ScriptedProvider, call, run
from test_agents import app as conversation_app

from fitness_agent.agent_harness import AgentHarness
from fitness_agent.agent_runtime import DEFAULT_PRELOADED_TOOLS
from fitness_agent.agent_tools import AgentTools
from fitness_agent.config import Settings
from fitness_agent.context_management import estimate_tokens, project_turn
from fitness_agent.db import BudgetExceeded
from fitness_agent.providers import ProviderError
from fitness_agent.tool_loading import LoadTools, validated_tools, visible_specs

app = conversation_app
ANSWER = {'role': 'assistant', 'content': '已根据工具返回整理，未写入实际记录。'}


def names(tools):
    """读取真正发送给供应商的参数目录，而非仅看内部权限集合。"""
    return {tool['function']['name'] for tool in tools}


def provider(responses, **changes):
    """驱动真实图但不联网，按需模式与全量基线使用相同模型调用限制。"""
    result = ScriptedProvider(responses)
    result.settings = result.settings.model_copy(update={'chat_tool_mode': 'progressive', **changes})
    return result


def test_initial_directory_is_compact_role_filtered_and_full_mode_preserved():
    """只减少暴露的参数，不把角色权限、候选确认或工具功能删掉以换取小目录。"""
    allowed = AgentHarness.allowed_tools('coordinator')
    full = visible_specs(allowed)
    initial = visible_specs(allowed, 'progressive')
    assert names(full) == allowed and names(initial) == {'load_tools'}
    loader = initial[0]['function']
    assert set(loader['parameters']['properties']['names']['items']['enum']) == allowed
    assert 'search_foods:' in loader['description'] and 'propose_nutrition_plan:' not in loader['description']
    assert estimate_tokens([], initial) < estimate_tokens([], full) * .4
    assert names(visible_specs(allowed, 'progressive', ['get_profile', 'confirm_record'])) == {'load_tools', 'get_profile'}
    loaded = visible_specs(allowed, 'progressive', ['get_profile'])
    assert 'get_profile:' not in loaded[0]['function']['description']
    assert next(tool for tool in loaded if tool['function']['name'] == 'get_profile') == next(
        tool for tool in full if tool['function']['name'] == 'get_profile')
    assert estimate_tokens([], loaded) < estimate_tokens([], initial)
    assert Settings(_env_file=None).chat_tool_mode == 'progressive'


def test_compact_directory_exposes_sheet_discovery_and_bound_session_modes():
    """导航截取首句后仍须能发现标题搜索、分页和会话两条入口，不能只在加载后才说明。"""
    allowed = AgentHarness.allowed_tools('coordinator')
    loader = visible_specs(allowed, 'progressive')[0]['function']
    row = next(line for line in loader['description'].splitlines() if line.startswith('get_training_state:'))
    assert all(word in row for word in ('标题', '训练单', '分页', '会话'))
    full = next(tool for tool in visible_specs(allowed) if tool['function']['name'] == 'get_training_state')
    assert {'query', 'status', 'offset', 'limit'} == set(full['function']['parameters']['properties'])


@pytest.mark.parametrize('requested', [['confirm_record'], ['propose_nutrition_plan'], ['delegate'], ['not_real']])
def test_loading_cannot_expand_coordinator_permissions(requested):
    """加载不是执行授权，也不能把饮食专职能力搬给主角色。"""
    with pytest.raises(ValueError, match='权限'):
        validated_tools(requested, AgentHarness.allowed_tools('coordinator'))


def test_loading_normalizes_names_and_rejects_oversized_or_extra_payload():
    """有界原生参数，不接受附加执行参数或用顺序/空白绕过重复保护。"""
    assert LoadTools(names=[' get_profile ', 'search_foods', 'get_profile']).names == ['get_profile', 'search_foods']
    for args in ({'names': []}, {'names': ['get_profile']*9}, {'names': ['get_profile'], 'execute': True}):
        with pytest.raises(ValidationError):
            LoadTools.model_validate(args)


def test_real_food_query_and_pending_candidate_use_loaded_schemas_only(app):
    """正式图中读真实目录并生成候选，加载元数据不是事实，确认边界仍保留。"""
    request = '合成验收，今天午餐吃了米饭150克，用FDC168930准备候选。'
    record = {'kind': 'meal', 'event_date': '2026-10-17', 'meal': 'lunch', 'items': [{'name': '米饭', 'grams': 150,
        'food_ref': {'id': '168930', 'version': 'usda-sr-legacy-2018-04-v1'}}]}
    model = provider([call('load_tools', {'names': ['search_foods', 'propose_personal_record']}),
        call('search_foods', {'query': '168930'}), call('propose_personal_record', {'record': record, 'source_quote': '今天午餐吃了米饭150克'}), ANSWER])
    card, _, _ = run(app.state.db, model, request)
    assert names(model.seen[0][1]) == {'load_tools', 'delegate', *DEFAULT_PRELOADED_TOOLS}
    assert names(model.seen[1][1]) == {'load_tools', 'delegate', 'search_foods', 'propose_personal_record'}
    assert len(card['cards']) == 1 and card['cards'][0]['personal_record']['status'] == 'pending'
    assert card['context_manifest']['tool_mode'] == 'progressive'
    assert set(card['context_manifest']['model_inputs'][0]['tool_names']) == names(model.seen[0][1])
    with app.state.db.connect() as conn:
        assert conn.execute('SELECT count(*) FROM personal_records').fetchone()[0] == 0


def test_unloaded_tool_is_blocked_before_domain_execution_and_can_be_loaded(app, monkeypatch):
    """未提供参数的请求不能先执行再警告；纠正加载后仍可正常查询。"""
    invoked = []
    original = AgentTools.invoke

    def spy(self, name, args, key):
        """记录真实领域执行，不把模型工具请求视作已经读了资料。"""
        invoked.append(name)
        return original(self, name, args, key)

    monkeypatch.setattr(AgentTools, 'invoke', spy)
    model = provider([call('get_profile', {'fields': ['goal']}), call('load_tools', {'names': ['get_profile']}),
        call('get_profile', {'fields': ['goal']}), ANSWER])
    card, _, _ = run(app.state.db, model)
    assert invoked == ['get_profile']
    assert any(not event['success'] and '未在当前模型请求' in event.get('error', '') for event in card['trace'])


def test_same_batch_does_not_use_schema_loaded_after_the_model_request(app):
    """模型输出时未见参数，同批加载不能追认该业务调用；下一轮才可调用。"""
    batch = call('load_tools', {'names': ['get_profile']}, 'load')
    batch['tool_calls'] += call('get_profile', {'fields': ['goal']}, 'premature')['tool_calls']
    model = provider([batch, call('get_profile', {'fields': ['goal']}, 'actual'), ANSWER])
    card, _, _ = run(app.state.db, model)
    failures = [entry for entry in card['trace'] if not entry['success']]
    assert len(failures) == 1 and failures[0]['tool'] == 'get_profile'
    assert len([entry for entry in card['trace'] if entry['tool'] == 'get_profile' and entry['success']]) == 1


def test_loading_replaces_current_set_and_does_not_count_as_read_fact(app):
    """非累积目录避免越用越大；旧实际查询仍是事实，不因参数卸载而删除。"""
    def finish(messages, tools):
        """最后请求只带第二次集合，仍保留第一次真实查询的原生结果。"""
        assert names(tools) == {'load_tools', 'delegate', 'search_foods'}
        assert any(m.get('role') == 'tool' and 'profile' in m['content'] for m in messages)
        return ANSWER

    model = provider([call('load_tools', {'names': ['get_profile']}), call('get_profile', {'fields': ['goal']}),
        call('load_tools', {'names': ['search_foods']}), finish])
    card, _, _ = run(app.state.db, model)
    assert len([entry for entry in card['trace'] if entry['tool'] == 'load_tools']) == 2


def test_repeated_loads_are_budgeted_and_normalized_loop_is_stopped(app):
    """元工具同样受共享工具次数与重复保护限制，不能绕开Harness。"""
    model = provider([call('load_tools', {'names': ['get_profile', 'search_foods']}),
        call('load_tools', {'names': [' search_foods ', 'get_profile']}),
        call('load_tools', {'names': ['get_profile', 'search_foods']}), ANSWER])
    card, _, _ = run(app.state.db, model)
    assert card['agent_usage']['tool_calls'] == 2
    assert not model.seen[-1][1]
    assert any('连续相同' in entry.get('error', '') for entry in card['trace'])


def test_load_only_is_not_evidence_for_fee_finalize(app):
    """只加载了参数还没有业务事实时，预算不足不能触发有据收尾。"""
    def blocked(messages, tools):
        """费用预检失败未产生模型费用，禁止额外无事实重试。"""
        raise BudgetExceeded('合成预留不足')

    model = provider([call('load_tools', {'names': ['search_foods']}), blocked])
    with pytest.raises(BudgetExceeded):
        run(app.state.db, model)
    assert len(model.seen) == 2


def test_checkpoint_keeps_loaded_set_and_mode_when_provider_settings_change(app):
    """续接按检查点的加载状态恢复，不重复加载或切到另一个工具模式。"""
    def fail(messages, tools):
        """模拟加载成功后的网络中断。"""
        raise ProviderError('合成供应商中断')

    first = provider([call('load_tools', {'names': ['search_foods']}), fail])
    with pytest.raises(ProviderError):
        run(app.state.db, first, request_id='loaded-tools-resume')
    second = ScriptedProvider([call('search_foods', {'query': '168930'}), ANSWER])
    card, _, _ = run(app.state.db, second, request_id='loaded-tools-resume')
    assert second.keys[0] == first.keys[-1]
    assert names(second.seen[0][1]) == {'load_tools', 'search_foods', 'delegate'}
    assert len([entry for entry in card['trace'] if entry['tool'] == 'load_tools']) == 1


def test_child_tools_are_isolated_and_parent_set_survives_delegation(app):
    """子角色从自己的能力目录开始，不继承主角色加载集合，回交不清空主角色。"""
    def child_start(messages, tools):
        """饮食子角色可加载自己的营养工具，但尚未见到其参数。"""
        assert names(tools) == {'load_tools'}
        assert 'get_nutrition_state:' in tools[0]['function']['description']
        return call('load_tools', {'names': ['get_nutrition_state']})

    def parent_finish(messages, tools):
        """主角色只恢复自己的已加载集合。"""
        assert names(tools) == {'load_tools', 'search_foods', 'delegate'}
        return ANSWER

    model = provider([call('load_tools', {'names': ['search_foods']}),
        call('delegate', {'agent': 'nutrition', 'task': '只查今天目标'}), child_start,
        call('get_nutrition_state', {'start_date': '2026-10-17', 'end_date': '2026-10-17'}), ANSWER, parent_finish])
    card, _, _ = run(app.state.db, model)
    assert card['agent_usage']['delegations'] == 1


def test_general_answer_needs_no_loading_and_history_does_not_reactivate_old_sets(app):
    """一般回答不增加加载轮次，历史控制结果只能作历史，不能充当本轮能力。"""
    model = provider([ANSWER])
    card, _, _ = run(app.state.db, model)
    assert card['agent_usage']['model_calls'] == 1 and card['agent_usage']['tool_calls'] == 0
    turn = {'id': 'old-load', 'text': '测试', 'model_messages': [call('load_tools', {'names': ['search_foods']}),
        {'role': 'tool', 'tool_call_id': 'call-1', 'content': json.dumps({'loaded_tools': ['search_foods']})}, ANSWER]}
    projected = project_turn(turn)
    result = json.loads(projected['messages'][1]['content'])
    assert result['requires_refresh'] and 'loaded_tools' not in result


def test_child_has_room_for_loading_and_three_domain_steps_without_raising_shared_limit(app):
    """多一步参数加载不挤掉原有三步领域链路，主/子/复查仍共享原12次上限。"""
    record = {'kind': 'meal', 'event_date': '2026-10-17', 'items': [{'name': '米饭', 'grams': 150,
        'food_ref': {'id': '168930', 'version': 'usda-sr-legacy-2018-04-v1'}}]}
    model = provider([call('delegate', {'agent': 'nutrition', 'task': '查目标并准备米饭候选'}),
        call('load_tools', {'names': ['get_nutrition_state', 'search_foods', 'propose_personal_record']}),
        call('get_nutrition_state', {'start_date': '2026-10-17', 'end_date': '2026-10-17'}),
        call('search_foods', {'query': '168930'}), call('propose_personal_record', {'record': record, 'source_quote': '午餐吃了米饭150克'}),
        ANSWER, ANSWER, {'role': 'assistant', 'content': '{"status":"pass","issues":[]}'}], chat_review_enabled=True)
    card, _, _ = run(app.state.db, model, '合成验收：午餐吃了米饭150克，准备候选。')
    assert card['agent_usage']['model_calls'] == 8 and model.settings.chat_max_calls == 12
    assert len(card['cards']) == 1 and card['quality']['status'] == 'passed'


def test_existing_full_checkpoint_keeps_full_mode_after_default_changes(app):
    """旧检查点保留当时的全量模式，不因默认值变化而错误阻断已排队的调用。"""
    def fail(messages, tools):
        """已查完资料后保留一个可恢复网络失败。"""
        raise ProviderError('合成旧模式中断')

    old = ScriptedProvider([call('search_foods', {'query': '168930'}), fail])
    with pytest.raises(ProviderError):
        run(app.state.db, old, request_id='old-full-mode-checkpoint')
    new = provider([ANSWER])
    run(app.state.db, new, request_id='old-full-mode-checkpoint')
    assert 'load_tools' not in names(new.seen[0][1]) and 'search_foods' in names(new.seen[0][1])


def test_default_api_route_preloads_high_frequency_tools_without_business_write(app, monkeypatch):
    """高频工具从首轮直接执行，后台入口无需额外加载或写入业务。"""
    from fastapi.testclient import TestClient

    model = provider([call('search_foods', {'query': '168930'}), ANSWER])
    monkeypatch.setattr('fitness_agent.conversation.ChatProvider', lambda *_: model)
    monkeypatch.setattr(model, 'close', lambda: None, raising=False)
    with TestClient(app) as client:
        client.headers['X-Access-Token'] = app.state.settings.access_token
        response = client.post('/api/chat', json={'text': '合成验收查询FDC168930', 'request_id': 'api-loaded-tools-default'})
        assert response.status_code == 200, response.text
        detail = client.get('/api/chat')
        assert detail.status_code == 200, detail.text
        assert next(row for row in detail.json() if row['id'] == 'api-loaded-tools-default')['status'] == 'completed'
    assert names(model.seen[0][1]) == {'load_tools', 'delegate', *DEFAULT_PRELOADED_TOOLS}
    assert len(model.seen) == 2
