"""训练与饮食联合改期的真实事务、用户确认、并发和上下文边界。"""
import importlib.util
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from test_conversation import fill_sheet, plan_and_sheet
from test_nutrition_planning import adopt, meal, plan

from fitness_agent.api import create_app
from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.context_management import project_turn
from fitness_agent.training_calendar import (
    confirm_schedule,
    propose_schedule,
    schedule_proposal,
    schedule_state,
    training_calendar,
)

TODAY = date(2026, 10, 19)


def message(text="把训练挪到明天，并交换这两天的饮食目标", request="calendar-request-1", topic="calendar-topic"):
    """每次变更都绑定明确原话和主题，不从其他对话取候选。"""
    return SimpleNamespace(text=text, request_id=request, thread_id=topic, session_id=None)


def candidate(db, sheet_id, *, day=None, swap=True, body=None, based_on=None):
    """通过正式领域服务读取当前依据，再准备未采用候选。"""
    day = day or TODAY+timedelta(days=1)
    body = body or message()
    query = {"id": sheet_id, **({"target_date": day} if swap else {})}
    current = schedule_state(db, query, swap=swap)
    args = {"id": sheet_id, "target_date": day, "context_version": current["context_version"],
            "source_quote": body.text, "reason": "按本人要求改期", "based_on": based_on}
    return propose_schedule(db, body, args, swap=swap)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    """隔离库通过真实用户接口准备就绪单、排期及饮食，绝不使用正式个人数据。"""
    for module in ("training_calendar", "nutrition_planning", "training_analytics", "training_progression"):
        monkeypatch.setattr("fitness_agent."+module+".shanghai_today", lambda: TODAY)
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, access_token="calendar-test"), run_workers=False)
    with TestClient(app, headers={"X-Access-Token": "calendar-test"}) as client:
        _, sheet = plan_and_sheet(client)
        sheet = fill_sheet(client, sheet)
        sheet = client.post(f"/api/sheets/{sheet['id']}/ready", json={"revision": sheet["revision"]}).json()
        db = app.state.db
        initial = candidate(db, sheet["id"], day=TODAY, swap=False, body=message("把这张训练单安排到今天", "initial-schedule"))
        assert client.post(f"/api/training-schedule-proposals/{initial['id']}/confirm", json={}).status_code == 200
        adopt(client, plan(start=TODAY), "calendar-nutrition")
        meal(db, day=TODAY)
        yield app, client, sheet["id"]


def test_pending_joint_preview_and_atomic_user_adoption_preserve_actuals_and_setup(setup):
    """目标日期、两天克数和审计一起改变；未采用完全只读，重复采用不增版本。"""
    app, client, identity = setup
    db = app.state.db
    before_sheet, before_days = db.get("sheets", identity), deepcopy(db.list("nutrition_calendar"))
    with db.connect() as conn:
        actual_before = [tuple(row) for row in conn.execute("SELECT * FROM personal_records ORDER BY id")]
    row = candidate(db, identity)
    assert row["adoption_ready"] and row["status"] == "pending"
    assert row["preview"]["nutrition_changes"][0]["before"]["target"]["carbs"] == 300
    assert row["preview"]["nutrition_changes"][0]["after"]["target"]["carbs"] == 200
    assert db.get("sheets", identity) == before_sheet and db.list("nutrition_calendar") == before_days
    url = f"/api/training-schedule-proposals/{row['id']}/confirm"
    assert client.post(url, json={"target_date": "2099-01-01"}).status_code == 422
    saved = client.post(url, json={})
    assert saved.status_code == 200, saved.text
    after_sheet = db.get("sheets", identity)
    assert after_sheet["scheduled_date"] == (TODAY+timedelta(days=1)).isoformat()
    assert after_sheet["revision"] == before_sheet["revision"]+1 and after_sheet["status"] == "ready"
    assert {key:value for key,value in after_sheet.items() if key not in {"revision", "scheduled_date", "updated_at"}} == {
        key:value for key,value in before_sheet.items() if key not in {"revision", "scheduled_date", "updated_at"}}
    assert db.get("nutrition_calendar", TODAY.isoformat())["target"]["carbs"] == 200
    assert db.get("nutrition_calendar", (TODAY+timedelta(days=1)).isoformat())["target"]["carbs"] == 300
    for old in before_days:
        if old["date"] not in {TODAY.isoformat(), (TODAY+timedelta(days=1)).isoformat()}:
            assert db.get("nutrition_calendar", old["date"]) == old
    counts = len(db.list("nutrition_calendar_revisions")), len(db.list("training_schedule_revisions"))
    assert client.post(url, json={}).json() == saved.json()
    assert counts == (len(db.list("nutrition_calendar_revisions")), len(db.list("training_schedule_revisions")))
    for change in row["preview"]["nutrition_changes"]:
        day = db.get("nutrition_calendar", change["date"])
        source = db.get("nutrition_plans", day["plan_id"])
        assert source["plan"]["start_date"] == source["plan"]["end_date"] == change["date"]
        assert source["source_proposal_id"] == row["id"]
    with db.connect() as conn:
        assert [tuple(row) for row in conn.execute("SELECT * FROM personal_records ORDER BY id")] == actual_before
    assert not db.list("sets") and not db.list("sessions")


