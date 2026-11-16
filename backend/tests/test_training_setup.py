import io
import zipfile
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient
from legacy_fixtures import legacy_start

from fitness_agent.api import create_app
from fitness_agent.config import Settings
from fitness_agent.domain import exact_prescription, normalize_draft
from fitness_agent.models import WorkoutItem


@pytest.fixture
def app(tmp_path):
    """创建用于训练设置测试的应用实例。"""
    return create_app(Settings(data_dir=tmp_path, access_token="setup-test", _env_file=None), run_workers=False)


@pytest.fixture
def client(app):
    """创建带设置测试令牌的测试客户端。"""
    with TestClient(app, headers={"X-Access-Token": "setup-test"}) as result:
        yield result


def evidence(value, **extra):
    """构造一条证据字典。"""
    return {"value": value, "kind": "explicit", "source_id": "source", "start_seconds": 5,
            "end_seconds": 10, "quote": str(value), "needs_review": False, **extra}


def seed_plan(app):
    """向数据库写入来源、作业及草稿计划。"""
    source = {"id": "source", "title": "划船教学", "duration_seconds": 200,
              "url": "https://www.bilibili.com/video/BVtest"}
    app.state.db.put("sources", "source", source)
    main = WorkoutItem(id="main", name="坐姿划船", sets=evidence(3), reps=evidence("10次")).model_dump()
    alternative = WorkoutItem(id="alt", name="哑铃划船", role="alternative", alternative_to="main",
                              relationship=evidence("没有器械时可以换哑铃划船"), intensity=evidence("5RM")).model_dump()
    other = WorkoutItem(id="other", name="高位下拉", sets=evidence("3–4组"), reps=evidence("8RM")).model_dump()
    draft = {"title": "原版训练", "items": [main, alternative, other], "notes": [],
             "overview": [evidence("开头预告今天练划船和下拉")], "intensity": [evidence("工作组采用5RM") ]}
    app.state.db.put("jobs", "job", {"id": "job", "source_id": "source", "status": "review", "draft": draft})
    return draft


def saved(client, app):
    """播种计划并保存返回其结果。"""
    seed_plan(app)
    response = client.post("/api/jobs/job/save")
    assert response.status_code == 200, response.text
    return response.json()


def setup(item_id, sets=3, reps=10, weight=20):
    """构造一条训练设置条目。"""
    return {"item_id": item_id, "sets": sets, "reps": reps, "weight_kg": weight, "cue_notes": "保持稳定"}


def test_alternatives_resolve_once_and_setup_does_not_rewrite_original(client, app):
    """验证平替只解析一次且设置不重写原计划。"""
    plan = saved(client, app)
    body = {"plan_id": plan["id"], "idempotency_key": "setup-session", "choices": {"main": "alt"},
            "setup": [setup("alt"), setup("other", sets=2, reps=8)]}
    start = legacy_start(client, json=body)
    assert start.status_code == 200, start.text
    detail = client.get(f"/api/sessions/{start.json()['id']}").json()
    assert [item["id"] for item in detail["plan"]["items"]] == ["alt", "other"]
    assert detail["plan"]["items"][0]["sets"] is None
    assert detail["session"]["setup"][0]["sets"] == 3
    assert client.get(f"/api/plans/{plan['id']}").json() == plan
    assert client.post("/api/sessions", json={**body, "setup": list(reversed(body["setup"]))}).json()["id"] == start.json()["id"]
    changed = deepcopy(body)
    changed["setup"][0]["weight_kg"] = 25
    assert client.post("/api/sessions", json=changed).status_code == 409
    assert client.post("/api/sessions", json={**body, "choices": {}}).status_code == 409


@pytest.mark.parametrize("choices", [{"other": "alt"}, {"alt": "main"}, {"main": "other"}, {"main": "missing"}])
def test_alternative_choice_must_match_its_own_main_slot(client, app, choices):
    """验证平替选择必须匹配其所属主项槽位。"""
    plan = saved(client, app)
    result = client.post("/api/sessions", json={"plan_id": plan["id"], "idempotency_key": "invalid-choice", "choices": choices})
    assert result.status_code == 422


@pytest.mark.parametrize("entries", [[], [setup("main")], [setup("main"), setup("main")],
                                      [setup("main"), setup("alt"), setup("other")]])
