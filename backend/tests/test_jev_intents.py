"""任务理解的协议与回退测试；固定响应只验证机制，不作为真实模型分数。"""
import copy
import json
from datetime import date

import httpx
import pytest

from fitness_agent import jev_client
from fitness_agent.config import Settings
from fitness_agent.db import Database
from fitness_agent.intent_evaluation import cases, llm_prediction, score_predictions
from fitness_agent.jev_intents import INTENTS, IntentInput, JevIntentAnalyzer, interpret_intents


def answer(selected=(), uncertain=()):
    """构造明确标注的原语替身，不声称模型理解了测试句子。"""
    return {"model": "jev-fixture", "answers": {key: {"type": "noul", "noul":
            .5 if key in uncertain else .98 if key in selected else .02} for key in INTENTS}}


@pytest.fixture
def setup(tmp_path):
    """所有实体、缓存和费用落在临时库，不加载真实 .env。"""
    settings = Settings(_env_file=None, data_dir=tmp_path, jev_api_key="test-key", jev_cost_per_call=.01)
    return settings, Database(settings.db_path)


def install(monkeypatch, result, failure=False):
    """拦截真实 HTTP 协议，保留批量问题与费用逻辑。"""
    original = httpx.Client
    calls = []

    def handle(request):
        """记录请求，只返回固定结果或模拟超时。"""
        assert request.url.path == "/v1/systemone"
        assert request.headers["authorization"] == "Bearer test-key"
        calls.append(json.loads(request.content))
        if failure:
            raise httpx.ReadTimeout("fixture", request=request)
        return httpx.Response(200, json=result)

    monkeypatch.setattr(jev_client.httpx, "Client", lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs))
    return calls


def test_compound_intents_preserved_and_never_authorize_execution(setup, monkeypatch):
    """多域多操作同时保留，不能用单一大类丢掉饮食或把分类当作写入许可。"""
    settings, db = setup
    selected = ["training", "nutrition", "body_status", "plan_change"]
    calls = install(monkeypatch, answer(selected))
    db.put("profiles", "mine", {"medical_notes": "不应自动上传的私人资料"})
    result = JevIntentAnalyzer(settings, db).analyze({"message": "肩不舒服，训练减量，饮食也调整"})
    assert result["selected"] == selected
    assert result["execution_authorized"] is False and result["status"] == "classified"
    assert len(calls) == 1 and len(calls[0]["questions"]) == len(INTENTS)
    assert all(q["type"] == "noul" for q in calls[0]["questions"].values())
    assert "medical_notes" not in json.dumps(calls[0])
    assert db.get("profiles", "mine")["medical_notes"] == "不应自动上传的私人资料"
    assert not db.list("sets") and not db.list("memories")


def test_uncertain_and_empty_topics_defer_without_forcing_user_question():
    """不确定交协调器继续理解，不自动生成多余追问或强制委派。"""
    result = interpret_intents(answer(["training"], ["context_reference"]))
    assert result["fallback"] == "coordinator" and result["unresolved"] == ["context_reference"]
    assert result["selected"] == ["training"]
    assert interpret_intents(answer())["fallback"] == "coordinator"


def test_cache_reuses_probabilities_with_new_threshold_and_context_separated(setup, monkeypatch):
    """阈值变化不付费重判，指代上下文变化则必须隔离缓存。"""
    settings, db = setup
    response = answer(["training"])
    response["answers"]["plan_change"]["noul"] = .8
    calls = install(monkeypatch, response)
    analyzer = JevIntentAnalyzer(settings, db)
    body = {"message": "再轻一点", "recent_user_messages": ["安排卧推"]}
    assert "plan_change" not in analyzer.analyze(body)["selected"]
    assert "plan_change" in analyzer.analyze(body, threshold=.75)["selected"]
    assert len(calls) == 1 and db.budget_summary()["spent"] == .01
    analyzer.analyze({**body, "recent_user_messages": ["安排晚饭"]})
    assert len(calls) == 2


