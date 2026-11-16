import io
import re
import zipfile
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient
from legacy_fixtures import legacy_start

from fitness_agent.api import create_app
from fitness_agent.config import Settings
from fitness_agent.domain import draft_fields
from fitness_agent.models import WorkoutItem


@pytest.fixture
def app(tmp_path):
    """创建用于删除测试的应用实例。"""
    return create_app(Settings(data_dir=tmp_path, access_token="deletion-test", _env_file=None), run_workers=False)


@pytest.fixture
def client(app):
    """创建带删除测试令牌的测试客户端。"""
    with TestClient(app, headers={"X-Access-Token": "deletion-test"}) as result:
        yield result


def original(client, app):
    """写入来源与作业并保存返回原始计划。"""
    app.state.db.put("sources", "source", {
        "id": "source", "title": "划船视频", "duration_seconds": 60,
        "url": "https://www.bilibili.com/video/BVexample",
    })
    item = WorkoutItem(id="row", name="坐姿划船", source_id="source", start_seconds=10,
                       end_seconds=20).model_dump()
    app.state.db.put("jobs", "job", {
        "id": "job", "source_id": "source", "status": "review",
        "draft": {"title": "背部训练", "items": [item], "notes": []},
    })
    response = client.post("/api/jobs/job/save")
    assert response.status_code == 200, response.text
    return response.json()


def add_suggestion(app, plan, suggestion_id="suggestion"):
    """向数据库写入一条针对计划的建议。"""
    result = {**draft_fields(plan), "id": suggestion_id, "plan_id": plan["id"],
              "changes": [], "missing_information": []}
    app.state.db.put("suggestions", suggestion_id, result)
    return result


@pytest.mark.parametrize("kind", ["original", "personal"])
def test_delete_restore_and_lists_are_idempotent(client, app, kind):
    """验证删除、恢复与列表操作幂等。"""
    plan = original(client, app)
    if kind == "personal":
        plan = client.post(f"/api/plans/{plan['id']}/clone", json={}).json()
    url = f"/api/plans/{plan['id']}"
    deleted = client.delete(url)
    assert deleted.status_code == 200
    assert deleted.json()["id"] == plan["id"] and deleted.json()["deleted_at"]
    assert client.delete(url).json() == deleted.json()
    stored = app.state.db.get("plans", plan["id"])
    assert {key: stored[key] for key in plan if key not in ("deleted_at", "updated_at")} == {
        key: value for key, value in plan.items() if key not in ("deleted_at", "updated_at")}
    assert plan["id"] not in {p["id"] for p in client.get("/api/plans").json()}
    assert [p["id"] for p in client.get("/api/plans?deleted=true").json()] == [plan["id"]]
    assert client.get(url).status_code == 409
    restored = client.post(url + "/restore")
    assert restored.status_code == 200 and restored.json()["deleted_at"] is None
    assert restored.json()["items"] == plan["items"]
    assert client.post(url + "/restore").json() == restored.json()
    assert client.get(url).json() == restored.json()
    assert client.get("/api/plans?deleted=true").json() == []
    assert plan["id"] in {p["id"] for p in client.get("/api/plans").json()}


def test_legacy_plan_without_deletion_field_is_active_and_restore_does_not_change_it(client, app):
    """验证无删除字段的旧计划仍有效且恢复不会改变它。"""
    plan = original(client, app)
    del plan["deleted_at"]
    app.state.db.put("plans", plan["id"], plan)
    assert client.get("/api/plans").json() == [plan]
    assert client.get("/api/plans?deleted=true").json() == []
    assert client.post(f"/api/plans/{plan['id']}/restore").json() == plan


