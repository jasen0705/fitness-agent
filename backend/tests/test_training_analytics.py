"""长期窗口、来源、单位、更正和 Agent 统计的一致性验收。"""
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from fitness_agent.agent_tools import AgentTools
from fitness_agent.api import create_app
from fitness_agent.config import Settings


@pytest.fixture
def history(tmp_path):
    """完整鉴权应用运行在临时目录，不接触本人数据或真实模型。"""
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, access_token="history-test"), run_workers=False)
    with TestClient(app, headers={"X-Access-Token": "history-test"}) as client:
        yield client, app.state.db


def local(db, identity="local", stamp="2026-01-01T16:30:00Z", status="completed", reps=8):
    """固定执行快照与实际组，区分预设、删除和上海跨日。"""
    db.put("sessions", identity, {"id": identity, "status": status, "created_at": stamp})
    db.put("session_plans", identity, {"title": "训练快照", "items": [
        {"id": "row", "name": "划船", "variant": "坐姿", "equipment": "绳索", "sets": 99}]})
    db.put("sets", identity, {"id": identity, "session_id": identity, "item_id": "row", "set_index": 1,
                             "weight_kg": 40, "reps": reps, "kind": "working"})


def imported(client, content, name="记录.csv"):
    """使用真实预览与确认链生成实际组，保留行身份与单位。"""
    preview = client.post("/api/external-records/preview", json={"source_name": name, "content": content}).json()
    response = client.post("/api/external-records/confirm", json={"preview_id": preview["preview_id"],
                           "accepted_row_ids": [row["row_id"] for row in preview["rows"]]})
    assert response.status_code == 200, response.text
    return response.json()["records"]


def overview(client, **kwargs):
    """固定窗口可显式覆盖，错误响应也原样保留用于断言。"""
    return client.get("/api/training-analytics", params={"start_date": "2026-01-01", "end_date": "2026-01-31", **kwargs})


def test_window_combines_sources_keeps_unknowns_and_matches_agent(history):
    """同名外部动作不合并变式；完整统计不受明细数量限制。"""
    client, db = history
    local(db)
    imported(client, "date,exercise,weight,reps,unit\n2026-01-02,划船,100,8,lb\n2026-01-03,划船,,10,kg")
    result = overview(client, bucket="day", limit=1).json()
    assert result["summary"]["recorded_sets"] == 3 and result["summary"]["training_days"] == 2
    assert result["summary"]["volume_kg_reps"] == pytest.approx(320 + 100 * .45359237 * 8)
    assert result["summary"]["missing_weight_sets"] == 1
    assert len(result["records"]) == 1 and result["records_truncated"]
    assert len(result["buckets"]) == 31 and result["buckets"][0]["volume_kg_reps"] is None
    assert result["buckets"][1]["recorded_sets"] == 2 and len(result["exercises"]) == 2
    assert next(row for row in result["exercises"] if row["origin"] == "external")["variant"] is None
    tools = AgentTools(db, None, [])
    actual = tools.invoke("get_training_summary", {"start_date": "2026-01-01", "end_date": "2026-01-31"}, "read-only")
    assert actual["summary"] == result["summary"] and not tools.cards


def test_indexed_query_covers_four_hundred_days(history):
    """四百天全部进入统计，没有最近几次会话截断。"""
    client, db = history
    with db.transaction() as conn:
        for n in range(400):
            day = (date(2025, 1, 1) + timedelta(days=n)).isoformat()
            db.write(conn, "external_sessions", f"s{n}", {"id": f"s{n}", "date": day})
            db.write(conn, "external_sets", f"r{n}", {"id": f"r{n}", "session_id": f"s{n}", "date": day,
                     "exercise": "卧推", "weight_kg": 50, "reps": 8, "source": {"name": "年度记录"}})
    result = overview(client, start_date="2025-01-01", end_date="2026-02-04", limit=2).json()
    assert result["summary"]["recorded_sets"] == 400 and result["summary"]["volume_kg_reps"] == 160000
    assert len(result["buckets"]) == 14 and result["summary"]["set_kinds"]["unknown"] == 400
    with db.connect() as conn:
        conn.execute("ANALYZE")
        plan = list(conn.execute("EXPLAIN QUERY PLAN SELECT id FROM entities WHERE kind='external_sets' "
                                "AND json_extract(data,'$.date') BETWEEN ? AND ?", ("2026-02-01", "2026-02-01")))
    assert any("external_sets_date" in row[3] for row in plan)


