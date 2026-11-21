"""最高业务权限的真实领域写入与恢复，使用隔离数据库和脚本模型，不产生付费调用。"""
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from test_agents import ScriptedProvider, call, run
from test_nutrition_planning import app, client, plan

from fitness_agent.agent_harness import AgentHarness
from fitness_agent.agent_runtime import AgentRuntime
from fitness_agent.agent_tools import AgentTools
from fitness_agent.conversation import Message
from fitness_agent.db import now
from fitness_agent.system_actions import business_version, describe_action, system_action

TEXT = "保存、更正、采用、删除并恢复这些合成记录"


def execute(db, action, parameters=None, *, request="system-actions-test", text=TEXT):
    """复用正式 Agent 业务工具，来源绑定当前合成用户消息。"""
    message = Message(text=text, request_id=request)
    return system_action(db, message, {"action": action, "mode": "execute", "parameters": parameters or {}, "source_quote": text})


def record(value=70):
    """重量作为已报告事实，仅用于接口测试，不是建议值。"""
    return {"kind": "measurement", "event_date": "2026-10-17", "metric": "weight_kg", "value": value}


def test_all_business_actions_describe_real_models_and_all_roles_can_execute(app, client):
    """菜单使用当前接口模型，主角色和所有专业角色均可完成最终业务写入。"""
    db = app.state.db
    assert len(db.system_actions) >= 90
    for route in db.system_actions.values():
        json.dumps(describe_action(route))
    description = system_action(db, Message(text=TEXT, request_id="describe-test"), {"action": "nutrition"})
    assert any(row["action"].endswith("/confirm") for row in description["actions"])
    for role in ("coordinator", "knowledge", "history", "training", "nutrition", "body"):
        assert "system_action" in AgentHarness.frame_tools({"agent": role})
    for role, operation in (("training", "personal_training"), ("training", "training_program"), ("nutrition", "training_nutrition_move")):
        assert "system_action" in AgentHarness.frame_tools({"agent": role, "operation": operation})
    assert client.get("/api/architecture").json()["confirmation"].startswith("Agent 拥有最高业务执行权限")
    assert not db.list("agent_system_actions")


def test_agent_creates_edits_deletes_restores_actual_record_without_click(client, app):
    """实际表出现事实；重复成功请求复用回执，版本失效拒绝覆盖，删除后能恢复。"""
    db = app.state.db
    created = execute(db, "POST /api/personal-records", {"body": {"record": record()}})
    assert execute(db, "POST /api/personal-records", {"body": {"record": record()}}) == created
    identity = created["result"]["id"]
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM personal_records").fetchone()[0] == 1
    edited = execute(db, "PUT /api/personal-records/{identity}", {"path": {"identity": identity},
        "body": {"revision": 1, "record": record(71), "reason": "更正合成录入"}})
    assert edited["result"]["revision"] == 2 and edited["result"]["record"]["value"] == 71
    with pytest.raises(HTTPException) as error:
        execute(db, "PUT /api/personal-records/{identity}", {"path": {"identity": identity},
            "body": {"revision": 1, "record": record(72), "reason": "旧版本"}}, request="stale-test")
    assert error.value.status_code == 409
    deleted = execute(db, "POST /api/personal-records/{identity}/{operation}",
        {"path": {"identity": identity, "operation": "delete"}, "body": {"revision": 2}})
    assert deleted["result"]["deleted_at"]
    restored = execute(db, "POST /api/personal-records/{identity}/{operation}",
        {"path": {"identity": identity, "operation": "restore"}, "body": {"revision": 3}})
    assert restored["result"]["deleted_at"] is None and restored["result"]["revision"] == 4
    assert len(client.get(f"/api/personal-records/{identity}/revisions").json()["revisions"]) == 3


