"""合成饮食库贯通网页、正式 Agent 工具、餐次修订与历史。"""
import json

import pytest

from test_agents import ScriptedProvider, call, run
from test_nutrition_planning import app, client
from test_system_actions import execute

from fitness_agent.conversation import Message
from fitness_agent.system_actions import system_action

FOODS = "/api/nutrition/foods"
RECORDS = "/api/personal-records"


def test_estimate_once_reuse_and_preserve_history(app, client):
    """食堂套餐只估一次；同餐支持小数份、不同来源、零与未知，修订库不会改旧餐。"""
    db = app.state.db
    dish = {"name": "合成一荤两素", "serving": "一盘带米饭", "source": "estimate", "category": "dish",
            "nutrition": {"protein": 25, "carbs": 60, "kcal": 530}}
    first = execute(db, "POST " + FOODS, {"body": dish}, request="food-import-1")["result"]
    assert client.post(FOODS, json=dish).json()["id"] == first["id"]
    assert client.get(RECORDS).json()["total"] == 0
    milk = {"name": "合成奶", "serving": "一盒", "basis": "per_100ml", "serving_size": 250, "source": "label",
            "nutrition": {"protein": 4, "fat": 0, "carbs": 5, "kcal": 50}}
    milk_row = client.post(FOODS, json=milk).json()
    lookup = system_action(db, Message(text="中午还是那份一荤两素", request_id="food-lookup"),
                           {"action": "GET " + FOODS, "mode": "execute", "parameters": {"query": {"query": "一荤"}}})
    assert lookup["result"]["foods"] == [first]
    items = [{"name": f["name"], "library_ref": {"id": f["id"], "revision": 1, "servings": qty}}
             for f, qty in ((first, 1), (milk_row, 0.5))]
    data = {"kind": "meal", "event_date": "2026-10-17", "meal": "lunch", "items": items}
    saved = execute(db, "POST " + RECORDS, {"body": {"record": data}}, request="food-log-1")["result"]
    assert saved["totals"]["protein"]["total_grams"] == 30
    assert saved["totals"]["fat"]["known_grams"] == 0 and not saved["totals"]["fat"]["complete"]
    assert saved["totals"]["known_energy_kcal"] == 592.5
    assert saved["totals"]["estimated_items"] == 1
    assert all(item["grams"] is None for item in saved["record"]["items"])
    changed = client.put(FOODS + "/" + first["id"], json={**dish, "nutrition": {"protein": 35}, "revision": 1})
    assert changed.json()["revision"] == 2
    old = client.get(RECORDS, params={"start_date": "2026-10-17", "end_date": "2026-10-17"}).json()["records"]
    assert len(old) == 1 and old[0]["totals"]["protein"]["total_grams"] == 30
    # 重试原餐、修订份数都必须沿用原版本；不能相信请求里改写过的营养快照。
    edited = saved["record"]
    edited["items"][0]["library_ref"]["servings"] = 0.5
    edited["items"][0]["per_serving"]["protein"] = 999
    response = client.put(RECORDS + "/" + saved["id"], json={"revision": 1, "record": edited})
    assert response.json()["totals"]["protein"]["total_grams"] == 17.5
    items[0]["library_ref"]["revision"] = 2
    new = client.post(RECORDS, json={"request_id": "next-meal-01", "record": data})
    assert new.json()["totals"]["protein"]["total_grams"] == 40
    assert client.post(RECORDS, json={"request_id": "next-meal-01", "record": data}).json()["id"] == new.json()["id"]


def test_label_basis_conflicts_and_unknown_reference(client):
    """包装按质量换算；名称歧义、过期编辑和不存在的版本都不能偷换或写错。"""
    food = {"name": "合成酵母面包", "serving": "一片", "basis": "per_100g", "serving_size": 45,
            "source": "label", "nutrition": {"carbs": 40}}
    row = client.post(FOODS, json=food).json()
    assert row["per_serving"]["carbs"] == 18 and row["per_serving"]["fat"] is None
    assert client.post(FOODS, json={**food, "serving_size": 60}).status_code == 409
    assert client.put(FOODS+"/"+row["id"], json={**food, "revision": 3}).status_code == 409
    assert client.post(FOODS, json={**food, "serving_size": None}).status_code == 422
    assert client.post(FOODS, json={**food, "nutrition": {}}).status_code == 422
    item = {"name": food["name"], "library_ref": {"id": row["id"], "revision": 7, "servings": 1}}
    record = {"kind": "meal", "event_date": "2026-10-17", "items": [item]}
    assert client.post(RECORDS, json={"request_id": "bad-food-01", "record": record}).status_code == 422
    assert client.get(RECORDS).json()["total"] == 0


