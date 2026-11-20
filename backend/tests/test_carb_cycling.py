"""碳循环的预算、日型、输入边界及现有日历保存链路，全部使用隔离数据。"""
import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from test_agents import ScriptedProvider, call, run
from test_nutrition_planning import app, client, meal

from fitness_agent.agent_tools import READ_TOOLS, AgentTools
from fitness_agent.context_management import project_turn
from fitness_agent.db import now
from fitness_agent.nutrition_planning import CarbCycleCalculation, calculate_carb_cycle


def inputs(**changes):
    """平均热量只是合成算术输入，日期不依赖测试运行当天。"""
    return {"title": "合成碳循环", "start_date": "2026-10-17", "end_date": "2026-10-23",
        "average_kcal": 2100, "protein_grams": 140, "fat_grams": 60,
        "cycle": ["high", "medium", "low", "high", "medium", "medium", "low"], **changes}


@pytest.mark.parametrize("length", [1, 7, 10, 14, 31, 366])
@pytest.mark.parametrize("cycle", [["high", "medium", "low", "high", "medium", "medium", "low"],
    ["high", "high", "high", "high", "high", "high", "low"], ["medium"]*7,
    ["high", "medium", "low", "high", "medium", "low", "medium", "high", "low"]])
def test_budget_tracks_applied_dates_including_partial_weeks(length, cycle):
    """日型数改变与不满周时仍保持总预算，蛋白质/脂肪不随高低碳漂移。"""
    value = inputs(cycle=cycle, end_date=(date(2026, 10, 17)+timedelta(days=length-1)).isoformat(), average_kcal=2137.3)
    result = calculate_carb_cycle(value)
    assert len(result["days"]) == length
    assert [row["day_type"] for row in result["days"]] == [cycle[index % len(cycle)] for index in range(length)]
    assert all(row["target"]["protein"] == 140 and row["target"]["fat"] == 60 for row in result["days"])
    actual = sum(4*row["target"]["protein"]+4*row["target"]["carbs"]+9*row["target"]["fat"] for row in result["days"])
    assert actual == pytest.approx(2137.3*length, abs=length*.020001)
    assert result["summary"]["total_kcal"] == pytest.approx(actual)
    assert result["summary"]["rounding_difference_kcal"] == pytest.approx(actual-2137.3*length, abs=.0001)
    carbs = [result["plan"]["targets"][kind]["carbs"] for kind in ("low", "medium", "high") if kind in cycle]
    assert all(a < b for a, b in zip(carbs, carbs[1:]))


@pytest.mark.parametrize("changes", [
    {"average_kcal": 1100}, {"average_kcal": "2100"}, {"protein_grams": True}, {"fat_grams": None},
    {"average_kcal": float("inf")}, {"protein_grams": float("nan")}, {"cycle": []}, {"cycle": ["high"]*29},
    {"cycle": ["regular"]*7}, {"carb_weights": {"low": 1, "medium": 1, "high": 2}},
    {"carb_weights": {"low": .5, "high": 2}}, {"carb_weights": {"low": 0, "medium": 1, "high": 2}},
    {"start_date": "2026-10-24"}, {"end_date": "2027-10-18"}, {"title": " "},
])
def test_missing_infeasible_and_nonnumeric_inputs_are_not_silently_filled(changes):
    """技术校验阻止未知补零、无碳水余额和含混的日型权重。"""
    with pytest.raises(ValidationError):
        calculate_carb_cycle(inputs(**changes))


def test_weights_scale_allocation_but_not_budget_and_keep_explicit_zero():
    """同比放大权重不改变分配，明确的零脂肪仍为零而非缺失。"""
    one = calculate_carb_cycle(inputs(fat_grams=0))
    two = calculate_carb_cycle(inputs(fat_grams=0, carb_weights={"low": 1.5, "medium": 2, "high": 2.5}))
    assert one["plan"]["targets"] == two["plan"]["targets"]
    assert all(row["target"]["fat"] == 0 for row in one["days"])
    assert two["summary"]["total_kcal"] == 14700