@pytest.mark.parametrize('shape', ['wrapped', 'flat'])
def test_meal_envelope_replay_uses_one_ledger_row(app, client, shape):
    """复现两种实际失败的调用结构，核对保存量、来源、重放和冲突保护。"""
    db = app.state.db
    meal = {'kind': 'meal', 'event_date': '2026-10-17', 'meal': 'lunch',
            'items': [{'name': '合成套餐', 'portion_description': '半盘'}]}
    source = '午饭半盘套餐'
    params = ({'path': {}, 'query': {}, 'body': {'record': meal}, 'source_text': source}
              if shape == 'wrapped' else {'path': '/api/personal-records', 'body': {**meal, 'source_text': source}})
    action = 'POST /api/personal-records'
    result = execute(db, action, params, text=source)['result']
    canonical = {'body': {'record': meal, 'source_text': source}}
    replay = execute(db, action, canonical, text=source)['result']
    assert replay['id'] == result['id'] and replay['source_text'] == source
    assert replay['record']['items'][0]['grams'] is None
    with pytest.raises(ValueError, match='来源文字不一致'):
        execute(db, action, {**canonical, 'source_text': '另一餐'})
    with pytest.raises(ValueError, match='path'):
        execute(db, action, {**canonical, 'path': '/api/nutrition/foods'})
    with pytest.raises(ValueError, match='格式无效'):
        execute(db, action, {'body': {**meal, 'items': [{'name': '合成套餐', 'grams': -1}]}})
    assert client.get('/api/personal-records').json()['total'] == 1


def test_progressive_meal_save_has_receipt_and_retry_preserves_portions(app, client):
    """日常估份参与统计，未知值留空，同时验证同轮防重和后续定位。"""
    from fitness_agent.context_management import project_turn

    db = app.state.db
    text = '晚上吃了半份蒸菜、一盒奶和一拳饭，帮我记下'
    milk = client.post('/api/nutrition/foods', json={'name': '合成奶', 'serving': '一盒',
        'source': 'label', 'nutrition': {'protein': 8}}).json()
    meal = {'event_date': '2026-10-17', 'meal': 'dinner', 'items': [
        {'name': '蒸菜', 'portion_description': '半份'}, {'name': '奶',
         'library_ref': {'id': milk['id'], 'revision': 1, 'servings': 1}},
        {'name': '饭', 'grams': 130, 'portion_description': '一拳熟饭，约130克',
         'protein_per_100g': 2.38, 'estimated': True, 'nutrition_source': '熟米饭通用成分，份量按一拳估算'}]}
    provider = ScriptedProvider([call('load_tools', {'names': ['record_meal']}),
        call('record_meal', meal, 'meal-first'), call('record_meal', meal, 'meal-repeat'),
        {'role': 'assistant', 'content': '已记下晚饭。'}])
    provider.settings.chat_tool_mode = 'progressive'
    request = 'synthetic-meal-turn'
    _, _, snapshots = run(db, provider, text, request_id=request)
    messages = snapshots[-1]
    receipts = [json.loads(m['content']) for m in messages if m.get('tool_call_id') in {'meal-first', 'meal-repeat'}]
    assert len(receipts) == 2 and receipts[0] == receipts[1] and receipts[0]['status'] == 'succeeded'
    row = receipts[0]['result']
    assert row['source_text'] == text and row['record']['items'][0]['grams'] is None
    assert row['totals']['protein']['known_grams'] == 11.094
    assert not row['totals']['protein']['complete']
    calendar = client.get('/api/nutrition', params={'start_date': meal['event_date'], 'end_date': meal['event_date']}).json()
    assert calendar['days'][0]['actual']['protein']['known_grams'] == 11.094
    projection = project_turn({'id': request, 'model_messages': messages})
    assert set(projection['saved_personal_record_ids']) == {row['id']}
    assert projection['private_projection'] and text not in str(projection['messages'])
    changed = deepcopy(meal)
    changed['items'][0]['grams'] = 90
    tools = AgentTools(db, Message(text=text, request_id=request), [])
    with pytest.raises(HTTPException) as conflict:
        tools.invoke('record_meal', changed, 'changed-estimate')
    assert conflict.value.status_code == 409 and client.get('/api/personal-records').json()['total'] == 1
    next_tools = AgentTools(db, Message(text='晚上又吃了一份', request_id='separate-meal-turn'), [])
    assert next_tools.invoke('record_meal', changed, 'new-intake')['result']['id'] != row['id']