@pytest.mark.parametrize("size,serving", [(40, "一片 40 克"), (250, "一瓶 250 毫升"), (None, "一碗")])
def test_agent_saves_per_serving_once_regardless_of_physical_size(app, client, size, serving):
    """已按份计算的值不因附带重量或容量再缩放；重试不多出食物或餐次。"""
    body = {"name": "合成常吃食品", "serving": serving, "serving_size": size, "basis": "per_serving",
            "source": "label", "nutrition": {"protein": 6.5, "fat": 0, "kcal": 130}}
    receipt = execute(app.state.db, "POST " + FOODS, {"body": body}, request="serving-size-save")["result"]
    assert receipt["serving_size"] == size
    assert receipt["per_serving"] == {"protein": 6.5, "fat": 0, "kcal": 130, "carbs": None}
    assert client.post(FOODS, json=body).json()["id"] == receipt["id"]
    updated = client.put(FOODS+"/"+receipt["id"], json={**body, "notes": "更正备注", "revision": 1}).json()
    assert updated["serving_size"] == size and updated["per_serving"] == receipt["per_serving"]
    assert len(client.get(FOODS).json()["foods"]) == 1 and client.get(RECORDS).json()["total"] == 0


def test_agent_can_correct_a_missing_size_from_validation_feedback(app, client):
    """正式工具回传缺哪一项和单位，原条目可按提示纠正。"""
    body = {"name": "合成饮品", "serving": "一瓶", "basis": "per_100ml", "nutrition": {"protein": 4}, "source": "label"}
    with pytest.raises(ValueError, match="serving_size.*毫升数"):
        execute(app.state.db, "POST " + FOODS, {"body": body}, request="missing-volume")
    assert client.get(FOODS).json()["foods"] == []
    body["serving_size"] = 200
    result = execute(app.state.db, "POST " + FOODS, {"body": body}, request="missing-volume")["result"]
    assert result["per_serving"]["protein"] == 8


def test_chat_import_then_log_from_returned_food(app, client):
    """两次聊天使用真正的工具回执；后一轮只引用份数，不能抄写或重估营养。"""
    db = app.state.db
    text = "这款合成蛋白粉每勺有20克蛋白质，存到饮食库"
    food = {"name": "合成蛋白粉", "serving": "一勺", "nutrition": {"protein": 20}, "source": "label"}
    add = call("system_action", {"mode": "execute", "action": "POST "+FOODS,
               "source_quote": text, "parameters": {"body": food}})
    run(db, ScriptedProvider([add, {"role": "assistant", "content": "已存为每勺20克蛋白质。"}]), text)
    text = "今天加餐喝了半勺上次那款蛋白粉"

    def log_found_food(messages, tools):
        """工具返回本人的条目与版本后，才能构造实际摄入记录。"""
        row, = json.loads(messages[-1]["content"])["result"]["foods"]
        record = {"kind": "meal", "meal": "snack", "event_date": "2026-10-17", "items": [
            {"name": row["name"], "library_ref": {"id": row["id"], "revision": row["revision"], "servings": 0.5}}]}
        return call("system_action", {"mode": "execute", "action": "POST "+RECORDS, "source_quote": text,
                    "parameters": {"body": {"record": record}}}, "log-serving")

    def answer(messages, tools):
        """读取已保存餐次的代码合计，验证给模型的实际证据。"""
        receipt = json.loads(messages[-1]["content"])
        assert receipt["status"] == "succeeded" and receipt["result"]["totals"]["protein"]["total_grams"] == 10
        return {"role": "assistant", "content": "加餐已记，半勺含10克蛋白质。"}

    find = call("system_action", {"mode": "execute", "action": "GET "+FOODS,
                "parameters": {"query": {"query": "蛋白粉"}}}, "lookup-powder")
    card, _, _ = run(db, ScriptedProvider([find, log_found_food, answer]), text)
    assert "10克" in card["text"]
    assert client.get(RECORDS, params={"start_date": "2026-10-17", "end_date": "2026-10-17"}).json()["total"] == 1
