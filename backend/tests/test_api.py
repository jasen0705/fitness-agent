import io
import zipfile
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient
from legacy_fixtures import legacy_start

from fitness_agent.api import create_app
from fitness_agent.config import Settings
from fitness_agent.db import Database, now
from fitness_agent.models import Evidence, WorkoutItem


@pytest.fixture
def app(tmp_path):
    """创建用于测试的应用实例。"""
    return create_app(Settings(data_dir=tmp_path, access_token="test-only-token", _env_file=None), run_workers=False)


@pytest.fixture
def client(app):
    """创建带访问令牌的测试客户端。"""
    with TestClient(app, headers={"X-Access-Token": "test-only-token"}) as test_client:
        yield test_client


def seed_review(app):
    """向数据库写入一条待审核作业及其草稿。"""
    db = app.state.db
    db.put("sources", "source-a", {"id": "source-a", "kind": "upload", "title": "教学视频",
                                    "duration_seconds": 120, "url": "https://www.bilibili.com/video/BVdemo"})
    evidence = {"value": 3, "kind": "explicit", "source_id": "source-a", "start_seconds": 10,
                "end_seconds": 12, "quote": "做三组", "needs_review": False}
    item = WorkoutItem(id="item-a", name="划船", variant="单臂", equipment="哑铃", sets=evidence,
                       start_seconds=10, end_seconds=20, source_id="source-a").model_dump()
    draft = {"title": "背部训练", "items": [item], "notes": []}
    db.put("jobs", "job-a", {"id": "job-a", "source_id": "source-a", "status": "review",
                             "stage": "review", "draft": draft, "warnings": [], "error": None, "created_at": now()})
    return draft


def save_original(client, app):
    """保存作业并返回其原始计划。"""
    seed_review(app)
    response = client.post("/api/jobs/job-a/save")
    assert response.status_code == 200, response.text
    return response.json()


def test_review_flags_block_plan_save_until_evidence_is_confirmed(client, app):
    """隐藏或嵌套的待确认依据也阻止入库，清除核对标记后才保存。"""
    draft = seed_review(app)
    draft["items"][0]["sets"]["needs_review"] = True
    app.state.db.update("jobs", "job-a", draft=draft)
    assert client.post("/api/jobs/job-a/save").status_code == 422
    assert app.state.db.list("plans") == []
    draft["items"][0]["sets"]["needs_review"] = False
    assert client.put("/api/jobs/job-a/draft", json=draft).status_code == 200
    assert client.post("/api/jobs/job-a/save").status_code == 200


def test_removed_imports_do_not_create_jobs_even_with_paid_config(tmp_path):
    """已有付费配置也不能重新开放下线的视频入口。"""
    settings = Settings(_env_file=None, data_dir=tmp_path, access_token="estimate-test", api_key="unused",
                        vision_input_per_million=20, vision_output_per_million=80, asr_per_minute=.1)
    app = create_app(settings, run_workers=False)
    with TestClient(app, headers={"X-Access-Token": "estimate-test"}) as client:
        assert client.get("/api/imports/estimate").status_code == 410
        assert client.post("/api/imports/link", json={"text": "https://www.bilibili.com/video/BVtest"}).status_code == 410
        assert app.state.db.list("jobs") == [] and app.state.db.list("sources") == []
        assert app.state.db.cost_history() == []


def test_personal_clone_keeps_video_default_provenance(client, app):
    """复制视频方案后仍标注原视频参数，仅本人修改的字段改标为本人填写。"""
    original = save_original(client, app)
    clone = client.post(f"/api/plans/{original['id']}/clone", json={}).json()
    sheet = client.post("/api/sheets", json={"plan_id": clone["id"], "request_id": "clone-keeps-provenance"}).json()
    assert sheet["setup"][0]["sets"] == 3
    assert sheet["setup"][0]["sources"]["sets"] == "planned"


