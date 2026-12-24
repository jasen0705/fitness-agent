"""使用临时账本验证个人案例的归属、改判和真实对话边界。"""

from fastapi.testclient import TestClient
import pytest

from fitness_agent.api import create_app
from fitness_agent.config import Settings


@pytest.fixture
def cases(tmp_path):
    """模拟已完成的真实轮次，不连接供应商。"""
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, access_token="case-test-token"), run_workers=False)
    turn = {"id": "case-turn", "status": "completed", "text": "合成问题", "execution_mode": "real_execution",
            "created_at": "2026-01-01T00:00:00+00:00", "model_messages": ["internal-only"],
            "card": {"text": "合成回复", "type": "answer", "quality": {"status": "passed"},
                     "cards": [{"type": "record_receipt", "text": "公开回执"}]}}
    app.state.db.put("chat_turns", turn["id"], turn)
    with TestClient(app, headers={"X-Access-Token": "case-test-token"}) as client:
        yield app.state.db, client, turn


PATH = "/api/runs/case-turn/review"
LIST = "/api/evaluations/real-cases"


def test_case_review_lifecycle(cases):
    """即使自动通过也可人工判差，跨设备冲突不能覆盖，移除后对话和自动结果不变。"""
    db, client, turn = cases
    assert client.get(LIST).json() == []
    detail = client.get(PATH).json()
    assert detail["review"] is None and detail["request"] == turn["text"]
    assert detail["answer"] == "合成回复\n\n公开回执" and "internal-only" not in str(detail)
    body = {"label": "bad", "comment": "  遗漏了另一项请求  ", "revision": None}
    saved = client.put(PATH, json=body).json()
    assert saved["label"] == "bad" and saved["comment"] == "遗漏了另一项请求"
    assert client.get(PATH).json()["review"] == saved
    assert client.put(PATH, json=body).status_code == 409
    result = client.put(PATH, json={"label": "good", "revision": saved["revision"]}).json()
    items = client.get(LIST).json()
    assert len(items) == 1 and items[0]["label"] == "good" and items[0]["turn_id"] == turn["id"]
    assert client.put(PATH, json={"label": None, "revision": result["revision"]}).status_code == 200
    assert client.get(LIST).json() == []
    assert db.get("chat_turns", turn["id"]) == turn


def test_case_review_access_and_scope(cases):
    """拒绝未授权、伪造原文、合成记录和不可评审的状态；已移除来源不可见。"""
    db, client, turn = cases
    payload = {"label": "good", "revision": None}
    for path in (PATH, LIST):
        assert client.get(path, headers={"X-Access-Token": "invalid"}).status_code == 401
    assert client.put(PATH, json=payload, headers={"X-Access-Token": "invalid"}).status_code == 401
    for change in ({"label":"wrong"}, {"comment":"字"*1001}, {"answer":"改写"}):
        assert client.put(PATH, json={**payload, **change}).status_code == 422
    assert client.put(PATH, json=payload).status_code == 200
    for change in ({"deleted_at":"2026-01-02"}, {"execution_mode":"synthetic_saved"},
                   {"execution_mode":"scripted_offline"}, {"status":"failed"}, {"status":"running"}):
        db.put("chat_turns", turn["id"], {**turn, **change})
        assert client.get(LIST).json() == []
        assert client.get(PATH).status_code in (404, 409)
        assert client.put(PATH, json=payload).status_code in (404, 409)


def test_manual_rating_keeps_business_verdict(cases):
    """与自动结论相反的人工评价不应覆盖原始评审及其统计。"""
    db, client, turn = cases
    with db.transaction() as conn:
        conn.execute("INSERT INTO agent_business_reviews VALUES (?,?,?,?)",
                     ("history:" + turn["id"], "fulfilled", '{"reason":"自动通过"}', turn["created_at"]))
    before = client.get("/api/business-reviews/summary").json()
    assert client.put(PATH, json={"label": "bad", "revision": None}).status_code == 200
    detail = client.get(PATH).json()
    assert detail["automatic"] == {"status": "fulfilled", "reason": "自动通过"}
    assert detail["review"]["label"] == "bad"
    assert client.get("/api/business-reviews/summary").json() == before