def test_deleted_plans_active_sets_and_shanghai_week_boundary(history):
    """进行中只统计实际组；归档和越界排除，计时组不伪造公斤次数。"""
    client, db = history
    local(db, "active", stamp="2026-01-04T16:00:00Z", status="active", reps=None)
    local(db, "deleted", status="deleted")
    local(db, "outside", stamp="2025-12-31T12:00:00Z")
    result = overview(client, bucket="week", end_date="2026-01-06").json()
    assert result["summary"]["recorded_sets"] == 1 and result["records"][0]["date"] == "2026-01-05"
    assert result["buckets"][0]["end_date"] == "2026-01-04" and result["buckets"][1]["recorded_sets"] == 1
    assert result["summary"]["calculable_sets"] == 0 and result["summary"]["volume_kg_reps"] is None
    db.update("sessions", "active", deleted_at="2026-01-05T00:00:00Z")
    assert overview(client).json()["summary"]["recorded_sets"] == 0


@pytest.mark.parametrize("params", [{"start_date": "2027-01-01"}, {"start_date": "2000-01-01"},
                                   {"limit": 0}, {"limit": 201}, {"bucket": "year"}, {"end_date": "bad"}])
def test_invalid_ranges(history, params):
    """无效窗口明确拒绝，不悄悄修改范围。"""
    assert overview(history[0], **params).status_code == 422


def test_authentication_and_literal_search(history):
    """真实访问码保护新接口，关键词不影响 SQL 边界。"""
    client, db = history
    local(db)
    assert overview(client, query="坐姿").json()["summary"]["recorded_sets"] == 1
    assert overview(client, query="' OR 1=1 --").json()["summary"]["recorded_sets"] == 0
    client.headers.clear()
    assert overview(client).status_code == 401


def test_correction_recomputes_windows_preserves_revision_and_reimport(history):
    """更正移动日期分组并保留原文，重导不恢复错误值或重复组。"""
    client, db = history
    content = "date,exercise,weight,reps,unit\n2026-01-02,卧推,100,8,lb"
    record = imported(client, content)[0]
    path = f"/api/external-records/{record['id']}"
    response = client.patch(path, json={"row_id": record["id"], "revision": 1, "date": "2026-02-02",
                                       "weight": 60, "unit": "kg", "reason": "更正单位和日期"})
    assert response.status_code == 200, response.text
    assert response.json()["raw"] == record["raw"] and response.json()["revision"] == 2
    assert overview(client).json()["summary"]["recorded_sets"] == 0
    assert overview(client, start_date="2026-02-01", end_date="2026-02-28").json()["summary"]["volume_kg_reps"] == 480
    revisions = client.get(path + "/revisions").json()["revisions"]
    assert len(revisions) == 1 and revisions[0]["before"]["weight"] == 100
    assert revisions[0]["after"]["weight"] == 60 and len(db.list("external_sessions")) == 1
    imported(client, content)
    assert db.get("external_sets", record["id"])["weight_kg"] == 60 and len(db.list("external_sets")) == 1
    assert client.patch(path, json={"row_id": record["id"], "revision": 1, "weight": 70}).status_code == 409


@pytest.mark.parametrize("change", [{"reps": 0}, {"weight": True}, {"date": "2026-02-30"}, {"weight": 50, "unit": None}])
def test_invalid_correction_rolls_back(history, change):
    """无效更正不修改记录，也不留下伪审计。"""
    client, db = history
    record = imported(client, "date,exercise,weight,reps,unit\n2026-01-02,卧推,50,8,kg")[0]
    response = client.patch(f"/api/external-records/{record['id']}", json={"row_id": record["id"], "revision": 1, **change})
    assert response.status_code == 422 and db.get("external_sets", record["id"]) == record
    assert not db.list("external_record_revisions")