def test_explicit_setup_requires_every_selected_item_exactly_once(client, app, entries):
    """验证显式设置要求每个选中项恰好出现一次。"""
    plan = saved(client, app)
    result = client.post("/api/sessions", json={"plan_id": plan["id"], "idempotency_key": "invalid-setup", "setup": entries})
    assert result.status_code == 422


def test_legacy_sessions_work_and_sets_are_idempotent_for_selected_items(client, app):
    """验证旧会话可用且选中项的组记录幂等。"""
    plan = saved(client, app)
    start = legacy_start(client, json={"plan_id": plan["id"], "idempotency_key": "legacy-start"}).json()
    detail = client.get(f"/api/sessions/{start['id']}").json()
    assert [item["id"] for item in detail["plan"]["items"]] == ["main", "other"]
    url = f"/api/sessions/{start['id']}/sets/one-check"
    assert client.put(url, json={"item_id": "alt", "set_index": 1, "reps": 10}).status_code == 422
    row = {"item_id": "main", "set_index": 1, "reps": 10, "weight_kg": 20}
    assert client.put(url, json=row).status_code == 200
    assert client.put(url, json=row).status_code == 200
    assert len(client.get(f"/api/sessions/{start['id']}").json()["sets"]) == 1


def test_setup_defaults_use_confirmed_exact_parameters_and_previous_actual_same_id(client, app):
    """视频次数 / RM 每次重置，重量从同一动作的历史实际记录带入。"""
    plan = saved(client, app)
    url = f"/api/plans/{plan['id']}/training-setup"
    initial = {entry["item_id"]: entry for entry in client.get(url).json()["setup"]}
    assert initial["main"]["sets"] == 3 and initial["main"]["reps"] == 10
    assert initial["alt"]["sets"] is None and initial["alt"]["reps"] is None
    assert initial["other"]["sets"] is None and initial["other"]["reps"] is None
    start = legacy_start(client, json={"plan_id": plan["id"], "idempotency_key": "history-start",
                                               "choices": {"main": "alt"},
                                               "setup": [setup("alt", sets=2), setup("other")]}).json()
    for index, reps in ((1, 9), (2, 8)):
        response = client.put(f"/api/sessions/{start['id']}/sets/group-{index}",
                              json={"item_id": "alt", "set_index": index, "reps": reps, "weight_kg": 25})
        assert response.status_code == 200, response.text
    client.post(f"/api/sessions/{start['id']}/complete", json={})
    defaults = {entry["item_id"]: entry for entry in client.get(url).json()["setup"]}
    assert defaults["main"] == initial["main"]
    assert defaults["alt"] == {"item_id": "alt", "sets": 2, "reps": None, "weight_kg": 25,
                                "duration_seconds": None, "cue_notes": "保持稳定", "prescription": "5RM"}


def test_rm_edit_and_per_set_weights_survive_reload_without_rewriting_video(client, app):
    """完整验证热身、正式、递减的独立持久化，重试以及下次恢复视频 RM。"""
    plan = saved(client, app)
    targets = [{"kind": "warmup", "weight_kg": 10, "reps": 15},
               {"kind": "working", "weight_kg": 30},
               {"kind": "drop", "weight_kg": 27.5, "drop_parent": 2},
               {"kind": "drop", "weight_kg": 25, "drop_parent": 2}]
    body = {"plan_id": plan["id"], "idempotency_key": "rm-weight-start", "choices": {"main": "alt"},
            "setup": [{**setup("alt", sets=4, reps=None, weight=30), "prescription": " 8–12RM ",
                       "set_targets": targets}, setup("other")]}
    response = legacy_start(client, json=body)
    assert response.status_code == 200, response.text
    session_id = response.json()["id"]
    assert client.post("/api/sessions", json=body).json()["id"] == session_id
    changed = deepcopy(body)
    changed["setup"][0]["set_targets"][2]["weight_kg"] = 26
    assert client.post("/api/sessions", json=changed).status_code == 409
    changed = deepcopy(body)
    changed["setup"][0]["prescription"] = "10RM"
    assert client.post("/api/sessions", json=changed).status_code == 409
    detail = client.get(f"/api/sessions/{session_id}").json()
    assert detail["session"]["setup"][0]["prescription"] == "8–12RM"
    assert detail["session"]["setup"][0]["reps"] is None
    assert detail["plan"]["items"][0]["intensity"]["value"] == "5RM"
    url = f"/api/sessions/{session_id}/sets/"
    assert client.put(url + "missing-count", json={"item_id": "alt", "set_index": 2, "weight_kg": 30}).status_code == 422
    for index, target in enumerate(targets, 1):
        record = {"item_id": "alt", "set_index": index, "weight_kg": target["weight_kg"], "reps": 15 if index == 1 else 8}
        result = client.put(url + str(index), json=record)
        assert result.status_code == 200, result.text
        assert result.json()["kind"] == target["kind"]
        assert result.json()["drop_parent"] == target.get("drop_parent")
        assert client.put(url + str(index), json=record).json()["id"] == result.json()["id"]
    assert client.put(url + "outside", json={"item_id": "alt", "set_index": 5, "reps": 8}).status_code == 422
    assert len(client.get(f"/api/sessions/{session_id}").json()["sets"]) == 4
    client.post(f"/api/sessions/{session_id}/complete", json={})
    defaults = {row["item_id"]: row for row in client.get(f"/api/plans/{plan['id']}/training-setup").json()["setup"]}
    assert defaults["alt"]["prescription"] == "5RM"
    assert defaults["alt"]["reps"] is None
    assert defaults["alt"]["weight_kg"] == 30  # 不取末段的 25 kg。
    assert defaults["alt"]["sets"] == 4
    assert [t["weight_kg"] for t in defaults["alt"]["set_targets"]] == [10, 30, 27.5, 25]
    assert client.get(f"/api/plans/{plan['id']}").json() == plan


