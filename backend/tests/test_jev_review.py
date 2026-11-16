"""隔离验证语义分流、故障降级、缓存与服务端审核权限，不调用真实模型。"""
import copy
import json
from datetime import UTC, date, datetime

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from fitness_agent import jev_review
from fitness_agent.api import create_app
from fitness_agent.config import Settings
from fitness_agent.db import Database
from fitness_agent.jev_review import JevReviewer
from fitness_agent.models import Draft, Evidence


@pytest.fixture
def review_setup(tmp_path):
    """使用临时数据库和可追溯口播，不接触个人视频与训练记录。"""
    settings = Settings(_env_file=None, data_dir=tmp_path, jev_api_key="test-key", jev_cost_per_call=.01)
    catalog = {"t0": {"value": "划船时核心保持稳定", "quote": "划船时核心保持稳定", "kind": "explicit",
                       "origin": "speech", "start_seconds": 1, "end_seconds": 3}}
    ev = Evidence(value="划船时收紧核心保持稳定", kind="inferred", source_id="s", start_seconds=1,
                  end_seconds=3, quote="划船时核心保持稳定", basis=["t0"], scope="teaching", origin="speech")
    draft = Draft(title="划船教学", items=[{"id": "i", "name": "划船", "cues": [ev]}]).model_dump()
    return settings, Database(settings.db_path), draft, catalog


def install_response(monkeypatch, probability=.97, failure=None):
    """模拟官方 Choice HTTP 契约，记录真实请求结构与次数。"""
    calls = []
    original = httpx.Client

    def handle(request):
        """通过 MockTransport 返回概率或故障，禁止测试访问网络。"""
        payload = json.loads(request.content)
        calls.append(payload)
        assert request.url.path == "/v1/systemone"
        assert request.headers["Authorization"] == "Bearer test-key"
        if failure == "timeout":
            raise httpx.ReadTimeout("timeout", request=request)
        answers = {key: {"type": "choice", "choice": "supports" if probability >= .5 else "contradicts",
                         "confidence": .99, "probabilities": {"supports": probability,
                          "contradicts": 1 - probability, "says_nothing": 0}} for key in payload["questions"]}
        if failure == "missing":
            answers = {}
        if failure == "invalid":
            answers["q0"]["probabilities"]["supports"] = -1
        return httpx.Response(200, json={"model": "jev-test", "answers": answers})

    monkeypatch.setattr(jev_review.httpx, "Client", lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs))
    return calls


@pytest.mark.parametrize("probability,passed", [(.97, True), (.9001, True), (.9, False), (.65, False), (.01, False)])
def test_risk_threshold_and_high_confidence_contradiction(review_setup, monkeypatch, probability, passed):
    """风险等于阈值也转人工；高置信度的矛盾不能自动放行。"""
    settings, db, draft, catalog = review_setup
    calls = install_response(monkeypatch, probability)
    result = JevReviewer(settings, db).review(draft, catalog, "s")
    cue = result["items"][0]["cues"][0]
    assert (cue["semantic_review"]["status"] == "passed") == passed
    assert cue["needs_review"] is not passed
    assert cue["kind"] == "inferred" and not cue["reviewed"]
    assert draft["items"][0]["cues"][0]["needs_review"]
    assert calls[0]["questions"]["q0"]["type"] == "choice"
    assert calls[0]["state"]["q0"]["context"]["name"] == "划船"
    assert Evidence.model_validate(cue).needs_review is not passed


@pytest.mark.parametrize("failure", ["timeout", "missing", "invalid"])
def test_failures_are_unverified_and_not_cached(review_setup, monkeypatch, failure):
    """超时、缺项和非法概率留给人工，不误记成功缓存。"""
    settings, db, draft, catalog = review_setup
    calls = install_response(monkeypatch, failure=failure)
    reviewer = JevReviewer(settings, db)
    for _ in range(2):
        cue = reviewer.review(draft, catalog, "s")["items"][0]["cues"][0]
        assert cue["semantic_review"]["status"] == "unverified" and cue["needs_review"]
    assert len(calls) == 2
    assert db.budget_summary()["spent"] == .02