def test_calculate_preview_confirm_reload_and_meals_remain_separate(client, app):
    """真实 API 算完不入日历，确认后可重读，高低碳不会修改实际餐或重复采用。"""
    db = app.state.db
    recorded = meal(db)
    with db.connect() as conn:
        original_meals = [dict(row) for row in conn.execute("SELECT * FROM personal_records ORDER BY id")]
    assert len(original_meals) == 1
    calculated = client.post("/api/nutrition/carb-cycling/calculate", json=inputs())
    assert calculated.status_code == 200, calculated.text
    assert not db.list("nutrition_plan_proposals") and not db.list("nutrition_calendar")
    plan = calculated.json()["plan"]
    pending = client.post("/api/nutrition/proposals", json={"request_id": "carb-cycle-save-01", "plan": plan}).json()
    assert not db.list("nutrition_calendar")
    assert pending["preview"]["total_days"] == 7
    endpoint = f"/api/nutrition/proposals/{pending['id']}/confirm"
    response = client.post(endpoint, json={"plan": plan})
    assert response.status_code == 200, response.text
    assert client.post(endpoint, json={"plan": plan}).json() == response.json()
    calendar = client.get("/api/nutrition?start_date=2026-10-17&end_date=2026-10-23").json()
    assert [row["calendar"]["day_type"] for row in calendar["days"]] == inputs()["cycle"]
    assert sum(row["target"]["macro_energy_kcal"] for row in calendar["days"]) == 14700
    with db.connect() as conn:
        assert [dict(row) for row in conn.execute("SELECT * FROM personal_records ORDER BY id")] == original_meals
    assert recorded["id"] and len(db.list("nutrition_calendar_revisions")) == 7


def test_endpoint_requires_authentication_and_invalid_calculation_does_not_write(client, app):
    """新的计算入口复用全局鉴权，非法输入不产生候选或日历。"""
    client.headers.pop("X-Access-Token")
    assert client.post("/api/nutrition/carb-cycling/calculate", json=inputs()).status_code == 401
    client.headers["X-Access-Token"] = "nutrition-test"
    assert client.post("/api/nutrition/carb-cycling/calculate", json=inputs(average_kcal=1000)).status_code == 422
    assert not app.state.db.list("nutrition_plan_proposals")
    assert not app.state.db.list("nutrition_calendar")


def test_agent_tool_uses_same_calculation_without_writes_or_cards(app):
    """主 Agent 与专业角色可按需读取计算，工具没有保存或采用权限。"""
    assert "calculate_carb_cycle" in READ_TOOLS
    tools = AgentTools(app.state.db, SimpleNamespace(session_id=None, thread_id=None), [])
    result = tools.invoke("calculate_carb_cycle", inputs(), "carb-calculation-only")
    assert result == calculate_carb_cycle(CarbCycleCalculation.model_validate(inputs()))
    assert tools.cards == [] and not app.state.db.list("nutrition_calendar")


