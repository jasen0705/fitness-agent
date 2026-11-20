"""目标日历与实际餐分离、数值计算、确认权限、完整性失效及 Agent 候选行为。"""
import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from test_agents import ScriptedProvider, call, run

from fitness_agent.api import create_app
from fitness_agent.config import Settings
from fitness_agent.nutrition_planning import (
    MacroTarget,
    NutritionPlan,
    NutritionProposal,
    NutritionWindow,
    energy,
    nutrition_for_model,
    nutrition_state,
    proposal_status,
    propose_nutrition,
)
from fitness_agent.personal_records import create_personal_record

TODAY = date(2026, 10, 17)


@pytest.fixture
def app(tmp_path, monkeypatch):
    """使用单独数据库和固定业务日期，测试不会使用真实密钥或私人记录。"""
    monkeypatch.setattr("fitness_agent.nutrition_planning.shanghai_today", lambda: TODAY)
    return create_app(Settings(_env_file=None, data_dir=tmp_path, access_token="nutrition-test"), run_workers=False)


@pytest.fixture
def client(app):
    """完整用户请求仍经过正式应用的鉴权与事务接口。"""
    with TestClient(app) as client:
        client.headers["X-Access-Token"] = "nutrition-test"
        yield client


def plan(start=TODAY, end=None):
    """三日循环只作为合成业务目标，不是个人营养推荐。"""
    return {"title": "合成碳循环", "start_date": start.isoformat(), "end_date": (end or start+timedelta(days=6)).isoformat(),
            "cycle": ["high", "medium", "low"], "targets": {
                "high": {"protein": 140, "carbs": 300, "fat": 50},
                "medium": {"protein": 140, "carbs": 200, "fat": 60},
                "low": {"protein": 140, "carbs": 100, "fat": 70}}, "training_notes": "高碳对应本人选择的训练日；不自动从训练容量推算"}


def preview(client, payload=None, request_id="nutrition-preview-01"):
    """只准备预览，不代表采用，也不写实际餐。"""
    response = client.post("/api/nutrition/proposals", json={"request_id": request_id, "plan": payload or plan()})
    assert response.status_code == 200, response.text
    return response.json()


def adopt(client, payload=None, request_id="nutrition-preview-01"):
    """通过真实确认入口采用合成目标。"""
    proposal = preview(client, payload, request_id)
    response = client.post(f"/api/nutrition/proposals/{proposal['id']}/confirm", json={})
    assert response.status_code == 200, response.text
    return response.json()


def meal(db, identity="meal-test-01", day=TODAY, **changes):
    """确定份量/标签成分用于验证算术，不把该数据当成真实食物库。"""
    item = {"name": "合成食物", "grams": 100, "protein_per_100g": 20, "carbs_per_100g": 30,
            "fat_per_100g": 10, "estimated": False, "nutrition_source": "合成标签", **changes.pop("item", {})}
    return create_personal_record(db, {"request_id": identity, "record": {"kind": "meal", "event_date": day.isoformat(),
        "items": [item], **changes}})


def state(db, start=TODAY, end=None, **changes):
    """日期显式传入，避免测试依赖运行当天和界面默认时间窗。"""
    return nutrition_state(db, {"start_date": start, "end_date": end or start, **changes})


def test_fixed_targets_cycle_offsets_preview_and_confirm_are_separate(client, app):
    """预览不生效，采用后自然日依次循环，三大营养素热量由代码统一计算。"""
    pending = preview(client)
    assert pending["preview"]["total_days"] == 7 and pending["preview"]["replaces_days"] == 0
    assert state(app.state.db)["days"][0]["target"] is None
    adopted = adopt(client)
    result = state(app.state.db, TODAY, TODAY+timedelta(days=6), limit=7)
    assert [day["calendar"]["day_type"] for day in result["days"]] == ["high", "medium", "low", "high", "medium", "low", "high"]
    assert result["days"][0]["target"]["macro_energy_kcal"] == 2210
    assert result["summary"]["target_days"] == 7 and not app.state.db.list("sessions")
    assert client.post(f"/api/nutrition/proposals/{adopted['id']}/confirm", json={}).json() == adopted
    assert len(app.state.db.list("nutrition_calendar_revisions")) == 7


