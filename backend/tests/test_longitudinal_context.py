"""长期摘要的数值金标、授权/失效、原生调用链及有界模型输入；不联网。"""
import json
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_agents import ScriptedProvider, call, run

from fitness_agent.api import create_app
from fitness_agent.config import Settings
from fitness_agent.context_management import project_turn
from fitness_agent.longitudinal_context import LongitudinalQuery, longitudinal_context, longitudinal_evidence
from fitness_agent.nutrition_planning import meal_version
from fitness_agent.personal_records import create_personal_record, public_record
from fitness_agent.providers import ProviderError

TODAY = date(2026, 10, 17)
WINDOW = {"start_date": "2025-01-01", "end_date": TODAY.isoformat()}
ANSWER = {"role": "assistant", "content": "已按当前记录整理，缺失日期不是零摄入，容量不等于强度。"}


@pytest.fixture
def app(tmp_path, monkeypatch):
    """三个领域使用同一固定上海日期与隔离数据库，不读取真实个人资料。"""
    for module in ("longitudinal_context", "nutrition_planning", "training_analytics"):
        monkeypatch.setattr(f"fitness_agent.{module}.shanghai_today", lambda: TODAY)
    return create_app(Settings(_env_file=None, data_dir=tmp_path, access_token="longitudinal-test", chat_review_enabled=False), run_workers=False)


@pytest.fixture
def client(app):
    """真实鉴权接口与工具同用一套实现。"""
    with TestClient(app, headers={"X-Access-Token": "longitudinal-test"}) as client:
        yield client


def training(db, identity="set-1", day="2025-01-02", weight=40):
    """合成实际组保留原文件出处，未知组别不补成正式组。"""
    db.put("external_sessions", identity, {"id": identity, "date": day})
    db.put("external_sets", identity, {"id": identity, "session_id": identity, "date": day,
           "exercise": "卧推", "weight_kg": weight, "reps": 8, "source": {"name": "合成长期测试"}})


def personal(db, identity, kind="meal", day="2025-01-02", **changes):
    """数值仅为算术金标；食物、病史与测量不是用户真实报告。"""
    record = {"kind": kind, "event_date": day}
    if kind == "meal":
        record["items"] = [{"name": "合成标签", "grams": 100, "protein_per_100g": 20,
                            "carbs_per_100g": None, "fat_per_100g": 0, "estimated": False}]
    elif kind == "measurement":
        record.update(metric="weight_kg", value=70, method="同一台秤晨起", estimated=False)
    else:
        record.update(category="history", content="PRIVATE_BODY_HISTORY", use_for_planning=True)
    record.update(changes)
    return create_personal_record(db, {"request_id": identity, "record": record})


def summary(db, domains=None, **changes):
    """默认跨年窗口，测试可显式缩小字段和月分页。"""
    return longitudinal_context(db, {**WINDOW, "domains": domains or ["training", "nutrition", "measurements"], "month_limit": 12, **changes})


def complete_day(db, day="2025-01-02"):
    """完整性声明与正式服务相同，绑定全部餐的当前版本。"""
    with db.transaction() as conn:
        rows = [public_record(row) for row in conn.execute("SELECT * FROM personal_records WHERE kind='meal' AND event_date=? AND deleted_at IS NULL", (day,))]
        db.write(conn, "nutrition_day_reviews", day, {"complete": True, "revision": 1, "meals_version": meal_version(rows)})


def test_cross_year_full_window_month_pagination_and_source_locators(app):
    """四百天全部进入统计；不从十二个月明细或最近几条推测全窗口。"""
    db = app.state.db
    for index in range(400):
        day = (date(2025, 1, 1)+timedelta(days=index)).isoformat()
        training(db, f"set-{index}", day)
    personal(db, "meal-known-1")
    personal(db, "meal-known-2", day="2026-02-01")
    result = summary(db)
    assert result["summary"]["training"]["recorded_sets"] == 400
    assert result["summary"]["training"]["volume_kg_reps"] == 128000
    assert result["summary"]["training"]["set_kinds"]["unknown"] == 400
    assert result["summary"]["nutrition"]["protein"]["known_grams"] == 40
    assert result["months_total"] == 22 and len(result["months"]) == 12 and result["next_month_offset"] == 12
    second = summary(db, month_offset=12)
    assert second["context_version"] == result["context_version"] and second["summary"] == result["summary"]
    assert len(second["months"]) == 10 and second["next_month_offset"] is None
    assert sum(month["training"]["recorded_sets"] for month in result["months"]+second["months"]) == 400
    assert result["sources"]["training"]["records"] == 400 and len(result["sources"]["training"]["examples"]) == 2
    assert result["sources"]["nutrition"]["read_arguments"]["kinds"] == ["meal"]


