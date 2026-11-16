"""模板交接核对真实参数、来源与平替，不把手工交付称为原生导入。"""
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from fitness_agent.api import create_app
from fitness_agent.config import Settings
from fitness_agent.models import WorkoutItem
from fitness_agent.xunji_movements import movement_names


@pytest.fixture
def client(tmp_path):
    """所有交接验收均使用隔离数据库，不接触用户训练数据。"""
    app = create_app(Settings(data_dir=tmp_path, access_token="template-test", _env_file=None), run_workers=False)
    with TestClient(app, headers={"X-Access-Token": "template-test"}) as instance:
        yield instance, app.state.db


def seed(db, **changes):
    """构造带视频明确出处的方案，并允许针对验收修改个别字段。"""
    evidence = {"value": 3, "kind": "explicit", "scope": "prescription", "source_id": "video",
                "start_seconds": 65, "quote": "做三组", "needs_review": False}
    item = WorkoutItem(id="main", name="划船", variant="单臂", sets=evidence).model_dump()
    item.update(changes)
    plan = {"id": "plan", "title": "背部模板", "kind": "original", "items": [item], "source_id": "video"}
    db.put("sources", "video", {"id": "video", "kind": "upload", "title": "原始视频"})
    db.put("plans", "plan", plan)
    return plan


def test_manual_handoff_preserves_missing_and_source_without_any_writes(client):
    """缺项和原句可以逐项核对，预览不能创建训练或声称已经导入。"""
    api, db = client
    before = deepcopy(seed(db))
    response = api.post("/api/xunji/templates/plan/preview", json={})
    assert response.status_code == 200
    result = response.json()
    assert result["format"] == "manual" and result["native_import_verified"] is False and result["payload"] is None
    assert result["items"][0]["sets"] == 3 and result["items"][0]["reps"] is None
    assert "做三组" in result["text"] and "01:05" in result["text"] and "尚未导入训记" in result["text"]
    assert db.get("plans", "plan") == before and db.list("sessions") == [] and db.list("sets") == []


def test_example_and_creator_actual_numbers_do_not_become_prescription(client):
    """博主实际次数和举例参数不升级为可执行的计划组次。"""
    api, db = client
    seed(db, sets={"value": 5, "kind": "explicit", "scope": "example"},
         reps={"value": 8, "kind": "explicit", "scope": "creator_actual"})
    result = api.post("/api/xunji/templates/plan/preview", json={}).json()
    assert result["items"][0]["sets"] is None and result["items"][0]["reps"] is None
    assert "组数待填写" in result["text"] and "每组次数：8" not in result["text"]


def test_handoff_uses_selected_alternative_and_preserves_combination(client):
    """已选择平替进入交付稿及组合顺序，不回退到原动作也不篡改方案。"""
    api, db = client
    plan = seed(db)
    alternative = WorkoutItem(id="alternative", name="下拉", role="alternative", alternative_to="main").model_dump()
    second = WorkoutItem(id="second", name="俯卧撑").model_dump()
    plan["items"].extend([alternative, second])
    plan["combinations"] = [{"id": "group", "title": "拉推组合", "kind": "superset", "item_ids": ["main", "second"]}]
    db.put("plans", "plan", plan)
    result = api.post("/api/xunji/templates/plan/preview", json={"choices": {"main": "alternative"}}).json()
    assert result["items"][0]["id"] == "alternative"
    assert result["combinations"][0]["item_ids"] == ["alternative", "second"]
    assert "拉推组合" in result["text"] and "轮数复制" in result["text"]
    assert db.get("plans", "plan")["combinations"][0]["item_ids"] == ["main", "second"]
    assert api.post("/api/xunji/templates/plan/preview", json={"choices": {"main": "second"}}).status_code == 422


def test_official_name_selection_is_validated_and_only_changes_handoff(client):
    """用户明确选择标准名后可用于交接；未知名和未选动作编号拒绝。"""
    api, db = client
    seed(db)
    name = movement_names()[0]
    result = api.post("/api/xunji/templates/plan/preview", json={"names": {"main": name}}).json()
    assert result["items"][0]["canonical_name"] == name
    assert db.get("plans", "plan")["items"][0]["name"] == "划船"
    assert api.post("/api/xunji/templates/plan/preview", json={"names": {"main": "不存在的官方动作名"}}).status_code == 422
    assert api.post("/api/xunji/templates/plan/preview", json={"names": {"unknown": name}}).status_code == 422


def test_pending_review_remains_visible_and_deleted_plan_is_unavailable(client):
    """交付稿不掩盖未审核证据，删除计划也不能从旧链接继续交付。"""
    api, db = client
    plan = seed(db, reps={"value": 8, "kind": "inferred", "needs_review": True})
    result = api.post("/api/xunji/templates/plan/preview", json={}).json()
    assert result["has_pending_review"] and result["items"][0]["reps"] is None
    plan["deleted_at"] = "2026-10-05T00:00:00Z"
    db.put("plans", "plan", plan)
    assert api.post("/api/xunji/templates/plan/preview", json={}).status_code == 409
    assert api.post("/api/xunji/templates/plan/preview", json={}, headers={"X-Access-Token": ""}).status_code == 401