def test_deleted_plan_rejects_new_operations_and_import_save_without_reviving(client, app):
    """验证已删除计划拒绝新操作与导入保存且不会复活。"""
    plan = original(client, app)
    url = f"/api/plans/{plan['id']}"
    client.delete(url)
    attempts = [
        client.get(url), client.get(url + "/training-setup"),
        client.put(url, json=draft_fields(plan)), client.post(url + "/clone", json={}),
        client.post(url + "/suggestions", json={"request": "只有三十分钟"}),
        client.post("/api/jobs/job/save"),
        client.post("/api/sessions", json={"plan_id": plan["id"], "idempotency_key": "new-session"}),
    ]
    for result in attempts:
        assert result.status_code == 409, result.text
        assert "已删除" in result.json()["detail"] and "恢复" in result.json()["detail"]
    assert client.get("/api/plans").json() == []
    assert app.state.db.get("jobs", "job")["plan_id"] == plan["id"]
    assert len(app.state.db.list("plans")) == 1
    assert app.state.db.list("sessions") == []
    client.post(url + "/restore")
    assert client.post("/api/jobs/job/save").json()["id"] == plan["id"]


def test_deleted_personal_plan_cannot_be_edited(client, app):
    """验证已删除的个人计划无法被编辑。"""
    plan = client.post("/api/plans", json={"title": "个人安排", "items": [
        WorkoutItem(name="哑铃划船").model_dump()]}).json()
    url = f"/api/plans/{plan['id']}"
    client.delete(url)
    assert client.put(url, json={**draft_fields(plan), "title": "新标题"}).status_code == 409
    assert app.state.db.get("plans", plan["id"])["title"] == "个人安排"


def test_deleted_source_and_deleted_adoption_never_create_or_revive_personal_plan(client, app):
    """验证已删除来源与采纳不会创建或复活个人计划。"""
    plan = original(client, app)
    add_suggestion(app, plan)
    client.delete(f"/api/plans/{plan['id']}")
    assert client.post("/api/suggestions/suggestion/adopt").status_code == 409
    assert len(app.state.db.list("plans")) == 1
    client.post(f"/api/plans/{plan['id']}/restore")
    adopted = client.post("/api/suggestions/suggestion/adopt").json()
    client.delete(f"/api/plans/{adopted['id']}")
    assert client.post("/api/suggestions/suggestion/adopt").status_code == 409
    assert len(app.state.db.list("plans")) == 2
    assert app.state.db.get("plans", adopted["id"])["deleted_at"]
    client.post(f"/api/plans/{adopted['id']}/restore")
    assert client.post("/api/suggestions/suggestion/adopt").json()["id"] == adopted["id"]
    # Once adopted, the independent personal plan remains available if its parent is removed.
    client.delete(f"/api/plans/{plan['id']}")
    assert client.post("/api/suggestions/suggestion/adopt").json()["id"] == adopted["id"]


def test_history_snapshots_and_active_training_survive_plan_deletion(client, app):
    """验证历史快照与进行中的训练在计划删除后仍保留。"""
    plan = original(client, app)
    source_before = deepcopy(app.state.db.get("sources", "source"))
    exercises_before = deepcopy(app.state.db.list("exercises"))
    start = {"plan_id": plan["id"], "idempotency_key": "completed-session"}
    history = legacy_start(client, json=start).json()
    row = {"item_id": "row", "set_index": 1, "reps": 10, "weight_kg": 20}
    client.put(f"/api/sessions/{history['id']}/sets/check-one", json=row)
    client.post(f"/api/sessions/{history['id']}/complete", json={"feedback": "轻松"})
    history_before = client.get(f"/api/sessions/{history['id']}").json()
    active_start = {**start, "idempotency_key": "active-session"}
    active = legacy_start(client, json=active_start).json()
    snapshot = client.get(f"/api/sessions/{active['id']}").json()["plan"]
    client.delete(f"/api/plans/{plan['id']}")
    assert client.post("/api/sessions", json=active_start).json() == active
    assert client.post("/api/sessions", json={**active_start, "choices": {"row": "row"}}).status_code == 409
    assert client.post("/api/sessions", json={**start, "idempotency_key": "new-after-delete"}).status_code == 409
    saved = client.put(f"/api/sessions/{active['id']}/sets/check-one", json=row)
    assert saved.status_code == 200
    assert client.post(f"/api/sessions/{active['id']}/complete", json={}).status_code == 200
    assert client.get(f"/api/sessions/{active['id']}").json()["plan"] == snapshot
    assert client.get(f"/api/sessions/{history['id']}").json() == history_before
    assert len(client.get("/api/sessions").json()) == 2
    assert app.state.db.get("sources", "source") == source_before
    assert app.state.db.list("exercises") == exercises_before


