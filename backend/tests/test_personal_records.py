"""个人长期事实的来源、完整统计、修订、隐私及 Agent 确认边界。"""
import json
from datetime import date, timedelta

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from test_agents import ScriptedProvider, call, run

from fitness_agent.agent_tools import CATALOG, READ_TOOLS, AgentTools
from fitness_agent.agents import SPECIALISTS
from fitness_agent.api import create_app
from fitness_agent.config import Settings
from fitness_agent.conversation import Message, refresh_card
from fitness_agent.personal_records import active_body_constraints, query_personal_records
from fitness_agent.providers import ProviderError


@pytest.fixture
def records(tmp_path, monkeypatch):
    """鉴权应用在临时目录运行，固定日期且不调用模型。"""
    monkeypatch.setattr("fitness_agent.personal_records.shanghai_today", lambda: date(2026, 10, 16))
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, access_token="records-test"), run_workers=False)
    with TestClient(app, headers={"X-Access-Token": "records-test"}) as client:
        yield client, app.state.db, app


def meal(**changes):
    """两种食物中一项缺份量，区分部分已知和完整整餐。"""
    return {"kind": "meal", "event_date": "2026-10-16", "meal": "lunch", "items": [
        {"name": "牛奶", "grams": 200, "protein_per_100g": 3, "carbs_per_100g": 5, "fat_per_100g": 0,
         "estimated": False, "nutrition_source": "包装标签"},
        {"name": "鸡蛋", "portion_description": "两个"}], **changes}


def body_status(**changes):
    """身体自述默认不向 Agent 开放。"""
    return {"kind": "body_status", "event_date": "2026-10-16", "category": "current_limitation",
            "content": "今天肩部不适", **changes}


def create(client, record=None, key="personal-request-001", **fields):
    """走用户真实录入入口，不直接写库绕过校验。"""
    response = client.post("/api/personal-records", json={"request_id": key, "record": record or meal(), **fields})
    assert response.status_code == 200, response.text
    return response.json()


def query(client, **params):
    """固定查询窗口便于比较更正前后聚合。"""
    return client.get("/api/personal-records", params={"start_date": "2026-10-01", "end_date": "2026-10-31", **params})


def test_macros_keep_unknowns_and_idempotency(records):
    """已知零脂肪与未知鸡蛋脂肪分别保存，重复保存不增加摄入。"""
    client, db, _ = records
    row = create(client, source_text="午饭牛奶200克和鸡蛋两个")
    assert row["totals"]["protein"] == {"known_grams": 6, "complete": False, "known_items": 1, "total_grams": None}
    assert row["totals"]["fat"]["known_grams"] == 0 and not row["totals"]["fat"]["complete"]
    assert create(client, source_text="午饭牛奶200克和鸡蛋两个")["id"] == row["id"]
    result = query(client).json()
    assert result["total"] == 1 and result["nutrition"]["protein"]["known_grams"] == 6
    assert not result["nutrition"]["protein"]["recorded_meals_complete"]
    assert client.post("/api/personal-records", json={"request_id": "personal-request-001", "record": meal(notes="不同")}).status_code == 409
    assert not db.cost_history()


def test_edit_date_audit_and_replay_original_preserve_current(records):
    """更正会移动日期，原请求重放不会恢复旧值，审计保留原话。"""
    client, _, _ = records
    row = create(client, source_text="午饭原话")
    updated = meal(event_date="2026-09-30", items=[{"name": "牛奶", "grams": 100, "protein_per_100g": 3}])
    response = client.put(f"/api/personal-records/{row['id']}", json={"revision": 1, "record": updated, "reason": "日期和份量说错了"})
    assert response.status_code == 200, response.text
    assert response.json()["revision"] == 2 and response.json()["totals"]["protein"]["total_grams"] == 3
    assert create(client, source_text="午饭原话")["revision"] == 2
    assert query(client).json()["total"] == 0
    assert query(client, start_date="2026-09-30").json()["total"] == 1
    assert client.put(f"/api/personal-records/{row['id']}", json={"revision": 1, "record": updated}).status_code == 409
    audit = client.get(f"/api/personal-records/{row['id']}/revisions").json()["revisions"][0]
    assert audit["before_payload"]["record"]["event_date"] == "2026-10-16"
    assert audit["after_payload"]["source_text"] == "午饭原话" and audit["reason"] == "日期和份量说错了"