def test_fixed_daily_plan_and_energy_formula():
    """固定目标无需设置高低碳；不强迫用户先建立复杂周期。"""
    value = plan()
    value.update(cycle=["regular"], targets={"regular": {"protein": 140, "carbs": 200, "fat": 60}})
    assert NutritionPlan.model_validate(value).cycle == ["regular"]
    assert energy(value["targets"]["regular"]) == 1900


def test_empty_or_partial_intake_never_becomes_zero_or_exact_remaining(client, app):
    """有目标但没记餐不能称为零；即使本人记全，缺成分时该宏量仍不出精确差额。"""
    db = app.state.db
    adopt(client)
    day = state(db)["days"][0]
    assert day["actual"]["protein"]["known_grams"] is None
    assert day["actual"]["protein"]["remaining_grams"] is None
    assert client.post(f"/api/nutrition/days/{TODAY}/intake-review", json={"complete": True, "revision": day["review_revision"], "meals_version": day["meals_version"]}).status_code == 422
    meal(db, item={"carbs_per_100g": None, "estimated": True})
    day = state(db)["days"][0]
    response = client.post(f"/api/nutrition/days/{TODAY}/intake-review", json={"complete": True, "revision": day["review_revision"], "meals_version": day["meals_version"]})
    assert response.status_code == 200
    actual = response.json()["days"][0]
    assert actual["contains_estimates"] and actual["all_intake_recorded"]
    assert actual["actual"]["protein"]["remaining_grams"] == 120
    assert actual["actual"]["carbs"]["known_grams"] is None and actual["actual"]["carbs"]["remaining_grams"] is None


def test_intake_review_stale_after_edit_add_delete_or_permission_change(client, app):
    """完整性只绑定本人当前全部餐记录，每次源变化都必须重新核对。"""
    db = app.state.db
    adopt(client)
    row = meal(db)
    day = state(db)["days"][0]
    assert not day["all_intake_recorded"] and day["actual"]["carbs"]["remaining_grams"] is None
    assert client.post(f"/api/nutrition/days/{TODAY}/intake-review", json={"complete": True, "revision": day["review_revision"], "meals_version": day["meals_version"]}).status_code == 200
    full = state(db)["days"][0]
    assert full["actual"]["protein"]["remaining_grams"] == 120
    updated = {**row["record"], "items": [{**row["record"]["items"][0], "grams": 150}]}
    response = client.put(f"/api/personal-records/{row['id']}", json={"revision": row["revision"], "record": updated, "reason": "合成更正"})
    assert response.status_code == 200
    stale = state(db)["days"][0]
    assert stale["review_stale"] and not stale["all_intake_recorded"] and stale["actual"]["protein"]["known_grams"] == 30
    assert stale["actual"]["protein"]["remaining_grams"] is None
    assert client.post(f"/api/nutrition/days/{TODAY}/intake-review", json={"complete": True, "revision": full["review_revision"], "meals_version": full["meals_version"]}).status_code == 409
    client.post(f"/api/nutrition/days/{TODAY}/intake-review", json={"complete": True, "revision": stale["review_revision"], "meals_version": stale["meals_version"]})
    meal(db, "second-meal-01")
    assert state(db)["days"][0]["review_stale"]


def test_user_complete_day_cannot_leak_or_sum_unavailable_meals_to_agent(client, app):
    """用户能看完整私有账本，Agent 只能使用授权记录，不能据隐藏餐输出剩余量。"""
    db = app.state.db
    adopt(client)
    meal(db)
    meal(db, "private-meal-01", item={"name": "PRIVATE_FOOD"}, use_for_planning=False)
    public = nutrition_state(db, {"start_date": TODAY, "end_date": TODAY}, for_agent=False)["days"][0]
    client.post(f"/api/nutrition/days/{TODAY}/intake-review", json={"complete": True, "revision": public["review_revision"], "meals_version": public["meals_version"]})
    own = client.get(f"/api/nutrition?start_date={TODAY}&end_date={TODAY}").json()["days"][0]
    assert own["all_intake_recorded"] and own["actual"]["protein"]["total_grams"] == 40
    agent = state(db)
    current = agent["days"][0]
    assert "PRIVATE_FOOD" not in json.dumps(agent)
    assert current["has_unavailable_meals"] and not current["all_intake_recorded"]
    assert current["actual"]["protein"]["known_grams"] == 20 and current["actual"]["protein"]["remaining_grams"] is None
    assert current["actual"]["protein"]["recorded_meals_complete"] and not current["actual"]["protein"]["complete"]


