"""对话与训练单行为验收：确认边界、实际历史、来源与并发版本。"""
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from fitness_agent.agent_tools import AgentTools
from fitness_agent.api import create_app
from fitness_agent.config import Settings
from fitness_agent.conversation import Message, last_performance, resolve_exercise
from fitness_agent.training_sheets import clean_setup


@pytest.fixture
def app(tmp_path):
    """使用隔离数据库且不启动视频分析或真实模型。"""
    return create_app(Settings(_env_file=None, data_dir=tmp_path, access_token="conversation-test", chat_review_enabled=False), run_workers=False)


@pytest.fixture
def client(app):
    """通过真实鉴权接口验证会话生命周期。"""
    with TestClient(app, headers={"X-Access-Token": "conversation-test"}) as client:
        yield client


def test_sft_preview_uses_visible_reply_without_changing_turn(app, client, monkeypatch):
    """试用需授权和显式打开，且不发送内部模型输入、不修改正式答复。"""
    from fitness_agent.conversation import httpx

    turn_id = "test-sft-turn"
    answer = "可以先用上次的重量，做一组看看动作是否稳定。"
    turn = {"id": turn_id, "status": "completed", "text": "明天照上次练吗？",
            "steps": [], "card": {"type": "answer", "text": answer}, "model_messages": ["仅供内部"]}
    app.state.db.put("chat_turns", turn_id, turn)
    url = f"/api/chat/{turn_id}/sft-preview"

    def generate(endpoint, **kwargs):
        """捕获微调服务收到的本轮问题和公开正文。"""
        assert endpoint == "http://127.0.0.1:8879/preview"
        assert kwargs["json"] == {"question": turn["text"], "context": answer}
        return httpx.Response(200, json={"text": "走！先从上次的重量试起 💪"}, request=httpx.Request("POST", endpoint))

    monkeypatch.setattr(httpx, "post", generate)
    assert client.post(url).status_code == 404
    assert "sft_preview" not in client.get("/api/chat").json()[0]
    app.state.settings.sft_reply_preview_enabled = True
    assert TestClient(app).post(url).status_code == 401
    assert client.get("/api/chat").json()[0]["sft_preview"] is True
    assert client.post(url).json() == {"text": "走！先从上次的重量试起 💪"}
    assert app.state.db.get("chat_turns", turn_id)["card"]["text"] == answer


def plan_and_sheet(client):
    """原计划只声明两组及 RM，重量和实际次数必须由用户填写。"""
    ev = lambda value: {"value": value, "kind": "user", "needs_review": False}
    plan = client.post("/api/plans", json={"title": "谭成义腿部训练", "items": [
        {"id": "squat", "name": "杠铃深蹲", "variant": "高杠", "equipment": "杠铃", "sets": ev(2), "intensity": ev("8–12RM")},
        {"id": "smith", "name": "史密斯深蹲", "variant": "史密斯机", "equipment": "史密斯机", "role": "alternative", "alternative_to": "squat", "sets": ev(2), "reps": ev(8)},
    ]}).json()
    response = client.post("/api/sheets", json={"plan_id": plan["id"], "request_id": "prepare-sheet-test"})
    assert response.status_code == 200, response.text
    return plan, response.json()