def test_soft_delete_restore_and_revision(records):
    """删除不参与统计和 Agent，恢复需要当前版本并留下审计。"""
    client, db, _ = records
    row = create(client)
    path = f"/api/personal-records/{row['id']}"
    assert client.post(path + "/delete", json={"revision": 1}).json()["revision"] == 2
    assert query(client).json()["total"] == 0
    assert query(client, include_deleted=True).json()["total"] == 1
    assert query_personal_records(db, {"include_deleted": True}, for_agent=True)["total"] == 0
    assert client.post(path + "/restore", json={"revision": 1}).status_code == 409
    assert client.post(path + "/restore", json={"revision": 2}).json()["revision"] == 3
    assert query(client).json()["total"] == 1
    assert len(client.get(path + "/revisions").json()["revisions"]) == 2


@pytest.mark.parametrize("record", [meal(items=[{"name": " "}]), meal(items=[{"name": "牛奶", "grams": True}]),
    meal(items=[{"name": "牛奶", "protein_per_100g": 101}]), meal(use_for_planning="true"),
    {"kind": "measurement", "event_date": "2026-10-16", "metric": "weight_kg", "value": True},
    {"kind": "measurement", "event_date": "2026-10-16", "metric": "body_fat_percent", "value": 101},
    body_status(content=" "), body_status(valid_until="2026-10-15")])
def test_record_boundaries_reject_invalid_values(records, record):
    """布尔值、单位范围和空白不能成为有效事实。"""
    client, _, _ = records
    assert client.post("/api/personal-records", json={"request_id": "invalid-request", "record": record}).status_code == 422
    assert query(client).json()["total"] == 0


def test_long_window_statistics_not_limited_by_detail_page(records):
    """四百天饮食全部计算，按本人/类型/日期索引查询。"""
    client, db, _ = records
    for n in range(400):
        create(client, meal(event_date=(date(2025, 1, 1) + timedelta(days=n)).isoformat(),
                            items=[{"name": "食物", "grams": 100, "protein_per_100g": 10}]), key=f"annual-meal-{n}")
    result = query(client, start_date="2025-01-01", end_date="2026-02-04", limit=1).json()
    assert result["total"] == 400 and len(result["records"]) == 1 and result["truncated"]
    assert result["nutrition"]["protein"]["known_grams"] == 4000
    with db.connect() as conn:
        plan = conn.execute("EXPLAIN QUERY PLAN SELECT * FROM personal_records WHERE owner_id=? AND kind=? AND event_date BETWEEN ? AND ?",
                            ("local", "meal", "2025-01-01", "2025-01-02")).fetchall()
    assert "personal_records_window" in str([tuple(row) for row in plan])


def test_body_privacy_validity_and_agent_read_filters(records):
    """授权、未来、解除和过期各自生效，身体内容不混入默认餐食查询。"""
    client, db, _ = records
    for n, changes in enumerate([{}, {"use_for_planning": True}, {"use_for_planning": True, "resolved": True},
        {"use_for_planning": True, "event_date": "2026-10-01", "valid_until": "2026-10-15"},
        {"use_for_planning": True, "event_date": "2026-10-17"}]):
        create(client, body_status(**changes), key=f"body-request-{n}")
    assert query(client).json()["total"] == 0
    assert query(client, kind="body_status").json()["total"] == 5
    constraints = active_body_constraints(db)
    assert len(constraints["constraints"]) == 1 and not constraints["truncated"]
    tools = AgentTools(db, None, [])
    assert tools.invoke("get_body_constraints", {}, "body-read") == constraints
    result = tools.invoke("get_personal_records", {"kinds": ["body_status"], "start_date": "2026-10-01", "end_date": "2026-10-31"}, "personal-read")
    assert result["total"] == 4


