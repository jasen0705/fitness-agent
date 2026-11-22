"""训练截图走真实接口和导入器；模型响应隔离，不声称读图准确率。"""
import importlib.util
import json
import sys
from copy import deepcopy
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_personal_intakes import audio, png

from fitness_agent.api import create_app
from fitness_agent.config import Settings
from fitness_agent.external_records import external_performances
from fitness_agent.providers import ProviderError
from fitness_agent.training_analytics import TrainingWindow, facts_summary, window_records


@pytest.fixture
def setup(tmp_path, monkeypatch):
    """在临时数据库上传真实可解码PNG，受控返回完成、计划与不明组。"""
    calls = []
    completed = {"exercise": "截图深蹲", "weight": "20", "reps": "8", "unit": "kg",
                 "reps_unit": "repetitions", "status": "completed", "observed_text": "完成 ✓ 深蹲20kg 8次"}
    observation = {"items": [deepcopy(completed), deepcopy(completed)], "warnings": ["合成夹具，不证明真实读图效果"]}

    class Provider:
        """记录真实边界参数，允许模拟供应商失败。"""
        fail = False

        def __init__(self, settings, db):
            """没有网络或正式数据访问。"""

        def json_completion(self, prompt, schema, frames, key, max_tokens):
            """供应商结果仍由生产代码进行严格结构验证。"""
            calls.append({"prompt": prompt, "frames": frames, "key": key, "max_tokens": max_tokens})
            if self.fail:
                raise ProviderError("受控失败")
            return deepcopy(observation)

        def close(self):
            """隔离供应商没有外部资源。"""

    monkeypatch.setattr("fitness_agent.personal_intakes.BailianProvider", Provider)
    settings = Settings(_env_file=None, data_dir=tmp_path, access_token="screenshots-test", api_key="test",
                        vision_input_per_million=1, vision_output_per_million=2)
    app = create_app(settings, run_workers=False)
    with TestClient(app) as client:
        client.headers["X-Access-Token"] = "screenshots-test"
        yield app.state.db, client, calls, observation, Provider


def upload(client, **changes):
    """本人明确填写训练日期，上传不自动识别。"""
    return client.post("/api/personal-intakes", data={"request_id": "training-shot-01", "purpose": "training",
        "event_date": "2026-10-20", "notes": "合成验收"} | changes, files={"file": ("training.png", png())})


def analyzed(client, **changes):
    """通过实际上传和分析接口返回可核对来源。"""
    result = upload(client, **changes)
    assert result.status_code == 200, result.text
    result = client.post(f"/api/personal-intakes/{result.json()['id']}/analyze")
    assert result.status_code == 200, result.text
    return result.json()


def confirm(client, preview, **changes):
    """仅显式选中组可进入历史；复用正式外部导入确认入口。"""
    return client.post("/api/external-records/confirm", json={"preview_id": preview["preview_id"],
        "accepted_row_ids": [row["row_id"] for row in preview["rows"]]} | changes)


def test_upload_review_confirmation_history_and_replay(setup):
    """两个完全相同的可见组都保留，但同张图重传换日期不会再计数。"""
    db, client, calls, _, _ = setup
    uploaded = upload(client).json()
    assert uploaded["status"] == "uploaded" and calls == []
    assert "media_name" not in uploaded and "request_payload" not in uploaded
    assert client.get(f"/api/personal-intakes/{uploaded['id']}/media").headers["content-type"].startswith("image/jpeg")
    assert client.get("/api/personal-intakes").json()["items"] == []
    assert len(client.get("/api/personal-intakes?purpose=training").json()["items"]) == 1
    source = analyzed(client)
    preview = source["preview"]
    assert source["status"] == "review" and source["proposal"] is None
    assert not db.list("external_sets") and not db.list("personal_records")
    assert not db.list("sets") and not db.list("sessions")
    assert external_performances(db, query="截图深蹲") == []
    assert len(preview["rows"]) == 2 and len({r["row_id"] for r in preview["rows"]}) == 2
    assert preview["source"]["kind"] == "training_screenshot" and not preview["source"]["native_format_verified"]
    assert preview["source"]["sha256"] == source["sha256"]
    assert len(calls) == 1 and "medical_notes" not in calls[0]["prompt"]
    assert "timestamp" not in calls[0]["frames"][0] and calls[0]["max_tokens"] == 4096
    assert analyzed(client)["preview"]["preview_id"] == preview["preview_id"] and len(calls) == 1
    saved = confirm(client, preview)
    assert saved.status_code == 200, saved.text
    assert saved.json()["imported_sets"] == 2
    record = db.list("external_sets")[0]
    assert record["kind"] == "unknown" and record["weight_basis"] is None
    assert record["raw"]["observed_text"].startswith("完成") and record["raw"]["screenshot_sha256"] == source["sha256"]
    assert record["source"]["intake_id"] == source["id"]
    history = external_performances(db, query="截图深蹲")
    assert len(history) == 1 and len(history[0]["sets"]) == 2
    assert history[0]["recorded_volume_kg_reps"] == 320 and history[0]["weight_basis"] is None
    assert "screenshot_sha256" in history[0]["sets"][0]["raw_text"]
    assert confirm(client, preview).json()["skipped_sets"] == 2
    repeated = analyzed(client, request_id="training-shot-02", event_date="2026-10-19")
    assert repeated["preview"]["summary"]["already_imported_rows"] == 2
    assert confirm(client, repeated["preview"]).json()["skipped_sets"] == 2
    assert len(db.list("external_sets")) == 2
    rows = window_records(db, TrainingWindow(start_date="2026-10-01", end_date="2026-10-21"))
    assert facts_summary(rows)["volume_kg_reps"] == 320 and len(rows) == 2


