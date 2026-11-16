"""真实离线目录、每百克口径、候选确认和来源快照的防错检查，不衡量食物识别准确率。"""
import math

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_agents import ScriptedProvider, call, run

from fitness_agent.agent_tools import READ_TOOLS
from fitness_agent.api import create_app
from fitness_agent.config import Settings
from fitness_agent.food_catalog import MACROS, catalog, food_detail, search_foods
from fitness_agent.personal_records import FoodPortion


@pytest.fixture
def client(tmp_path):
    """所有事实写入隔离临时库，不配置或调用外部服务。"""
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, access_token='food-test'), run_workers=False)
    with TestClient(app) as result:
        result.headers['X-Access-Token'] = 'food-test'
        yield result, app.state.db


def meal(**changes):
    """关联熟中粒米饭；名称仍可使用用户原话，库原描述另行保留。"""
    return {'kind': 'meal', 'event_date': '2026-10-17', 'meal': 'lunch', 'items': [{'name': '米饭', 'grams': 150,
        'food_ref': {'id': '168930', 'version': 'usda-sr-legacy-2018-04-v1'}}], **changes}


def test_frozen_catalog_metadata_counts_units_and_zero_values():
    """整库哈希和全部数值有界，零值不冒充未知，通用数值不标实际实测。"""
    metadata, rows, aliases = catalog()
    assert len(rows) == 7793 and metadata['basis'] == 'per_100g' and metadata['license'] == 'CC0-1.0'
    assert len(aliases['names']) == 30
    for row in rows.values():
        for key in MACROS:
            assert row[key] is None or math.isfinite(row[key]) and 0 <= row[key] <= 100
    egg = food_detail('173424')
    assert egg['protein_per_100g'] == 12.58 and egg['fat_per_100g'] == 10.61
    assert egg['estimated'] and 'hard-boiled' in egg['description']
    assert food_detail('171413')['protein_per_100g'] == 0


@pytest.mark.parametrize('query', ['白米饭', '　白米饭　', 'rice white cooked', 'RICE WHITE COOKED'])
def test_cooked_query_never_matches_uncooked_and_returns_multiple_options(query):
    """中文辅助与英文词项一致，熟食不能子串命中uncooked，多个做法保持候选。"""
    result = search_foods({'query': query, 'limit': 20})
    assert result['total'] > 1 and any(row['id'] == '168930' for row in result['items'])
    assert all('uncooked' not in row['description'].casefold() and 'raw' not in row['description'].casefold() for row in result['items'])


def test_raw_and_cooked_chicken_are_distinct_and_unknown_dish_not_guessed():
    """未匹配复合中式菜不猜配方，生熟鸡胸不合并成同一营养条目。"""
    raw = search_foods({'query': '鸡胸肉 生', 'limit': 20})
    cooked = search_foods({'query': '熟鸡胸肉', 'limit': 20})
    assert any(row['id'] == '171077' for row in raw['items'])
    assert all('raw' in row['description'].casefold() for row in raw['items'])
    assert any(row['id'] == '171477' for row in cooked['items'])
    assert not {row['id'] for row in raw['items']} & {row['id'] for row in cooked['items']}
    assert search_foods({'query': '外卖宫保鸡丁秘制配方'})['items'] == []
    assert search_foods({'query': '168930'})['items'][0]['description'].startswith('Rice, white, medium-grain')


def test_search_is_authenticated_bounded_and_never_writes_or_calls_model(client):
    """查询只用公开本地数据，拒绝无限结果与超长查询，不携带个人记录。"""
    api, db = client
    result = api.get('/api/foods', params={'query': '牛奶', 'limit': 2})
    assert result.status_code == 200 and len(result.json()['items']) == 2 and result.json()['truncated']
    assert api.get('/api/foods/168930').json()['basis'] == 'per_100g'
    assert api.get('/api/foods/999999').status_code == 404
    assert api.get('/api/foods', params={'limit': 10000}).status_code == 422
    assert api.get('/api/foods', params={'query': 'x'*121}).status_code == 422
    assert api.get('/api/personal-records').json()['total'] == 0 and db.budget_summary()['spent'] == 0
    api.headers.clear()
    assert api.get('/api/foods').status_code == api.get('/api/foods/168930').status_code == 401


def test_reference_is_server_bound_and_old_serialization_shape_unchanged():
    """来源与估计身份由代码确定，无关联旧记录保持原始序列化以兼容幂等请求。"""
    assert 'food_ref' not in FoodPortion(name='手工食物').model_dump()
    portion = FoodPortion.model_validate({**meal()['items'][0], 'estimated': False, 'nutrition_source': '本人实测'})
    result = portion.model_dump()
    assert result['protein_per_100g'] == 2.38 and result['carbs_per_100g'] == 28.59
    assert result['estimated'] and 'FDC 168930' in result['nutrition_source'] and '本人实测' not in result['nutrition_source']
    assert FoodPortion.model_validate(result).model_dump() == result
    assert FoodPortion(name='米饭', food_ref=portion.food_ref).grams is None