def test_proposal_only_user_confirmation_writes_fact(records):
    """模型只能创建原话候选；用户另选授权，重复确认不复制事实。"""
    client, db, _ = records
    message = Message(text="帮我记下今天肩部不适", request_id="proposal-request")
    tools = AgentTools(db, message, [])
    args = {"record": body_status(use_for_planning=True), "source_quote": "今天肩部不适"}
    proposal = tools.invoke("propose_personal_record", args, "proposal-call")
    assert proposal["status"] == "pending" and not proposal["record"]["use_for_planning"]
    assert query(client, kind="body_status").json()["total"] == 0
    assert len(tools.cards) == 1 and tools.invoke("propose_personal_record", args, "another-call")["id"] == proposal["id"]
    path = f"/api/personal-record-proposals/{proposal['id']}/confirm"
    assert client.post(path, json={"use_for_planning": "true"}).status_code == 422
    saved = client.post(path, json={"use_for_planning": True}).json()
    assert saved["status"] == "confirmed" and saved["record"]["use_for_planning"]
    assert client.post(path, json={"use_for_planning": False}).json()["saved_record"]["id"] == saved["saved_record"]["id"]
    assert len(active_body_constraints(db)["constraints"]) == 1
    refresh_card(db, tools.cards[0])
    assert tools.cards[0]["personal_record"]["status"] == "confirmed"
    assert client.post(path.replace("confirm", "reject")).status_code == 409


@pytest.mark.parametrize("payload,quote,text", [
    (body_status(content="肩袖撕裂"), "肩部不适", "肩部不适"),
    ({"kind": "measurement", "event_date": "2026-10-16", "metric": "weight_kg", "value": 80}, "体重70公斤", "体重70公斤"),
    (meal(), "牛奶200克", "牛奶200克"), (body_status(), "今天肩部不适", "这是助手的旧推断")])
def test_agent_cannot_invent_source_measurement_diagnosis_or_food(records, payload, quote, text):
    """原话与字段校验在共享工具层，不依赖模型遵循提示词。"""
    _, db, _ = records
    tools = AgentTools(db, Message(text=text, request_id="bad-proposal-request"), [])
    with pytest.raises(HTTPException):
        tools.invoke("propose_personal_record", {"record": payload, "source_quote": quote}, "invalid")
    assert not db.list("personal_record_proposals")


def test_estimated_food_proposal_and_rejection(records):
    """模型输入不能把自拟成分标成标签事实；取消候选后不能采用。"""
    client, db, _ = records
    tools = AgentTools(db, Message(text="午饭牛奶200克", request_id="meal-proposal-request"), [])
    result = tools.invoke("propose_personal_record", {"record": meal(items=[meal()["items"][0]]), "source_quote": "牛奶200克"}, "meal-call")
    assert result["record"]["items"][0]["estimated"] and "模型" in result["record"]["items"][0]["nutrition_source"]
    path = f"/api/personal-record-proposals/{result['id']}"
    assert client.post(path + "/reject").json()["status"] == "rejected"
    assert client.post(path + "/confirm", json={"use_for_planning": True}).status_code == 409
    assert query(client).json()["total"] == 0


def test_measurement_method_not_in_quote_stays_unknown(records):
    """报告早上体重不等于空腹或晨起测量，模型不能自行补全测量条件。"""
    _, db, _ = records
    tools = AgentTools(db, Message(text="今天早上体重71.6公斤", request_id="method-source-request"), [])
    args = {"record": {"kind": "measurement", "event_date": "2026-10-16", "metric": "weight_kg",
                       "value": 71.6, "method": "晨起空腹称量"}, "source_quote": "今天早上体重71.6公斤"}
    result = tools.invoke("propose_personal_record", args, "method-source")
    assert result["record"]["method"] == "" and result["status"] == "pending"