@pytest.mark.parametrize("change", [{"status": "planned"}, {"status": "incomplete"}, {"status": "unknown"},
    {"reps_unit": "seconds"}, {"reps_unit": "unknown"}, {"observed_text": " "}])
def test_non_actual_or_untraceable_rows_are_excluded(setup, change):
    """计划、计时与无依据项不进入可选预览，原始候选仍保留供核对。"""
    db, client, _, observation, _ = setup
    observation["items"] = [{**observation["items"][0], **change}]
    source = analyzed(client)
    assert source["status"] == "no_match" and source["preview"] is None
    assert len(source["excluded"]) == 1 and source["observation"]["items"]
    assert not db.list("external_record_previews") and not db.list("external_sets")


def test_bad_reps_block_batch_until_owner_edits_and_unit_confirms(setup):
    """模糊数字不猜测；一行错误阻止整批，修正后仍需确认缺失单位。"""
    db, client, _, observation, _ = setup
    observation["items"][0].update(reps="8?", unit=None)
    preview = analyzed(client)["preview"]
    assert preview["summary"]["invalid_rows"] == 1
    assert confirm(client, preview).status_code == 422 and not db.list("external_sets")
    edits = [{"row_id": preview["rows"][0]["row_id"], "reps": 8}]
    assert confirm(client, preview, edits=edits).status_code == 422 and not db.list("external_sets")
    assert confirm(client, preview, edits=edits, default_unit_confirmed=True).json()["imported_sets"] == 2


def test_record_page_previews_positive_actual_reps_without_a_checkmark(setup):
    """训记导入页使用同一规则，正次数进预览，零次和计划组排除。"""
    db, client, _, observation, _ = setup
    observed = {**observation['items'][0], 'status': 'unknown', 'observed_text': '截图深蹲 20kg × 8次'}
    observation.update(page_kind='record', items=[observed, {**observed, 'reps': '0'},
                                                    {**observed, 'status': 'planned'}])
    source = analyzed(client)
    assert source['preview']['summary']['valid_rows'] == 1
    assert len(source['excluded']) == 2
    assert not db.list('external_sets')


def test_missing_weight_stays_unknown_and_screenshot_date_conflict_is_visible(setup):
    """不把空白重量写成0，也不悄悄覆盖截图日期；本人可在原有编辑器核对。"""
    db, client, _, observation, _ = setup
    observation["items"] = [{**observation["items"][0], "weight": None, "date": "2026-10-19"}]
    preview = analyzed(client)["preview"]
    row = preview["rows"][0]
    assert row["date"] == "2026-10-19" and row["weight"] is None
    assert any("日期不一致" in warning for warning in row["warnings"])
    assert confirm(client, preview).status_code == 200
    assert db.list("external_sets")[0]["weight_kg"] is None