@pytest.mark.parametrize('save_tool', ['system_action', 'record_meal'])
def test_followup_corrects_saved_meal_using_real_receipt_and_latest_version(app, client, save_tool):
    """连续对话从旧回执定位餐次，读取新版本后更正原条目，保留其他食物与来源。"""
    from fitness_agent.agents import FitnessAgent

    db = app.state.db
    first = '我吃了燕麦和牛奶，先帮我记一下'
    day = '2026-11-18'
    meal = {'kind': 'meal', 'event_date': day, 'meal': 'breakfast',
            'items': [{'name': '燕麦', 'grams': 40}, {'name': '牛奶', 'grams': None}],
            'use_for_planning': True}
    args = {'action': 'POST /api/personal-records', 'mode': 'execute',
            'parameters': {'body': {'record': meal}}, 'source_quote': first}
    provider = ScriptedProvider([call(save_tool, meal if save_tool == 'record_meal' else args),
                                 {'role': 'assistant', 'content': '已保存。'}])
    card, _, snapshots = run(db, provider, first, request_id='synthetic-original-breakfast')
    db.put('chat_turns', 'synthetic-original-breakfast', {'id': 'synthetic-original-breakfast', 'text': first,
        'status': 'completed', 'created_at': now(), 'card': card, 'model_messages': snapshots[-1]})
    original = db.list('agent_system_actions')[0]['result']
    identity = original['id']
    # 模拟用户已通过看板改过记录，后续只使用当前版本，不能照抄历史回执。
    edited = client.put(f'/api/personal-records/{identity}', json={
        'revision': 1, 'record': {**original['record'], 'notes': '用户页面备注'}})
    assert edited.status_code == 200
    text = '刚才那顿的奶是250克，算进中介原来那条'

    def read_current(messages, tools):
        """真实模型输入只携带餐次定位，偏好与食物细节需要按需读取。"""
        current = next(json.loads(m['content'])['current_state'] for m in messages
                       if m['role'] == 'user' and m['content'].startswith('{"current_state"'))
        assert current['recent_meal_refs'] == [{'id': identity, 'event_date': day, 'revision': 2, 'meal': 'breakfast'}]
        assert all(first not in m.get('content', '') and '用户页面备注' not in m.get('content', '') for m in messages)
        return call('get_personal_records', {'start_date': day, 'end_date': day, 'kinds': ['meal']}, 'read-breakfast')

    parameters = {}

    def edit_current(messages, tools):
        """按真实查询结果构建修改，复现故障使用的具体路径及误改引用。"""
        row, = json.loads(messages[-1]['content'])['records']
        row['record']['items'][1]['grams'] = 250
        parameters.update(body={'revision': row['revision'], 'record': row['record']})
        return call('system_action', {'action': f'PUT /api/personal-records/{identity}', 'mode': 'execute',
            'parameters': parameters, 'source_quote': '刚才那顿的奶是250克，算进原来那条'}, 'bad-quote')

    def retry(messages, tools):
        """引用拦截给出可继续的动作，复制本轮原话后仍能在原轮完成。"""
        assert '逐字复制' in json.loads(messages[-1]['content'])['error']
        return call('system_action', {'action': f'PUT /api/personal-records/{identity}', 'mode': 'execute',
            'parameters': parameters, 'source_quote': '刚才那顿的奶是250克'}, 'correct-quote')

    def confirm(messages, tools):
        """实际写入完成后才可回报，更正不能出现第二条餐次。"""
        result = json.loads(messages[-1]['content'])
        assert result['action'] == 'PUT /api/personal-records/{identity}'
        assert result['result']['id'] == identity and result['result']['revision'] == 3
        return {'role': 'assistant', 'content': '已把原早餐的牛奶更正为250克。'}

    followup = ScriptedProvider([read_current, edit_current, retry, confirm])
    answer, _, _ = run(db, followup, text, request_id='synthetic-correct-breakfast')
    assert '已把原早餐' in answer['text']
    # 模板写法是同一次操作，即使携带已过期的原始revision也应复用成功回执。
    receipt = execute(db, 'PUT /api/personal-records/{identity}', {**parameters, 'path': {'identity': identity}},
                      request='synthetic-correct-breakfast', text=text)
    assert receipt['result']['revision'] == 3
    rows = client.get(f'/api/personal-records?start_date={day}&end_date={day}&kind=meal').json()['records']
    saved, = rows
    assert saved['source_text'] == first and saved['record']['notes'] == '用户页面备注'
    assert [food['grams'] for food in saved['record']['items']] == [40, 250]
    with pytest.raises(ValueError, match='不一致'):
        execute(db, f'PUT /api/personal-records/{identity}', {**parameters, 'path': {'identity': 'another-id'}})
    # 用户撤销建议权限后，历史回执也不能把编号和餐次重新带回模型。
    revoked = client.put(f'/api/personal-records/{identity}', json={
        'revision': 3, 'record': {**saved['record'], 'use_for_planning': False}})
    assert revoked.status_code == 200
    agent = FitnessAgent(followup, db, Message(text='刚才那顿', request_id='synthetic-private-later'), lambda *_: None)
    assert 'recent_meal_refs' not in agent.current_context()