@pytest.mark.parametrize("targets", [
    [{"kind": "warmup", "weight_kg": 10}],
    [{"kind": "working", "weight_kg": 20}, {"kind": "drop", "weight_kg": -2, "drop_parent": 1}],
    [{"kind": "working", "weight_kg": 20}, {"kind": "drop", "weight_kg": 20, "drop_parent": 1}],
    [{"kind": "working", "weight_kg": 20}, {"kind": "drop", "weight_kg": 15}],
    [{"kind": "working", "weight_kg": 20}, {"kind": "drop", "weight_kg": 15, "drop_parent": 2}],
    [{"kind": "working", "weight_kg": 20}, {"kind": "warmup", "weight_kg": 10},
     {"kind": "drop", "weight_kg": 5, "drop_parent": 1}],
])
def test_invalid_group_structure_rejected_without_creating_session(client, app, targets):
    """拒绝错误类别、断开的递减链、未递减或负重量，不产生半成品训练。"""
    plan = saved(client, app)
    response = client.post("/api/sessions", json={"plan_id": plan["id"], "idempotency_key": "invalid-weights",
        "setup": [{**setup("main", sets=len(targets)), "set_targets": targets}, setup("other")]})
    assert response.status_code == 422
    assert app.state.db.list("sessions") == []


def test_empty_added_setup_fields_keep_legacy_idempotency(client, app):
    """旧请求无处方、无逐组字段时，升级后的重试仍返回原会话。"""
    plan = saved(client, app)
    body = {"plan_id": plan["id"], "idempotency_key": "legacy-key-schema",
            "setup": [setup("main"), setup("other")]}
    original = legacy_start(client, json=body).json()
    for row in body["setup"]:
        row.update(prescription="", set_targets=[])
    assert client.post("/api/sessions", json=body).json()["id"] == original["id"]


@pytest.mark.parametrize("sets", [evidence("5RM"), evidence(5, quote="使用5RM重量"), evidence("5 RM"),
                                  evidence(5, quote="每组用5RM")])
def test_rm_preserved_as_intensity_never_sets(sets):
    """验证 RM 被保留为强度而非组数。"""
    item = WorkoutItem(name="划船", sets=sets).model_dump()
    assert item["sets"] is None
    assert "RM" in item["intensity"]["value"]
    assert item["intensity"]["quote"] == sets["quote"]
    assert item["intensity"]["needs_review"]
    assert exact_prescription(sets, "sets") is None


def test_rm_in_shared_quote_does_not_remove_real_sets():
    """验证共享引用中的 RM 不会移除真实组数。"""
    item = WorkoutItem(name="划船", sets=evidence(3, quote="做3组，每组5RM"))
    assert item.sets.value == 3
    assert exact_prescription(evidence(5, quote="每组用5RM"), "sets") is None
    assert exact_prescription(evidence(5, quote="每组用5RM"), "reps") is None
    assert exact_prescription(evidence(3, quote="做三组，每组5RM"), "sets") == 3