def test_owner_can_record_zero_added_plates_without_claiming_zero_total_resistance(setup):
    """本人核对挂片0kg的口径后保留额外0kg；机器原始识别不能代填口径。"""
    db, client, _, observation, _ = setup
    for item in observation['items']:
        item.update(weight='0', observed_text='合成挂片器械 0kg×8次')
    preview = analyzed(client)['preview']
    edits = [{'row_id': row['row_id'], 'weight_basis': 'added_load'} for row in preview['rows']]
    saved = confirm(client, preview, edits=edits)
    assert saved.status_code == 200, saved.text
    assert all(row['weight_kg'] == 0 and row['weight_basis'] == 'added_load' and row['edits']['weight_basis'] == 'added_load'
        for row in db.list('external_sets'))
    history = external_performances(db)[0]
    assert history['weight_basis'] == 'added_load' and '总阻力' in history['weight_basis_notice']
    rows = window_records(db, TrainingWindow(start_date='2026-10-01', end_date='2026-10-21'))
    assert all(row['weight_basis'] == 'added_load' for row in rows)
    row = db.list('external_sets')[0]
    result = client.patch(f"/api/external-records/{row['id']}", json={'row_id': row['id'], 'revision': 1,
        'weight_basis': None, 'reason': '撤回口径确认'})
    assert result.status_code == 200 and result.json()['weight_basis'] is None
    revisions = client.get(f"/api/external-records/{row['id']}/revisions").json()['revisions']
    assert revisions[0]['before']['weight_basis'] == 'added_load' and revisions[0]['after']['weight_basis'] is None
    assert external_performances(db)[0]['weight_basis'] is None
    assert confirm(client, preview).json()['skipped_sets'] == 2


def test_failure_retry_auth_and_purpose_collision(setup):
    """失败保留来源，重试沿用键；同提交编号不能把饮食改成训练或绕过鉴权。"""
    db, client, calls, _, provider = setup
    provider.fail = True
    source = analyzed(client)
    assert source["status"] == "failed" and not db.list("external_sets")
    provider.fail = False
    assert client.post(f"/api/personal-intakes/{source['id']}/analyze").json()["status"] == "review"
    assert calls[0]["key"] == calls[1]["key"]
    assert upload(client, purpose="meal").status_code == 409
    client.headers.clear()
    for method, path in [("GET", "/api/personal-intakes?purpose=training"),
                         ("GET", f"/api/personal-intakes/{source['id']}/media"),
                         ("POST", f"/api/personal-intakes/{source['id']}/analyze")]:
        assert client.request(method, path).status_code == 401


def test_training_audio_rejected_without_model_or_fact_writes(setup):
    """用途边界不把训练语音误送进饮食识别分支。"""
    db, client, calls, _, _ = setup
    result = client.post("/api/personal-intakes", data={"purpose": "training", "event_date": "2026-10-20",
        "request_id": "audio-training-01"}, files={"file": ("training.wav", audio())})
    assert result.status_code == 422 and not calls and not db.list("personal_intakes")


def test_evaluation_runner_scores_exact_fields_and_keeps_staging_unverified(tmp_path, monkeypatch):
    """评测脚本真实执行：仅暂存不能算通过，受控读图才模拟核对和重放。"""
    spec = importlib.util.spec_from_file_location("screenshot_evaluation", Path(__file__).resolve().parents[2] / "scripts/evaluate_training_screenshots.py")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    monkeypatch.setattr(runner, "Settings", lambda **kwargs: Settings(_env_file=None, api_key="test",
        vision_input_per_million=1, vision_output_per_million=2))
    for name in ("mixed.png", "planned.png"):
        (tmp_path / name).write_bytes(png())
    output = tmp_path / "staging.json"
    monkeypatch.setattr(sys, "argv", ["evaluation", "--fixtures-dir", str(tmp_path), "--output", str(output)])
    assert runner.main() == 0
    staged = json.loads(output.read_text(encoding="utf-8"))
    assert staged["passed"] is None and staged["content_review"] == "unverified" and staged["budget"]["spent"] == 0
    calls = []

    class Provider:
        """合成两个严格响应，仅验证打分器而非真实模型效果。"""
        def __init__(self, settings, db):
            """不访问外部服务。"""

        def json_completion(self, *args, **kwargs):
            """第一张三组实际次数，第二张仅计划。"""
            calls.append(True)
            item = {"exercise": "深蹲", "date": "2026-10-20", "weight": "20", "reps": "8", "unit": "kg",
                "reps_unit": "repetitions", "status": "completed", "observed_text": "已完成 深蹲20kg8次"}
            return {"items": [item, item, {**item, "weight": None, "reps": "6"}] if len(calls) == 1 else [{**item, "status": "planned"}]}

        def close(self):
            """没有外部资源。"""

    monkeypatch.setattr("fitness_agent.personal_intakes.BailianProvider", Provider)
    output = tmp_path / "scored.json"
    monkeypatch.setattr(sys, "argv", ["evaluation", "--live", "--fixtures-dir", str(tmp_path), "--output", str(output)])
    assert runner.main() == 0
    scored = json.loads(output.read_text(encoding="utf-8"))
    assert scored["passed"] is True and len(calls) == 2
    assert scored["cases"][0]["simulated_owner_confirmation"]["replayed_imported"] == 0
    assert scored["cases"][0]["actual_sets_before_confirmation"] == 0
    assert scored["content_review"] == "unverified" and scored["independent_test_set"] is False
    with pytest.raises(SystemExit):
        runner.main()