@pytest.mark.parametrize("defect", ["missing", "extra", "bool", "type", "range"])
def test_invalid_answers_fail_closed(setup, monkeypatch, defect):
    """缺项、额外项、布尔或非法概率不能被当作任务识别成功。"""
    settings, db = setup
    response = answer(["training"])
    if defect == "missing":
        response["answers"].pop("training")
    elif defect == "extra":
        response["answers"]["execute"] = {"type": "noul", "noul": 1}
    elif defect == "type":
        response["answers"]["training"]["type"] = "choice"
    else:
        response["answers"]["training"]["noul"] = True if defect == "bool" else 1.01
    calls = install(monkeypatch, response)
    analyzer = JevIntentAnalyzer(settings, db)
    assert analyzer.analyze({"message": "查训练"})["status"] == "unavailable"
    assert analyzer.analyze({"message": "查训练"})["fallback"] == "coordinator"
    assert len(calls) == 2 and db.budget_summary()["spent"] == .02


def test_timeout_is_not_retried_or_cached(setup, monkeypatch):
    """请求失败只尝试一次，费用保守结算且不写成功缓存。"""
    settings, db = setup
    calls = install(monkeypatch, {}, failure=True)
    result = JevIntentAnalyzer(settings, db).analyze({"message": "帮我安排训练"})
    assert result["status"] == "unavailable" and len(calls) == 1
    assert db.budget_summary()["reserved"] == 0 and db.budget_summary()["spent"] == .01


def test_expired_trial_stops_new_intent_calls(setup, monkeypatch):
    """意图识别和视频审查共享试用到期限制，不另开隐含免费通道。"""
    settings, db = setup
    settings.jev_trial_until = date(2000, 1, 1)
    calls = install(monkeypatch, answer())
    assert JevIntentAnalyzer(settings, db).analyze({"message": "查历史"})["status"] == "unavailable"
    assert not calls and not db.cost_history()


@pytest.mark.parametrize("threshold", [0, .5, 1, float("nan"), True])
def test_invalid_threshold_never_sends_request(setup, monkeypatch, threshold):
    """实验参数无效时在付费前拒绝，不能放宽到全自动通过。"""
    settings, db = setup
    calls = install(monkeypatch, answer())
    with pytest.raises(ValueError):
        JevIntentAnalyzer(settings, db).analyze({"message": "查历史"}, threshold)
    assert not calls


def test_context_validation_preserves_input_and_rejects_oversize():
    """不能截断后半句的否定或更正，过大上下文明确拒绝。"""
    body = IntentInput(message="不要记录", recent_user_messages=["记录训练"])
    assert body.state()["message"] == "不要记录"
    with pytest.raises(ValueError):
        IntentInput(message="调整", recent_user_messages=["前" * 4001]).state()


def test_scoring_penalizes_dropped_intents_abstention_and_failure():
    """不能靠全不确定或全选否获得高覆盖；复合意图漏一项会损失整句得分。"""
    rows = cases()[:2]
    predictions = [{"id": row["id"], "status": "classified", "labels": {
        key: "yes" if expected else "no" for key, expected in row["expected"].items()}} for row in rows]
    assert score_predictions(rows, predictions)["exact_match"] == 1
    missed = copy.deepcopy(predictions)
    missed[1]["labels"]["nutrition"] = "no"
    scored = score_predictions(rows, missed)
    assert scored["exact_match"] == .5 and scored["fn"] == 1 and scored["positive_recall"] < 1
    missed[0].update(status="unavailable", labels={})
    assert score_predictions(rows, missed)["coverage"] == .5
    assert score_predictions(rows, missed)["failed_samples"] == 1
    with pytest.raises(ValueError):
        score_predictions(rows, predictions[:1])


@pytest.mark.parametrize("invalid", [False, True])
def test_llm_baseline_keeps_output_budget_and_validates_labels(invalid):
    """不能人为截断基线再宣称路由器更好；基线也拒绝缺项，不冒充概率。"""
    class Provider:
        """只校验对照调用参数，无任何网络连接。"""
        model = "llm-fixture"

        def complete(self, messages, tools, key, **kwargs):
            """沿用配置输出额度，并检查与 JEV 相同的九个问题。"""
            assert "max_tokens" not in kwargs
            assert not tools and kwargs["response_format"] == {"type": "json_object"}
            assert set(json.loads(messages[1]["content"])["questions"]) == set(INTENTS)
            labels = {key: "no" for key in INTENTS}
            if invalid:
                labels.pop("training")
            return {"content": json.dumps({"labels": labels})}

    if invalid:
        with pytest.raises(ValueError):
            llm_prediction(Provider(), {"message": "问好"}, "fixture")
    else:
        result = llm_prediction(Provider(), {"message": "问好"}, "fixture")
        assert result["status"] == "classified" and not result["probabilities"]
