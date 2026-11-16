"""相对排期日期统一由服务器计算，覆盖真实候选、边界和跨日重放。"""
from datetime import date, timedelta

import pytest
from test_training_calendar import TODAY, candidate, message
from test_training_calendar import setup as calendar_setup

from fitness_agent import training_calendar as calendar

setup = calendar_setup


def prepare(db, identity, expression, key="relative-target"):
    """从原话传日期表达式，完整走已有候选及宏量交换流程。"""
    body = message(f"把训练改到{expression}并交换两天饮食目标，不采用", key)
    return calendar.prepare_nutrition_move(db, body, {"id":identity, "target_date":expression,
        "source_quote":body.text, "reason":"按本人相对日期要求准备"})


@pytest.mark.parametrize("expression,offset", [("明天",1), ("后天",2)])
def test_relative_days_produce_concrete_dates_and_complete_calendar_changes(setup, expression, offset):
    """实际落库候选及两天宏量使用正确日期，保留用户表达且不采用。"""
    app, _, identity = setup
    db = app.state.db
    before = db.get("sheets", identity), db.list("nutrition_calendar")
    row = prepare(db, identity, expression)
    expected = (TODAY+timedelta(days=offset)).isoformat()
    assert row["target_date"] == expected and row["adoption_ready"]
    assert {c["date"] for c in row["preview"]["nutrition_changes"]} == {TODAY.isoformat(), expected}
    assert row["preparation"]["requested_target"] == expression
    assert before == (db.get("sheets", identity), db.list("nutrition_calendar"))


def test_today_alias_can_move_tomorrows_training_back_to_today(setup):
    """今天是零偏移，不把它解析为明天或禁止合法的向前改期。"""
    app, _, identity = setup
    db = app.state.db
    row = candidate(db, identity, swap=False)
    calendar.confirm_schedule(db, row["id"])
    prepared = prepare(db, identity, "今天")
    assert prepared["from_date"] == (TODAY+timedelta(days=1)).isoformat()
    assert prepared["target_date"] == TODAY.isoformat() and prepared["adoption_ready"]


@pytest.mark.parametrize("base,expected", [(date(2026,12,31),date(2027,1,2)), (date(2028,2,28),date(2028,3,1))])
def test_relative_preparation_crosses_year_and_leap_month_using_real_targets(setup, monkeypatch, base, expected):
    """重建对应业务日的真实已采用周期，验证跨年和闰日不会生成错日候选。"""
    from test_nutrition_planning import adopt, plan

    app, client, identity = setup
    db = app.state.db
    for module in ("training_calendar", "nutrition_planning", "training_analytics"):
        monkeypatch.setattr("fitness_agent."+module+".shanghai_today", lambda:base)
    adopt(client, plan(start=base), "relative-boundary-"+base.isoformat())
    sheet = db.get("sheets", identity)
    db.update("sheets", identity, scheduled_date=base.isoformat(), revision=sheet["revision"]+1)
    row = prepare(db, identity, "后天")
    assert row["target_date"] == expected.isoformat() and row["adoption_ready"]


def test_same_relative_request_after_midnight_keeps_original_receipt(setup, monkeypatch):
    """相对词不能让同一请求跨日重算并偷偷产生另一张可采用候选。"""
    app, _, identity = setup
    db = app.state.db
    row = prepare(db, identity, "后天")
    before = db.list("training_schedule_proposals")
    monkeypatch.setattr(calendar, "shanghai_today", lambda:TODAY+timedelta(days=1))
    replay = prepare(db, identity, "后天")
    assert replay["id"] == row["id"] and replay["target_date"] == (TODAY+timedelta(days=2)).isoformat()
    assert replay["status"] == "expired" and db.list("training_schedule_proposals") == before


