"""业务评审与执行状态独立，聊天响应、预算和后台重启都有覆盖。"""
import json
from threading import Event
from time import monotonic, sleep

import httpx
import pytest
from fastapi.testclient import TestClient
from test_agents import ScriptedProvider

from fitness_agent.api import create_app
from fitness_agent.business_review import BusinessReviewWorker, Verdict, packet_for
from fitness_agent.config import Settings
from fitness_agent.db import Database
from fitness_agent.observability import ObservationStore, RunObservation


def test_chat_completes_before_review_and_dashboard_classifies_business_failure(tmp_path, monkeypatch):
    """当前答复照常交付，独立判分进入观测且重放 GET 不会重复执行。"""
    entered, release = Event(), Event()
    evaluated = []

    def judge(self, packet, trace_id):
        """阻塞评审，验证浏览器请求无需等后台模型。"""
        evaluated.append(packet)
        entered.set()
        assert release.wait(6)
        return {"outcome": "misunderstood", "issues": ["missing_write"],
                "reason": "请求改日历，实际没有写入。", "version": "test", "model": "mock"}

    settings = Settings(_env_file=None, data_dir=tmp_path, chat_review_enabled=False, business_review_enabled=True)
    app = create_app(settings, require_access_code=False)
    provider = ScriptedProvider([{"role": "assistant", "content": "这周的训练很稳定。"}])
    provider.close = lambda: None
    app.state.chat_provider_factory = lambda *_: provider
    monkeypatch.setattr(BusinessReviewWorker, "judge", judge)
    identity = "background-review-turn"
    with TestClient(app) as client:
        try:
            sent = client.post("/api/chat", json={"request_id": identity, "text": "把明天改为休息日"})
            assert sent.status_code == 200
            assert entered.wait(5)
            trace = "/api/observability/turns/" + identity
            assert client.get(trace).json()["business_review"]["status"] == "running"
            assert client.get("/api/chat").json()[0]["card"]["text"] == "这周的训练很稳定。"
        finally:
            release.set()
        deadline = monotonic() + 5
        while monotonic() < deadline:
            data = client.get("/api/observability/summary").json()
            if data["business_quality"]["failed"]:
                break
            sleep(.03)
        assert data["outcomes"] == {"completed": 1}
        assert data["business_quality"] == {"outcomes": {"misunderstood": 1}, "graded": 1, "failed": 1}
        failure = data["business_failures"][0]
        assert failure["turn_id"] == identity
        assert client.get(trace).json()["business_review"]["issues"] == ["missing_write"]
    assert len(evaluated) == 1
    assert evaluated[0]["request"] == "把明天改为休息日"


def test_packet_reads_same_thread_and_prior_text_only(tmp_path):
    """前文可以还原短确认，别的主题、未来轮次、内部消息和工具原文不外发。"""
    db = Database(tmp_path / "app.sqlite3")
    turn = {"id": "current", "thread_id": "mine", "created_at": "2026-12-11", "text": "好，照那个改",
            "card": {"text": "我可以改", "trace": [
                {"tool": "system_action", "args": {"action": "nutrition.calendar.put", "mode": "describe",
                                                  "raw": "PRIVATE_TOOL"}, "success": True}]},
            "model_messages": [{"role": "assistant", "reasoning_content": "PRIVATE_REASONING"}],
            "run_tool_results": [{"tool": "system_action", "status": "described", "error": "PRIVATE_RESULT"}]}
    for identity, topic, date in (("mine", "mine", "2026-12-10"), ("other", "other", "2026-12-10"),
                                  ("future", "mine", "2026-12-12")):
        db.put("chat_turns", identity, {"id": identity, "thread_id": topic, "status": "completed",
            "created_at": date, "text": identity, "card": {"text": "换到周三还是周五？"}})
    packet = packet_for(db, turn)
    assert packet["conversation"] == [{"user": "mine", "assistant": "换到周三还是周五？"}]
    assert packet["tools"] == [{"tool": "system_action", "success": True, "action": "nutrition.calendar.put",
                                "mode": "describe"}]
    assert "PRIVATE_" not in json.dumps(packet)


def test_judge_budget_and_recovery_are_independent(tmp_path, monkeypatch):
    """账本拒绝和进程中断不计成答偏，不对同一已尝试评审再次请求。"""
    settings = Settings(_env_file=None, data_dir=tmp_path, monthly_budget=1,
                        chat_api_key="synthetic-key", chat_api_base_url="https://api.deepseek.com",
                        chat_model="deepseek-flash", chat_input_per_million=2, chat_output_per_million=8)
    db = Database(settings.db_path, 0)
    store = ObservationStore(db, business_review_enabled=True)
    worker = BusinessReviewWorker(db, settings)
    turn = {"id": "budget-turn", "created_at": "2026-12-10", "status": "completed", "text": "请记录",
            "card": {"text": "已记录"}, "execution_mode": "real_execution"}
    run = RunObservation(turn, "test", "local", monotonic())
    db.put("chat_turns", turn["id"], {**turn, "trace_id": run.trace_id})
    store.save(run, run.finish("completed"))

    def forbidden(*args, **kwargs):
        """模拟到达上游就失败，因为预留拒绝应先发生。"""
        pytest.fail("budget blocked must not call upstream")

    monkeypatch.setattr(httpx.Client, "post", forbidden)
    assert worker.run_once()
    assert store.read(run.trace_id)["business_review"] == {"status": "budget_blocked"}
    assert not worker.run_once()

    with db.transaction() as conn:
        conn.execute("UPDATE agent_business_reviews SET status='running' WHERE trace_id=?", (run.trace_id,))
    worker.start()
    worker.close()
    assert store.read(run.trace_id)["business_review"] == {"status": "unavailable"}


@pytest.mark.parametrize("outcome,issues", [("fulfilled", ["missing_write"]), ("misunderstood", [])])
def test_verdict_rejects_inconsistent_labels(outcome, issues):
    """无效评分不能被当成通过或失败。"""
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Verdict.model_validate({"outcome": outcome, "issues": issues, "reason": "测试"})