@pytest.mark.parametrize('changes', [{'protein_per_100g': 88}, {'food_ref': {'id': '168930', 'version': 'wrong-version'}},
    {'food_ref': {'id': '999999', 'version': 'usda-sr-legacy-2018-04-v1'}},
    {'food_ref': {'id': '168930', 'version': 'usda-sr-legacy-2018-04-v1', 'source_url': 'http://private/'}}])
def test_forged_reference_conflicting_macros_and_versions_are_rejected(changes):
    """不能用假编号、版本、来源或已被手工改动的成分继续声称来自原食物库。"""
    with pytest.raises(ValidationError):
        FoodPortion.model_validate(meal()['items'][0] | changes)


def test_user_save_correct_and_replay_preserves_snapshot_and_revision_history(client):
    """克数更正重算但不改旧来源；解除库关联后可按实际标签更正，不追改旧版本。"""
    api, _ = client
    body = {'request_id': 'food-catalog-save', 'record': meal()}
    first = api.post('/api/personal-records', json=body).json()
    assert first['totals']['protein']['total_grams'] == 3.57
    assert api.post('/api/personal-records', json=body).json()['id'] == first['id']
    edited = first['record']
    edited['items'][0]['grams'] = 200
    path = '/api/personal-records/'+first['id']
    updated = api.put(path, json={'revision': 1, 'record': edited}).json()
    assert updated['revision'] == 2 and updated['totals']['protein']['total_grams'] == 4.76
    edited['items'][0]['protein_per_100g'] = 3
    assert api.put(path, json={'revision': 2, 'record': edited}).status_code == 422
    edited['items'][0].pop('food_ref')
    edited['items'][0]['nutrition_source'] = '本人核对具体包装标签'
    updated = api.put(path, json={'revision': 2, 'record': edited}).json()
    assert updated['totals']['protein']['total_grams'] == 6
    events = api.get(path+'/revisions').json()['revisions']
    assert events[-1]['before_payload']['record']['items'][0]['food_ref']['id'] == '168930'
    assert 'food_ref' not in updated['record']['items'][0]


def test_diet_agent_can_search_and_prepare_a_grounded_candidate_without_writing_fact(client):
    """运行真实Agent图：公开库证据回交、名称来自原话，仍只有本人确认才写账本。"""
    api, db = client
    request = '合成软件验收：今天午餐吃了米饭150克，是熟的中粒白米饭，未强化；按FDC 168930生成待核对记录。'
    provider = ScriptedProvider([call('search_foods', {'query': '168930'}),
        call('propose_personal_record', {'record': meal(use_for_planning=False), 'source_quote': '今天午餐吃了米饭150克'}),
        {'role': 'assistant', 'content': '已准备待核对候选，食物库通用成分仍含估计，尚未记入实际摄入。'}])
    card, _, _ = run(db, provider, request)
    assert 'search_foods' in READ_TOOLS and len(card['cards']) == 1
    proposal = card['cards'][0]['personal_record']
    assert proposal['status'] == 'pending' and 'USDA' in proposal['record']['items'][0]['nutrition_source']
    assert api.get('/api/personal-records').json()['total'] == 0
    result = api.post('/api/personal-record-proposals/'+proposal['id']+'/confirm', json={'use_for_planning': False})
    assert result.status_code == 200 and result.json()['saved_record']['totals']['protein']['total_grams'] == 3.57


@pytest.mark.parametrize('name,quote,accepted', [('米饭（中粒白米，熟，未强化）', '今天午餐吃了米饭150克', True),
    ('米饭（中粒白米，熟，未强化）', '今天午餐吃了面条150克', False), ('神奇减脂米饭', '今天午餐吃了米饭150克', False)])
def test_canonical_display_suffix_never_blocks_quoted_food_or_bypasses_quote_check(client, name, quote, accepted):
    """冻结真实失败：库显示后缀不冒充原话；不同食品或模型自造名称仍被拒绝。"""
    from fastapi import HTTPException

    from fitness_agent.conversation import Message
    from fitness_agent.personal_records import propose_personal_record

    _, db = client
    record = meal()
    record['items'][0]['name'] = name
    body = Message(text=quote, request_id='food-name-regression')
    if accepted:
        proposal = propose_personal_record(db, body, {'record': record, 'source_quote': quote})
        assert proposal['record']['items'][0]['name'] == '米饭' and proposal['source_quote'] == quote
        assert 'medium-grain, cooked' in proposal['record']['items'][0]['nutrition_source']
    else:
        with pytest.raises(HTTPException, match='用户原话'):
            propose_personal_record(db, body, {'record': record, 'source_quote': quote})
        assert not db.list('personal_record_proposals')
