"""用真实 SQLite 和鉴权接口验证业务看板的历史补评及下钻口径。"""
from datetime import date
from time import monotonic

from fastapi.testclient import TestClient

from fitness_agent import business_dashboard
from fitness_agent.api import create_app
from fitness_agent.config import Settings
from fitness_agent.db import encode, now
from fitness_agent.observability import RunObservation


def test_dashboard_joins_live_and_historical_reviews_and_keeps_reviews_after_trace_expiry(tmp_path, monkeypatch):
    """一轮只计一次，上海日期分桶，链路过期后仍可查看分类和原话。"""
    monkeypatch.setattr(business_dashboard, "shanghai_today", lambda: date(2026, 12, 14))
    settings = Settings(_env_file=None, data_dir=tmp_path, access_token="test-dashboard-only")
    app = create_app(settings, run_workers=False, observation_environment="cloud")
    db = app.state.db
    cases = [
        ("live", "2026-12-13T17:30:00+00:00", "live-trace", "misunderstood", ["context_mismatch", "missing_write"]),
        ("legacy", "2026-10-24T10:00:00+00:00", None, "partial", ["missing_write"]),
        ("insufficient", "2026-12-14T01:00:00+00:00", None, "insufficient_evidence", []),
        ("tool", "2026-12-14T01:00:00+00:00", None, "blocked_by_tool", []),
        ("ungraded", "2026-12-14T01:00:00+00:00", None, None, []),
    ]
    def save_review(key, status, issues):
        """保存允许为空的分类标签及示例理由。"""
        with db.transaction() as conn:
            conn.execute("INSERT INTO agent_business_reviews VALUES (?,?,?,?)",
                         (key, status, encode({"issues": issues, "reason": "示例理由"}), now()))

    for identity, created, trace, status, issues in cases:
        db.put("chat_turns", identity, {
            "id": identity, "text": "TEST PRIVATE REQUEST", "card": {"text": "TEST PRIVATE RESPONSE"},
            "status": "completed", "created_at": created, "trace_id": trace, "execution_mode": "real_execution",
        })
        if status:
            save_review(trace or "history:" + identity, status, issues)
    save_review("history:live", "fulfilled", [])  # 已有正式评审优先，避免重复计数。
    db.put("chat_turns", "offline", {"id": "offline", "status": "completed", "created_at": "2026-12-14T02:00:00Z",
                                    "execution_mode": "scripted_offline"})
    with db.transaction() as conn:
        conn.execute("INSERT INTO agent_observations VALUES (?,?,?,?,?,?,?,?,?,NULL)",
                     ("live-trace", "live", "2025-12-13T17:30:00+00:00", "test", "cloud", "real_execution",
                      "{}", "[]", "{}"))
    headers = {"X-Access-Token": settings.access_token}
    with TestClient(app) as client:
        api = "/api/business-reviews"
        assert client.get(api + "/summary").status_code == 401
        assert client.get(api + "/cases/live").status_code == 401
        summary = client.get(api + "/summary", headers=headers).json()
        assert (summary["total"], summary["graded"], summary["failed"]) == (5, 3, 2)
        assert summary["issues"] == [{"code": "missing_write", "count": 2}, {"code": "context_mismatch", "count": 1}]
        assert summary["interval"] == "week"
        assert summary["end_date"] == "2026-12-14"
        assert sum(row["fulfilled"] for row in summary["trend"]) == 0
        month = client.get(api + "/summary?range=30", headers=headers).json()
        assert month["interval"] == "week" and month["trend"][0]["date"] == "2026-11-15"
        assert sum(row["graded"] for row in month["trend"]) == month["graded"] == 2
        recent = client.get(api + "/summary?range=7", headers=headers).json()
        assert (recent["total"], recent["graded"], recent["failed"]) == (4, 2, 1)
        assert recent["trend"][-1]["date"] == "2026-12-14" and recent["trend"][-1]["misunderstood"] == 1
        matched = client.get(api + "/cases?issue=missing_write", headers=headers)
        assert [item["turn_id"] for item in matched.json()["items"]] == ["live", "legacy"]
        assert "TEST PRIVATE" not in matched.text
        assert client.get(api + "/cases?outcome=blocked_by_tool", headers=headers).json()["total"] == 1
        legacy = client.get(api + "/cases/legacy", headers=headers).json()
        assert legacy["trace_id"] is None and legacy["request"] == "TEST PRIVATE REQUEST"
        assert legacy["answer"] == "TEST PRIVATE RESPONSE"
        save_review("history:ungraded", "fulfilled", [])
        revised = client.get(api + "/summary?range=7", headers=headers).json()
        assert revised["trend"][-1]["fulfilled"] == revised["outcomes"]["fulfilled"] == 1
        assert revised["graded"] == 3 and revised["failed"] == 1  # 工具受阻不折算为通过。
        assert client.get(api + "/cases/offline", headers=headers).status_code == 404

        from fitness_agent.observability import ObservationStore
        run = RunObservation({"id": "later"}, "test", "cloud", monotonic())
        ObservationStore(db).save(run, run.finish("completed"))
        retained = client.get(api + "/cases/live", headers=headers).json()
        assert retained["trace_id"] is None and retained["status"] == "misunderstood"