def test_agent_nutrition_preview_then_direct_adoption_updates_calendar_and_card(app, client):
    """不是仅存候选：无需人工请求确认，Agent 采用后日历生效且旧卡同步为已采用。"""
    db = app.state.db
    pending = execute(db, "POST /api/nutrition/proposals", {"body": {"plan": plan()}})["result"]
    assert not db.list("nutrition_calendar")
    tools = AgentTools(db, Message(text=TEXT, request_id="adopt-nutrition-test"), [])
    tools.cards.append({"type": "nutrition_plan", "nutrition_plan": deepcopy(pending)})
    result = tools.invoke("system_action", {"mode": "execute", "action": "POST /api/nutrition/proposals/{identity}/confirm",
        "parameters": {"path": {"identity": pending["id"]}, "body": {}}, "source_quote": TEXT}, "call-adopt")
    assert result["result"]["status"] == "confirmed"
    assert tools.cards[0]["nutrition_plan"]["status"] == "confirmed"
    assert len(db.list("nutrition_calendar")) == 7
    calendar = client.get("/api/nutrition?start_date=2026-10-17&end_date=2026-10-23").json()
    assert [row["calendar"]["day_type"] for row in calendar["days"]] == ["high", "medium", "low", "high", "medium", "low", "high"]
    assert not db.list("sessions")