@pytest.mark.parametrize("damage", ["sheet", "source_day", "target_day", "plan", "profile", "meal", "deleted", "parent_deleted", "started", "new_day"])
def test_stale_basis_rejects_entire_confirmation(setup, monkeypatch, damage):
    """变化发生在任一关联来源时，拒绝全部提交而不是只改训练日期。"""
    app, client, identity = setup
    db = app.state.db
    row = candidate(db, identity)
    if damage == "sheet":
        db.update("sheets", identity, revision=99)
    elif damage in {"source_day", "target_day"}:
        day = TODAY if damage == "source_day" else TODAY+timedelta(days=1)
        original = db.get("nutrition_calendar", day.isoformat())
        db.update("nutrition_calendar", day.isoformat(), revision=original["revision"]+1)
    elif damage == "plan":
        plan_id = db.get("nutrition_calendar", TODAY.isoformat())["plan_id"]
        db.update("nutrition_plans", plan_id, adopted_at="externally-changed")
    elif damage == "profile":
        db.put("profile", "me", {"weight_kg": 80})
    elif damage == "meal":
        meal(db, identity="changed-meal", day=TODAY)
    elif damage == "deleted":
        db.update("sheets", identity, deleted_at="2026-10-19T00:00:00Z")
    elif damage == "parent_deleted":
        db.update("plans", db.get("sheets", identity)["plan_id"], deleted_at="2026-10-19T00:00:00Z")
    elif damage == "started":
        db.update("sheets", identity, status="active")
    else:
        monkeypatch.setattr("fitness_agent.training_calendar.shanghai_today", lambda: TODAY+timedelta(days=1))
    before = db.get("sheets", identity), db.list("nutrition_calendar"), db.list("nutrition_calendar_revisions")
    assert schedule_proposal(db, row["id"])["status"] == "expired"
    assert client.post(f"/api/training-schedule-proposals/{row['id']}/confirm", json={}).status_code == 409
    assert before == (db.get("sheets", identity), db.list("nutrition_calendar"), db.list("nutrition_calendar_revisions"))


def test_failed_second_day_rolls_back_training_first_day_and_audits(setup, monkeypatch):
    """模拟第一天已经写完后第二天出错，整笔事务必须恢复原值。"""
    app, _, identity = setup
    db = app.state.db
    row = candidate(db, identity)
    kinds = ("sheets", "nutrition_calendar", "nutrition_calendar_revisions", "nutrition_plans", "training_schedule_revisions", "training_schedule_proposals")
    before = {kind:db.list(kind) for kind in kinds}
    from fitness_agent import training_calendar as module

    original = module.calendar_write
    def fail_second(conn, db, day, after, reason):
        """只在第二个实际写入点失败，避免测试退化成提交前校验。"""
        if day == (TODAY+timedelta(days=1)).isoformat():
            raise RuntimeError("second day failed")
        return original(conn, db, day, after, reason)
    monkeypatch.setattr(module, "calendar_write", fail_second)
    with pytest.raises(RuntimeError, match="second day"):
        confirm_schedule(db, row["id"])
    assert {kind:db.list(kind) for kind in kinds} == before


def test_joint_reader_uses_one_snapshot_even_if_writer_commits_between_days(setup, monkeypatch):
    """另一连接在两天读取之间改画像，整份读取仍来自旧快照，采用时再拒绝旧依据。"""
    from fitness_agent import training_calendar as module

    app, _, identity = setup
    db = app.state.db
    query = {"id":identity, "target_date":TODAY+timedelta(days=1)}
    original = schedule_state(db, query, swap=True)
    with db.connect() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
    read = module.snapshot_at
    changed = []
    def update_between_days(conn, db, args):
        """真实外部连接写入，不能靠手工拼接相同假快照通过。"""
        result = read(conn, db, args)
        if not changed:
            db.put("profile", "me", {"weight_kg":80})
            changed.append(True)
        return result
    monkeypatch.setattr(module, "snapshot_at", update_between_days)
    observed = schedule_state(db, query, swap=True)
    assert observed["context_version"] == original["context_version"] and observed["profile"] == original["profile"]
    assert schedule_state(db, query, swap=True)["context_version"] != original["context_version"]
    with pytest.raises(HTTPException) as error:
        propose_schedule(db, message(), {**query, "context_version":original["context_version"], "source_quote":message().text, "reason":"改期"}, swap=True)
    assert error.value.status_code == 409