def test_domain_selection_authorization_future_and_body_exclusion(app):
    """选择训练不顺带读取个人表；病史、未授权测量、未来实际值不进入摘要。"""
    db = app.state.db
    training(db)
    personal(db, "private-body-1", kind="body_status")
    personal(db, "private-weight-1", kind="measurement", value=999, use_for_planning=False)
    personal(db, "future-weight-1", kind="measurement", day="2026-10-18", value=998)
    personal(db, "shared-weight-1", kind="measurement", value=70)
    result = summary(db, ["training"])
    assert set(result["summary"]) == {"training"} and set(result["sources"]) == {"training"}
    all_domains = summary(db, end_date="2026-12-31")
    assert all_domains["effective_range"]["end_date"] == TODAY.isoformat()
    text = json.dumps(all_domains)
    assert "PRIVATE_BODY_HISTORY" not in text
    assert all_domains["summary"]["measurements"]["weight_kg"]["latest"]["value"] == 70
    assert all_domains["sources"]["measurements"]["records"] == 1
    assert all_domains["summary"]["measurements"]["weight_kg"]["records"] == 1


def test_nutrition_partial_complete_mean_target_and_zero_are_distinct(app):
    """有标签零脂肪仍是零，未知碳水仍为空；全年均值不能用不完整日期凑分母。"""
    db = app.state.db
    personal(db, "meal-mean-test-1")
    personal(db, "meal-mean-test-2", day="2025-01-03")
    complete_day(db)
    db.put("nutrition_calendar", "2025-01-02", {"status": "active", "target": {"protein": 30, "carbs": 100, "fat": 5}})
    value = summary(db, ["nutrition"])["summary"]["nutrition"]
    assert value["recorded_days"] == 2 and value["recorded_meals"] == 2
    assert value["protein"] == {"known_grams": 40, "complete_days": 1, "complete_day_mean_grams": 20,
                               "target_comparable_days": 1, "mean_target_difference_grams": -10,
                               "comparison":{"days":1,"target_grams":30,"intake_grams":20,"intake_minus_target_grams":-10,
                                   "mean_daily_difference_grams":-10,"intake_to_target_ratio":.666667,"days_with_estimates":0}}
    assert value["carbs"]["known_grams"] is None and value["carbs"]["complete_day_mean_grams"] is None
    assert value["fat"]["known_grams"] == 0 and value["fat"]["complete_day_mean_grams"] == 0
    personal(db, "unshared-meal-1", use_for_planning=False)
    complete_day(db)
    value = summary(db, ["nutrition"])["summary"]["nutrition"]
    assert value["recorded_meals"] == 2 and value["protein"]["complete_days"] == 0
    assert value["protein"]["known_grams"] == 40 and value["protein"]["mean_target_difference_grams"] is None
    assert value['protein']['comparison'] is None


@pytest.mark.parametrize("latest,expected", [({}, 2), ({"method": "不同秤"}, None),
    ({"method": ""}, None), ({"estimated": True}, None)])
def test_measurement_endpoint_difference_requires_same_known_method(app, latest, expected):
    """单位字段独立；无明确可比口径时不把数字差包装成身体变化。"""
    db = app.state.db
    personal(db, "weight-first-01", kind="measurement")
    personal(db, "weight-last-01", kind="measurement", day="2026-01-02", value=72, **latest)
    value = summary(db, ["measurements"])["summary"]["measurements"]["weight_kg"]
    assert value["endpoint_difference"] == expected and value["latest"]["value"] == 72
    assert value["first"]["revision"] == 1


def test_readonly_api_matches_tool_auth_validation_and_no_persisted_summary(client, app):
    """界面/Agent同源；查询不生成记忆、餐、组或持久缓存。"""
    db = app.state.db
    training(db)
    before = db.list("external_sets")
    response = client.post("/api/longitudinal-context", json={**WINDOW, "domains": ["training"], "month_limit": 12})
    assert response.status_code == 200
    assert response.json() == summary(db, ["training"])
    assert db.list("external_sets") == before and not db.list("memories")
    assert client.post("/api/longitudinal-context", json={**WINDOW, "domains": ["training"], "owner_id": "other"}).status_code == 422
    assert client.post("/api/longitudinal-context", json={"domains": ["training"], "start_date": "2027-01-01", "end_date": "2027-02-01"}).status_code == 422
    client.headers.clear()
    assert client.post("/api/longitudinal-context", json={**WINDOW, "domains": ["training"]}).status_code == 401


