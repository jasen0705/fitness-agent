"""查询语义核对的输入、缓存、预算与真实工具接线；模拟概率不作为质量成绩。"""
import json
from datetime import date

import httpx
import pytest
from test_agents import ScriptedProvider, call, run

from fitness_agent import jev_client
from fitness_agent.agent_tools import AgentTools
from fitness_agent.agents import FitnessAgent
from fitness_agent.config import Settings
from fitness_agent.conversation import Message
from fitness_agent.db import Database
from fitness_agent.providers import ProviderError
from fitness_agent.query_review import (
    DIMENSIONS,
    JevQueryReviewer,
    QueryReviewBlocked,
    interpret_review,
    review_questions,
)
from fitness_agent.retrieval import evidence_for_model

QUERY = {"query": "没加重 原因", "query_variants": ["负荷未增加 原因", "不稳所以没加重"],
    "collections": ["dialogue"], "start_date": "2025-01-01", "end_date": "2026-10-16"}
REQUEST = "查我上次为什么没有加重，只找历史原话，不查身体或病史。"


def answer(count=3, bad=None):
    """构造单个低分维度；固定分数只验证判断边界，不模拟真实准确率。"""
    return {"model": "synthetic-jev", "answers": {key: {"type": "noul", "noul": .05 if key == bad else .95}
        for key in review_questions(count)}}


def install(monkeypatch, response):
    """仅替换HTTP传输，保留JEV协议验证、缓存、预留与结算的真实代码。"""
    requests = []
    original = httpx.Client

    def send(request):
        """捕获发送内容，不发出网络请求。"""
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=response)

    monkeypatch.setattr(jev_client.httpx, "Client", lambda **kwargs: original(transport=httpx.MockTransport(send), **kwargs))
    return requests


@pytest.fixture
def setup(tmp_path):
    """使用隔离业务库及独立账本，不触碰正式数据与连接。"""
    return (Settings(_env_file=None, data_dir=tmp_path, jev_api_key="synthetic", jev_cost_per_call=.01,
        chat_query_review="jev"), Database(tmp_path/'app.sqlite3'), Database(tmp_path/'billing.sqlite3'))


def test_one_batch_only_current_request_and_queries_with_cached_threshold(setup, monkeypatch):
    """十二问批次只含当前要求，不上传个人库；更严格阈值复用概率、不能重发。"""
    settings, db, billing = setup
    db.put("profile", "me", {"medical_notes": "NEVER_SEND_PROFILE"})
    requests = install(monkeypatch, answer())
    reviewer = JevQueryReviewer(settings, billing)
    body = {"request": REQUEST, "query": QUERY}
    result = reviewer.review(body)
    assert result["status"] == "approved" and len(requests) == 1
    assert len(requests[0]["questions"]) == 12 and len(requests[0]["state"]["queries"]) == 3
    assert set(requests[0]["state"]) == {"user_request", "queries", "structured_scope"}
    assert "NEVER_SEND_PROFILE" not in json.dumps(requests) and not db.cost_history()
    assert billing.budget_summary()["spent"] == .01
    assert reviewer.review(body, threshold=.99)["status"] == "not_approved" and len(requests) == 1
    reviewer.review({**body, "request": REQUEST+"不要猜测原因。"})
    assert len(requests) == 2


@pytest.mark.parametrize("defect", ["missing", "extra", "bool", "type", "nan"])
def test_bad_protocol_never_approves(setup, monkeypatch, defect):
    """缺项、额外项、布尔、错原语和非有限概率均保留不可用，不部分放行。"""
    settings, _, billing = setup
    result = answer()
    if defect == "missing":
        result["answers"].pop("q0_meaning")
    elif defect == "extra":
        result["answers"]["execute"] = {"type": "noul", "noul": 1}
    else:
        result["answers"]["q0_meaning"] = {"type": "choice" if defect == "type" else "noul",
            "noul": True if defect == "bool" else float("nan")}
    requests = install(monkeypatch, result)
    assert JevQueryReviewer(settings, billing).review({"request": REQUEST, "query": QUERY})["status"] == "unavailable"
    assert len(requests) == 1 and billing.budget_summary()["spent"] == .01


@pytest.mark.parametrize("threshold", [True, .5, 1, float("nan")])
def test_invalid_threshold_is_rejected_before_network(setup, monkeypatch, threshold):
    """阈值配置错误先拒绝，不能消耗额度后才报告参数错误。"""
    settings, _, billing = setup
    requests = install(monkeypatch, answer())
    with pytest.raises(ValueError):
        JevQueryReviewer(settings, billing).review({"request": REQUEST, "query": QUERY}, threshold)
    assert not requests and not billing.cost_history()


@pytest.mark.parametrize("current_request", ["", " ", "字"*2001, True])
def test_invalid_current_request_cannot_be_truncated_or_sent(setup, monkeypatch, current_request):
    """输入边界不静默裁剪尾部限制，也不能把布尔转成用户原话后发送。"""
    settings, _, billing = setup
    requests = install(monkeypatch, answer())
    with pytest.raises(ValueError):
        JevQueryReviewer(settings, billing).review({"request": current_request, "query": QUERY})
    assert not requests and not billing.cost_history()