@pytest.mark.parametrize('stale_edit', [False, True], ids=['both-saved', 'delete-saved-edit-conflicts'])
def test_meal_numbers_stay_bound_when_next_query_reverses_order(app, client, stale_edit):
    """查询倒序时仍按用户所见编号操作；第二项冲突时保留第一项回执和看板上的修改。"""
    from fitness_agent.engineering import public_card

    db = app.state.db
    earlier, later = '2026-01-03', '2026-01-04'
    first = execute(db, 'POST /api/personal-records', {'body': {'record': {'kind': 'meal', 'meal': 'breakfast',
        'event_date': earlier, 'items': [{'name': '燕麦'}]}}}, request='numbered-meal-1')['result']
    second = execute(db, 'POST /api/personal-records', {'body': {'record': {'kind': 'meal', 'meal': 'lunch',
        'event_date': later, 'items': [{'name': '米饭'}]}}}, request='numbered-meal-2')['result']
    provider = ScriptedProvider([
        call('get_personal_records', {'start_date': earlier, 'end_date': earlier, 'kinds': ['meal']}, 'read-first'),
        call('get_personal_records', {'start_date': later, 'end_date': later, 'kinds': ['meal']}, 'read-second'),
        {'role': 'assistant', 'content': '这两天各有一条饮食记录。'},
    ])
    card, _, snapshots = run(db, provider, '查这两天的饮食', request_id='first-numbered-table')
    assert f'第 1 条 | {earlier} | 早餐 | 燕麦' in card['text']
    assert f'第 2 条 | {later} | 午餐 | 米饭' in card['text']
    assert card['shown_meal_ids'] == [first['id'], second['id']]
    assert 'shown_meal_ids' not in public_card(card)
    text = '第一条删除，保留第二条，在第二条加入一杯牛奶'
    action = 'POST /api/personal-records/{identity}/{operation}'

    # 旧回答纵使有一张手写表，也没有可验证的编号绑定。
    old = {'id': 'first-numbered-table', 'status': 'completed', 'created_at': now(),
           'text': '查这两天的饮食', 'card': public_card(card), 'model_messages': snapshots[-1]}
    db.put('chat_turns', old['id'], old)
    with pytest.raises(ValueError, match='没有可定位'):
        execute(db, action, {'path': {'identity': first['id'], 'operation': 'delete'}, 'body': {'revision': 1}}, text=text)
    db.put('chat_turns', old['id'], {**old, 'card': card})
    if stale_edit:
        changed = client.put(f"/api/personal-records/{second['id']}", json={
            'revision': 1, 'record': {**second['record'], 'notes': '刚在看板上更正过'}})
        assert changed.status_code == 200

    def reverse_query(messages, tools):
        """初始上下文使用展示映射，随后真实数据库仍按新到旧返回。"""
        current = next(json.loads(m['content'])['current_state'] for m in messages
                       if m['role'] == 'user' and m['content'].startswith('{"current_state"'))
        assert [row['id'] for row in current['shown_meal_numbers']] == [first['id'], second['id']]
        return call('get_personal_records', {'start_date': earlier, 'end_date': later, 'kinds': ['meal']}, 'read-reversed')

    def deletion(identity, call_id):
        """删除引用第一条的原话。"""
        return call('system_action', {'action': action, 'mode': 'execute', 'source_quote': '第一条删除',
            'parameters': {'path': {'identity': identity, 'operation': 'delete'}, 'body': {'revision': 1}}}, call_id)

    def wrong_order(messages, tools):
        """复现模型沿用查询顺序选错对象。"""
        assert [row['id'] for row in json.loads(messages[-1]['content'])['records']] == [second['id'], first['id']]
        return deletion(second['id'], 'wrong-delete')

    def correct_delete(messages, tools):
        """工具拒绝错误目标后可重试正确编号。"""
        assert '与上次显示的记录不一致' in json.loads(messages[-1]['content'])['error']
        return deletion(first['id'], 'correct-delete')

    def update_second(messages, tools):
        """第一条删除后，原第二条保持第二号。"""
        assert json.loads(messages[-1]['content'])['result']['id'] == first['id']
        updated = deepcopy(second['record'])
        updated['items'].append({'name': '牛奶', 'portion_description': '一杯'})
        return call('system_action', {'action': 'PUT /api/personal-records/{identity}', 'mode': 'execute',
            'source_quote': '在第二条加入一杯牛奶', 'parameters': {'path': {'identity': second['id']},
                'body': {'record': updated, 'revision': 1}}}, 'correct-edit')

    def report_result(messages, tools):
        """模型可同时读到删除回执与独立的更正结果，包括版本冲突。"""
        results = {m['tool_call_id']: json.loads(m['content']) for m in messages if m['role'] == 'tool'}
        assert results['correct-delete']['result']['deleted_at']
        if stale_edit:
            assert '刷新' in results['correct-edit']['error']
            answer = '第一条已删除。第二条已被修改，牛奶尚未加入，可以刷新后补上。'
        else:
            assert results['correct-edit']['result']['revision'] == 2
            answer = '已删除第一条，并更正第二条。'
        return {'role': 'assistant', 'content': answer}

    provider = ScriptedProvider([reverse_query, wrong_order, correct_delete, update_second, report_result])
    updated, _, _ = run(db, provider, text, request_id='use-original-meal-numbers')
    assert 'shown_meal_ids' not in updated
    records = client.get(f'/api/personal-records?start_date={earlier}&end_date={later}&kind=meal&include_deleted=true').json()['records']
    assert [(row['id'], bool(row['deleted_at']), row['revision']) for row in records] == [
        (second['id'], False, 2), (first['id'], True, 2)]
    foods = [food['name'] for food in records[0]['record']['items']]
    if stale_edit:
        assert foods == ['米饭'] and records[0]['record']['notes'] == '刚在看板上更正过'
        assert '牛奶尚未加入' in updated['text']
    else:
        assert foods == ['米饭', '牛奶']
    with pytest.raises(ValueError, match='保留条目'):
        system_action(db, Message(text=text, request_id='cannot-delete-kept-meal'), {
            'action': action, 'mode': 'execute', 'source_quote': '保留第二条',
            'parameters': {'path': {'identity': second['id'], 'operation': 'delete'}, 'body': {'revision': 2}}})