@pytest.mark.parametrize("changes", [{"domains": []}, {"domains": ["body_status"]}, {"start_date": "2000-01-01"},
    {"month_limit": 13}, {"month_offset": True}, {"end_date": "2020-01-01"}, {"metric": "weight_kg"}, {"domains": ["nutrition"], "exercise_query": "卧推"}])
def test_invalid_scope_is_rejected(changes):
    """领域、时间、筛选与分页错误不能扩大读取范围。"""
    with pytest.raises(ValidationError):
        LongitudinalQuery.model_validate({**WINDOW, "domains": ["training"], **changes})


def test_api_correction_revocation_deletion_and_review_changes_invalidate(client, app):
    """修订移动日期、撤权、删除、改完整性声明都更新版本，不使用旧摘要缓存。"""
    db = app.state.db
    row = personal(db, "revision-weight-1", kind="measurement")
    previous = summary(db)
    payload = {**row["record"], "event_date": "2026-02-01", "value": 71}
    response = client.put(f"/api/personal-records/{row['id']}", json={"revision": 1, "record": payload})
    assert response.status_code == 200, response.text
    changed = summary(db)
    assert changed["context_version"] != previous["context_version"]
    assert changed["summary"]["measurements"]["weight_kg"]["latest"]["revision"] == 2
    response = client.put(f"/api/personal-records/{row['id']}", json={"revision": 2, "record": {**payload, "use_for_planning": False}})
    assert response.status_code == 200, response.text
    revoked = summary(db)
    assert revoked["context_version"] != changed["context_version"] and revoked["summary"]["measurements"] == {}
    meal = personal(db, "revision-meal-1")
    before_review = summary(db)
    complete_day(db)
    assert summary(db)["context_version"] != before_review["context_version"]
    response = client.post(f"/api/personal-records/{meal['id']}/delete", json={"revision": 1})
    assert response.status_code == 200, response.text
    assert summary(db)["summary"]["nutrition"]["protein"]["known_grams"] is None


@pytest.mark.parametrize('query, show_records', [
    ('结合一年记录评估训练节奏', False), ('列出2025年以来每月的训练数据', True),
])
def test_progressive_agent_uses_summary_manifest_and_private_history_projection(app, query, show_records):
    """默认按需模式真正执行新工具，摘要只进入本轮，不从旧对话重放。"""
    db = app.state.db
    training(db)
    model = ScriptedProvider([call("load_tools", {"names": ["get_longitudinal_context"]}),
        call("get_longitudinal_context", {**WINDOW, "domains": ["training"], "show_records": show_records}), ANSWER])
    model.settings = model.settings.model_copy(update={"chat_tool_mode": "progressive"})
    card, _, stored = run(db, model, query)
    assert card["context_manifest"]["longitudinal_sources"][0]["sources"]["training"]["records"] == 1
    assert len(card["cards"]) == int(show_records) and len(db.list("external_sets")) == 1
    if show_records:
        locator = card["cards"][0]["longitudinal_context"]
        assert set(locator) == {"id", "arguments"} and "summary" not in locator
        assert locator["arguments"]["domains"] == ["training"]
    projected = project_turn({"id": "old-summary", "model_messages": stored[-1]})
    assert projected["private_projection"] and "volume_kg_reps" not in json.dumps(projected["messages"])


def test_nutrition_domain_requires_real_specialist_delegation(app):
    """主角色不能借组合工具绕过饮食专职链路；错误回传后仍可正确委派。"""
    model = ScriptedProvider([call("get_longitudinal_context", {**WINDOW, "domains": ["nutrition"]}),
        call("delegate", {"agent": "nutrition", "task": "查询历史饮食"}),
        call("get_longitudinal_context", {**WINDOW, "domains": ["nutrition"]}), ANSWER, ANSWER])
    card, _, _ = run(app.state.db, model)
    blocked = [row for row in card["trace"] if row["tool"] == "get_longitudinal_context"]
    assert not blocked[0]["success"] and blocked[1]["success"] and blocked[1]["agent"] == "nutrition"