def test_cache_reuses_probabilities_but_reapplies_threshold(review_setup, monkeypatch):
    """改阈值不重新付费，改证据上下文不复用旧判断。"""
    settings, db, draft, catalog = review_setup
    calls = install_response(monkeypatch)
    reviewer = JevReviewer(settings, db)
    assert not reviewer.review(draft, catalog, "s")["items"][0]["cues"][0]["needs_review"]
    settings.jev_review_threshold = .02
    assert reviewer.review(draft, catalog, "s")["items"][0]["cues"][0]["needs_review"]
    assert len(calls) == 1
    draft["items"][0]["name"] = "卧推"
    reviewer.review(draft, catalog, "s")
    assert len(calls) == 2


@pytest.mark.parametrize("defect", ["quote", "time", "end_time", "source", "basis", "inferred_source", "source_pending", "issue", "number"])
def test_hard_defects_never_reach_model(review_setup, monkeypatch, defect):
    """来源、数值和已知冲突不能通过高概率洗掉。"""
    settings, db, draft, catalog = review_setup
    calls = install_response(monkeypatch)
    cue = draft["items"][0]["cues"][0]
    if defect == "quote":
        cue["quote"] = "视频根本没有说的话"
    elif defect == "time":
        cue["start_seconds"], cue["end_seconds"] = 90, 91
    elif defect == "end_time":
        cue["end_seconds"] = 10
    elif defect == "source":
        cue["source_id"] = "elsewhere"
    elif defect == "basis":
        cue["basis"] = ["missing"]
    elif defect == "inferred_source":
        catalog["t0"]["kind"] = "inferred"
    elif defect == "source_pending":
        catalog["t0"]["needs_review"] = True
    elif defect == "issue":
        draft["issues"] = [cue]
        draft["items"][0]["cues"] = []
    elif defect == "number":
        cue.update(kind="explicit", scope="prescription", value=99)
        draft["items"][0].update(sets=cue, cues=[])
    result = JevReviewer(settings, db).review(draft, catalog, "s")
    assert not calls
    assert all(ev["needs_review"] for ev, _ in jev_review.entries(result))


def test_missing_config_budget_and_call_cap_fail_closed(review_setup, monkeypatch):
    """未配置、超预算和超出单次核对条数都保留人工状态。"""
    settings, db, draft, catalog = review_setup
    calls = install_response(monkeypatch)
    settings.jev_api_key = ""
    assert JevReviewer(settings, db).review(draft, catalog, "s")["items"][0]["cues"][0]["needs_review"]
    settings.jev_api_key = "test-key"
    db.monthly_budget = 0
    assert JevReviewer(settings, db).review(draft, catalog, "s")["items"][0]["cues"][0]["needs_review"]
    assert not calls
    db.monthly_budget = 100
    draft["items"][0]["cues"] = [{**draft["items"][0]["cues"][0], "value": f"保持稳定 {i}"} for i in range(97)]
    result = JevReviewer(settings, db).review(draft, catalog, "s")
    assert len(calls) == 8
    assert sum(ev["needs_review"] for ev in result["items"][0]["cues"]) == 1


def test_content_change_and_model_generated_credentials_are_rejected(review_setup, monkeypatch):
    """证据改变撤销机器凭据，生成模型不能签发审核通过状态。"""
    settings, db, draft, catalog = review_setup
    install_response(monkeypatch)
    cue = JevReviewer(settings, db).review(draft, catalog, "s")["items"][0]["cues"][0]
    with pytest.raises(ValidationError):
        Evidence.model_validate(cue, context={"model_generated": True})
    cue["value"] = "另一个结论"
    changed = Evidence.model_validate(cue)
    assert changed.needs_review and changed.semantic_review is None