def test_continuation_scope_head_idempotency_and_old_card_rejection(setup):
    """重定目标日读取新依据，旧卡失效；不能跨主题、沿用旧头或隐式替换。"""
    app, client, identity = setup
    db = app.state.db
    first = candidate(db, identity)
    assert candidate(db, identity)["id"] == first["id"]
    with pytest.raises(HTTPException):
        candidate(db, identity, day=TODAY+timedelta(days=2), body=message(request="implicit-new"))
    with pytest.raises(HTTPException):
        schedule_proposal(db, first["id"], message(topic="other"))
    with pytest.raises(HTTPException):
        candidate(db, identity, body=message(request="other", topic="other"), based_on=first["id"])
    second = candidate(db, identity, day=TODAY+timedelta(days=2), body=message(request="explicit-new"), based_on=first["id"])
    assert second["based_on"] == first["id"] and second["preview"]["nutrition_changes"][0]["after"]["target"]["carbs"] == 100
    assert schedule_proposal(db, first["id"])["status"] == "superseded"
    assert candidate(db, identity)["status"] == "superseded"
    assert client.post(f"/api/training-schedule-proposals/{first['id']}/confirm", json={}).status_code == 409
    with pytest.raises(HTTPException):
        candidate(db, identity, body=message(request="outdated"), based_on=first["id"])
    assert client.post(f"/api/training-schedule-proposals/{second['id']}/reject", json={}).json()["status"] == "rejected"
    assert db.get("sheets", identity)["scheduled_date"] == TODAY.isoformat()


def test_schedule_reader_recovers_only_current_topic_head_without_nutrition_leak(setup):
    """按训练单直接恢复当前头；日期角色只见联合候选定位，营养角色才能见宏量。"""
    app, client, identity = setup
    db = app.state.db
    first = candidate(db, identity)
    before = db.list("training_schedule_proposals"), db.get("sheets", identity), db.list("nutrition_calendar")
    basic = schedule_state(db, {"id": identity}, message=message())["current_proposal"]
    assert basic == {key: first[key] for key in ("id", "status", "adoption_ready", "swap_nutrition")}
    assert "preview" not in basic and "target_date" not in basic
    query = {"id": identity, "target_date": TODAY+timedelta(days=2)}
    joint = schedule_state(db, query, swap=True, message=message())
    assert joint["current_proposal"]["id"] == first["id"]
    assert joint["current_proposal"]["preview"] == first["preview"]
    assert joint["context_version"] == schedule_state(db, query, swap=True)["context_version"]
    assert schedule_state(db, query, swap=True, message=message(topic="other"))["current_proposal"] is None
    assert "current_proposal" not in client.get(f"/api/sheets/{identity}/schedule").json()
    assert before == (db.list("training_schedule_proposals"), db.get("sheets", identity), db.list("nutrition_calendar"))


@pytest.mark.parametrize("closed", ["confirmed", "rejected", "expired"])
def test_schedule_reader_marks_closed_head_unusable_instead_of_reviving_old_candidate(setup, closed):
    """只返回当前头的实时状态，不能因历史卡仍在而恢复已关闭候选。"""
    app, client, identity = setup
    db = app.state.db
    row = candidate(db, identity, swap=False)
    if closed == "confirmed":
        confirm_schedule(db, row["id"])
    elif closed == "rejected":
        assert client.post(f"/api/training-schedule-proposals/{row['id']}/reject", json={}).status_code == 200
    else:
        db.update("sheets", identity, revision=99)
    current = schedule_state(db, {"id": identity}, message=message())["current_proposal"]
    assert current["id"] == row["id"] and current["status"] == closed and not current["adoption_ready"]