@pytest.mark.parametrize("change", ["training", "measurement", "date"])
def test_interrupted_run_rechecks_source_versions_before_resume(app, monkeypatch, change):
    """已读摘要后中断，恢复时来源改变会在下一次模型请求前被拦截。"""
    db = app.state.db
    training(db)
    row = personal(db, "resume-weight-1", kind="measurement")

    def fail(messages, tools):
        """模拟外部供应商中断，只保存本轮已有事实。"""
        raise ProviderError("合成中断")

    model = ScriptedProvider([call("get_longitudinal_context", {**WINDOW, "domains": ["training", "measurements"]}), fail])
    with pytest.raises(ProviderError):
        run(db, model, request_id="longitudinal-resume")
    if change == "training":
        db.update("external_sets", "set-1", weight_kg=50, revision=2)
    elif change == "measurement":
        with db.transaction() as conn:
            payload = {**row["record"], "use_for_planning": False}
            conn.execute("UPDATE personal_records SET payload=? WHERE id=?", (json.dumps(payload), row["id"]))
    else:
        monkeypatch.setattr("fitness_agent.longitudinal_context.shanghai_today", lambda: TODAY+timedelta(days=1))
    resumed = ScriptedProvider([ANSWER])
    with pytest.raises(ValueError, match="长期摘要"):
        run(db, resumed, request_id="longitudinal-resume")
    assert not resumed.seen


def test_cross_domain_read_uses_one_sqlite_snapshot(app, monkeypatch):
    """读取训练后另一个连接已提交更正，本次测量仍使用同一个起始快照。"""
    from fitness_agent.training_analytics import window_records

    db = app.state.db
    training(db)
    row = personal(db, "snapshot-weight-1", kind="measurement")

    def concurrent_change(*args, **kwargs):
        """真实WAL并发写入，不把两个时刻的记录混成同一个摘要。"""
        values = window_records(*args, **kwargs)
        with db.transaction() as conn:
            conn.execute("UPDATE personal_records SET payload=?,revision=2 WHERE id=?", (json.dumps({**row["record"], "value": 75}), row["id"]))
        return values

    monkeypatch.setattr("fitness_agent.longitudinal_context.window_records", concurrent_change)
    value = summary(db, ["training", "measurements"])
    assert value["summary"]["measurements"]["weight_kg"]["latest"]["value"] == 70
    monkeypatch.setattr("fitness_agent.longitudinal_context.window_records", window_records)
    assert summary(db, ["measurements"])["summary"]["measurements"]["weight_kg"]["latest"]["value"] == 75


def test_wide_months_remain_bounded_and_reviewer_gets_statistics_and_limits(app):
    """八项测量和三领域并存时自动缩短月页，不丢全窗摘要或复核限制。"""
    db = app.state.db
    for month in range(1, 13):
        day = f"2025-{month:02d}-02"
        training(db, f"wide-training-{month}", day)
        personal(db, f"wide-meal-{month}", day=day)
        for metric in ("weight_kg", "height_cm", "waist_cm", "chest_cm", "hip_cm", "arm_cm", "thigh_cm", "body_fat_percent"):
            personal(db, f"wide-measure-{month}-{metric}", kind="measurement", day=day, metric=metric, value=70, method="合成测量法"*60)
    value = summary(db)
    assert len(json.dumps(value, ensure_ascii=False, separators=(",", ":"))) < 22000
    assert value["month_page_limited"] and 0 < len(value["months"]) < 12
    assert value["next_month_offset"] == len(value["months"])
    evidence = longitudinal_evidence(value)
    assert len(json.dumps(evidence, ensure_ascii=False)) < 10000
    for domain, count in evidence.get('monthly_omitted', {}).items():
        assert domain in value['scope']['domains'] and domain not in evidence['monthly_tables']
        assert count == len(value['months'])
    narrow = summary(db, domains=['measurements'], month_limit=1)
    table = longitudinal_evidence(narrow)['monthly_tables']['measurements']
    rows = [dict(zip(table['columns'], row, strict=True)) for row in table['rows']]
    assert len(rows) == 8*len(narrow['months'])
    for month in narrow['months']:
        actual = [row for row in rows if row['start_date'] == month['start_date']]
        assert {row['metric'] for row in actual} == set(month['measurements'])
        for row in actual:
            original = month['measurements'][row['metric']]
            assert row['records'] == original['records']
            assert {key: row['latest.'+key] for key in original['latest']} == original['latest']
    assert evidence["summary"]["training"] == value["summary"]["training"] and "不是强度" in evidence["notice"]
    assert evidence["summary"]["measurements"]["weight_kg"]["first"]["method_omitted"]
    assert len(value["summary"]["measurements"]["weight_kg"]["first"]["method"]) == 300
    assert "months" not in evidence and evidence["context_version"] == value["context_version"]
    assert evidence["monthly_tables"]["training"]["rows"]