def test_agent_applies_nine_day_cycle_across_month_and_retries(client, app):
    """Agent 正式写入由起始日展开，绑定新鲜依据，重试不多写日历版本。"""
    from fitness_agent.conversation import Message
    from fitness_agent.nutrition_planning import nutrition_state

    db = app.state.db
    start, end = "2026-10-28", "2026-11-05"
    kinds = ["medium", "low", "medium", "high", "low", "medium", "low", "high", "medium"]
    span = {"start_date": start, "end_date": end}
    bases = nutrition_state(db, span)
    data = inputs(start_date=start, end_date=None, cycle=kinds, context_version=bases["context_version"],
                  training_notes="第8天长耐力训练，第9天轻量技术练习")
    user = Message(text="把这个训练周期写到饮食计划", request_id="nine-day-cycle-test")
    agent = AgentTools(db, user, [])
    command = {**data, "source_quote": user.text}
    preview = calculate_carb_cycle({key: value for key, value in data.items() if key != "context_version"})
    assert preview["plan"]["end_date"] == end and not db.list("nutrition_calendar")
    receipt = agent.invoke("apply_carb_cycle", command, "apply")
    assert receipt["write"] and receipt["result"]["status"] == "confirmed"
    assert agent.invoke("apply_carb_cycle", command, "retry") == receipt
    days = client.get("/api/nutrition", params=span).json()["days"]
    assert [row["calendar"]["day_type"] for row in days] == kinds
    assert [row["calendar"]["cycle_offset"] for row in days] == list(range(9))
    assert days[7]["date"] == "2026-11-04" and days[8]["date"] == end
    assert all(row["calendar"]["plan_id"] == receipt["result"]["saved_plan_id"] for row in days)
    assert len(db.list("nutrition_calendar_revisions")) == 9

    second = AgentTools(db, Message(text=user.text, request_id="stale-nine-cycle"), [])
    with pytest.raises(HTTPException, match="饮食依据已变化"):
        second.invoke("apply_carb_cycle", command, "stale")
    assert len(db.list("nutrition_plan_proposals")) == 1
    assert len(db.list("nutrition_calendar_revisions")) == 9


def test_calculated_cycle_survives_private_history_for_followup(app):
    """同主题追问能复用九天数值和权重，同时不重放身体观察、原话及自由文本。"""
    data = inputs(cycle=["medium"]*8+["high"], end_date=None, training_notes="合成个人备注")
    evaluation = calculate_carb_cycle(data)
    turn = {"id": "cycle-evaluation", "status": "completed", "created_at": now(), "model_messages": [
        {"role": "user", "content": "合成原话"},
        call("get_body_constraints", {}, "constraints"),
        {"role": "tool", "tool_call_id": "constraints", "content": '{"private":"合成身体观察"}'},
        call("calculate_carb_cycle", data, "calc"),
        {"role": "tool", "tool_call_id": "calc", "content": json.dumps(evaluation, ensure_ascii=False)},
    ]}
    projected = project_turn(turn)
    assert projected["private_projection"]
    context = projected["messages"][0]["content"]
    saved = json.loads(context)["carb_cycle_calculation"]
    assert saved["cycle"] == data["cycle"] and saved["end_date"] == "2026-10-25"
    assert saved["average_kcal"] == data["average_kcal"] and saved["carb_weights"]["high"] == 1.25
    assert "合成" not in context
    db = app.state.db
    db.put("chat_turns", turn["id"], turn)
    text = "按刚才算好的日型写进饮食计划"

    def read_range(messages, tools):
        """追问先用上轮保留的计算依据读取对应日期，目录一次加载。"""
        assert "carb_cycle_calculation" in json.dumps(messages)
        assert {"get_nutrition_state", "apply_carb_cycle"} <= {tool["function"]["name"] for tool in tools}
        return call("get_nutrition_state", {"start_date": saved["start_date"], "end_date": saved["end_date"]}, "state")

    def apply(messages, tools):
        """把实际读取的版本交给正式写入工具。"""
        version = json.loads(messages[-1]["content"])["context_version"]
        return call("apply_carb_cycle", {**saved, "source_quote": text, "context_version": version}, "apply")

    def acknowledge(messages, tools):
        """以服务端已采用的回执确认生效。"""
        receipt = json.loads(messages[-1]["content"])
        assert receipt["result"]["status"] == "confirmed" and receipt["result"]["saved_plan_id"]
        return {"role": "assistant", "content": "九天碳循环已写入饮食计划。"}

    provider = ScriptedProvider([call("load_tools", {"names": ["get_nutrition_state", "apply_carb_cycle"]}),
                                read_range, apply, acknowledge])
    provider.settings.chat_tool_mode = "progressive"
    card, _, _ = run(db, provider, text=text, request_id="follow-up-cycle-test")
    assert "已写入" in card["text"] and len(db.list("nutrition_calendar")) == 9