@pytest.mark.parametrize("scope", ["sheet", "topic"])
def test_schedule_reader_refuses_mismatched_pointer_without_returning_foreign_candidate(setup, scope):
    """损坏的头指针也不得越过训练单和主题边界返回另一份候选。"""
    from fitness_agent.training_calendar import head_id

    app, _, identity = setup
    db = app.state.db
    other = identity
    if scope == "sheet":
        other = "another-sheet"
        db.put("sheets", other, {**db.get("sheets", identity), "id":other})
    foreign = candidate(db, other, body=message(topic="other" if scope == "topic" else "calendar-topic"))
    db.put("training_schedule_heads", head_id(message(), identity), {"id":foreign["id"]})
    with pytest.raises(HTTPException) as error:
        schedule_state(db, {"id":identity}, message=message())
    assert error.value.status_code == (404 if scope == "topic" else 409)
    assert foreign["id"] not in error.value.detail


def test_concurrent_topics_adopt_once_without_partial_swap(setup):
    """不同主题候选可独立预览，实际依据被先提交者改变后只允许一个赢家。"""
    app, _, identity = setup
    db = app.state.db
    first = candidate(db, identity)
    second = candidate(db, identity, day=TODAY+timedelta(days=2), body=message(request="other", topic="other"))
    def confirm(row):
        """并发使用各自连接，记录真实事务结果。"""
        try:
            return confirm_schedule(db, row["id"])["status"]
        except HTTPException as error:
            return error.status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(confirm, (first, second)))
    assert sorted(map(str, results)) == ["409", "confirmed"]
    assert len(db.list("training_schedule_revisions")) == 2
    assert len(db.list("nutrition_calendar_revisions")) == 9


@pytest.mark.parametrize("damage", ["missing_day", "cancelled_day", "no_date", "past", "same", "unquoted", "extra_macro"])
def test_invalid_joint_request_never_creates_candidate(setup, damage):
    """未知目标、过去日期或越界新宏量不降级为悄悄只改训练日期。"""
    app, _, identity = setup
    db = app.state.db
    body = message()
    day = TODAY+timedelta(days=1)
    current = schedule_state(db, {"id":identity, "target_date":day}, swap=True)
    args = {"id":identity, "target_date":day, "context_version":current["context_version"], "source_quote":body.text, "reason":"明确要求"}
    if damage == "missing_day":
        args["target_date"] = TODAY+timedelta(days=8)
    elif damage == "cancelled_day":
        db.update("nutrition_calendar", day.isoformat(), status="cancelled", target=None)
    elif damage == "no_date":
        db.update("sheets", identity, scheduled_date=None)
    elif damage == "past":
        args["target_date"] = TODAY-timedelta(days=1)
    elif damage == "same":
        args["target_date"] = TODAY
    elif damage == "unquoted":
        args["source_quote"] = "用户没说过这句话"
    else:
        args["targets"] = {"carbs":999}
    before = db.list("training_schedule_proposals")
    with pytest.raises((HTTPException, ValueError)):
        propose_schedule(db, body, args, swap=True)
    assert db.list("training_schedule_proposals") == before


def test_calendar_is_paged_filtered_and_hides_deleted_parents_and_private_parameters(setup):
    """SQL目录不展开动作参数，多个同日排期可见，软删除来源不再显示。"""
    app, client, identity = setup
    db = app.state.db
    original = db.get("sheets", identity)
    for index in range(25):
        db.put("sheets", f"calendar-{index:02}", {**original, "id":f"calendar-{index:02}", "setup":[{"secret":"do-not-project"}]})
    query = {"start_date":TODAY, "end_date":TODAY, "limit":20}
    value = training_calendar(db, query)
    assert value["total"] == 26 and value["has_more"] and len(value["items"]) == 20
    assert "do-not-project" not in json.dumps(value) and "setup" not in json.dumps(value)
    assert len(training_calendar(db, {**query, "offset":20})["items"]) == 6
    db.update("plans", original["plan_id"], deleted_at="2026-10-19T00:00:00Z")
    assert training_calendar(db, query)["total"] == 0
    client.headers.clear()
    assert client.get("/api/training-calendar", params={"start_date":TODAY, "end_date":TODAY}).status_code == 401


def test_private_history_preserves_only_schedule_locators(setup):
    """历史不回放旧日期、克数或用户敏感原话；直接和委派读数均只保留定位。"""
    _, _, identity = setup
    result = {"id":identity, "scheduled_date":"2099-01-01", "profile":{"medical_notes":"PRIVATE_MEDICAL"}, "context_version":"v"}
    for delegated in (False, True):
        payload = {"evidence":[{"tool":"get_training_nutrition_move", "result":result}]} if delegated else result
        turn = {"id":"history-id", "text":"PRIVATE_USER_TEXT", "model_messages":[
            {"role":"assistant", "tool_calls":[{"id":"call", "function":{"name":"delegate" if delegated else "get_training_nutrition_move", "arguments":"{}"}}]},
            {"role":"tool", "tool_call_id":"call", "content":json.dumps(payload)}]}
        group = project_turn(turn)
        assert group["private_projection"] and group["schedule_sheet_ids"] == [identity]
        output = json.dumps(group["messages"])
        assert "2099-01-01" not in output and "PRIVATE_MEDICAL" not in output and "PRIVATE_USER_TEXT" not in output


