"""训练截图的完整场次去重、单份回执、排除原因与历史更正一致性。"""
from copy import deepcopy

from test_chat_attachments import approved, training_reading, upload
from test_chat_attachments import setup as attachment_setup
from test_personal_intakes import png

from fitness_agent.chat_record_identity import screenshot_signature
from fitness_agent.chat_record_receipts import receipt_content
from fitness_agent.chat_training_records import with_record_receipt
from fitness_agent.drop_sets import set_volume

setup = attachment_setup


def test_drop_stages_attach_by_column_and_count_only_the_parent(setup):
    """跨列识别顺序不决定主组；歧义阶段不变成独立组，已知负荷逐段相加。"""
    app, client, _, _, perception, _ = setup
    reading = training_reading()
    template = reading["training"]["items"][0]
    reading["training"]["items"] = [
        {**template, "set_label": label, "parent_set_label": parent, "weight": weight, "reps": reps}
        for label, parent, weight, reps in (
            ("1", None, "5", "10"), ("2", None, "7.5", "8"),
            ("d1", "1", "2.5", "12"), ("d1", "2", "5", "10"), ("d2", "2", "2.5", "12"),
            ("d1", None, "2.5", "12"),
        )
    ]
    perception.reading, perception.record = reading, True
    source = upload(client).json()
    body = approved(client, source, text="记录一下")
    assert client.post("/api/chat", json=body).status_code == 200
    rows = app.state.db.list("external_sets")
    assert sorted((row["weight_kg"], len(row["drop_stages"]), set_volume(row)) for row in rows) == [
        (5, 1, 80), (7.5, 2, 140),
    ]
    turn = app.state.db.get("chat_turns", body["request_id"])
    assert turn["attachment_record_result"]["excluded_items"] == 1
    board = client.get("/api/training-board?anchor=2026-10-14").json()
    assert board["summary"]["recorded_sets"] == 2
    assert board["summary"]["volume_kg_reps"] == 220
    public = client.get("/api/chat?thread_id=legacy").json()[-1]["card"]["cards"][0]["record_receipt"]
    assert public["total_sets"] == 2
    assert any("7.5 kg × 8 次 → 5 kg × 10 次 → 2.5 kg × 12 次" in row["drop_description"]
               for row in public["records"])


def test_reupload_as_different_file_reuses_saved_sets_and_preserves_equal_sets(setup):
    """用另一个文件重传同一场训练，聊天明细、实际组和看板必须一致。"""
    app, client, _, _, perception, _ = setup
    perception.reading, perception.record = training_reading(), True
    first = upload(client).json()
    body = approved(client, first, text='记录一下')
    client.post('/api/chat', json=body)
    original = deepcopy(app.state.db.list('external_sets'))
    second = upload(client, content=png()+b'different-file', request='upload-another-file').json()
    assert second['id'] != first['id']
    again = approved(client, second, text='记下这张', request='record-another-file')
    client.post('/api/chat', json=again)
    receipt = app.state.db.get('chat_turns', again['request_id'])['attachment_record_result']
    assert receipt['imported_sets'] == 0 and receipt['skipped_sets'] == 4
    assert set(receipt['record_ids']) == {row['id'] for row in original}
    assert app.state.db.list('external_sets') == original
    assert sum(row['weight'] == 20 for row in original) == 2
    public = client.get('/api/chat?thread_id=legacy').json()[-1]['card']
    assert len(public['cards']) == 1
    view = public['cards'][0]['record_receipt']
    assert view['total_sets'] == 4 and '没有重复保存' in view['header']
    assert len(view['records']) == sum(row['total_sets'] for row in view['summary']) == 4
    assert view['excluded_count'] == len(view['excluded']) == 2
    assert any('0次' in item['reason'] for item in view['excluded'])
    assert any('计划组' in item['reason'] for item in view['excluded'])
    day = '2026-10-14'
    assert {row['date'] for row in view['records']} == {day}
    response = client.get('/api/training-board', params={'anchor': day})
    assert response.status_code == 200, response.text
    board_day = next(row for row in response.json()['days'] if row['date'] == day)
    exercise, = board_day['exercises']
    assert exercise['exercise'] == view['summary'][0]['exercise'] == '卧推'
    assert board_day['summary']['recorded_sets'] == exercise['recorded_sets'] == view['total_sets']
    assert {(group['weight_kg'], group['reps'], group['count']) for group in exercise['groups']} == {
        (20, 10, 2), (0, 10, 1), (None, 10, 1)}