def test_every_api_requires_token_and_cannot_use_media_query_for_other_api(app):
    """验证所有接口都需要令牌且不能通过查询参数绕过。"""
    with TestClient(app) as anonymous:
        assert anonymous.get("/api/profile").status_code == 401
        assert anonymous.get("/api/profile?token=test-only-token").status_code == 401
        assert anonymous.post("/api/plans", json={}).status_code == 401
        assert anonymous.get("/api/status", headers={"X-Access-Token": "wrong"}).status_code == 401


def test_status_does_not_expose_secret_and_disables_unconfigured_models(client):
    """验证状态接口不泄露密钥并禁用未配置的模型。"""
    data = client.get("/api/status").json()
    assert not data["configured"]
    assert "FITNESS_API_KEY" in data["missing_config"]
    assert "test-only-token" not in str(data)
    assert data["budget"]["limit"] == 100


def test_original_immutable_clone_is_independent_and_save_is_idempotent(client, app):
    """验证原始计划不可变、克隆独立且保存幂等。"""
    original = save_original(client, app)
    assert client.post("/api/jobs/job-a/save").json()["id"] == original["id"]
    assert len(client.get("/api/plans").json()) == 1
    payload = {key: original[key] for key in ("title", "items", "notes")}
    assert client.put(f"/api/plans/{original['id']}", json=payload).status_code == 409
    personal = client.post(f"/api/plans/{original['id']}/clone", json={}).json()
    payload["items"][0]["sets"]["value"] = 4
    response = client.put(f"/api/plans/{personal['id']}", json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["items"][0]["sets"]["kind"] == "user"
    assert client.get(f"/api/plans/{original['id']}").json()["items"][0]["sets"]["value"] == 3


def test_inferred_or_demonstrated_repetitions_are_not_original_prescriptions(client, app):
    """验证推断或示范得出的次数不会成为原始处方。"""
    draft = seed_review(app)
    draft["items"][0]["reps"] = {"value": 8, "kind": "observed", "source_id": "source-a",
                                  "start_seconds": 10, "needs_review": False}
    app.state.db.update("jobs", "job-a", draft=draft)
    plan = client.post("/api/jobs/job-a/save").json()
    assert plan["items"][0]["reps"] is None


def test_out_of_bounds_evidence_cannot_be_saved(client, app):
    """验证越界证据无法保存。"""
    draft = seed_review(app)
    draft["items"][0]["sets"]["end_seconds"] = 999
    assert client.put("/api/jobs/job-a/draft", json=draft).status_code == 422


def test_manual_library_keeps_source_and_variants_do_not_merge(client, app):
    """验证手动库保留来源且变式不会合并。"""
    original = save_original(client, app)
    source_item = original["items"][0]
    payload = {"title": "自己组合", "items": [deepcopy(source_item)], "notes": []}
    personal = client.post("/api/plans", json=payload).json()
    assert personal["source_id"] is None
    assert personal["items"][0]["source_id"] == "source-a"
    payload["items"][0]["variant"] = "双臂"
    changed = client.post("/api/plans", json=payload).json()
    assert changed["items"][0]["exercise_id"] != source_item["exercise_id"]


def test_train_sets_idempotent_and_plan_snapshot_retained(client, app):
    """验证训练组记录幂等且计划快照被保留。"""
    original = save_original(client, app)
    personal = client.post(f"/api/plans/{original['id']}/clone", json={}).json()
    body = {"plan_id": personal["id"], "idempotency_key": "start-key-0001"}
    session = legacy_start(client, json=body).json()
    assert client.post("/api/sessions", json=body).json()["id"] == session["id"]
    row = {"item_id": "item-a", "set_index": 1, "weight_kg": 15, "reps": 10,
           "duration_seconds": None, "effort": 7, "notes": ""}
    for key in ("same-key", "same-key", "another-retry-key"):
        assert client.put(f"/api/sessions/{session['id']}/sets/{key}", json=row).status_code == 200
    detail = client.get(f"/api/sessions/{session['id']}").json()
    assert len(detail["sets"]) == 1
    edit = {key: personal[key] for key in ("title", "items", "notes")}
    edit["title"] = "修改后的计划"
    assert client.put(f"/api/plans/{personal['id']}", json=edit).status_code == 200
    assert client.get(f"/api/sessions/{session['id']}").json()["plan"]["title"] != edit["title"]
    client.post(f"/api/sessions/{session['id']}/complete", json={"feedback": "完成"})
    assert client.put(f"/api/sessions/{session['id']}/sets/same-key", json=row).status_code == 200
    row["reps"] = 12
    assert client.put(f"/api/sessions/{session['id']}/sets/same-key", json=row).status_code == 409
    next_session = legacy_start(client, json={**body, "idempotency_key": "start-key-0002"}).json()
    assert len(client.get(f"/api/sessions/{next_session['id']}").json()["previous_sets"]) == 1


def test_set_requires_real_reps_or_duration_and_plan_item(client, app):
    """验证训练组必须提供真实的次数或时长及计划条目。"""
    plan = save_original(client, app)
    session = legacy_start(client, json={"plan_id": plan["id"], "idempotency_key": "test-session"}).json()
    url = f"/api/sessions/{session['id']}/sets/test-key"
    assert client.put(url, json={"item_id": "item-a", "set_index": 1}).status_code == 422
    assert client.put(url, json={"item_id": "other", "set_index": 1, "reps": 10}).status_code == 422


def test_profile_optional_and_no_remote_call_for_missing_config(client, app):
    """验证资料可选且缺少配置时不发起远程调用。"""
    assert client.get("/api/profile").json()["height_cm"] is None
    assert client.put("/api/profile", json={"goal": "保持规律", "equipment": ["哑铃"]}).status_code == 200
    plan = save_original(client, app)
    assert client.post(f"/api/plans/{plan['id']}/suggestions", json={"request": "只有30分钟"}).status_code == 409


def test_wiki_unique_filenames_and_links_never_contain_access_token(client, app):
    """验证 Wiki 文件名唯一且链接不包含访问令牌。"""
    plan = save_original(client, app)
    client.post(f"/api/plans/{plan['id']}/clone", json={})
    response = client.get("/api/export/wiki")
    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        contents = "\n".join(archive.read(name).decode() for name in archive.namelist())
        assert "[[动作/" in contents and "[[训练/" in contents
        assert "00:10.00" in contents
        assert "test-only-token" not in contents
        assert len(archive.namelist()) == len(set(archive.namelist()))


def test_source_paths_not_exposed_and_media_cannot_escape_data_dir(client, app, tmp_path):
    """验证来源路径不暴露且媒体无法越出数据目录。"""
    outside = tmp_path.parent / "private-file.mp4"
    outside.write_bytes(b"private")
    app.state.db.put("sources", "secret", {"id": "secret", "original_path": str(outside)})
    assert "original_path" not in client.get("/api/sources/secret").json()
    assert client.get("/api/media/secret").status_code == 404


def test_removed_link_import_does_not_accept_any_url(client):
    """内网或平台链接都收到下线状态，不再进入抓取流程。"""
    for url in ("http://127.0.0.1/private", "https://www.bilibili.com/video/BVdemo"):
        assert client.post("/api/imports/link", json={"text": url, "part": 2}).status_code == 410


def test_removed_upload_creates_no_media(client, app):
    """已下线的上传不会接收媒体或创建作业。"""
    response = client.post("/api/imports/upload", files={"file": ("bad.mp4", b"not a video", "video/mp4")})
    assert response.status_code == 410
    assert not list(app.state.settings.data_dir.rglob("*.mp4"))
    assert not client.get("/api/jobs").json()


def test_atomic_budget_prevents_concurrent_overspending(tmp_path):
    """验证原子预算防止并发超额消费。"""
    db = Database(tmp_path / "test.sqlite3", monthly_budget=1)
    def attempt(index):
        """尝试预留费用并捕获超额异常。"""
        try:
            return db.reserve_cost(str(index), 0.6)
        except ValueError:
            return False
    with ThreadPoolExecutor(max_workers=5) as pool:
        assert sum(pool.map(attempt, range(5))) == 1
    assert db.budget_summary()["reserved"] == pytest.approx(0.6)
    costs = db.cost_history()
    key = costs[0]["key"]
    assert db.reserve_cost(key, 0.6) is False
    db.settle_cost(key, 0.2, {"actual": True})
    reopened = Database(db.path, monthly_budget=1)
    assert reopened.budget_summary()["spent"] == pytest.approx(0.2)
    assert reopened.budget_summary()["reserved"] == 0


def test_adoption_idempotent_and_original_preserved(client, app):
    """验证建议采纳幂等且原始计划保持不变。"""
    original = save_original(client, app)
    proposal = {key: deepcopy(original[key]) for key in ("title", "items", "notes")}
    proposal.update(id="suggestion", plan_id=original["id"], missing_information=[], changes=[])
    proposal["items"][0]["sets"].update(value=2, kind="inferred", needs_review=True)
    app.state.db.put("suggestions", "suggestion", proposal)
    result = client.post("/api/suggestions/suggestion/adopt")
    assert result.status_code == 200, result.text
    assert result.json()["items"][0]["sets"]["kind"] == "inferred"
    assert client.post("/api/suggestions/suggestion/adopt").json()["id"] == result.json()["id"]
    assert client.get(f"/api/plans/{original['id']}").json()["items"][0]["sets"]["value"] == 3


def test_missing_information_blocks_adoption(client, app):
    """验证缺少信息会阻止建议采纳。"""
    original = save_original(client, app)
    proposal = {**original, "id": "incomplete", "plan_id": original["id"], "missing_information": ["缺少活动限制信息"]}
    app.state.db.put("suggestions", "incomplete", proposal)
    assert client.post("/api/suggestions/incomplete/adopt").status_code == 409


def test_cross_site_mutations_rejected(client):
    """验证跨站请求的变更被拒绝。"""
    response = client.put("/api/profile", json={"goal": "changed"}, headers={"Origin": "https://evil.example"})
    assert response.status_code == 403


def test_library_cues_keep_original_provenance_and_accumulate_new_sources(client, app):
    """验证旧证据补齐可选字段后保留原始来源，并可累积新来源。"""
    draft = seed_review(app)
    cue = {"value": "保持躯干稳定", "kind": "explicit", "source_id": "source-a", "start_seconds": 10,
           "end_seconds": 12, "quote": "保持躯干稳定", "needs_review": False}
    cue = Evidence.model_validate(cue).model_dump()
    draft["items"][0]["cues"] = [cue]
    app.state.db.update("jobs", "job-a", draft=draft)
    plan = client.post("/api/jobs/job-a/save").json()
    payload = {"title": "手动搭配", "items": [deepcopy(plan["items"][0])], "notes": []}
    manual = client.post("/api/plans", json=payload)
    assert manual.status_code == 200, manual.text
    assert manual.json()["items"][0]["cues"][0] == cue
    payload["items"][0]["cues"].append({"value": "个人提示", "kind": "user", "needs_review": False})
    client.put(f"/api/plans/{manual.json()['id']}", json=payload)
    exercise_id = plan["items"][0]["exercise_id"]
    exercise = app.state.db.get("exercises", exercise_id)
    assert len(exercise["evidence"]) == 2
    assert exercise["evidence"][0] == cue


def test_removed_video_upload_never_parses_multipart(tmp_path):
    """视频上传直接下线，即使请求体超大也不进入 multipart 解析。"""
    tiny = create_app(Settings(data_dir=tmp_path, access_token="token", max_upload_bytes=4, _env_file=None), run_workers=False)
    with TestClient(tiny, headers={"X-Access-Token": "token"}) as test:
        response = test.post("/api/imports/upload", content=b"x", headers={"Content-Length": str(2 * 1024**2)})
        assert response.status_code == 410
        response = test.post("/api/imports/upload", content=iter([b"x" * (1024**2 + 10)]),
                             headers={"Content-Type": "multipart/form-data; boundary=test-boundary"})
        assert response.status_code == 410


def test_read_connections_close_on_windows(tmp_path):
    """验证在 Windows 上读取连接会被关闭。"""
    db = Database(tmp_path / "read.sqlite3")
    db.put("one", "item", {"value": 1})
    assert db.get("one", "item")["value"] == 1
    db.list("one")
    db.cache_get("unknown")
    db.budget_summary()
    # Windows disallows renaming a file while a SQLite connection still owns its handle.
    db.path.rename(tmp_path / "closed.sqlite3")


def test_wiki_rename_keeps_plan_identity_and_historical_wording(client, app):
    """验证重命名保留计划身份和历史表述。"""
    original = save_original(client, app)
    personal = client.post(f"/api/plans/{original['id']}/clone", json={}).json()
    exercise_id = original["items"][0]["exercise_id"]
    session = legacy_start(client, json={"plan_id": personal["id"],
                                               "idempotency_key": "rename-session"}).json()
    renamed = client.put(f"/api/exercises/{exercise_id}", json={"name": "哑铃划船", "verified": True}).json()
    assert "划船" in renamed["aliases"]
    payload = {key: personal[key] for key in ("title", "items", "notes")}
    payload["title"] = "只改计划标题"
    updated = client.put(f"/api/plans/{personal['id']}", json=payload)
    assert updated.status_code == 200, updated.text
    assert updated.json()["items"][0]["exercise_id"] == exercise_id
    assert len(client.get("/api/exercises").json()) == 1
    assert client.get(f"/api/plans/{original['id']}").json()["items"][0]["name"] == "划船"
    assert client.get(f"/api/sessions/{session['id']}").json()["plan"]["items"][0]["name"] == "划船"
    # Explicitly using the renamed movement or a recorded alias still refers to the same Wiki.
    payload["items"][0]["name"] = "哑铃划船"
    assert client.post("/api/plans", json=payload).json()["items"][0]["exercise_id"] == exercise_id
    payload["items"][0]["variant"] = "双臂"
    different = client.put(f"/api/plans/{personal['id']}", json=payload).json()
    assert different["items"][0]["exercise_id"] != exercise_id


def test_wiki_preserves_multiple_demonstrations_without_cues(client, app):
    """验证 Wiki 保留多次示范且不附带提示。"""
    original = save_original(client, app)
    exercise_id = original["items"][0]["exercise_id"]
    client.put(f"/api/exercises/{exercise_id}", json={"name": "划船", "verified": True})
    app.state.db.put("sources", "source-b", {"id": "source-b", "kind": "upload", "title": "第二位博主",
                                            "duration_seconds": 100})
    item = deepcopy(original["items"][0])
    item.update(source_id="source-b", start_seconds=50, end_seconds=60, sets=None)
    payload = {"title": "第二段示范", "items": [item], "notes": []}
    for _ in range(2):
        response = client.post("/api/plans", json=payload)
        assert response.status_code == 200, response.text
    exercise = app.state.db.get("exercises", exercise_id)
    assert exercise["evidence"] == []
    assert len(exercise["demonstrations"]) == 2
    assert not exercise["verified"]
    with zipfile.ZipFile(io.BytesIO(client.get("/api/export/wiki").content)) as archive:
        name = next(n for n in archive.namelist() if n.startswith("动作/"))
        exported = archive.read(name).decode()
        assert "教学视频" in exported and "第二位博主" in exported
        assert "00:10.00–00:20.00" in exported and "00:50.00–01:00.00" in exported
        assert "https://www.bilibili.com/video/BVdemo" in exported
        assert "本地视频，请在练记中回看" in exported


def test_legacy_wiki_export_keeps_demo_without_evidence(client, app):
    """验证旧版 Wiki 导出在无证据时仍保留示范。"""
    original = save_original(client, app)
    exercise_id = original["items"][0]["exercise_id"]
    exercise = app.state.db.get("exercises", exercise_id)
    exercise.pop("demonstrations")
    app.state.db.put("exercises", exercise_id, exercise)
    with zipfile.ZipFile(io.BytesIO(client.get("/api/export/wiki").content)) as archive:
        name = next(n for n in archive.namelist() if n.startswith("动作/"))
        assert "00:10.00–00:20.00" in archive.read(name).decode()