def test_auth_owner_and_specialist_permissions(records):
    """记录接口鉴权且不接收身份，只有写候选权限，没有事实写入工具。"""
    client, db, app = records
    row = create(client)
    with TestClient(app) as anonymous:
        for method, path in [("GET", "/api/personal-records"), ("POST", "/api/personal-records"),
                             ("GET", f"/api/personal-records/{row['id']}/revisions"),
                             ("POST", "/api/personal-record-proposals/unknown/confirm")]:
            assert anonymous.request(method, path, json={}).status_code == 401
    assert client.post("/api/personal-records", json={"request_id": "owner-injection", "owner_id": "other", "record": meal()}).status_code == 422
    with db.transaction() as conn:
        conn.execute("UPDATE personal_records SET owner_id='other' WHERE id=?", (row["id"],))
    assert query(client).json()["total"] == 0
    assert client.get(f"/api/personal-records/{row['id']}/revisions").status_code == 404
    assert {"get_body_constraints", "get_personal_records"} <= READ_TOOLS
    assert "propose_personal_record" not in READ_TOOLS
    assert all("propose_personal_record" in SPECIALISTS[name].tools for name in ("nutrition", "body", "training"))
    assert "create_personal_record" not in CATALOG


def test_user_can_correct_candidate_before_adoption(records):
    """核对弹窗提交人的修改，确认时保留原话而不是强迫先保存模型误差。"""
    client, db, _ = records
    tools = AgentTools(db, Message(text="午饭牛奶200克", request_id="review-edit-request"), [])
    proposal = tools.invoke("propose_personal_record", {"record": meal(items=[meal()["items"][0]]), "source_quote": "牛奶200克"}, "review")
    path = f"/api/personal-record-proposals/{proposal['id']}/confirm"
    assert client.post(path, json={"record": body_status(), "use_for_planning": True}).status_code == 422
    result = client.post(path, json={"record": meal(items=[{**meal()["items"][0], "grams": 250}]), "use_for_planning": False}).json()
    assert result["saved_record"]["totals"]["protein"]["total_grams"] == 7.5
    assert result["saved_record"]["source_text"] == "牛奶200克" and not result["record"]["use_for_planning"]


def test_nutrition_specialist_returns_raw_shared_evidence(records):
    """饮食角色的结论与原始数值同时回交主 Agent，测试不模拟语义准确率。"""
    client, db, _ = records
    create(client)

    def child(messages, tools):
        """专职角色实际获得共享查询结果和规定工具权限。"""
        result = json.loads(messages[-1]["content"])
        assert result["nutrition"]["protein"]["known_grams"] == 6
        assert not result["nutrition"]["protein"]["recorded_meals_complete"]
        names = {tool["function"]["name"] for tool in tools}
        assert "propose_personal_record" in names and "propose_training_update" not in names
        return {"role": "assistant", "content": "已知蛋白质6克，鸡蛋份量与成分待核对。"}

    def parent(messages, tools):
        """整合时有可核对事实，不只收到子 Agent 自述。"""
        result = json.loads(messages[-1]["content"])
        assert result["evidence"][0]["result"]["nutrition"]["protein"]["known_grams"] == 6
        return {"role": "assistant", "content": result["answer"]}

    provider = ScriptedProvider([call("delegate", {"agent": "nutrition", "task": "核对十月饮食"}),
        call("get_personal_records", {"start_date": "2026-10-01", "end_date": "2026-10-31"}), child, parent])
    card, _, _ = run(db, provider, "帮我核对这个月的饮食记录", request_id="nutrition-delegation")
    assert card["agent_usage"]["delegations"] == 1 and "待核对" in card["text"]


def test_resuming_old_personal_facts_is_rejected_after_edit(records):
    """中断期间有人更正或撤销授权，旧检查点不能继续用旧身体或饮食数据回答。"""
    client, db, _ = records
    row = create(client)

    def fail(messages, tools):
        """模拟读完事实后的远程失败，保持真实可恢复检查点。"""
        raise ProviderError("模型中断")

    provider = ScriptedProvider([call("get_personal_records", {"start_date": "2026-10-01", "end_date": "2026-10-31"}), fail])
    with pytest.raises(ProviderError):
        run(db, provider, request_id="personal-resume")
    assert client.put(f"/api/personal-records/{row['id']}", json={"revision": 1, "record": meal(use_for_planning=False)}).status_code == 200
    resumed = ScriptedProvider([])
    with pytest.raises(ValueError, match="饮食或身体记录已变化"):
        run(db, resumed, request_id="personal-resume")
    assert resumed.seen == []