@pytest.mark.parametrize("rm", ["8–12RM", "8-12RM", "12~15RM", "8到12 R M", "8至12rm"])
def test_rm_range_keeps_both_bounds_when_migrating_legacy_sets(rm):
    """验证迁移旧组数时 RM 区间保留两端边界。"""
    for original in [evidence(rm), evidence(12, quote=f"使用{rm}重量")]:
        item = WorkoutItem(name="划船", sets=original)
        assert item.sets is None
        assert item.intensity.value == rm
        assert item.intensity.quote == original["quote"]
        assert exact_prescription(original, "sets") is None


def test_editing_legacy_rm_mistake_keeps_original_provenance(app):
    """验证编辑旧 RM 错误保留原始来源。"""
    draft = seed_plan(app)
    draft["items"][0]["sets"] = evidence(5, quote="使用5RM重量")
    result = normalize_draft(draft, app.state.db, original=draft, user_edit=True)
    assert result["items"][0]["sets"] is None
    intensity = result["items"][0]["intensity"]
    assert intensity["kind"] == "explicit" and intensity["quote"] == "使用5RM重量"
    assert intensity["needs_review"]


@pytest.mark.parametrize("target", ["missing", "alt", "alt2"])
def test_invalid_alternative_references_rejected_on_final_draft(app, target):
    """验证最终草稿中的非法平替引用被拒绝。"""
    draft = seed_plan(app)
    draft["items"][1]["alternative_to"] = target
    draft["items"].append(WorkoutItem(id="alt2", name="另一平替", role="alternative", alternative_to="main").model_dump())
    with pytest.raises(Exception, match="平替动作"):
        normalize_draft(draft, app.state.db)


def test_overview_and_intensity_sources_validated_and_preserved_on_clone_adopt_export(client, app):
    """验证总览与强度来源在克隆、采纳、导出中被校验并保留。"""
    plan = saved(client, app)
    clone = client.post(f"/api/plans/{plan['id']}/clone", json={}).json()
    assert clone["overview"] == plan["overview"] and clone["intensity"] == plan["intensity"]
    proposal = {key: deepcopy(plan[key]) for key in ("title", "items", "notes", "overview", "intensity")}
    proposal.update(id="proposal", plan_id=plan["id"], missing_information=[])
    app.state.db.put("suggestions", "proposal", proposal)
    adopted = client.post("/api/suggestions/proposal/adopt").json()
    assert adopted["overview"] == plan["overview"] and adopted["intensity"] == plan["intensity"]
    invalid = deepcopy(proposal)
    invalid = {key: invalid[key] for key in ("title", "items", "notes", "overview", "intensity")}
    invalid["overview"][0]["end_seconds"] = 201
    assert client.put(f"/api/plans/{clone['id']}", json=invalid).status_code == 422
    with zipfile.ZipFile(io.BytesIO(client.get("/api/export/wiki").content)) as archive:
        text = "\n".join(archive.read(name).decode() for name in archive.namelist())
        assert "视频总览" in text and "总体强度依据" in text
        assert "可选平替（替代 坐姿划船）" in text and "平替依据" in text
        assert "持续秒数：未说明" not in text and "休息秒数：未说明" not in text


def test_analysis_endpoint_redacts_paths_and_frames_stay_inside_data(client, app, tmp_path):
    """验证分析接口脱敏路径且帧不越出数据目录。"""
    seed_plan(app)
    frame = tmp_path / "frame.jpg"
    frame.write_bytes(b"jpeg-sample")
    outside = tmp_path.parent / "outside.jpg"
    outside.write_bytes(b"private")
    app.state.db.update("sources", "source", frames=[{"timestamp": 5, "path": str(frame)},
                                                       {"timestamp": 10, "path": str(outside)}],
                        transcript=[{"text": "口播", "start_seconds": 5, "end_seconds": 6, "words": []}],
                        outline={"segments": [{"role": "overview", "start_seconds": 0, "end_seconds": 10}]})
    response = client.get("/api/sources/source/analysis")
    assert response.status_code == 200
    assert str(tmp_path) not in response.text and "words" not in response.text
    assert response.json()["frames"][1]["url"] == "/api/media/source/frames/1"
    assert client.get("/api/media/source/frames/0").content == b"jpeg-sample"
    assert client.get("/api/media/source/frames/1").status_code == 404
    assert client.get("/api/media/source/frames/-1").status_code == 404
    assert client.get("/api/media/source/frames/2").status_code == 404