def test_target_overlap_requires_new_preview_and_preserves_actuals_and_audit(client, app):
    """并行预览不能覆盖先采用的目标；重新预览后变更留完整历史，不改实际餐。"""
    db = app.state.db
    food = meal(db)
    first = preview(client)
    alternate = plan()
    alternate["targets"]["high"]["protein"] = 150
    second = preview(client, alternate, "second-preview-01")
    assert client.post(f"/api/nutrition/proposals/{first['id']}/confirm", json={}).status_code == 200
    assert client.post(f"/api/nutrition/proposals/{second['id']}/confirm", json={}).status_code == 409
    fresh = preview(client, alternate, "second-preview-02")
    assert fresh["preview"]["replaces_days"] == 7
    assert client.post(f"/api/nutrition/proposals/{fresh['id']}/confirm", json={}).status_code == 200
    audits = client.get(f"/api/nutrition/days/{TODAY}/revisions").json()
    assert len(audits) == 2 and audits[0]["before"]["target"]["protein"] == 140 and audits[0]["after"]["target"]["protein"] == 150
    assert client.get(f"/api/personal-records?start_date={TODAY}&end_date={TODAY}&kind=meal").json()["records"] == [food]
    current = state(db)["days"][0]["calendar"]
    assert client.post(f"/api/nutrition/days/{TODAY}/clear", json={"revision": 1, "reason": "取消"}).status_code == 409
    assert client.post(f"/api/nutrition/days/{TODAY}/clear", json={"revision": current["revision"], "reason": "本人取消今日目标"}).status_code == 200
    assert state(db)["days"][0]["target"] is None
    assert client.get(f"/api/personal-records?start_date={TODAY}&end_date={TODAY}&kind=meal").json()["records"] == [food]


def test_adoption_rechecks_body_profile_and_meal_source_versions(client, app):
    """目标生成后的新限制、体重资料或实际餐，不能被旧候选静默忽略。"""
    db = app.state.db
    for n, change in enumerate([
        lambda: db.put("profile", "me", {"weight_kg": 70}),
        lambda: create_personal_record(db, {"request_id": "body-for-nutrition", "record": {"kind": "body_status",
            "event_date": TODAY.isoformat(), "category": "professional_note", "content": "合成专业饮食约束", "use_for_planning": True}}),
        lambda: meal(db),
    ]):
        candidate = preview(client, request_id=f"changed-basis-{n}")
        change()
        assert client.post(f"/api/nutrition/proposals/{candidate['id']}/confirm", json={}).status_code == 409
    assert not db.list("nutrition_calendar")


def test_agent_candidate_scope_and_day_change_reuse_existing_numbers(client, app):
    """改低碳只改今天，不让模型改其他天数值，也不能从另一个主题读候选。"""
    db = app.state.db
    adopt(client)
    args = state(db)
    message = SimpleNamespace(text="今天训练取消，改成低碳日", request_id="agent-day-change-01", thread_id="a", session_id=None)
    candidate = propose_nutrition(db, message, {"day": TODAY, "day_type": "low", "context_version": args["context_version"],
        "source_quote": message.text, "reason": "用户选择只调整今天"})
    assert state(db)["days"][0]["calendar"]["day_type"] == "high"
    assert candidate["origin"] == "adopted_targets_day_change" and candidate["plan"]["targets"]["low"]["carbs"] == 100
    assert client.post(f"/api/nutrition/proposals/{candidate['id']}/confirm", json={}).status_code == 200
    assert state(db)["days"][0]["calendar"]["day_type"] == "low"
    assert state(db, TODAY+timedelta(days=1))["days"][0]["calendar"]["day_type"] == "medium"
    with pytest.raises(HTTPException) as error:
        proposal_status(db, candidate["id"], SimpleNamespace(thread_id="b", session_id=None))
    assert error.value.status_code == 404


