"""真实训练统计跨模型、委派和复核路径的保真投影，不调用付费模型。"""
import json
from copy import deepcopy
from datetime import date, timedelta

import pytest
from test_agents import ScriptedProvider, call, run
from test_agents import app as conversation_app

from fitness_agent.agent_runtime import AgentRuntime
from fitness_agent.training_analytics import training_analytics
from fitness_agent.training_context import history_for_model, training_for_model

app = conversation_app


@pytest.mark.parametrize('max_chars', [2400, 9000])
def test_large_history_preserves_rows_and_notes_without_repeated_raw_payload(max_chars):
    """重复原文不撑爆模型输入；实际值、零/未知及来源笔记保留，遗漏有计数，原始证据不变。"""
    raw = {'summary': {'recorded_sets_count': 100}, 'performances': [{
        'name': '合成卧推', 'date': '2026-10-14', 'session_id': 'synthetic-history', 'weight_basis': None,
        'sets': [{'id': f'set-{i}', 'set_index': i+1, 'weight_kg': None if i==0 else 0 if i==1 else 20,
                  'reps': 10, 'kind': 'unknown', 'raw_text': '合成原文'*1000,
                  'raw': {'备注': '最后一组还有两次余力', '重复识别': '合成原文'*1000}}
                 for i in range(100)]}]}
    before = deepcopy(raw)
    value = history_for_model(raw, max_chars=max_chars)
    assert len(json.dumps(value, ensure_ascii=False).encode('utf-8')) <= max_chars
    item = value['performances'][0]
    assert item['sets_count'] == 100 and item['omitted_sets'] + len(item['sets']) == 100
    assert raw == before
    sets = value['performances'][0]['sets']
    assert sets[0]['weight_kg'] is None and sets[1]['weight_kg'] == 0
    assert sets[0]['source_notes']['备注'] == '最后一组还有两次余力'
    assert 'raw_text' not in sets[0] and 'raw' not in sets[0]
    assert value['summary'] == raw['summary']
    projection = value['model_projection']
    assert projection['included_sets'] == len(sets)
    assert projection['included_sets'] + projection['omitted_sets'] == 100


def seed_training(db):
    """七百天实际组，部分重量未知、明确零重量及长来源名，不写正式个人库。"""
    with db.transaction() as conn:
        for index in range(700):
            day = (date(2024, 11, 1)+timedelta(days=index)).isoformat()
            db.write(conn, "external_sessions", f"s{index}", {"id": f"s{index}", "date": day})
            db.write(conn, "external_sets", f"r{index}", {"id": f"r{index}", "session_id": f"s{index}", "date": day,
                "exercise": "合成动作", "weight_kg": None if index < 100 else (0 if index == 100 else 40),
                "reps": 10, "source": {"name": "合成来源"*60}})
    args = {"start_date": "2024-11-01", "end_date": "2026-10-01", "limit": 200, "bucket": "month"}
    return args, training_analytics(db, args)


@pytest.mark.parametrize("max_chars", [2000, 4000, 9000])
def test_large_projection_keeps_complete_summary_unknowns_and_omission_counts(app, max_chars):
    """小上下文仍保留完整窗口数值，明细省略数量与原明细上限分开，不改原结果。"""
    _, raw = seed_training(app.state.db)
    before = deepcopy(raw)
    value = training_for_model(raw, max_chars=max_chars)
    assert raw == before and len(json.dumps(value, ensure_ascii=False).encode('utf-8')) <= max_chars
    assert value["summary"] == raw["summary"]
    assert value["summary"]["recorded_sets"] == 700 and value["summary"]["missing_weight_sets"] == 100
    assert value["summary"]["calculable_sets"] == 600 and value["summary"]["volume_kg_reps"] == 239600
    assert value["range"] == raw["range"] and value["notice"] == raw["notice"]
    assert value["records_total"] == 700 and value["records_truncated"]
    for section, counts in value["model_projection"]["sections"].items():
        assert counts["source_rows"] == len(raw[section])
        table = value.get('detail_tables', {}).get(section)
        if table is None:
            assert counts['included_rows'] == 0 and counts['omitted_rows'] == len(raw[section])
            continue
        assert counts["included_rows"] == len(table["rows"])
        assert counts["omitted_rows"] == len(raw[section])-len(table["rows"])
        recovered = [dict(zip(table["columns"], row, strict=True)) for row in table["rows"]]
        assert recovered == raw[section][:len(recovered)]
    assert len(json.dumps(raw, ensure_ascii=False)) > 22000