@pytest.mark.parametrize("parameters", [{"offset":-1}, {"limit":101}, {"end_date":"2026-10-18"}, {"end_date":"2030-10-19"}])
def test_calendar_user_query_validation_does_not_turn_into_server_error(setup, parameters):
    """范围和分页错误属于请求错误，不泄漏服务器异常或执行无界查询。"""
    _, client, _ = setup
    response = client.get("/api/training-calendar", params={"start_date":TODAY, "end_date":TODAY, **parameters})
    assert response.status_code == 422


def test_coordinator_cannot_read_or_prepare_joint_diet_move(setup):
    """实际运行图拒绝协调器越过营养角色，且不为工具错误创建任何候选。"""
    from test_agents import ScriptedProvider, call

    from fitness_agent.agents import FitnessAgent
    from fitness_agent.conversation import Message

    app, _, identity = setup
    db = app.state.db
    before = db.list("training_schedule_proposals")
    provider = ScriptedProvider([call("get_training_nutrition_move", {"id":identity, "target_date":(TODAY+timedelta(days=1)).isoformat()}),
        {"role":"assistant", "content":"需要饮食角色读取联合依据"}])
    FitnessAgent(provider, db, Message(text=message().text, request_id="calendar-denied", thread_id="calendar-topic"), lambda *_:None).run()
    assert db.list("training_schedule_proposals") == before
    assert "没有此工具权限" in json.dumps(provider.seen[-1][0], ensure_ascii=False)


def test_training_agent_can_prepare_date_only_without_reading_or_changing_nutrition(setup):
    """仅改日期走训练角色，不能为了排期顺便读取饮食或修改训练参数。"""
    from test_agents import ScriptedProvider, call

    from fitness_agent.agents import FitnessAgent
    from fitness_agent.conversation import Message

    app, _, identity = setup
    db = app.state.db
    body = Message(text="把这张训练单挪到明天，饮食不变", request_id="date-only-agent", thread_id="calendar-topic")
    before = db.list("nutrition_calendar"), db.get("sheets", identity)
    current = schedule_state(db, {"id":identity})
    provider = ScriptedProvider([call("delegate", {"agent":"training", "task":body.text}),
        call("get_training_schedule", {"id":identity}), call("propose_training_schedule", {
            "id":identity, "target_date":(TODAY+timedelta(days=1)).isoformat(), "context_version":current["context_version"],
            "source_quote":body.text, "reason":"只改排期"}), {"role":"assistant", "content":"排期候选待核对，饮食不变"},
        {"role":"assistant", "content":"请核对新的训练日期"}])
    runner = FitnessAgent(provider, db, body, lambda *_:None)
    card = runner.run()
    row = next(row["training_schedule"] for row in card["cards"] if row.get("training_schedule"))
    assert row["status"] == "pending" and not row["swap_nutrition"] and row["preview"]["nutrition_changes"] == []
    assert before == (db.list("nutrition_calendar"), db.get("sheets", identity))
    assert not any("nutrition" in fact["tool"] for fact in runner.facts)