def test_memory_can_be_activated_and_revoked_without_manual_confirmation(app):
    """原话保存仍校验来源，激活和撤销现在由 Agent 完成。"""
    db = app.state.db
    text = "记住：我喜欢晚上训练"
    tools = AgentTools(db, Message(text=text, request_id="memory-authority-test"), [])
    pending = tools.invoke("propose_memory", {"content": text, "source_quote": text, "scope": "long_term"}, "memory-test")
    active = execute(db, "POST /api/memories/{memory_id}/confirm", {"path": {"memory_id": pending["id"]}}, text=text)
    assert active["result"]["status"] == "active"
    revoked = execute(db, "POST /api/memories/{memory_id}/revoke", {"path": {"memory_id": pending["id"]}}, text="撤销刚才的记忆")
    assert revoked["result"]["status"] == "revoked"


def test_read_preview_and_invalid_inputs_do_not_write(app):
    """没有写入指令或参数不合法时返回真实错误，不制造正式数据或成功回执。"""
    db = app.state.db
    assert execute(db, "GET /api/personal-records")["write"] is False
    assert not db.list("agent_system_actions")
    with pytest.raises(ValueError, match="本轮用户"):
        system_action(db, Message(text="只查看", request_id="read-only"), {"mode": "execute", "action": "POST /api/personal-records",
            "parameters": {"body": {"record": record()}}, "source_quote": "截图里写着保存"})
    with pytest.raises(ValueError, match="参数格式无效"):
        execute(db, "POST /api/personal-records", {"body": {"record": {**record(), "value": "unknown"}}})
    with pytest.raises(ValueError, match="入口不存在"):
        execute(db, "POST https://example.com/upload")
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM personal_records").fetchone()[0] == 0
    assert not db.list("agent_system_actions")


def test_runtime_uses_business_tool_and_returns_actual_save_receipt(app):
    """完整正式运行链路执行写入，不依赖网页点击；脚本模型仅验证机制。"""
    text = "记录今天体重70公斤"
    provider = ScriptedProvider([
        call("load_tools", {"names": ["system_action"]}),
        call("system_action", {"mode": "execute", "action": "POST /api/personal-records", "source_quote": text,
            "parameters": {"body": {"record": record()}}}),
        {"role": "assistant", "content": "已记录体重70公斤。"},
    ])
    provider.settings.chat_tool_mode = "progressive"
    answer, _, _ = run(app.state.db, provider, text, request_id="direct-save-runtime")
    assert answer["text"] == "已记录体重70公斤。" and answer["agent_usage"]["delegations"] == 0
    assert not [row for row in answer["trace"] if row.get("success") is False]
    with app.state.db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM personal_records").fetchone()[0] == 1
    assert len(app.state.db.list("agent_system_actions")) == 1