def test_small_result_is_unchanged_and_unknown_zero_survive_tables():
    """小结果不加无谓包装，列式表不把零或未知改成其他值，所有原始字段可定位。"""
    raw = {"summary": {"volume_kg_reps": None}, "buckets": [], "exercises": [], "records": []}
    assert training_for_model(raw) == raw
    raw['buckets'] = [{'label': '本月'}]
    raw['exercises'] = [{'exercise': '合成动作'}]
    raw["records"] = [{"id": str(i), "weight_kg": 0 if i % 2 else None, "reps": 0, "extra": "值"*100} for i in range(100)]
    value = training_for_model(raw, max_chars=2000)
    table = value["detail_tables"]["records"]
    recovered = [dict(zip(table["columns"], row, strict=True)) for row in table["rows"]]
    assert recovered and recovered == raw["records"][:len(recovered)]
    assert recovered[0]["weight_kg"] is None and recovered[0]["reps"] == 0
    assert recovered[1]["weight_kg"] == 0


def test_chinese_result_below_character_limit_still_respects_byte_budget():
    """中文内容字符数能放下但字节数不能时也压缩，不把未展示组数当作不存在。"""
    raw = {'summary': {'recorded_sets': 2}, 'buckets': [], 'exercises': [], 'records': [
        {'id': str(i), 'source_name': '中文来源'*600, 'weight_kg': None if i == 0 else 0, 'reps': 10}
        for i in range(2)]}
    before = deepcopy(raw)
    assert len(json.dumps(raw, ensure_ascii=False)) < 9000 < len(json.dumps(raw, ensure_ascii=False).encode('utf-8'))
    projected = training_for_model(raw)
    assert len(json.dumps(projected, ensure_ascii=False).encode('utf-8')) <= 9000
    assert raw == before and projected['summary'] == raw['summary']
    counts = projected['model_projection']['sections']['records']
    assert counts['source_rows'] == counts['included_rows'] + counts['omitted_rows'] == 2


def test_real_model_input_and_reviewer_keep_large_statistics(app):
    """实际运行图的工具消息及独立复核均收到完整汇总，原始事实仍可做版本核对。"""
    args, raw = seed_training(app.state.db)

    def answer(messages, tools):
        """过去这里仅剩过长错误，现在直接读真实数值并保留范围限制。"""
        text = next(row["content"] for row in messages if row["role"] == "tool")
        assert len(text.encode('utf-8')) <= 9000
        content = json.loads(text)
        assert content["summary"] == raw["summary"] and "error" not in content
        assert content["model_projection"]["sections"]["records"]["omitted_rows"] > 0
        return {"role": "assistant", "content": "实际已记700组，100组重量未知，仅统计记录，不作安排。"}

    def review(messages, tools):
        """复核核对同一数值和明确的省略，而不是把子角色转述当原始证据。"""
        packet = json.loads(messages[-1]["content"])
        assert packet["evidence"][0]["result"]["summary"] == raw["summary"]
        assert len(json.dumps(packet['evidence'][0]['result'], ensure_ascii=False).encode('utf-8')) <= 9000
        assert "omitted" not in packet["evidence"][0]
        return {"role": "assistant", "content": '{"status":"pass","issues":[]}'}

    model = ScriptedProvider([call("get_training_summary", args), answer, review])
    model.settings.chat_review_enabled = True
    model.settings.chat_review_mode = "always"
    card, _, saved = run(app.state.db, model, "查询全窗训练统计，不要开始或记组")
    assert card["quality"]["status"] == "passed" and card["agent_usage"]["model_calls"] == 3
    assert saved and not app.state.db.list("proposals")


def test_handoff_and_reviewer_use_bounded_summary_even_after_other_evidence(app):
    """剩余证据预算较小时仍提供真实汇总，变更原始来源会改变投影指纹。"""
    args, raw = seed_training(app.state.db)
    facts = [{"id": "first", "tool": "get_profile", "arguments": {}, "result": {"goal": "合成"*2500}},
        {"id": "second", "tool": "get_training_summary", "arguments": args, "result": raw}]
    packets = AgentRuntime.evidence(facts)
    assert packets[1]["result"]["summary"] == raw["summary"]
    old_version = packets[1]["result"]["model_projection"]["source_version"]
    raw["records"][0]["weight_kg"] = 1
    assert training_for_model(raw)["model_projection"]["source_version"] != old_version
