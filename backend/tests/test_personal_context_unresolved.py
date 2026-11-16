"""截图导入后的身份缺失不能被误读为没有历史，也不能当作已核实相同器械。"""
from copy import deepcopy

import pytest
from test_personal_training import actual_history
from test_training_screenshots import analyzed, confirm
from test_training_screenshots import setup as screenshot_setup

from fitness_agent.conversation import Message
from fitness_agent.personal_training import get_context, propose, read_proposal

setup = screenshot_setup


def test_screenshot_history_remains_visible_when_variant_and_equipment_unknown(setup):
    """用户按具体动作身份提问时，显示同名但身份待核对的外部组。"""
    db, client, _, _, _ = setup
    source = analyzed(client)
    assert confirm(client, source["preview"]).status_code == 200
    body = Message(text="根据我的截图记录安排下一次截图深蹲，高杠、杠铃。", request_id="unresolved-context-01")
    context = get_context(db, body, {"exercises": [{"name": "截图深蹲", "variant": "高杠", "equipment": "杠铃"}]})
    item = context["history"][0]
    assert item["recorded_sets"] == 0
    assert item["unresolved_recorded_sets"] == 2
    assert len(item["unresolved_actuals"]) == 2
    assert all(row["variant"] is None and row["equipment"] is None and row["weight_basis"] is None for row in item["unresolved_actuals"])


def test_hidden_unresolved_source_change_expires_proposal_without_changing_visible_rows(setup):
    """未展示的同名未知组也参与依据，不能漏掉更正而继续采用旧建议。"""
    db, client, _, observation, _ = setup
    observation["items"] = [deepcopy(observation["items"][0]) for _ in range(8)]
    source = analyzed(client)
    assert confirm(client, source["preview"]).json()["imported_sets"] == 8
    body = Message(text="我决定新建截图深蹲，高杠杠铃，两组八次，含杆总重20kg，休息60秒。先核对截图，不声称历史器械已确认。",
        request_id="unresolved-proposal-01")
    selector = {"name": "截图深蹲", "variant": "高杠", "equipment": "杠铃"}
    query = {"exercises": [selector]}
    before = get_context(db, body, query)
    item = before["history"][0]
    assert item["unresolved_recorded_sets"] == 8 and item["unresolved_omitted"] == 5
    assert len(item["unresolved_actuals"]) == 3 and item["recent_actuals"] == []
    candidate = propose(db, body, {"plan": {"title": "本人指定的合成候选", "items": [{**selector, "sets": 2,
        "reps": 8, "weight_kg": 20, "weight_basis": "total_including_bar", "rest_seconds": 60}]},
        "start_date": before["query"]["start_date"], "end_date": before["query"]["end_date"],
        "context_version": before["context_version"], "source_quote": body.text, "reason": "按本人指定参数准备，未知历史不视为相同器械",
        "fallback": "出现不适停止，核对后再调整。"})
    visible = {row["id"] for row in item["unresolved_actuals"]}
    hidden = next(row for row in db.list("external_sets") if row["id"] not in visible)
    response = client.patch(f"/api/external-records/{hidden['id']}", json={"row_id": hidden["id"], "revision": 1,
        "reps": 7, "reason": "本人更正一组实际次数"})
    assert response.status_code == 200, response.text
    after = get_context(db, body, query)
    assert after["history"] == before["history"] and after["context_version"] != before["context_version"]
    assert read_proposal(db, body, {"id": candidate["id"]})["status"] == "expired"
    assert client.post(f"/api/personal-training/proposals/{candidate['id']}/adopt").status_code == 409


@pytest.mark.parametrize("query,expected", [
    ({"name": "徒手深蹲", "variant": "标准", "equipment": "自身体重"}, (8, 0)),
    ({"name": "徒手深蹲", "variant": "其他变式", "equipment": "自身体重"}, (0, 0)),
    ({"name": "徒手深蹲"}, (8, 0)),
])
def test_known_mismatches_do_not_become_unresolved_and_exact_matches_do_not_double_count(setup, query, expected):
    """已有明确身份的相反记录不能混成待核对，也不能在两类重复计数。"""
    db, _, _, _, _ = setup
    actual_history(db)
    body = Message(text="核对动作历史", request_id="identity-query-test")
    item = get_context(db, body, {"exercises": [query]})["history"][0]
    assert (item["recorded_sets"], item["unresolved_recorded_sets"]) == expected
    assert item["unresolved_actuals"] == []
    assert '0不代表其他身份或相近名称无记录' in item['notice']
    assert len(db.list('sets')) == 8


@pytest.mark.parametrize('dates,expected', [
    ({}, 365),
    ({'start_date': '2024-02-28', 'end_date': '2024-03-01'}, 3),
    ({'start_date': '2025-12-31', 'end_date': '2026-01-01'}, 2),
    ({'start_date': '2024-02-29', 'end_date': '2024-02-29'}, 1),
])
def test_context_exposes_inclusive_window_days_without_changing_query(setup, dates, expected):
    """服务端覆盖天数包含两端，跨闰日/年界仍正确，查询不混入派生字段。"""
    db, _, _, _, _ = setup
    body = Message(text='核对历史窗口', request_id='window-days-test')
    context = get_context(db, body, {'exercises': [{'name': '徒手深蹲'}], **dates})
    assert context['window_days'] == expected
    assert set(context['query']) == {'exercises', 'start_date', 'end_date'}
    assert all(context['query'][key] == value for key, value in dates.items())