def test_agent_reads_state_then_only_prepares_real_candidate(app):
    """用实际 Agent 工具链取上下文版本，候选没有确认权限且不自动生效。"""
    db = app.state.db

    def candidate(messages, tools):
        """后续工具参数必须取真实状态版本，不能使用夹具伪造 hash。"""
        current = json.loads(messages[-1]["content"])
        return call("propose_nutrition_plan", {"plan": plan(), "context_version": current["context_version"],
            "source_quote": "安排一周碳循环", "reason": "合成测试按用户目标准备"})

    provider = ScriptedProvider([call("delegate", {"agent": "nutrition", "task": "安排一周碳循环"}),
        call("get_nutrition_state", {"start_date": TODAY.isoformat(), "end_date": (TODAY+timedelta(days=6)).isoformat()}),
        candidate, {"role": "assistant", "content": "饮食候选已准备，等待本人核对。"}, {"role": "assistant", "content": "已准备待核对候选，尚未生效。"}])
    result, _, _ = run(db, provider, "安排一周碳循环", request_id="nutrition-agent-01")
    assert any(card["type"] == "nutrition_plan" for card in result["cards"])
    assert len(db.list("nutrition_plan_proposals")) == 1 and not db.list("nutrition_calendar")
    root_state = json.loads(provider.seen[0][0][-2]["content"])["current_state"]
    child_state = json.loads(provider.seen[1][0][-1]["content"])["current_state"]
    assert child_state["current_date"] == root_state["current_date"] and child_state["timezone"] == "Asia/Shanghai"


def test_longitudinal_400_days_uses_all_records_and_targets_not_detail_limit(client, app):
    """一年以上统计不靠最近七轮或31条明细；未声明完整的摄入不冒充全天总量。"""
    db = app.state.db
    start = TODAY-timedelta(days=399)
    for number in range(400):
        meal(db, f"year-meal-{number:04}", day=start+timedelta(days=number))
    adopt(client, plan(start, start+timedelta(days=365)), "first-year-goals")
    adopt(client, plan(start+timedelta(days=366), TODAY), "remaining-year-goals")
    result = state(db, start, TODAY, limit=1)
    assert result["days_truncated"] and len(result["days"]) == 1
    assert result["summary"]["target_days"] == 400 and result["summary"]["protein"]["target_grams"] == 56000
    assert result["summary"]["protein"]["known_intake_grams"] == 8000
    assert result["summary"]["protein"]["fully_comparable_days"] == 0


@pytest.mark.parametrize("changes", [{"cycle": ["unknown"]}, {"cycle": ["regular"]},
    {"title": " "}, {"end_date": "2026-10-16"}, {"end_date": "2027-10-18"},
    {"targets": {"low": {"protein": 140, "carbs": 300, "fat": 60}, "high": {"protein": 140, "carbs": 100, "fat": 60}}}])
def test_cycle_trust_boundary(changes):
    """拒绝缺日型、倒序碳量和非法日期，不能用验证通过暗示医学适用。"""
    with pytest.raises(ValueError):
        NutritionPlan.model_validate({**plan(), **changes})


@pytest.mark.parametrize("target", [{"protein": True, "carbs": 200, "fat": 60}, {"protein": 140, "carbs": float("nan"), "fat": 60},
    {"protein": 0, "carbs": 0, "fat": 0}, {"protein": -1, "carbs": 200, "fat": 60}])
def test_macro_boundary(target):
    """布尔、负数、NaN及全零占位不能进入目标计算。"""
    with pytest.raises(ValueError):
        MacroTarget.model_validate(target)


def test_future_completion_auth_and_mutation_boundaries(client, app):
    """未来餐不能声明已记全，模型目录没有采用或完整性写入工具。"""
    from fitness_agent.agent_tools import CATALOG

    assert not any("confirm" in name or "intake_review" in name for name in CATALOG)
    assert client.post(f"/api/nutrition/days/{TODAY+timedelta(days=1)}/intake-review", json={"complete": True, "revision": 0, "meals_version": "0"*64}).status_code == 422
    client.headers.pop("X-Access-Token")
    assert client.get("/api/nutrition").status_code == 401
    assert client.post("/api/nutrition/proposals", json={"request_id": "not-authenticated", "plan": plan()}).status_code == 401
    with pytest.raises(ValueError):
        NutritionWindow.model_validate({"limit": True})
    with pytest.raises(ValueError):
        NutritionProposal.model_validate({"plan": plan(), "day": TODAY, "day_type": "low", "context_version": "0"*64, "source_quote": "原话", "reason": "理由"})


def test_current_completion_revision_prevents_concurrent_tab_overwrite(client, app):
    """同餐版本也不能让旧页面取消另一页刚确认的完整性。"""
    db = app.state.db
    meal(db, item={"grams": 1000})
    adopt(client)
    before = state(db)["days"][0]
    request = {"complete": True, "revision": before["review_revision"], "meals_version": before["meals_version"]}
    assert client.post(f"/api/nutrition/days/{TODAY}/intake-review", json=request).status_code == 200
    assert client.post(f"/api/nutrition/days/{TODAY}/intake-review", json={**request, "complete": False}).status_code == 409
    current = state(db)["days"][0]
    assert current["all_intake_recorded"] and current["actual"]["protein"]["remaining_grams"] == -60
    assert current["actual_macro_energy_kcal"] == 2900 and current["remaining_macro_energy_kcal"] == -690