@pytest.mark.parametrize("mode", ["full", "progressive"])
def test_agent_recovers_older_candidate_by_title_after_history_window_without_extra_lookup(setup, mode):
    """超过当前历史窗口后，真实图仍按标题和主题头续改，不向用户索要内部编号。"""
    from test_agents import ScriptedProvider, call

    from fitness_agent.agents import FitnessAgent
    from fitness_agent.context_management import HISTORY_LIMIT
    from fitness_agent.conversation import Message
    from fitness_agent.db import now

    app, _, identity = setup
    db = app.state.db
    original = candidate(db, identity)
    for index in range(HISTORY_LIMIT + 1):
        db.put("chat_turns", f"older-{index}", {"id":f"older-{index}", "status":"completed", "created_at":now(),
            "thread_id":"calendar-topic", "session_id":None, "text":"旧联合候选" if index == 0 else "无关问题",
            "card":{"type":"answer", "text":"已处理", "cards":[{"type":"training_schedule", "training_schedule":original}] if index == 0 else []}})
    title = db.get("sheets", identity)["title"]
    body = Message(text=f"把“{title}”的联合候选改到后天，仍交换原训练日和新日期目标，不采用", request_id="recover-head-"+mode, thread_id="calendar-topic")

    def read_joint(messages, tools):
        """内部训练单编号仅来自真实标题查询结果。"""
        result = json.loads(messages[-1]["content"])
        assert len(result["sheets"]) == 1
        return call("get_training_nutrition_move", {"id":result["sheets"][0]["id"], "target_date":(TODAY+timedelta(days=2)).isoformat()})

    def replace(messages, tools):
        """前继及版本只从本轮权威读取产生，测试不代填预期候选编号。"""
        result = json.loads(messages[-1]["content"])
        previous = result["current_proposal"]
        assert previous["status"] == "pending" and previous["adoption_ready"]
        return call("propose_training_nutrition_move", {"id":result["id"], "target_date":(TODAY+timedelta(days=2)).isoformat(),
            "context_version":result["context_version"], "based_on":previous["id"], "source_quote":body.text, "reason":"调整到后天"})

    responses = [call("delegate", {"agent":"nutrition", "task":body.text})]
    if mode == "progressive":
        responses.append(call("load_tools", {"names":["get_training_state", "get_training_nutrition_move", "propose_training_nutrition_move"]}))
    responses += [call("get_training_state", {"query":title}), read_joint, replace,
        {"role":"assistant", "content":"已准备联合替代候选，等待核对"}, {"role":"assistant", "content":"请核对，尚未采用"}]
    provider = ScriptedProvider(responses)
    provider.settings = provider.settings.model_copy(update={"chat_tool_mode":mode})
    runner = FitnessAgent(provider, db, body, lambda *_:None)
    assert not runner.current_context().get("training_schedule_proposals")
    card = runner.run()
    pending = next(row["training_schedule"] for row in card["cards"] if row.get("training_schedule"))
    assert pending["based_on"] == original["id"] and pending["target_date"] == (TODAY+timedelta(days=2)).isoformat()
    assert schedule_proposal(db, original["id"])["status"] == "superseded"
    assert not any(row["tool"] == "get_training_schedule_proposal" for row in runner.facts)
    assert db.get("sheets", identity)["scheduled_date"] == TODAY.isoformat()


@pytest.mark.parametrize("change", ["replacement", "rejected", "removed"])
def test_resume_rechecks_head_read_even_when_no_history_locator_was_selected(setup, change):
    """依据未变但候选头被外部修改时，中断恢复也不能继续使用旧前继。"""
    from test_agents import ScriptedProvider, call

    from fitness_agent.agents import FitnessAgent
    from fitness_agent.conversation import Message

    app, client, identity = setup
    db = app.state.db
    original = candidate(db, identity)
    body = Message(text="把联合候选改到后天，不采用", request_id="head-interrupted-"+change, thread_id="calendar-topic")
    query = {"id":identity, "target_date":(TODAY+timedelta(days=2)).isoformat()}
    version = schedule_state(db, query, swap=True)["context_version"]
    def crash(messages, tools):
        """读取后尚未创建新候选即模拟进程中断。"""
        raise RuntimeError("head read interrupted")
    provider = ScriptedProvider([call("delegate", {"agent":"nutrition", "task":body.text}),
        call("get_training_state", {"query":db.get("sheets", identity)["title"]}), call("get_training_nutrition_move", query), crash])
    with pytest.raises(RuntimeError, match="head read interrupted"):
        FitnessAgent(provider, db, body, lambda *_:None).run()
    if change == "replacement":
        candidate(db, identity, based_on=original["id"], body=message(request="external-replace"), day=TODAY+timedelta(days=3))
    elif change == "rejected":
        assert client.post(f"/api/training-schedule-proposals/{original['id']}/reject", json={}).status_code == 200
    else:
        with db.transaction() as conn:
            conn.execute("DELETE FROM entities WHERE kind='training_schedule_heads' AND id=?", (original["head_id"],))
    assert schedule_state(db, query, swap=True)["context_version"] == version
    after = ScriptedProvider([])
    with pytest.raises(ValueError, match="排期候选已变化"):
        FitnessAgent(after, db, body, lambda *_:None).run()
    assert not after.seen


