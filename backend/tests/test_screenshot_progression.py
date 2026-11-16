"""合成截图到下一次负荷的完整接口链；受控读图不证明真实截图准确率。"""
import struct
import zlib
from datetime import timedelta

import pytest
from test_personal_intakes import png
from test_training_progression import candidate, ready, review
from test_training_screenshots import confirm
from test_training_screenshots import setup as screenshot_setup

from fitness_agent.conversation import Message
from fitness_agent.personal_training import get_context, propose
from fitness_agent.training_analytics import shanghai_today

setup = screenshot_setup


def dated_image(day):
    """PNG占位图用日期元数据区分两份合成来源；读图内容由隔离Provider明确提供。"""
    data = b'date\0' + day.encode()
    chunk = b'tEXt' + data
    return png()[:-12] + struct.pack('>I', len(data)) + chunk + struct.pack('>I', zlib.crc32(chunk)) + png()[-12:]


def prepare_next(client, db, observation, *, zero_added=False):
    """截图到候选走本人接口；零额外量另需本人确认口径及绝对步长，固有阻力不补填。"""
    assert not db.list('plans') and not db.list('external_sets')
    weight, basis = (0, 'added_load') if zero_added else (80, 'total_including_bar')
    for number, age in enumerate((2, 6)):
        day = (shanghai_today() - timedelta(days=age)).isoformat()
        for row in observation['items']:
            row.update(exercise='杠铃深蹲', weight=str(weight), reps='12', date=day,
                       observed_text=f'合成已完成记录：杠铃深蹲{weight}kg12次')
        uploaded = client.post('/api/personal-intakes', data={'purpose': 'training', 'event_date': day,
            'request_id': f'screenshot-progression-{number}'}, files={'file': ('training.png', dated_image(day))})
        assert uploaded.status_code == 200, uploaded.text
        source = client.post(f"/api/personal-intakes/{uploaded.json()['id']}/analyze").json()
        assert source['status'] == 'review'
        assert len(db.list('external_sets')) == number * 2
        edits = {'edits': [{'row_id': row['row_id'], 'weight_basis': basis} for row in source['preview']['rows']]} if zero_added else {}
        assert confirm(client, source['preview'], **edits).json()['imported_sets'] == 2
    selector = {'name': '杠铃深蹲', 'variant': '高杠', 'equipment': '杠铃'}
    body = Message(text=f"我确认现在准备高杠杠铃深蹲，先建个人草稿，两组8次，{'额外负重' if zero_added else '含杆总重'}{weight}kg，休息60秒；历史身份仍需单独核对。",
        request_id='screenshot-personal-draft')
    context = get_context(db, body, {'exercises': [selector]})
    assert context['history'][0]['recorded_sets'] == 0 and context['history'][0]['unresolved_recorded_sets'] == 4
    proposal = propose(db, body, {'plan': {'title': '合成截图后下一次深蹲', 'items': [{**selector,
        'sets': 2, 'reps': 8, 'weight_kg': weight, 'weight_basis': basis, 'rest_seconds': 60}]},
        'start_date': context['query']['start_date'], 'end_date': context['query']['end_date'],
        'context_version': context['context_version'], 'source_quote': body.text, 'reason': '按本人指定建立待核对草稿',
        'fallback': '出现不适或动作失控时停止，核对后再调整。'})
    assert not db.list('plans') and not db.list('sheets')
    adopted = client.post(f"/api/personal-training/proposals/{proposal['id']}/adopt")
    assert adopted.status_code == 200, adopted.text
    sheet = db.get('sheets', adopted.json()['sheet_id'])
    extra_rule = {'absolute_added_load': True, 'load_inventory': {'equipment_key': '同一深蹲架和杠铃',
        'weight_basis': 'added_load', 'weights_kg': [0, 2.5]}} if zero_added else {}
    policy = client.put(f"/api/sheets/{sheet['id']}/progression/personal-1", json={'revision': 0,
        'origin': 'external', 'rep_min': 8, 'rep_max': 12, 'increment_kg': 2.5,
        'minimum_rir': 2, 'qualifying_sessions': 2, 'max_age_days': 30, **extra_rule})
    assert policy.status_code == 200, policy.text
    ready(client)
    report = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert report['status'] == 'needs_input' and len(report['items'][0]['sources']) == 2
    for source in report['items'][0]['sources']:
        assert all(row['kind'] == 'unknown' and row['weight_basis'] == (basis if zero_added else None) for row in source['records'])
        checked = review(client, sheet, source, item_id='personal-1', weight_basis=basis)
        assert checked.status_code == 200, checked.text
    report = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert report['status'] == 'ready' and report['items'][0]['decision'] == 'increase_weight'
    assert {(row['weight_kg'], row['reps']) for row in report['items'][0]['next_targets']} == {(weight + 2.5, 8)}
    pending = candidate(client, sheet, report)
    assert pending.status_code == 200, pending.text
    assert len(db.list('external_sets')) == 4 and not db.list('sets') and not db.list('sessions')
    assert all(row['weight_kg'] == weight and row['kind'] == 'unknown' for row in db.list('external_sets'))
    return sheet, pending.json()