def test_gate_rejects_batch_before_any_search_and_keeps_billing_separate(setup, monkeypatch):
    """单条改写不支持也拒绝整批，不通过删除疑点、上传语料或搜索后再遮掩实现通过。"""
    settings, db, billing = setup
    requests = install(monkeypatch, answer(bad="q2_details"))
    searched = []
    monkeypatch.setattr("fitness_agent.semantic_retrieval.search_hybrid", lambda *args: searched.append(args))
    tools = AgentTools(db, Message(text=REQUEST, request_id="query-review-test"), ["OLD_USER_CONTEXT"], settings, billing=billing)
    with pytest.raises(QueryReviewBlocked) as error:
        tools.invoke("search_evidence", QUERY, "test-key")
    assert error.value.report["status"] == "not_approved"
    assert not searched and not tools.cards and len(requests) == 1
    assert "OLD_USER_CONTEXT" not in json.dumps(requests) and not db.cost_history()
    assert billing.budget_summary()["spent"] == .01


def test_uncertainty_missing_config_expiry_and_failed_reservation_stop_search(setup, monkeypatch):
    """不确定不能冒充通过；无配置、到期或预留拒绝均不发请求，不表示历史不存在。"""
    settings, db, billing = setup
    response = answer()
    response["answers"]["q0_details"]["noul"] = .5
    assert interpret_review(response, 3)["queries"][0]["status"] == "uncertain"
    requests = install(monkeypatch, answer())
    body = {"request": REQUEST, "query": QUERY}
    for update in ({"jev_trial_until": date(2000, 1, 1)}, {"jev_api_key": ""}):
        assert JevQueryReviewer(settings.model_copy(update=update), billing).review(body)["status"] == "unavailable"
    monkeypatch.setattr(billing, "reserve_cost", lambda *args: False)
    assert JevQueryReviewer(settings, billing).review(body)["status"] == "unavailable"
    assert not requests and not billing.cost_history() and not db.cost_history()


def test_approved_gate_keeps_arguments_and_actual_authorization(setup, monkeypatch):
    """模型全部通过不能开启身体查询；实际工具继续执行原集合与身体开关并展示来源。"""
    settings, db, billing = setup
    requests = install(monkeypatch, answer())
    body = Message(text=REQUEST, request_id="query-approved")
    tools = AgentTools(db, body, [REQUEST], settings, billing=billing)
    result = tools.invoke("search_evidence", QUERY, "key")
    assert result["query"]["include_body_status"] is False and result["query"]["collections"] == ["dialogue"]
    assert result["query_review"]["status"] == "approved" and len(requests) == 1
    assert evidence_for_model(result)["query_review"]["status"] == "approved"
    assert tools.cards[0]["retrieval"] == result


def test_native_runner_uses_provider_billing_and_pairs_blocked_tool_message(setup, monkeypatch):
    """走真实运行图，拒绝结果不是事实，错误文本可渲染，原语费用进入调用方账本。"""
    settings, db, billing = setup
    requests = install(monkeypatch, answer(bad="q2_details"))
    model = ScriptedProvider([call("search_evidence", QUERY), {"role": "assistant", "content": "查询尚未执行，不能判断历史是否存在。"}])
    model.settings = model.settings.model_copy(update={"chat_query_review": "jev", "jev_api_key": settings.jev_api_key,
        "jev_cost_per_call": settings.jev_cost_per_call})
    model.db = billing
    runner = FitnessAgent(model, db, Message(text=REQUEST, request_id="native-query-audit"), lambda *args: None)
    card = runner.run()
    assert not runner.facts and not card["cards"] and len(requests) == 1
    assert billing.budget_summary()["spent"] == .01 and not db.cost_history()
    blocked = next(row for row in card["trace"] if row["tool"] == "search_evidence")
    assert not blocked["success"] and isinstance(blocked["error"], str)
    assert blocked["query_review"]["status"] == "not_approved"
    tool_message = next(row for row in model.seen[1][0] if row["role"] == "tool")
    assert json.loads(tool_message["content"])["query_review"]["status"] == "not_approved"


def test_default_off_adds_no_request_and_runtime_preserves_mode_on_resume(setup, monkeypatch):
    """默认不增加调用；中断后切换核对模式必须拒绝旧检查点，不能在恢复时绕过。"""
    settings, db, _ = setup
    requests = install(monkeypatch, answer(1))
    tools = AgentTools(db, Message(text=REQUEST, request_id="off-query-review"), [], settings.model_copy(update={"chat_query_review": "off"}))
    assert "query_review" not in tools.invoke("search_evidence", {**QUERY, "query_variants": []}, "key") and not requests
    def interrupted(messages, specs):
        """让已保存prepare节点之后的模型调用失败，而不是返回一个异常对象。"""
        raise ProviderError("synthetic interruption")

    first = ScriptedProvider([interrupted])
    with pytest.raises(ProviderError):
        run(db, first, text=REQUEST, request_id="mode-switch-checkpoint")
    second = ScriptedProvider([call("search_evidence", QUERY)])
    second.settings = second.settings.model_copy(update={"chat_query_review": "jev"})
    with pytest.raises(ValueError, match="模式已变化"):
        run(db, second, text=REQUEST, request_id="mode-switch-checkpoint")
    assert not requests and len(DIMENSIONS) == 4