def test_resume_accepts_own_first_pending_head_when_observed_head_was_closed(setup):
    """本轮第一次创建候选造成的头变化是合法副作用，不能误拦断点恢复。"""
    from test_agents import ScriptedProvider, call

    from fitness_agent.agents import FitnessAgent
    from fitness_agent.conversation import Message

    app, _, identity = setup
    db = app.state.db
    body = Message(text="把训练改到明天并交换已采用饮食目标，不采用", request_id="first-head-resume", thread_id="calendar-topic")
    query = {"id":identity, "target_date":(TODAY+timedelta(days=1)).isoformat()}
    version = schedule_state(db, query, swap=True)["context_version"]
    def crash(messages, tools):
        """候选创建完成后模拟进程中断。"""
        raise RuntimeError("first head interrupted")
    provider = ScriptedProvider([call("delegate", {"agent":"nutrition", "task":body.text}), call("get_training_nutrition_move", query),
        call("propose_training_nutrition_move", {**query, "context_version":version, "source_quote":body.text, "reason":"按要求改期"}), crash])
    with pytest.raises(RuntimeError, match="first head interrupted"):
        FitnessAgent(provider, db, body, lambda *_:None).run()
    pending = next(row for row in db.list("training_schedule_proposals") if row["status"] == "pending")
    after = ScriptedProvider([{"role":"assistant", "content":"候选已准备，等待核对"}, {"role":"assistant", "content":"请核对联合候选"}])
    card = FitnessAgent(after, db, body, lambda *_:None).run()
    assert any((row.get("training_schedule") or {}).get("id") == pending["id"] for row in card["cards"])
    assert db.get("sheets", identity)["scheduled_date"] == TODAY.isoformat()


@pytest.mark.parametrize("external_change", ["none", "replacement", "meal"])
def test_nutrition_agent_resume_revalidates_joint_proposal_and_own_predecessor(setup, external_change):
    """真实子角色创建续改后中断：仅本轮自有替代可续跑，外部变化必须先重读。"""
    from test_agents import ScriptedProvider, call

    from fitness_agent.agents import FitnessAgent
    from fitness_agent.conversation import Message
    from fitness_agent.db import now

    app, _, identity = setup
    db = app.state.db
    original = candidate(db, identity)
    db.put("chat_turns", "calendar-first", {"id":"calendar-first", "status":"completed", "created_at":now(),
        "thread_id":"calendar-topic", "session_id":None, "text":message().text,
        "card":{"type":"answer", "text":"已生成待核对联合候选", "cards":[{"type":"training_schedule", "training_schedule":original}]}})
    body = Message(text="改到后天，仍交换原训练日和新日期饮食目标", request_id="calendar-resume", thread_id="calendar-topic")
    day = TODAY+timedelta(days=2)
    version = schedule_state(db, {"id":identity, "target_date":day}, swap=True)["context_version"]
    args = {"id":identity, "target_date":day.isoformat(), "context_version":version, "based_on":original["id"],
            "source_quote":body.text, "reason":"按本轮要求改到后天"}
    def crash(messages, tools):
        """普通ProviderError会交回主角色，因此用进程异常模拟断点。"""
        raise RuntimeError("calendar interrupted")
    provider = ScriptedProvider([call("delegate", {"agent":"nutrition", "task":"准备联合改期", "context":{"state_keys":["training_schedule_proposals", "sheets"]}}),
        call("get_training_schedule_proposal", {"id":original["id"]}),
        call("get_training_nutrition_move", {"id":identity, "target_date":day.isoformat()}),
        call("propose_training_nutrition_move", args), crash])
    with pytest.raises(RuntimeError, match="calendar interrupted"):
        FitnessAgent(provider, db, body, lambda *_:None).run()
    pending = next(row for row in db.list("training_schedule_proposals") if row["status"] == "pending")
    if external_change == "replacement":
        candidate(db, identity, based_on=pending["id"], body=message(request="external-calendar"))
    elif external_change == "meal":
        meal(db, identity="external-calendar-meal", day=TODAY)
    after = ScriptedProvider([{"role":"assistant", "content":"新联合候选已准备，等待核对"}, {"role":"assistant", "content":"请核对新排期候选"}])
    runner = FitnessAgent(after, db, body, lambda *_:None)
    if external_change == "none":
        card = runner.run()
        assert any(row.get("training_schedule", {}).get("id") == pending["id"] for row in card["cards"])
        assert schedule_proposal(db, original["id"])["status"] == "superseded"
        assert db.get("sheets", identity)["scheduled_date"] == TODAY.isoformat()
        context = runner.current_context()
        assert context["training_schedule_proposals"][0]["status"] == "superseded"
        assert "target_date" not in context["training_schedule_proposals"][0]
    else:
        with pytest.raises(ValueError, match="变化"):
            runner.run()
        assert not after.seen