def test_api_persists_machine_review_and_save_without_false_human_confirmation(review_setup, monkeypatch):
    """机器通过减少待核对项，保存、再次读取和用户编辑后状态保持正确。"""
    settings, db, draft, catalog = review_setup
    settings.access_token = "test"
    db.put("sources", "s", {"id": "s", "duration_seconds": 20, "title": "训练"})
    db.put("jobs", "j", {"id": "j", "status": "review", "source_id": "s", "draft": draft, "evidence_catalog": catalog})
    app = create_app(settings, run_workers=False)
    install_response(monkeypatch)
    with TestClient(app, headers={"X-Access-Token": "test"}) as client:
        response = client.post("/api/jobs/j/semantic-review", json=draft)
        assert response.status_code == 200, response.text
        checked = response.json()["draft"]
        cue = checked["items"][0]["cues"][0]
        assert not cue["reviewed"] and not cue["needs_review"]
        assert client.put("/api/jobs/j/draft", json=checked).status_code == 200
        changed = copy.deepcopy(checked)
        changed["items"][0]["name"] = "卧推"
        response = client.put("/api/jobs/j/draft", json=changed)
        assert response.status_code == 200, response.text
        assert response.json()["draft"]["items"][0]["cues"][0]["needs_review"]
        # 恢复已核对上下文再请求一次，最后仍由用户明确点击保存。
        response = client.post("/api/jobs/j/semantic-review", json=checked)
        assert response.status_code == 200
        saved = client.post("/api/jobs/j/save")
        assert saved.status_code == 200, saved.text
        assert not saved.json()["items"][0]["cues"][0]["reviewed"]


def test_api_does_not_accept_client_invented_review(review_setup, monkeypatch):
    """浏览器不能复制机器通过凭据使未核对的推断通过保存。"""
    settings, db, draft, catalog = review_setup
    settings.access_token = "test"
    install_response(monkeypatch)
    forged = JevReviewer(settings, db).review(draft, catalog, "s")
    db.put("sources", "s", {"id": "s", "duration_seconds": 20})
    db.put("jobs", "j", {"id": "j", "status": "review", "source_id": "s", "draft": draft})
    with TestClient(create_app(settings, run_workers=False), headers={"X-Access-Token": "test"}) as client:
        response = client.put("/api/jobs/j/draft", json=forged)
        assert response.status_code == 200
        cue = response.json()["draft"]["items"][0]["cues"][0]
        assert cue.get("semantic_review") is None


def test_no_api_preserves_original_workflow_and_reports_configuration(review_setup, monkeypatch):
    """未接通 API 时不新增人工负担，按钮状态与服务端拒绝一致。"""
    settings, db, draft, catalog = review_setup
    calls = install_response(monkeypatch)
    settings.jev_api_key = ""
    settings.access_token = "test"
    assert settings.jev_review_max_cost == 0
    assert JevReviewer(settings, db).review(draft, catalog, "s") == draft
    db.put("sources", "s", {"id": "s", "duration_seconds": 20})
    db.put("jobs", "j", {"id": "j", "status": "review", "source_id": "s", "draft": draft})
    with TestClient(create_app(settings, run_workers=False), headers={"X-Access-Token": "test"}) as client:
        info = client.get("/api/jobs/j").json()
        assert not info["jev_review_available"] and "尚未配置" in info["jev_review_message"]
        assert client.post("/api/jobs/j/semantic-review", json=draft).status_code == 409
    assert not calls and db.get("jobs", "j")["draft"] == draft
    settings.jev_api_key = "test-key"
    assert settings.jev_review_max_cost == .08


def test_removing_another_issue_keeps_passed_review(review_setup, monkeypatch):
    """逐条审核互不干扰，避免队列反复膨胀。"""
    from fitness_agent.domain import normalize_draft

    settings, db, draft, catalog = review_setup
    install_response(monkeypatch)
    checked = JevReviewer(settings, db).review(draft, catalog, "s")
    checked["issues"] = [copy.deepcopy(draft["items"][0]["cues"][0])]
    changed = copy.deepcopy(checked)
    changed["issues"] = []
    result = normalize_draft(changed, db, {"id": "s", "duration_seconds": 20}, checked, user_edit=True)
    cue = result["items"][0]["cues"][0]
    assert cue["semantic_review"]["status"] == "passed" and not cue["needs_review"]