def test_nutrition_card_only_history_is_private_but_locator_survives():
    """旧卡无内部工具消息时也不重放个人目标，只保留可重查候选编号。"""
    from fitness_agent.context_management import project_turn

    old = {"id": "old-nutrition", "text": "PRIVATE_USER_DATA", "status": "completed", "card": {
        "type": "answer", "text": "PRIVATE_TARGET", "cards": [{"nutrition_plan": {"id": "candidate", "source_quote": "PRIVATE_QUOTE"}}]}}
    projected = project_turn(old)
    assert projected["private_projection"] and "PRIVATE" not in json.dumps(projected["messages"])
    assert projected["nutrition_proposal_ids"] == ["candidate"]


def test_resume_nutrition_observation_rechecks_sources(app):
    """中断续接不重新调用模型取旧目标；事实改变后拒绝继续旧判断。"""
    from fitness_agent.providers import ProviderError

    def fail(messages, tools):
        """在真实工具完成后模拟供应商中断。"""
        raise ProviderError("合成中断")

    db = app.state.db
    query = {"start_date": TODAY.isoformat(), "end_date": TODAY.isoformat()}
    with pytest.raises(ProviderError):
        run(db, ScriptedProvider([call("delegate", {"agent": "nutrition", "task": "查看今日饮食"}), call("get_nutrition_state", query),
                                 {"role": "assistant", "content": "当前尚无目标或完整记录。"}, fail]), request_id="nutrition-resume-01")
    resumed = ScriptedProvider([{"role": "assistant", "content": "当前尚无已采用目标或完整实际记录。"}])
    card, _, _ = run(db, resumed, request_id="nutrition-resume-01")
    assert len(resumed.seen) == 1 and "尚无" in card["text"]
    with pytest.raises(ProviderError):
        run(db, ScriptedProvider([call("delegate", {"agent": "nutrition", "task": "查看今日饮食"}), call("get_nutrition_state", query),
                                 {"role": "assistant", "content": "当前尚无目标或完整记录。"}, fail]), request_id="nutrition-resume-02")
    meal(db)
    with pytest.raises(ValueError, match="饮食目标、记录或适用限制已变化"):
        run(db, ScriptedProvider([]), request_id="nutrition-resume-02")


def test_agent_cannot_invent_past_goal_or_ignore_scope_version(app):
    """当前状态版本必须覆盖同一日期范围，原话必须存在，过去安排不能由模型补造。"""
    db = app.state.db
    message = SimpleNamespace(text="安排下周饮食", request_id="nutrition-boundary-01", thread_id="a", session_id=None)
    source = state(db)
    request = {"plan": plan(), "context_version": source["context_version"], "source_quote": message.text, "reason": "用户请求"}
    with pytest.raises(HTTPException) as mismatch:
        propose_nutrition(db, message, request)
    assert mismatch.value.status_code == 409
    with pytest.raises(HTTPException) as quote:
        propose_nutrition(db, message, {**request, "source_quote": "伪造的用户原话"})
    assert quote.value.status_code == 422
    with pytest.raises(HTTPException) as past:
        propose_nutrition(db, message, {**request, "plan": plan(TODAY-timedelta(days=1), TODAY)})
    assert past.value.status_code == 422 and not db.list("nutrition_plan_proposals")


def test_user_edit_can_change_macros_but_not_confirmed_date_range(client, app):
    """人工核对可修正模型值，改变作用日期必须重新预览，确认重试不能覆盖另一份内容。"""
    proposal = preview(client)
    edited = plan()
    edited["end_date"] = TODAY.isoformat()
    assert client.post(f"/api/nutrition/proposals/{proposal['id']}/confirm", json={"plan": edited}).status_code == 422
    edited = plan()
    edited["targets"]["high"]["protein"] = 150
    assert client.post(f"/api/nutrition/proposals/{proposal['id']}/confirm", json={"plan": edited}).status_code == 200
    assert state(app.state.db)["days"][0]["target"]["protein"] == 150
    assert client.post(f"/api/nutrition/proposals/{proposal['id']}/confirm", json={"plan": plan()}).status_code == 409