def test_legacy_joint_read_and_proposal_share_relative_date_resolution(setup):
    """只读/分步入口复用同一换算器，日期别名与ISO得到相同依据版本。"""
    app, _, identity = setup
    db = app.state.db
    relative = calendar.schedule_state(db, {"id":identity, "target_date":"后天"}, swap=True)
    absolute = calendar.schedule_state(db, {"id":identity, "target_date":(TODAY+timedelta(days=2)).isoformat()}, swap=True)
    assert relative["context_version"] == absolute["context_version"]
    body = message("改到后天并交换目标", "relative-primitive")
    row = calendar.propose_schedule(db, body, {"id":identity, "target_date":"后天", "context_version":relative["context_version"],
        "source_quote":body.text, "reason":"相对目标日"}, swap=True)
    assert row["target_date"] == (TODAY+timedelta(days=2)).isoformat() and row["adoption_ready"]


@pytest.mark.parametrize("expression", ["三天半之后", "not-a-date"])
def test_unclear_target_is_rejected_without_any_candidate(setup, expression):
    """不把任意自然语言猜成日期，未支持表达仍要求明确输入。"""
    app, _, identity = setup
    db = app.state.db
    before = db.list("training_schedule_proposals")
    with pytest.raises(ValueError):
        prepare(db, identity, expression)
    assert db.list("training_schedule_proposals") == before


def test_model_cannot_supply_its_own_reference_day(setup):
    """锚定日只能来自服务器运行状态，模型参数不能伪造换算基准。"""
    app, _, identity = setup
    db = app.state.db
    body = message("把训练改到后天并交换两天饮食目标", "forged-anchor")
    with pytest.raises(ValueError):
        calendar.prepare_nutrition_move(db, body, {"id":identity, "target_date":"后天",
            "source_quote":body.text, "reason":"改期", "reference_date":"2099-01-01"})
    assert not any(row.get("request_id") == body.request_id for row in db.list("training_schedule_proposals"))


def test_checkpoint_before_native_call_keeps_original_relative_day_across_midnight(setup, monkeypatch):
    """跨日续接按原请求日期理解后天，仍对当天有效数据重新核对并只生成待确认候选。"""
    from test_agents import ScriptedProvider, call

    from fitness_agent.agents import FitnessAgent
    from fitness_agent.conversation import Message

    app, _, identity = setup
    db = app.state.db
    scheduled = TODAY+timedelta(days=3)
    calendar.confirm_schedule(db, candidate(db, identity, day=scheduled, swap=False)["id"])
    body = Message(text="把训练改到后天并交换两天饮食目标，不采用", request_id="midnight-anchor", thread_id="midnight-topic")
    def crash(messages, tools):
        """委派已保存、业务工具尚未执行时模拟进程中断。"""
        raise RuntimeError("before relative tool")
    before = ScriptedProvider([call("delegate", {"agent":"nutrition", "operation":"training_nutrition_move", "task":body.text}), crash])
    before.settings.chat_tool_mode = "progressive"
    with pytest.raises(RuntimeError, match="before relative tool"):
        FitnessAgent(before, db, body, lambda *_:None).run()
    for module in ("training_calendar", "nutrition_planning", "training_analytics"):
        monkeypatch.setattr("fitness_agent."+module+".shanghai_today", lambda:TODAY+timedelta(days=1))
    after = ScriptedProvider([call("prepare_training_nutrition_move", {"id":identity, "target_date":"后天", "source_quote":body.text, "reason":"按原请求日期改期"}),
        {"role":"assistant", "content":"已生成待确认候选"}, {"role":"assistant", "content":"请核对，尚未采用"}])
    after.settings.chat_tool_mode = "progressive"
    card = FitnessAgent(after, db, body, lambda *_:None).run()
    row = next(c["training_schedule"] for c in card["cards"] if c.get("training_schedule"))
    assert row["adoption_ready"] and row["target_date"] == (TODAY+timedelta(days=2)).isoformat()
    assert row["preparation"]["reference_date"] == TODAY.isoformat()
    assert db.get("sheets", identity)["scheduled_date"] == scheduled.isoformat()