def test_concurrent_edit_is_not_overwritten(review_setup, monkeypatch):
    """JEV 网络返回前另一页面保存，旧请求必须冲突退出。"""
    settings, db, draft, _ = review_setup
    settings.access_token = "test"
    db.put("sources", "s", {"id": "s", "duration_seconds": 20})
    db.put("jobs", "j", {"id": "j", "status": "review", "source_id": "s", "draft": draft})

    def concurrent_review(self, data, catalog, source):
        """模拟另一个请求已成功保存新标题。"""
        changed = copy.deepcopy(draft)
        changed["title"] = "另一页面的新版本"
        db.update("jobs", "j", draft=changed)
        return data

    monkeypatch.setattr(JevReviewer, "review", concurrent_review)
    with TestClient(create_app(settings, run_workers=False), headers={"X-Access-Token": "test"}) as client:
        assert client.post("/api/jobs/j/semantic-review", json=draft).status_code == 409
    assert db.get("jobs", "j")["draft"]["title"] == "另一页面的新版本"


def test_plan_suggestion_preserves_only_unchanged_local_review(review_setup, monkeypatch):
    """生成建议时不让模型传回审核凭据，原样保留的证据由本地恢复凭据。"""
    from fitness_agent import pipeline
    from fitness_agent.video_agents import model_data

    settings, db, draft, catalog = review_setup
    install_response(monkeypatch)
    checked = JevReviewer(settings, db).review(draft, catalog, "s")
    output = {**model_data(checked), "changes": [], "missing_information": []}
    settings.api_key = "test"
    settings.vision_input_per_million = settings.vision_output_per_million = settings.asr_per_minute = 1

    class Provider:
        """替身只返回没有本地核对字段的模型正文。"""

        def suggest(self, *args):
            """避免网络并隔离建议后的证据恢复规则。"""
            return copy.deepcopy(output)

        def close(self):
            """本替身没有网络资源。"""

    monkeypatch.setattr(pipeline, "BailianProvider", lambda *args: Provider())
    result = pipeline.suggest_plan(checked, {}, [], "整理", db, settings)
    assert result["items"][0]["cues"][0]["semantic_review"]["status"] == "passed"
    output["items"][0]["cues"][0]["value"] = "新建议"
    result = pipeline.suggest_plan(checked, {}, [], "整理", db, settings)
    cue = result["items"][0]["cues"][0]
    assert cue["needs_review"] and cue["semantic_review"] is None


@pytest.mark.parametrize("utc_time,expired", [("2026-10-22T15:59:59", False), ("2026-10-22T16:00:00", True)])
def test_trial_deadline_blocks_new_requests_at_beijing_midnight(review_setup, monkeypatch, utc_time, expired):
    """10 月 22 日北京时间内可用，23 日零点起即使进程未重启也不能新增请求。"""
    from fitness_agent import config

    settings, db, _, _ = review_setup
    settings.jev_trial_until = date(2026, 10, 22)
    settings.jev_cost_per_call = 0

    class TrialClock(datetime):
        """给配置提供可控的 UTC 时刻，再按实际调用的时区转换。"""

        @classmethod
        def now(cls, tz=None):
            """模拟截止日边界，不修改系统时间。"""
            return datetime.fromisoformat(utc_time).replace(tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(config, "datetime", TrialClock)
    assert settings.jev_trial_expired is expired
    calls = install_response(monkeypatch)
    reviewer = JevReviewer(settings, db)
    if expired:
        with pytest.raises(ValueError, match="到期"):
            reviewer.request({"q0": {}}, "trial-expiry")
        assert not calls
        assert "到期" in settings.jev_review_message
    else:
        assert reviewer.request({"q0": {}}, "trial-active")["answers"]["q0"]["choice"] == "supports"
        assert len(calls) == 1
        assert db.cost_history()[0]["spent"] == 0