def test_wiki_excludes_deleted_plans_and_links_but_keeps_action_sources(client, app):
    """验证 Wiki 排除已删除计划与链接但保留动作来源。"""
    plan = original(client, app)
    child = client.post(f"/api/plans/{plan['id']}/clone", json={"title": "我的安排"}).json()
    client.delete(f"/api/plans/{plan['id']}")
    with zipfile.ZipFile(io.BytesIO(client.get("/api/export/wiki").content)) as archive:
        paths = set(archive.namelist())
        assert len([name for name in paths if name.startswith("训练/")]) == 1
        assert any(child["id"][:8] in name for name in paths)
        assert not any(plan["id"][:8] in name for name in paths)
        for name in paths:
            text = archive.read(name).decode()
            assert plan["id"][:8] not in text
            for target in re.findall(r"\[\[([^]|]+)(?:\|[^]]+)?\]\]", text):
                assert target + ".md" in paths
        action = next(name for name in paths if name.startswith("动作/"))
        assert "00:10.00–00:20.00" in archive.read(action).decode()
        assert "https://www.bilibili.com/video/BVexample" in archive.read(action).decode()
    client.delete(f"/api/plans/{child['id']}")
    with zipfile.ZipFile(io.BytesIO(client.get("/api/export/wiki").content)) as archive:
        assert not any(name.startswith("训练/") for name in archive.namelist())
        assert any(name.startswith("动作/") for name in archive.namelist())


def test_suggestion_finishing_after_delete_is_not_saved(client, app, monkeypatch):
    """验证删除后才完成的建议不会被保存。"""
    plan = original(client, app)
    settings = app.state.settings
    settings.api_key = "test-only"
    settings.vision_input_per_million = settings.vision_output_per_million = settings.asr_per_minute = 0

    def generate(*args):
        """在生成建议前将计划标记为已删除。"""
        stored = app.state.db.get("plans", plan["id"])
        stored["deleted_at"] = "2026-09-28T00:00:00+00:00"
        app.state.db.put("plans", plan["id"], stored)
        return {**draft_fields(plan), "changes": [], "missing_information": []}

    monkeypatch.setattr("fitness_agent.pipeline.suggest_plan", generate)
    result = client.post(f"/api/plans/{plan['id']}/suggestions", json={"request": "只有三十分钟"})
    assert result.status_code == 409 and "已删除" in result.json()["detail"]
    assert app.state.db.list("suggestions") == []


@pytest.mark.parametrize("method,path", [("delete", "/api/plans/missing"),
                                         ("post", "/api/plans/missing/restore")])
def test_delete_restore_missing_plan_is_404(client, method, path):
    """验证对不存在的计划删除或恢复返回 404。"""
    assert getattr(client, method)(path).status_code == 404


def test_delete_restore_require_authentication_and_reject_cross_site(client, app):
    """验证删除与恢复需要认证并拒绝跨站请求。"""
    plan = original(client, app)
    url = f"/api/plans/{plan['id']}"
    with TestClient(app) as anonymous:
        assert anonymous.delete(url).status_code == 401
        assert anonymous.post(url + "/restore").status_code == 401
    assert client.delete(url, headers={"Origin": "https://untrusted.example"}).status_code == 403
    assert client.post(url + "/restore", headers={"Origin": "https://untrusted.example"}).status_code == 403
    assert client.get(url).status_code == 200