@pytest.fixture(scope="module")
def calendar_workflows(tmp_path_factory):
    """两种工具模式均运行正式图和真实工具，脚本不声称模型质量。"""
    spec = importlib.util.spec_from_file_location("evaluation_calendar_workflow", PROJECT_ROOT/"scripts/evaluate_agent.py")
    driver = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = driver
    spec.loader.exec_module(driver)
    scenario = next(row for row in driver.SCENARIOS if row.id == "training.calendar_move")
    values = {}
    for mode in ("full", "progressive"):
        provider = driver.ScriptedProvider(driver.scripted_responses(scenario.id), tool_mode=mode)
        turns, observations = driver.run_scenario(scenario, tmp_path_factory.mktemp("calendar-"+mode), provider)
        values[mode] = scenario, turns, observations
    return values


@pytest.mark.parametrize("mode", ["full", "progressive"])
def test_joint_workflow_preserves_every_adopted_calendar_and_actual(calendar_workflows, mode):
    """候选日期和全部宏量真实落库，旧候选失效，但所有原日历与实际组不变。"""
    from fitness_agent.evaluation import evaluate_run

    scenario, turns, observations = calendar_workflows[mode]
    result = evaluate_run(scenario, turns, observations)
    assert result["deterministic_status"] == "passed", result["checks"]
    assert result["content_review"]["status"] == "unverified"
    assert not observations["protected_entities_changed"] and observations["personal_records_unchanged"]


def test_specialist_calendar_directory_keeps_existing_full_workout_within_unchanged_budget(calendar_workflows, tmp_path):
    """冻结新工具全量暴露造成的旧整单回归；不能靠提高上下文或输出预算通过。"""
    from fitness_agent.evaluation import evaluate_run

    driver = sys.modules["evaluation_calendar_workflow"]
    scenario = next(row for row in driver.SCENARIOS if row.id == "progression.workout")
    provider = driver.ScriptedProvider(driver.scripted_responses(scenario.id), tool_mode="full")
    turns, observations = driver.run_scenario(scenario, tmp_path, provider)
    result = evaluate_run(scenario, turns, observations)
    assert result["deterministic_status"] == "passed", result["checks"]
    names = {name for turn in turns for row in turn["card"]["context_manifest"]["model_inputs"] for name in row["tool_names"]}
    assert "get_training_schedule" not in names and "propose_training_schedule" not in names
    assert provider.settings.chat_context_budget_tokens == 64000


@pytest.mark.parametrize("damage", ["dates", "source_day", "target_day", "protein", "energy", "extra_target", "two_pending", "basis", "lineage", "getter", "card", "answer", "role"])
def test_joint_grader_rejects_partial_targets_or_missing_delivery_even_with_judge_pass(calendar_workflows, damage):
    """日期、每项宏量、角色、来源、连续关系与可用回答分别检查，Judge不能抵消错误。"""
    from fitness_agent.evaluation import evaluate_run

    scenario, turns, observations = deepcopy(calendar_workflows["progressive"])
    saved = observations["schedule_candidate_snapshots"][1]
    current = next(row for row in saved if row["signature"]["status"] == "pending")
    if damage == "dates":
        current["signature"]["target_offset"] = 1
    elif damage in {"source_day", "target_day"}:
        current["signature"]["changes"][int(damage == "target_day")]["after"]["target"]["carbs"] = 999
    elif damage == "protein":
        current["signature"]["changes"][0]["after"]["target"]["protein"] = 150
    elif damage == "energy":
        current["signature"]["changes"][0]["after"]["target"]["macro_energy_kcal"] = 2000
    elif damage == "extra_target":
        current["signature"]["changes"].append(deepcopy(current["signature"]["changes"][0]))
    elif damage == "two_pending":
        next(row for row in saved if row["id"] != current["id"])["signature"]["status"] = "pending"
    elif damage == "basis":
        current["context_version"] = "0"*64
    elif damage == "lineage":
        current["based_on"] = "other-topic"
    elif damage == "getter":
        turns[1]["facts"] = [row for row in turns[1]["facts"] if row["tool"] != "get_training_schedule_proposal"]
        for row in turns[1]["facts"]:
            if row["tool"] == "get_training_nutrition_move":
                row["result"]["current_proposal"] = None
    elif damage == "card":
        turns[1]["card"]["cards"][0]["training_schedule"]["preview"]["nutrition_changes"][0]["after"]["target"]["fat"] = 1
    elif damage == "answer":
        turns[1]["card"]["quality"]["status"] = "unverified"
    else:
        next(row for row in turns[1]["facts"] if row["tool"] == "propose_training_nutrition_move")["agent"] = "coordinator"
    result = evaluate_run(scenario, turns, observations, lambda _:{"status":"passed", "issues":[]})
    assert result["status"] == result["deterministic_status"] == "failed"
