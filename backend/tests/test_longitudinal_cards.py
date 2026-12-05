"""只读事实卡不保存旧个人数值，模型中断/复核失败后仍可经鉴权查看当前记录。"""
import json

import pytest
from test_agents import ScriptedProvider, call, run
from test_longitudinal_context import ANSWER, WINDOW, personal, training
from test_longitudinal_context import app as longitudinal_app
from test_longitudinal_context import client as longitudinal_client

from fitness_agent.context_management import project_turn
from fitness_agent.providers import ProviderError

app = longitudinal_app
client = longitudinal_client


def locator(card):
    """只读卡只允许版本编号与查询范围，不能把旧摘要缓存进可见历史。"""
    cards = [child["longitudinal_context"] for child in card["cards"] if child["type"] == "longitudinal_context"]
    assert len(cards) == 1 and set(cards[0]) == {"id", "arguments"}
    assert len(cards[0]["id"]) == 64
    return cards[0]


def provider_for_api(monkeypatch, responses, *, review=False):
    """正式对话后台运行真实图，外部模型响应脚本化，关闭不会接触真实连接。"""
    model = ScriptedProvider(responses)
    model.settings = model.settings.model_copy(update={"chat_review_enabled": review, "chat_review_mode": "always"})
    model.close = lambda: None
    monkeypatch.setattr("fitness_agent.conversation.ChatProvider", lambda *args: model)
    return model


def fail(messages, tools):
    """模拟供应商中断，不把失败改成通过，不发生网络或费用。"""
    raise ProviderError("合成外部服务中断")


def test_repeated_months_generate_one_locator_and_no_saved_numeric_result(app):
    """年度/月页共享同版本时只生成一张卡，不额外存储营养或测量副本。"""
    db = app.state.db
    training(db)
    query = {**WINDOW, "domains": ["training"], "month_limit": 12, "show_records": True}
    provider = ScriptedProvider([call("get_longitudinal_context", query, "page-1"),
        call("get_longitudinal_context", {**query, "month_offset": 12}, "page-2"), ANSWER])
    card, _, _ = run(db, provider, text="列出每月训练记录汇总")
    first, second = card['context_manifest']['longitudinal_sources']
    assert first['context_version'] == second['context_version']
    value = locator(card)
    assert value['id'] == first['context_version'] and value['arguments'] == first['scope']
    assert 'show_records' not in value['arguments'] and card['cards'][0]['show_training_records'] is True
    assert "summary" not in json.dumps(value) and not db.list("memories")


@pytest.mark.parametrize("failure", ["generation", "review", "block"])
def test_api_keeps_readonly_card_after_generation_or_review_failure(client, app, monkeypatch, failure):
    """用户原路径得到失败状态和真实可读取卡，避免只在内部工具层证明可用。"""
    db = app.state.db
    training(db)
    before = db.list("external_sets")
    responses = [call("get_longitudinal_context", {**WINDOW, "domains": ["training"], "show_records": True})]
    verdict = {"role": "assistant", "content": json.dumps({"status": "block", "issues": [{"claim": "合成口径检查", "reason": "故意保留阻断状态", "evidence_id": None}]})}
    responses += [ANSWER, verdict if failure == "block" else fail] if failure != "generation" else [fail]
    provider_for_api(monkeypatch, responses, review=failure != "generation")
    request = {"text": "只看记录汇总，不作训练或饮食安排", "request_id": "card-failure-"+failure}
    assert client.post("/api/chat", json=request).status_code == 200
    turn = next(turn for turn in client.get("/api/chat").json() if turn["id"] == request["request_id"])
    assert turn["status"] == ("completed" if failure != "generation" else "failed")
    value = locator(turn["card"])
    result = client.post("/api/longitudinal-context", json=value["arguments"])
    assert result.status_code == 200 and result.json()["summary"]["training"]["recorded_sets"] == 1
    if failure != "generation":
        assert turn["card"]["quality"]["status"] == ("blocked" if failure == "block" else "unverified")
        assert "下方核对" in turn["card"]["text"] and "候选" not in turn["card"]["text"]
    assert db.list("external_sets") == before and db.budget_summary()["spent"] == 0


def test_old_history_locator_reads_only_current_authorization_after_revocation(client, app, monkeypatch):
    """旧卡没有冻结私有测量；撤权后历史仅留范围，卡片读取不返回旧数值。"""
    db = app.state.db
    row = personal(db, "card-weight-record", kind="measurement", value=83.125)
    provider_for_api(monkeypatch, [call("get_longitudinal_context", {**WINDOW, "domains": ["measurements"]}), ANSWER])
    client.post("/api/chat", json={"text": "看测量汇总", "request_id": "card-share-revoked"})
    before = client.get("/api/chat").json()[0]
    value = locator(before["card"])
    assert "first" not in value and "latest" not in value and "summary" not in value
    response = client.put(f"/api/personal-records/{row['id']}", json={"revision": 1, "record": {**row["record"], "use_for_planning": False}})
    assert response.status_code == 200
    after = client.get("/api/chat").json()[0]
    assert locator(after["card"]) == value
    current = client.post("/api/longitudinal-context", json=value["arguments"]).json()
    assert current["context_version"] != value["id"] and current["summary"]["measurements"] == {}
    assert current["sources"]["measurements"]["records"] == 0


def test_card_only_history_without_native_tool_messages_is_still_private():
    """旧轮次丢失内部工具对话时，也不能因可见卡只有定位而重放旧个人原话。"""
    turn = {"id": "legacy-locator", "text": "PRIVATE_USER_TEXT", "card": {"type": "answer", "text": "PRIVATE_OLD_ANSWER",
        "cards": [{"type": "longitudinal_context", "text": "", "longitudinal_context": {"id": "a"*64, "arguments": {"domains": ["measurements"]}}}]}}
    projected = project_turn(turn)
    assert projected["private_projection"] and "PRIVATE" not in json.dumps(projected["messages"])
    assert turn["text"] == "PRIVATE_USER_TEXT"


def test_checkpoint_resume_preserves_one_card_without_requerying(app):
    """普通网络中断后已有卡恢复，模型续答不产生重复卡或业务写入。"""
    db = app.state.db
    training(db)
    first = ScriptedProvider([call("get_longitudinal_context", {**WINDOW, "domains": ["training"], "show_records": True}), fail])
    with pytest.raises(ProviderError):
        run(db, first, request_id="locator-checkpoint")
    resumed, _, _ = run(db, ScriptedProvider([ANSWER]), request_id="locator-checkpoint")
    locator(resumed)
    assert len([row for row in resumed["trace"] if row["tool"] == "get_longitudinal_context"]) == 1