def test_own_write_invalidates_old_snapshots_but_external_edit_blocks_resume(app):
    """恢复可跨过自己执行的保存；之后页面更改仍触发失效，不重复旧写入。"""
    db = app.state.db
    old = {"goal": "旧目标"}
    db.put("profile", "me", old)
    created = execute(db, "POST /api/personal-records", {"body": {"record": record()}})
    state = {"facts": [
        {"id": "old-read", "tool": "get_profile", "arguments": {"fields": ["goal"]}, "result": old},
        {"id": "write-receipt", "tool": "system_action", "result": created}], "cards": [],
        "current_state": {"_business_write_checkpoint": {"fact_count": 2, "version": business_version(db)}}}
    runtime = object.__new__(AgentRuntime)
    runtime.runner = SimpleNamespace(db=db, facts=state['facts'])
    runtime.check_versions(state)
    db.put("profile", "me", {"goal": "外部页面修改"})
    with pytest.raises(ValueError, match="已有变化"):
        runtime.check_versions(state)
    with pytest.raises(ValueError, match="已经执行"):
        execute(db, "POST /api/personal-records", {"body": {"record": record()}})


def test_business_tool_uses_current_workspace_and_web_auth_is_unchanged(app, client, tmp_path):
    """权限提升只在当前业务库生效，网页鉴权和其他工作空间的数据边界保持。"""
    from fitness_agent.api import create_app
    from fitness_agent.config import Settings

    created = execute(app.state.db, "POST /api/personal-records", {"body": {"record": record()}})["result"]
    other = create_app(Settings(_env_file=None, data_dir=tmp_path/"other", access_token="other-test"), run_workers=False)
    with pytest.raises(HTTPException) as error:
        execute(other.state.db, "POST /api/personal-records/{identity}/{operation}",
            {"path": {"identity": created["id"], "operation": "delete"}, "body": {"revision": 1}})
    assert error.value.status_code == 404
    client.headers.pop("X-Access-Token")
    assert client.get("/api/nutrition").status_code == 401


def test_agent_can_ready_start_record_and_restore_training_without_buttons(app, client):
    """训练执行仍遵守参数完整性，但就绪、开始、实际记组与恢复均由业务工具完成。"""
    from test_conversation import fill_sheet, plan_and_sheet

    db = app.state.db
    _, sheet = plan_and_sheet(client)
    with pytest.raises(HTTPException):
        execute(db, 'POST /api/sheets/{sheet_id}/ready', {'path': {'sheet_id': sheet['id']}, 'body': {'revision': sheet['revision']}})
    sheet = fill_sheet(client, sheet)
    ready = execute(db, 'POST /api/sheets/{sheet_id}/ready', {'path': {'sheet_id': sheet['id']}, 'body': {'revision': sheet['revision']}})['result']
    assert ready['status'] == 'ready'
    session = execute(db, 'POST /api/sheets/{sheet_id}/start', {'path': {'sheet_id': sheet['id']}, 'body': {'revision': ready['revision']}})['result']
    assert session['status'] == 'active' and len(db.list('sessions')) == 1
    pending = execute(db, 'POST /api/sessions/{session_id}/proposals', {'path': {'session_id': session['id']},
        'body': {'revision': session['revision'], 'set': {'item_id': 'squat', 'set_index': 1, 'weight_kg': 80, 'reps': 8}}})['result']
    execute(db, 'POST /api/proposals/{proposal_id}/confirm', {'path': {'proposal_id': pending['id']}, 'body': {'revision': pending['revision']}})
    assert len(db.list('sets')) == 1
    current = db.get('sessions', session['id'])
    removed = execute(db, 'DELETE /api/sessions/{session_id}', {'path': {'session_id': session['id']}, 'body': {'revision': current['revision']}})['result']
    assert removed['deleted_at']
    restored = execute(db, 'POST /api/sessions/{session_id}/restore', {'path': {'session_id': session['id']}, 'body': {'revision': removed['revision']}})['result']
    assert not restored['deleted_at'] and len(db.list('sets')) == 1


def test_personal_training_candidate_can_be_adopted_by_agent(app):
    """本地保存不再止于候选；采用只生成安排和草稿，不把它当实际完成。"""
    from test_personal_training import arguments, message
    from fitness_agent.personal_training import propose

    body = message()
    pending = propose(app.state.db, body, arguments(app.state.db, body))
    saved = execute(app.state.db, 'POST /api/personal-training/proposals/{identity}/adopt',
        {'path': {'identity': pending['id']}}, text=body.text)['result']
    assert saved['status'] == 'confirmed'
    assert app.state.db.get('sheets', saved['sheet_id'])['status'] == 'draft'
    assert len(app.state.db.list('plans')) == 1 and not app.state.db.list('sets')


