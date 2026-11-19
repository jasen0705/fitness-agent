"""C 版正式看板读取完整历史，不写记录，也不把未知和排期当作训练。"""
import json

import pytest
from fastapi.testclient import TestClient

from fitness_agent.api import create_app
from fitness_agent.config import Settings


@pytest.fixture
def board(tmp_path):
    """使用隔离数据库和鉴权，不接模型或个人训练历史。"""
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, access_token="board-test"), run_workers=False)
    with TestClient(app, headers={"X-Access-Token": "board-test"}) as client:
        yield client, app.state.db


def add_sets(db, day, weights, identity="one", basis=None, deleted=False):
    """合成导入组直接进入测试数据库，涵盖零、缺失和重量口径。"""
    db.put("external_sessions", identity, {"id": identity, "date": day,
                                         "deleted_at": "2026-10-30" if deleted else None})
    for index, weight in enumerate(weights):
        key = f"{identity}-{index}"
        db.put("external_sets", key, {"id": key, "session_id": identity, "date": day,
            "exercise": "卧推", "weight_kg": weight, "reps": 10, "weight_basis": basis,
            "source": {"name": "合成记录.csv"}, "kind": "working"})


def test_board_full_window_zero_unknown_schedule_and_readonly(board):
    """超过200组仍全量统计；相同组压缩展示，计划与真实记录独立。"""
    client, db = board
    add_sets(db, "2026-10-29", [25] * 230 + [0, None], basis="total")
    add_sets(db, "2026-10-21", [20], identity="older", basis="total")
    add_sets(db, "2026-10-29", [999], identity="deleted", deleted=True)
    db.put("plans", "plan", {"id": "plan", "title": "已采用方案"})
    db.put("sheets", "scheduled", {"id": "scheduled", "title": "肩部安排", "plan_id": "plan",
                                  "scheduled_date": "2026-10-30", "status": "draft"})
    before = json.dumps(db.list("external_sets"), sort_keys=True)
    response = client.get("/api/training-board", params={"anchor": "2026-10-30", "weeks": 6})
    assert response.status_code == 200, response.text
    value = response.json()
    assert value["start_date"] == "2026-10-26" and value["end_date"] == "2026-11-01"
    assert value["summary"]["recorded_sets"] == 232
    assert value["summary"]["volume_kg_reps"] == 57500
    day = value["days"][3]
    assert sum(group["count"] for group in day["exercises"][0]["groups"]) == 232
    assert {group["weight_kg"] for group in day["exercises"][0]["groups"]} == {0, None, 25}
    assert value["days"][4]["summary"]["recorded_sets"] == 0
    assert value["days"][4]["scheduled"][0]["title"] == "肩部安排"
    assert [point["weight_kg"] for point in value["movements"][0]["points"]] == [None, None, None, None, 20, 25]
    assert json.dumps(db.list("external_sets"), sort_keys=True) == before
    assert not db.list("chat_turns")


def test_board_basis_separation_missing_week_and_cross_year(board):
    """相同名称不同口径不连线，跨年周保持七天，未知重量不补零。"""
    client, db = board
    add_sets(db, "2026-01-01", [0], basis="added_load")
    add_sets(db, "2026-01-01", [None], identity="unknown")
    value = client.get("/api/training-board?anchor=2026-01-01&weeks=4").json()
    assert value["start_date"] == "2025-12-29" and len(value["days"]) == 7
    assert len(value["buckets"]) == 4 and len(value["movements"]) == 2
    assert {row["points"][-1]["weight_kg"] for row in value["movements"]} == {0, None}
    assert value["buckets"][0]["volume_kg_reps"] is None


def test_board_auth_and_bounded_parameters(board):
    """看板继承原鉴权，只允许固定周跨度和有效日历范围。"""
    client, _ = board
    assert client.get("/api/training-board", headers={"X-Access-Token": "wrong"}).status_code == 401
    for query in ("weeks=999", "anchor=2026-02-30", "anchor=0001-01-01"):
        assert client.get(f"/api/training-board?{query}").status_code == 422
    value = client.get("/api/training-board?anchor=2026-10-30&weeks=12").json()
    assert len(value["buckets"]) == 12 and value["summary"]["recorded_sets"] == 0


def test_month_calendar_totals_and_week_trends_use_independent_ranges(board):
    """闰年二月统计首尾两天，排除月外记录；趋势仍截止锚点所在周。"""
    client, db = board
    for day, weight in [('2024-01-31', 90), ('2024-02-01', 10), ('2024-02-29', 0), ('2024-03-01', 80)]:
        add_sets(db, day, [weight], identity=day)
    response = client.get('/api/training-board?period=month&anchor=2024-02-01&weeks=4')
    assert response.status_code == 200
    month = response.json()
    assert len(month['days']) == 29
    assert [month['days'][i]['date'] for i in (0, -1)] == ['2024-02-01', '2024-02-29']
    assert month['summary']['training_days'] == month['summary']['recorded_sets'] == 2
    assert month['summary']['volume_kg_reps'] == 100
    assert month['trend_end_date'] == '2024-02-04'
    assert [b['recorded_sets'] for b in month['buckets']] == [0, 0, 0, 2]
    assert month['movements'][0]['recorded_sets'] == 2
    assert client.get('/api/training-board?period=year').status_code == 422