def test_owner_confirmed_zero_added_screenshot_can_prepare_next_extra_load(setup):
    """两次合成截图零挂片经本人逐项核对后提出2.5kg额外量，未确认前不改实际组。"""
    from fitness_agent.training_progression import ADDED_LOAD_NOTICE

    db, client, _, observation, _ = setup
    _, pending = prepare_next(client, db, observation, zero_added=True)
    assert ADDED_LOAD_NOTICE in pending['fallback']
    assert {row['weight_kg'] for row in db.list('external_sets')} == {0}
    assert {row['weight_basis'] for row in db.list('external_sets')} == {'added_load'}
    assert not db.list('sessions') and not db.list('sets')


def test_screenshot_to_personal_draft_review_next_load_adopt_and_start(setup):
    """本人明确核对后生成82.5kg目标；采用、就绪、开始均不伪造实际组。"""
    db, client, _, observation, _ = setup
    sheet, pending = prepare_next(client, db, observation)
    adopted = client.post(f"/api/proposals/{pending['id']}/confirm", json={'revision': pending['revision']})
    assert adopted.status_code == 200, adopted.text
    sheet = adopted.json()
    assert client.post(f"/api/sheets/{sheet['id']}/ready", json={'revision': sheet['revision']}).status_code == 200
    response = client.post(f"/api/sheets/{sheet['id']}/start", json={'revision': sheet['revision']})
    assert response.status_code == 200, response.text
    assert response.json()['setup'][0]['set_targets'][0]['weight_kg'] == 82.5
    assert len(db.list('external_sets')) == 4 and not db.list('sets')


@pytest.mark.parametrize('phase', ['adopt', 'ready', 'start'])
def test_source_correction_blocks_each_later_gate(setup, phase):
    """截图实际组更正后，未采用、已采用未就绪、已就绪三个阶段都不能沿用旧依据。"""
    db, client, _, observation, _ = setup
    sheet, pending = prepare_next(client, db, observation)
    if phase != 'adopt':
        response = client.post(f"/api/proposals/{pending['id']}/confirm", json={'revision': pending['revision']})
        assert response.status_code == 200, response.text
        sheet = response.json()
    if phase == 'start':
        assert client.post(f"/api/sheets/{sheet['id']}/ready", json={'revision': sheet['revision']}).status_code == 200
    source = db.list('external_sets')[0]
    response = client.patch(f"/api/external-records/{source['id']}", json={'row_id': source['id'], 'revision': 1,
        'weight': 70, 'reason': '本人重新对照截图更正'})
    assert response.status_code == 200, response.text
    if phase == 'adopt':
        response = client.post(f"/api/proposals/{pending['id']}/confirm", json={'revision': pending['revision']})
    else:
        response = client.post(f"/api/sheets/{sheet['id']}/{phase}", json={'revision': sheet['revision']})
    assert response.status_code == 409, response.text
    assert not db.list('sets') and not db.list('sessions') and len(db.list('external_sets')) == 4


def test_progression_review_cannot_reinterpret_explicit_record_weight_basis(setup):
    """本人曾确认额外负重后，后续核对不能把同一数字当含杆总重使用。"""
    db, client, _, observation, _ = setup
    sheet, _ = prepare_next(client, db, observation)
    latest = client.get(f"/api/sheets/{sheet['id']}/next-training").json()['items'][0]['sources'][0]
    row = db.get('external_sets', latest['records'][0]['id'])
    response = client.patch(f"/api/external-records/{row['id']}", json={'row_id': row['id'], 'revision': 1,
        'weight_basis': 'added_load', 'reason': '本人明确该行记录为额外负重'})
    assert response.status_code == 200, response.text
    report = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    source = next(source for source in report['items'][0]['sources'] if any(r['id'] == row['id'] for r in source['records']))
    assert review(client, sheet, source, item_id='personal-1', weight_basis='total_including_bar').status_code == 200
    report = client.get(f"/api/sheets/{sheet['id']}/next-training").json()
    assert report['status'] == 'needs_input'
    assert '重量口径与本次核对不同' in ' '.join(report['items'][0]['sources'][0]['eligibility_gaps'] + report['items'][0]['sources'][1]['eligibility_gaps'])