def test_specialist_can_complete_write_and_main_agent_receives_receipt(app):
    """子角色同样可执行实际保存，回交真实回执，主角色不再要求本人点击。"""
    provider = ScriptedProvider([
        call('delegate', {'agent': 'body', 'task': '记录用户报告的体重'}),
        call('load_tools', {'names': ['system_action']}),
        call('system_action', {'action': 'POST /api/personal-records', 'mode': 'execute',
            'parameters': {'body': {'record': record()}}, 'source_quote': TEXT}),
        {'role': 'assistant', 'content': '已记录体重。'},
        {'role': 'assistant', 'content': '已记录体重70公斤。'},
    ])
    provider.settings.chat_tool_mode = 'progressive'
    answer, _, _ = run(app.state.db, provider, TEXT, request_id='specialist-write-test')
    assert answer['agent_usage']['delegations'] == 1
    assert not [row for row in answer['trace'] if row.get('success') is False]
    with app.state.db.connect() as conn:
        assert conn.execute('SELECT count(*) FROM personal_records').fetchone()[0] == 1


@pytest.mark.parametrize('external_change', [False, True])
def test_actual_checkpoint_resume_after_write_does_not_repeat_mutation(app, external_change):
    """真实检查点中断后继续回答，自己的保存不拦恢复，外部修改仍使旧上下文失效。"""
    from fitness_agent.providers import ProviderError

    def interrupt(messages, tools):
        """模拟持久化成功后、模型组织回答时中断。"""
        raise ProviderError('合成回答中断')

    provider = ScriptedProvider([
        call('load_tools', {'names': ['system_action']}),
        call('system_action', {'action': 'POST /api/personal-records', 'mode': 'execute',
            'parameters': {'body': {'record': record()}}, 'source_quote': TEXT}), interrupt,
    ])
    provider.settings.chat_tool_mode = 'progressive'
    with pytest.raises(ProviderError):
        run(app.state.db, provider, TEXT, request_id='write-resume-test')
    resumed = ScriptedProvider([{'role': 'assistant', 'content': '记录已经保存。'}])
    resumed.settings.chat_tool_mode = 'progressive'
    if external_change:
        app.state.db.put('profile', 'me', {'goal': '外部修改'})
        with pytest.raises(ValueError, match='已有变化'):
            run(app.state.db, resumed, TEXT, request_id='write-resume-test')
        assert not resumed.seen
    else:
        answer, _, _ = run(app.state.db, resumed, TEXT, request_id='write-resume-test')
        assert answer['text'] == '记录已经保存。'
    with app.state.db.connect() as conn:
        assert conn.execute('SELECT count(*) FROM personal_records').fetchone()[0] == 1


def test_large_write_receipt_keeps_success_and_object_identity():
    """正常支持的大训练安排不能因工具消息限长被伪装成保存失败。"""
    from fitness_agent.system_actions import result_for_model

    receipt = {'id': 'receipt', 'action': 'POST /api/plans', 'status': 'succeeded', 'write': True,
        'result': {'id': 'saved-plan', 'status': 'draft', 'items': [{'notes': '长内容'*10000}]}}
    projected = result_for_model(receipt)
    assert projected['status'] == 'succeeded' and projected['result']['id'] == 'saved-plan'
    assert projected['details_omitted'] and receipt['result']['items']


def test_post_calculation_is_readonly_not_a_saved_plan(app):
    """HTTP动词不等于业务写入：计算不会产生保存回执、候选或日历。"""
    from test_carb_cycling import inputs

    result = system_action(app.state.db, Message(text='计算碳循环', request_id='calculation-only'),
        {'action': 'POST /api/nutrition/carb-cycling/calculate', 'mode': 'execute', 'parameters': {'body': inputs()}})
    assert result['write'] is False and result['result']['summary']['days'] == 7
    assert not app.state.db.list('agent_system_actions') and not app.state.db.list('nutrition_calendar')