def fill_sheet(client, sheet):
    """模拟用户补齐全部动作与平替的默认参数。"""
    rows = [clean_setup(row) for row in sheet["setup"]]
    for row in rows:
        row.update(weight_kg=80, reps=8, rest_seconds=60)
    body = {"revision": sheet["revision"], "setup": rows, "order": sheet["order"], "choices": sheet["choices"]}
    response = client.put(f"/api/sheets/{sheet['id']}", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def start_ready(client):
    """只有明确点击就绪再开始，才生成测试执行快照。"""
    plan, sheet = plan_and_sheet(client)
    sheet = fill_sheet(client, sheet)
    assert client.post(f"/api/sheets/{sheet['id']}/ready", json={"revision": sheet["revision"]}).status_code == 200
    response = client.post(f"/api/sheets/{sheet['id']}/start", json={"revision": sheet["revision"]})
    assert response.status_code == 200, response.text
    return plan, sheet, response.json()


def test_missing_parameters_and_ready_revision_gate(client, app):
    """缺重量或次数不能就绪；编辑就绪单会退回草稿，旧版本不能开始。"""
    plan, sheet = plan_and_sheet(client)
    assert sheet["status"] == "draft"
    assert sheet["setup"][0]["weight_kg"] is None
    assert sheet["setup"][0]["sources"]["weight_kg"] == "missing"
    assert sheet["setup"][0]["prescription"] == "8–12RM"
    assert sheet["missing"]
    url = f"/api/sheets/{sheet['id']}"
    assert client.post(url + "/start", json={"revision": 1}).status_code == 409
    assert client.post(url + "/ready", json={"revision": 1}).status_code == 422
    assert app.state.db.list("sessions") == []
    updated = fill_sheet(client, sheet)
    assert updated["setup"][0]["sources"]["weight_kg"] == "user"
    assert updated["estimated_seconds"] == 108
    assert client.post(url + "/ready", json={"revision": updated["revision"]}).json()["status"] == "ready"
    newer = fill_sheet(client, updated)
    assert newer["status"] == "draft"
    assert client.post(url + "/start", json={"revision": updated["revision"]}).status_code == 409
    assert client.get(f"/api/plans/{plan['id']}").json() == plan


def test_record_proposal_confirm_retry_undo_and_frozen_sheet(client, app):
    """确认前零实际写入，重复确认只有一条记录，撤销后准备快照不改变。"""
    plan, sheet, session = start_ready(client)
    assert client.post(f"/api/sheets/{sheet['id']}/start", json={"revision": sheet["revision"]}).json()["id"] == session["id"]
    snapshot = client.get(f"/api/sheets/{sheet['id']}").json()
    record = {"item_id": "squat", "set_index": 1, "weight_kg": 82.5, "reps": 6}
    body = {"revision": 1, "request_id": "record-proposal-one", "set": record}
    proposal = client.post(f"/api/sessions/{session['id']}/proposals", json=body).json()
    assert app.state.db.list("sets") == []
    assert client.put(f"/api/sessions/{session['id']}/sets/bypass", json=record).status_code == 409
    result = client.post(f"/api/proposals/{proposal['id']}/confirm", json={"revision": 1})
    assert result.status_code == 200, result.text
    assert client.post(f"/api/proposals/{proposal['id']}/confirm", json={"revision": 1}).status_code == 200
    assert len(app.state.db.list("sets")) == 1
    assert app.state.db.list("sets")[0]["weight_kg"] == 82.5
    assert client.get(f"/api/sheets/{sheet['id']}").json() == snapshot
    assert client.post(f"/api/sessions/{session['id']}/undo", json={"revision": result.json()["revision"]}).status_code == 200
    assert app.state.db.list("sets") == []
    assert client.get(f"/api/plans/{plan['id']}").json() == plan


def test_superset_rounds_reference_exclusion_repeat_and_undo(client, app):
    """组合轮次数进入预设，确认后按轮交替；重复确认和撤销不会污染原计划。"""
    ev = lambda value: {"value": value, "kind": "user", "needs_review": False}
    body = {"title": "热身超级组", "items": [
        {"id": "prep", "name": "个人准备", "role": "reference"},
        {"id": "fly", "name": "蝴蝶机夹胸", "stage": "warmup"},
        {"id": "pushup", "name": "俯卧撑", "stage": "warmup"},
        {"id": "press", "name": "卧推", "sets": ev(1)},
    ], "combinations": [{"id": "warmup", "title": "夹胸加俯卧撑", "kind": "superset",
                          "item_ids": ["fly", "pushup"], "sets": ev(2), "evidence": ev("热身超级组")}]}
    created = client.post("/api/plans", json=body)
    assert created.status_code == 200, created.text
    plan = created.json()
    sheet = client.post("/api/sheets", json={"plan_id": plan["id"], "request_id": "prepare-superset"}).json()
    assert sheet["order"] == ["fly", "pushup", "press"]
    assert [row["sets"] for row in sheet["setup"]] == [2, 2, 1]
    sheet = fill_sheet(client, sheet)
    url = f"/api/sheets/{sheet['id']}"
    assert client.post(url + "/ready", json={"revision": sheet["revision"]}).status_code == 200
    session = client.post(url + "/start", json={"revision": sheet["revision"]}).json()
    assert session["setup"][0]["set_targets"][0]["kind"] == "warmup"
    expected = [("fly", 1, 1), ("pushup", 1, 0), ("fly", 2, 1), ("pushup", 2, 2)]
    for item_id, set_index, next_index in expected:
        proposal = client.post(f"/api/sessions/{session['id']}/proposals", json={
            "revision": session["revision"], "request_id": f"round-{item_id}-{set_index}",
            "set": {"item_id": item_id, "set_index": set_index, "weight_kg": 0, "reps": 10}}).json()
        result = client.post(f"/api/proposals/{proposal['id']}/confirm", json={"revision": session["revision"]})
        assert result.status_code == 200, result.text
        before = len(app.state.db.list("sets"))
        assert client.post(f"/api/proposals/{proposal['id']}/confirm", json={"revision": session["revision"]}).status_code == 200
        assert len(app.state.db.list("sets")) == before
        session = result.json()
        assert session["active_index"] == next_index
    undone = client.post(f"/api/sessions/{session['id']}/undo", json={"revision": session["revision"]})
    assert undone.status_code == 200, undone.text
    assert undone.json()["active_index"] == 1
    assert len(app.state.db.list("sets")) == 3
    assert client.get(f"/api/plans/{plan['id']}").json() == plan


@pytest.mark.parametrize("tool,arguments,text", [
    ("propose_record", {"weight_kg": 82.5, "reps": 6, "report_quote": "这组 82.5 做了 6 个"}, "这组 82.5 做了 6 个"),
    ("propose_change", {"kind": "weight", "weight_kg": 82.5}, "下一组加 2.5 公斤"),
    ("propose_change", {"kind": "next"}, "下一个动作"),
    ("propose_change", {"kind": "skip"}, "跳过这个动作"),
    ("propose_change", {"kind": "replace", "replacement_id": "smith", "weight_kg": 80, "reps": 8, "sets": 2}, "这个动作换史密斯深蹲"),
    ("propose_change", {"kind": "reps", "reps": 6}, "下一组做 6 次"),
])
def test_runtime_tools_only_propose_before_confirmation(client, app, tool, arguments, text):
    """新工具只能提出建议，确认后仅修改执行快照。"""
    _, sheet, session = start_ready(client)
    before = deepcopy(app.state.db.get("sessions", session["id"]))
    tools = AgentTools(app.state.db, Message(text=text, request_id="runtime-tool-test", session_id=session["id"]), [])
    result = tools.invoke(tool, {"revision": 1, **arguments}, "runtime-test")
    assert result["proposal"]["status"] == "pending"
    assert app.state.db.get("sessions", session["id"]) == before
    assert app.state.db.list("sets") == []
    confirmed = client.post(f"/api/proposals/{result['proposal']['id']}/confirm", json={"revision": 1})
    assert confirmed.status_code == 200, confirmed.text
    assert app.state.db.get("sheets", sheet["id"])["setup"] == sheet["setup"]


def test_history_uses_actual_and_keeps_variants(client, app):
    """历史只报告已完成的实际组，名称相近的不同变式保持分开。"""
    _, _, session = start_ready(client)
    record = {"item_id": "squat", "set_index": 1, "weight_kg": 72.5, "reps": 6}
    proposal = client.post(f"/api/sessions/{session['id']}/proposals", json={"revision": 1, "request_id": "history-proposal", "set": record}).json()
    client.post(f"/api/proposals/{proposal['id']}/confirm", json={"revision": 1})
    candidates = resolve_exercise(app.state.db, "深蹲")
    assert len(candidates) == 2
    assert all(last_performance(app.state.db, candidate) is None for candidate in candidates)
    client.post(f"/api/sessions/{session['id']}/complete", json={})
    actual = [last_performance(app.state.db, candidate) for candidate in candidates]
    actual = [row for row in actual if row]
    assert len(actual) == 1
    assert actual[0]["sets"][0]["weight_kg"] == 72.5
    assert actual[0]["sets"][0]["reps"] == 6


def test_chat_uses_model_schema_traces_and_idempotency(client, app, monkeypatch):
    """模型读取真实工具结果后自由回答；没有确认工具，重试不重复付费。"""
    plan, _ = plan_and_sheet(client)
    calls = []

    def parsed(self, messages, tools, request_key, max_tokens=2400):
        """默认按需加载参数，再检索、显式准备和回答；每次都核对实际可见工具。"""
        import json
        calls.append(messages.copy())
        names = {tool["function"]["name"] for tool in tools}
        assert not names & {"start_session", "confirm", "complete_session"}
        if len(calls) == 1:
            from fitness_agent.agent_runtime import DEFAULT_PRELOADED_TOOLS

            assert names == {'load_tools', 'delegate', *DEFAULT_PRELOADED_TOOLS}
            name, arguments = 'load_tools', {'names': ['find_plans', 'prepare_training']}
        elif len(calls) == 2:
            assert names == {'load_tools', 'delegate', 'find_plans', 'prepare_training'}
            name, arguments = "find_plans", {"author": "谭成义", "body_part": "腿"}
        elif len(calls) == 3:
            assert plan["id"] in messages[-1]["content"]
            name, arguments = "prepare_training", {"id": plan["id"]}
        else:
            assert "仅草稿" in messages[-1]["content"]
            return {"role": "assistant", "content": "这份方案包含高杠深蹲及已保存平替。草稿仍缺实际重量和次数，请核对后就绪。"}
        return {"role": "assistant", "content": "", "tool_calls": [{"id": f"call-{len(calls)}", "type": "function",
                 "function": {"name": name, "arguments": json.dumps(arguments)}}]}

    monkeypatch.setattr("fitness_agent.conversation.ChatProvider.complete", parsed)
    body = {"text": "今天想跟着谭成义练腿", "request_id": "test-chat-message"}
    assert client.post("/api/chat", json=body).status_code == 200
    result = client.get("/api/chat").json()[0]
    assert result["card"]["type"] == "answer", result
    assert any(card["type"] == "plan_confirm" for card in result["card"]["cards"])
    assert {step["tool"] for step in result["steps"]} >= {"find_plans", "prepare_training"}
    assert "model_messages" not in result
    assert client.post("/api/chat", json=body).status_code == 200
    assert len(calls) == 4
    assert app.state.db.list("sessions") == []


def test_actual_guesses_and_new_training_during_active_session_are_rejected(client, app):
    """不能把未报告的值写成实际；训练中仍可读取方案，但不能创建新训练单。"""
    plan, _, session = start_ready(client)
    tools = AgentTools(app.state.db, Message(text="这组练完了", request_id="no-effects-test", session_id=session["id"]), [])
    with pytest.raises(ValueError, match="报告原文"):
        tools.invoke("propose_record", {"revision": 1, "weight_kg": 100, "reps": 10, "report_quote": "100 公斤 10次"}, "guess")
    with pytest.raises(ValueError, match="不能新建"):
        tools.invoke("prepare_training", {"id": plan["id"]}, "cannot-prepare")
    with pytest.raises(ValueError, match="具体数值"):
        tools.invoke("propose_change", {"revision": 1, "kind": "weight"}, "no-value")
    assert tools.invoke("get_plan", {"id": plan["id"]}, "read")["id"] == plan["id"]
    assert tools.invoke("show_import", {}, "entry")["notice"]
    assert app.state.db.list("sets") == [] and app.state.db.list("proposals") == []


def test_stale_proposal_cannot_change_progress(client, app):
    """先确认一项后，基于同一旧版本生成的其他建议失效。"""
    _, _, session = start_ready(client)
    tools = AgentTools(app.state.db, Message(text="下一组加2.5", request_id="stale-test-requests", session_id=session["id"]), [])
    cards = [tools.invoke("propose_change", {"revision": 1, "kind": "weight", "weight_kg": 82.5}, f"stale-{i}") for i in range(2)]
    assert client.post(f"/api/proposals/{cards[0]['proposal']['id']}/confirm", json={"revision": 1}).status_code == 200
    assert client.post(f"/api/proposals/{cards[1]['proposal']['id']}/confirm", json={"revision": 1}).status_code == 409


def test_old_start_cannot_bypass_readiness_and_weight_is_required(client, app):
    """旧入口不能创建缺参数训练；新记录建议必须明确实际重量。"""
    plan, _, session = start_ready(client)
    before = app.state.db.list("sessions")
    result = client.post("/api/sessions", json={"plan_id": plan["id"], "idempotency_key": "cannot-bypass-ready"})
    assert result.status_code == 409 and app.state.db.list("sessions") == before
    result = client.post(f"/api/sessions/{session['id']}/proposals", json={"revision": 1, "request_id": "no-weight-record", "set": {"item_id": "squat", "set_index": 1, "reps": 6}})
    assert result.status_code == 422 and not app.state.db.list("sets")


def test_runtime_missing_alternative_parameters_can_be_supplied_without_preparation_changes(client, app):
    """未准备平替允许小卡片补参，连续替换保持槽位并不改原训练单。"""
    _, sheet = plan_and_sheet(client)
    rows = [clean_setup(row) for row in sheet["setup"]]
    rows[0].update(weight_kg=80, reps=8)
    sheet = client.put(f"/api/sheets/{sheet['id']}", json={"revision": 1, "setup": rows, "order": sheet["order"], "choices": sheet["choices"]}).json()
    client.post(f"/api/sheets/{sheet['id']}/ready", json={"revision": sheet["revision"]})
    session = client.post(f"/api/sheets/{sheet['id']}/start", json={"revision": sheet["revision"]}).json()
    original_sheet = app.state.db.get("sheets", sheet["id"])
    tools = AgentTools(app.state.db, Message(text="换成史密斯深蹲", request_id="missing-alt-params", session_id=session["id"]), [])
    card = tools.invoke("propose_change", {"kind": "replace", "revision": 1, "replacement_id": "smith"}, "missing-alt-params")
    assert card["status"] == "needs_input" and card["form"]["weight_kg"] is None
    assert app.state.db.get("sessions", session["id"]) == session
    body = {"revision": 1, "request_id": "fill-alt-proposal", "replacement_id": "smith", "weight_kg": 60, "reps": 8, "sets": 2}
    proposal = client.post(f"/api/sessions/{session['id']}/replacement", json=body).json()
    assert not app.state.db.list("sets")
    result = client.post(f"/api/proposals/{proposal['id']}/confirm", json={"revision": 1})
    assert result.status_code == 200, result.text
    assert result.json()["setup"][-1]["weight_kg"] == 60
    reverse = tools.invoke("propose_change", {"kind": "replace", "revision": 2, "replacement_id": "squat", "weight_kg": 80, "reps": 8, "sets": 2}, "replace-back-main")
    assert reverse["proposal"]["status"] == "pending", reverse
    assert client.post(f"/api/proposals/{reverse['proposal']['id']}/confirm", json={"revision": 2}).status_code == 200
    assert app.state.db.get("sheets", sheet["id"]) == original_sheet


def test_defaults_use_planned_sets_and_actual_weights_from_exact_variant(client, app):
    """新单优先原计划组数；跨方案只按相同变式取真实重量，并保留来源。"""
    plan, _, session = start_ready(client)
    proposal = client.post(f"/api/sessions/{session['id']}/proposals", json={"revision": 1, "request_id": "defaults-from-actual", "set": {"item_id": "squat", "set_index": 1, "weight_kg": 72.5, "reps": 6}}).json()
    client.post(f"/api/proposals/{proposal['id']}/confirm", json={"revision": 1})
    client.post(f"/api/sessions/{session['id']}/complete", json={})
    plan["kind"] = "original"
    plan["items"][0]["sets"] = {"value": 4, "kind": "explicit", "needs_review": False}
    plan["items"][0]["intensity"]["kind"] = "explicit"
    app.state.db.put("plans", plan["id"], plan)
    sheet = client.post("/api/sheets", json={"plan_id": plan["id"], "request_id": "new-actual-defaults"}).json()
    row = sheet["setup"][0]
    assert row["sets"] == 4 and row["sources"]["sets"] == "planned"
    assert row["weight_kg"] == 72.5 and row["sources"]["weight_kg"] == "last_actual"
    assert row["reps"] is None and row["sources"]["reps"] == "missing"
    assert sheet["setup"][1]["weight_kg"] is None


def test_chat_history_refreshes_confirmation_and_expires_old_replacement_form(client, app):
    """再次打开助手时，已确认卡不再显示可提交，旧平替补参卡不能误导用户。"""
    _, _, session = start_ready(client)
    proposal = client.post(f"/api/sessions/{session['id']}/proposals", json={"revision": 1, "request_id": "history-card-status", "set": {"item_id": "squat", "set_index": 1, "weight_kg": 80, "reps": 8}}).json()
    app.state.db.put("chat_turns", "history-card-turn", {"id": "history-card-turn", "session_id": session["id"], "text": "已记录", "status": "completed", "steps": [], "card": {"type": "proposal", "text": "确认后记录", "proposal": proposal}})
    app.state.db.put("chat_turns", "old-alt-form", {"id": "old-alt-form", "session_id": session["id"], "text": "换平替", "status": "completed", "steps": [], "card": {"type": "replacement", "replacement": {"session_id": session["id"], "revision": 1}}})
    client.post(f"/api/proposals/{proposal['id']}/confirm", json={"revision": 1})
    turns = {turn["id"]: turn for turn in client.get(f"/api/chat?session_id={session['id']}").json()}
    assert turns["history-card-turn"]["card"]["proposal"]["status"] == "confirmed"
    assert turns["old-alt-form"]["card"]["type"] == "notice"