@pytest.mark.parametrize("payload", ["[]", '{"domains":null}', '{"domains":5}'])
def test_malformed_summary_tool_payload_is_returned_as_error_instead_of_crashing(app, payload):
    """模型发来非对象JSON仍走工具错误回传，不越过参数边界。"""
    invalid = call("get_longitudinal_context")
    invalid["tool_calls"][0]["function"]["arguments"] = payload
    model = ScriptedProvider([invalid, ANSWER])
    card, _, _ = run(app.state.db, model)
    assert not card["trace"][0]["success"]


def test_frozen_evaluation_preserves_gold_and_reports_measurement_overhead(tmp_path):
    """报告真实执行全部月页，保留小样本负收益，不伪造模型质量或费用改善。"""
    import importlib.util

    from fitness_agent.config import PROJECT_ROOT

    path = PROJECT_ROOT/"scripts/evaluate_longitudinal_context.py"
    spec = importlib.util.spec_from_file_location("longitudinal_evaluation", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    result = module.evaluate(tmp_path/"isolated-evaluation")
    assert result["model_calls"] == result["cost_cny"] == 0 and not result["independent_test_set"]
    assert len(result["cases"]) == 4 and all(case["all_gold_checks_passed"] for case in result["cases"])
    assert all(case["months"] == 24 and case["month_pages"] >= 2 for case in result["cases"])
    assert result["cases"][2]["reduction_percent"] < 0
    with pytest.raises(FileExistsError):
        module.evaluate(tmp_path/"isolated-evaluation")


def test_default_summary_covers_entire_window_without_inviting_month_pagination(app):
    """冻结真实失败的根因：只问全窗数量时，一次统计完整且没有待补读的月页。"""
    db = app.state.db
    training(db)
    training(db, "late-training", "2026-08-01")
    value = longitudinal_context(db, {**WINDOW, "domains": ["training"]})
    assert value["summary"]["training"]["recorded_sets"] == 2
    assert value["months"] == [] and value["next_month_offset"] is None and value["months_total"] == 22
    assert "一次" in LongitudinalQuery.model_json_schema()["properties"]["month_limit"]["description"]


def test_monthly_evidence_keeps_values_and_deduplicates_summary_across_pages(app):
    """逐月答案的复核也能看到各月数据，不能只靠年度总数核验月度陈述。"""
    from fitness_agent.agent_runtime import AgentRuntime

    db = app.state.db
    training(db)
    personal(db, "monthly-evidence-meal")
    first = summary(db)
    second = summary(db, month_offset=12)
    facts = [{"id": f"fact-{index}", "tool": "get_longitudinal_context", "arguments": {**WINDOW, "month_limit": 12, "month_offset": index*12},
              "result": value} for index, value in enumerate((first, second))]
    packets = AgentRuntime.evidence(facts)
    assert len(packets) == 2 and all("result" in packet for packet in packets)
    assert "summary" in packets[0]["result"] and "summary" not in packets[1]["result"]
    assert len(packets[1]["result"]["monthly_tables"]["training"]["rows"]) == 10
    for domain, key in (("training", "recorded_sets"), ("nutrition", "fat.known_grams")):
        table = packets[0]["result"]["monthly_tables"][domain]
        column = table["columns"].index(key)
        actual = [row[column] for row in table["rows"]]
        expected = [month[domain][key] if "." not in key else month[domain]["fat"]["known_grams"] for month in first["months"]]
        assert actual == expected


def test_ten_year_partial_month_window_can_read_its_last_month(app):
    """3660天可跨122个不完整月份，最后一页不能被参数上限挡住。"""
    value = summary(app.state.db, ["training"], start_date="2016-09-30", end_date="2026-10-08", month_offset=121, month_limit=1)
    assert value["months_total"] == 122 and value["months"][0]["start_date"] == "2026-10-01"
    assert value["next_month_offset"] is None