def test_signature_keeps_session_date_values_and_group_multiplicity():
    """不合并同日不同场次、不同日期或不同组数；只忽略数值排版与动作括号空格。"""
    row = {'date': '2026-10-14', 'session': '晚间', 'exercise': '悍马机推胸（版本 3）', 'weight': '0', 'unit': 'kg', 'reps': '10'}
    formatted = {**row, 'exercise': '悍马机推胸(版本3)', 'weight': '0.0', 'reps': '10.0'}
    assert screenshot_signature([row, row]) == screenshot_signature([formatted, formatted])
    for changed in ({'date': '2026-10-15'}, {'session': '早间'}, {'reps': '8'}, {'weight': '5'}):
        assert screenshot_signature([row]) != screenshot_signature([{**row, **changed}])
    assert screenshot_signature([row]) != screenshot_signature([row, row])


def test_receipt_does_not_mix_full_history_and_reads_current_corrections(setup):
    """来源不同的旧历史不进入本次表；修改后摘要、组次和合计都重读同一份记录。"""
    app, client, _, _, perception, _ = setup
    perception.reading, perception.record = training_reading(), True
    source = upload(client).json()
    body = approved(client, source, text='记录一下')
    client.post('/api/chat', json=body)
    turn = app.state.db.get('chat_turns', body['request_id'])
    receipt = turn['attachment_record_result']
    old_card = {'type':'answer', 'text':'模型重复的记录表', 'cards':[{'type':'stat', 'performances':[{'sets':[{}]*16}]}]}
    before = deepcopy(old_card)
    card = with_record_receipt(old_card, receipt, app.state.db, turn)
    assert old_card == before
    assert not any(row.get('performances') for row in card['cards'])
    assert card['text'] == '' and card['cards'][0]['record_receipt']['total_sets'] == 4
    identity = receipt['record_ids'][0]
    response = client.patch('/api/external-records/'+identity, json={'row_id':identity, 'revision':1,'weight':22.5,'unit':'kg'})
    assert response.status_code == 200, response.text
    new = client.get('/api/chat?thread_id=legacy').json()[0]['card']['cards'][0]['record_receipt']
    assert '22.5 kg' in new['text'] and new['records'][0]['revision'] == 2
    assert len(new['records']) == new['total_sets'] == sum(row['total_sets'] for row in new['summary'])


def test_summary_example_is_ten_actual_sets_and_does_not_invent_machine_bodyweight():
    """按用户希望的三行动作摘要组织，0kg原值不擅自改为器械自重。"""
    rows=[]
    for exercise, weights in [('杠铃卧推',[20,25,25,25]),('上斜哑铃卧推',[5,7.5,7.5,7.5]),('悍马机推胸（版本3）',[0,0])]:
        rows.extend({'id':str(len(rows)+index),'date':'2026-10-14','exercise':exercise,'weight':weight,'unit':'kg','reps':10} for index,weight in enumerate(weights))
    result = receipt_content({'write_status':'saved','imported_sets':10}, rows, [])
    assert '3 个动作、10 组' in result['header']
    assert len(result['summary']) == 3 and len(result['records']) == 10
    assert [r['sets'] for r in result['summary']] == ['1 + 3 组','1 + 3 组','2 组']
    assert '0 kg × 10 次' in result['text'] and '器械自重' not in result['text']


def test_archived_screenshot_keeps_receipt_honest_and_old_upload_alias_reuses_current_records(setup):
    """归档旧版本不再显示已保存；重传旧识别通过归档映射复用保留组，不恢复旧错项。"""
    from fitness_agent.chat_record_identity import matching_screenshot_records

    app, client, _, _, perception, _ = setup
    perception.reading, perception.record = training_reading(), True
    source=upload(client).json()
    body=approved(client,source,text='记录一下')
    client.post('/api/chat',json=body)
    db=app.state.db
    turn=db.get('chat_turns',body['request_id'])
    receipt=turn['attachment_record_result']
    records=[db.get('external_sets',identity) for identity in receipt['record_ids']]
    originals=deepcopy(records)
    for row in records:
        db.put('external_duplicate_sets',row['id'],row)
    with db.transaction() as conn:
        for row in records:
            conn.execute("DELETE FROM entities WHERE kind='external_sets' AND id=?",(row['id'],))
    projected=with_record_receipt(turn['card'],receipt,db,turn)
    assert projected['cards'][0]['record_receipt']['write_status']=='archived'
    assert '已归档' in projected['cards'][0]['text']
    for row in records:
        db.put('external_sets',row['id'],row)
    db.put('external_screenshot_aliases',screenshot_signature(originals),{'record_ids':receipt['record_ids'][:2]})
    with db.connect() as conn:
        matched=matching_screenshot_records(conn,originals)
    assert len(matched)==2 and {row['id'] for row in matched}==set(receipt['record_ids'][:2])
