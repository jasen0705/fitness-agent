"""真实导入接口到原 Agent 工具的闭环验收，使用合成组和隔离数据库。"""
import pytest
from fastapi.testclient import TestClient

from fitness_agent.agent_tools import READ_TOOLS, AgentTools
from fitness_agent.api import create_app
from fitness_agent.config import Settings
from fitness_agent.conversation import Message
from fitness_agent.models import WorkoutItem


@pytest.fixture
def workspace(tmp_path):
    """复用原应用及鉴权中间件，不调用付费模型或真实训记账号。"""
    app = create_app(Settings(data_dir=tmp_path, access_token="bridge-test", _env_file=None), run_workers=False)
    with TestClient(app, headers={"X-Access-Token": "bridge-test"}) as client:
        yield client, app.state.db


def import_rows(client):
    """用重复重量的两组实际记录确认不会被合并为一组。"""
    preview = client.post("/api/external-records/preview", json={"source_name": "实际组.csv",
        "content": "日期,动作,重量,次数,单位\n2026-10-05,划船,40,8,kg\n2026-10-05,划船,40,8,kg\n"}).json()
    return preview, client.post("/api/external-records/confirm", json={"preview_id": preview["preview_id"],
        "accepted_row_ids": [row["row_id"] for row in preview["rows"]]})


def test_external_history_reaches_original_agent_tool_and_keeps_source(workspace):
    """已确认实际组进入原工具，重复导入仍两组，筛选缺失变式不猜测。"""
    client, db = workspace
    _, response = import_rows(client)
    assert response.status_code == 200
    tools = AgentTools(db, Message(text="复盘最近划船", request_id="external-history"), [])
    result = tools.invoke("get_history", {"query": "划船"}, "history-call")
    assert result["summary"]["recorded_sets_count"] == 2
    assert result["summary"]["recorded_set_kinds"]["unknown"] == 2
    performance = result["performances"][0]
    assert performance["origin"] == "external" and performance["source_name"] == "实际组.csv"
    assert performance["sets"][0]["source_row"] == 2 and "2026-10-05" in performance["sets"][0]["raw_text"]
    assert performance["recorded_volume_kg_reps"] == 640
    assert db.list("sessions") == [] and db.list("sets") == []
    _, repeated = import_rows(client)
    assert repeated.json()["imported_sets"] == 0 and repeated.json()["skipped_sets"] == 2
    filtered = tools.invoke("get_history", {"query": "划船", "variant": "单臂"}, "filtered-call")
    assert filtered["performances"] == [] and "未标" in filtered["scope"]


def test_recent_limit_applies_across_local_and_external_sources(workspace):
    """最近会话限量在来源合并后应用，不让旧本地记录挤掉新导入组。"""
    client, db = workspace
    import_rows(client)
    db.put("sessions", "local", {"id": "local", "status": "completed", "created_at": "2026-09-20T08:00:00Z"})
    db.put("session_plans", "local", {"items": [{"id": "row", "name": "划船"}]})
    db.put("sets", "local-set", {"session_id": "local", "item_id": "row", "set_index": 1,
                                 "weight_kg": 30, "reps": 8})
    tools = AgentTools(db, Message(text="最近一次", request_id="recent-history"), [])
    result = tools.invoke("get_history", {"limit": 1}, "history-limited")
    assert result["summary"]["matched_sessions_count"] == 1
    assert result["performances"][0]["origin"] == "external"
    assert result["source_counts"] == {"local_sessions": 1, "external_sessions": 1}


def test_missing_weight_and_unit_remain_unknown_without_forcing_default(workspace):
    """未记录重量时不虚构 kg，也不要求用户确认一个不存在的重量单位。"""
    client, _ = workspace
    preview = client.post("/api/external-records/preview", json={"source_name": "未记录重量.csv",
        "content": "日期,动作,次数\n2026-10-05,引体向上,8\n"}).json()
    row = preview["rows"][0]
    assert row["weight_kg"] is None and row["unit"] is None and row["unit_inferred"] is False
    response = client.post("/api/external-records/confirm", json={"preview_id": preview["preview_id"],
        "accepted_row_ids": [row["row_id"]]})
    assert response.status_code == 200 and response.json()["imported_sets"] == 1
    assert response.json()["records"][0]["weight_kg"] is None


def test_template_tool_only_creates_visible_handoff_card(workspace):
    """主 Agent 与只读子 Agent 均可取交付稿，不能因此写入训练或外部账号。"""
    _, db = workspace
    db.put("plans", "template", {"id": "template", "title": "视频核对后的模板", "kind": "original",
                                 "items": [WorkoutItem(id="row", name="深蹲").model_dump()]})
    tools = AgentTools(db, Message(text="整理给训记", request_id="template-tool"), [])
    result = tools.invoke("get_xunji_template", {"id": "template"}, "handoff-call")
    assert "get_xunji_template" in READ_TOOLS
    assert result["native_import_verified"] is False and result["format"] == "manual"
    assert tools.cards[0]["type"] == "handoff" and tools.cards[0]["handoff"]["text"] == result["text"]
    assert db.list("sessions") == [] and db.list("sets") == []