def test_real_sized_week_state_keeps_tools_available_until_candidate_exists(app):
    """按真实8192输出预留和整周明细测试，压缩空日后还能创建候选，不只输出一张表。"""
    db = app.state.db
    meal(db)
    meal(db, "unknown-lunch-01", item={"grams": None, "protein_per_100g": None, "carbs_per_100g": None, "fat_per_100g": None})
    window = {"start_date": TODAY.isoformat(), "end_date": (TODAY+timedelta(days=6)).isoformat(), "limit": 7}
    original = nutrition_state(db, window)
    raw = json.dumps(original, ensure_ascii=False)
    projected = nutrition_for_model(original)
    assert projected["context_version"] == original["context_version"] and len(json.dumps(projected, ensure_ascii=False).encode()) < len(raw.encode())
    assert projected["days"][0]["actual"]["protein"]["remaining_grams"] is None
    assert "不能断言还有缺口" in projected["notice"]
    assert "不能按零" in projected["days"][1]["actual"] and json.dumps(original, ensure_ascii=False) == raw
    from fitness_agent.agent_runtime import AgentRuntime

    forwarded = AgentRuntime.evidence([{"id": "week-state", "tool": "get_nutrition_state", "arguments": window, "result": original}])
    assert forwarded[0]["result"] == projected and json.dumps(original, ensure_ascii=False) == raw

    def candidate(messages, tools):
        """本轮必须仍能提供候选工具，不能因未记录日的冗余字段提前收尾。"""
        assert any(tool["function"]["name"] == "propose_nutrition_plan" for tool in tools)
        result = json.loads(messages[-1]["content"])
        return call("propose_nutrition_plan", {"plan": plan(), "context_version": result["context_version"],
                    "source_quote": "安排一周碳循环", "reason": "准备可核对日历"})

    provider = ScriptedProvider([call("delegate", {"agent": "nutrition", "task": "安排一周碳循环"}), call("get_nutrition_state", window),
        candidate, {"role": "assistant", "content": "饮食候选待核对。"}, {"role": "assistant", "content": "已准备候选，尚未采用。"}])
    provider.settings.chat_max_output_tokens = 8192
    card, _, _ = run(db, provider, "安排一周碳循环", request_id="nutrition-week-budget-01")
    assert any(item["type"] == "nutrition_plan" for item in card["cards"])
    assert not db.list("nutrition_calendar")


def test_nutrition_review_identifiers_come_from_typed_fact_sources():
    """复查接受真正提供的计划/身体约束编号，不从用户自由文本中捞伪造编号。"""
    from fitness_agent.answer_quality import evidence_identifiers

    packet = {"evidence": [
        {"id": "state-fact", "tool": "get_nutrition_state", "result": {"plans": [{"id": "adopted-plan"}], "constraints": [{"id": "body-record"}], "profile": {"goal": "FAKE_ID"}}},
        {"id": "proposal-fact", "tool": "propose_nutrition_plan", "result": {"id": "actual-candidate"}},
    ]}
    assert evidence_identifiers(packet) == {"state-fact", "proposal-fact", "adopted-plan", "body-record", "actual-candidate"}


def test_only_nutrition_role_can_prepare_quantitative_diet_goal(app):
    """复杂目标定义只交给饮食角色，协调器幻觉调用也被执行权限拒绝。"""
    from fitness_agent.agent_harness import AgentHarness

    assert "propose_nutrition_plan" in AgentHarness.allowed_tools("nutrition")
    coordinator = AgentHarness.allowed_tools("coordinator")
    assert {"get_nutrition_state", "apply_carb_cycle"} <= coordinator
    assert not ({"get_nutrition_plan_proposal", "propose_nutrition_plan"} & coordinator)
    assert all("propose_nutrition_plan" not in AgentHarness.allowed_tools(role) for role in ("coordinator", "training", "body", "history", "knowledge"))
    provider = ScriptedProvider([call("propose_nutrition_plan", {"plan": plan(), "source_quote": "安排饮食", "reason": "测试", "context_version": "0"*64}),
        {"role": "assistant", "content": "应先委派饮食角色准备候选。"}])
    card, _, _ = run(app.state.db, provider, "安排饮食", request_id="nutrition-role-boundary")
    assert not app.state.db.list("nutrition_plan_proposals")
    assert any("没有此工具权限" in row.get("error", "") for row in card["trace"])
