"""多后端决策原语调用：统一协议，按提供商隔离连接、缓存、期限和费用。"""
import hashlib
import json
import math
import uuid

import httpx

from .observability import model_cache, span
from .providers import serialize_cached_call


def validate_answers(data, questions):
    """按请求类型核对全部答案，拒绝缺项、额外标签、布尔概率与非有限数。"""
    if not isinstance(data, dict) or not isinstance(data.get("model"), str) or not data["model"].strip():
        raise ValueError("判断模型返回模型无效")
    answers = data.get("answers")
    if not isinstance(answers, dict) or set(answers) != set(questions):
        raise ValueError("判断模型返回不完整")
    for key, question in questions.items():
        answer = answers[key]
        if not isinstance(answer, dict) or answer.get("type") != question["type"]:
            raise ValueError("判断模型返回类型不正确")
        if question["type"] == "noul":
            numbers = [answer.get("noul")]
        else:
            probabilities = answer.get("probabilities")
            if not isinstance(probabilities, dict) or set(probabilities) != set(question["criteria"]):
                raise ValueError("判断模型返回选项不完整")
            numbers = [*probabilities.values(), answer.get("confidence")]
        if any(type(value) not in (float, int) or not math.isfinite(value) or not 0 <= value <= 1 for value in numbers):
            raise ValueError("判断概率无效")
        if question["type"] == "choice":
            choice = answer.get("choice")
            if abs(sum(probabilities.values()) - 1) > .001 or choice not in probabilities:
                raise ValueError("判断概率分布无效")
            if probabilities[choice] != max(probabilities.values()):
                raise ValueError("判断选项与概率不一致")
    usage = data.get('usage') or {}
    if not isinstance(usage, dict):
        raise TypeError('判断模型用量身份无效')
    if usage.get('truncated') or usage.get('state_tokens_dropped', 0) or usage.get('truncated_questions'):
        raise ValueError('判断输入被截断，保留原协调器处理')
    return {"answers": answers, "model": data["model"]}


class DecisionClient:
    """统一Choice/Noul客户端；领域判断由调用者定义，不授予执行权限。"""

    def __init__(self, settings, db, provider=None):
        """持有所选后端连接和预算，Laya不继承Jev凭据或试用期限。"""
        self.settings, self.db = settings, db
        self.provider = provider or settings.decision_provider
        if self.provider not in {'laya', 'jev'}:
            raise ValueError('未知决策后端')
        self.base = getattr(settings, self.provider + '_api_base_url').rstrip('/')
        self.model = getattr(settings, self.provider + '_model')
        self.key = getattr(settings, self.provider + '_api_key')
        self.cost = settings.jev_cost_per_call if self.provider == 'jev' else 0
        self.identity = [self.provider, self.base, self.model]
        self.cache_hit = None

    @serialize_cached_call
    def request(self, state, questions, cache_key, kind, timeout=45):
        """单次最多十二个 Choice/Noul，不自动重试；成功缓存，异常保守结算。"""
        if not 1 <= len(questions) <= 12 or any(q.get("type") not in {"choice", "noul"} for q in questions.values()):
            raise ValueError("判断请求需要 1–12 个 Choice/Noul 问题")
        digest = hashlib.sha256(json.dumps([self.identity, state, questions], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        cache_key = 'decision:' + digest
        cached = self.db.cache_get(cache_key)
        self.cache_hit = cached is not None
        if cached is not None:
            model_cache(self.model)
            return validate_answers(cached, questions)
        settings = self.settings
        if self.provider == 'jev' and settings.jev_missing_config:
            raise ValueError(settings.jev_review_message)
        billing_key = cache_key + ":" + uuid.uuid4().hex
        if self.db.reserve_cost(billing_key, self.cost) is False:
            raise ValueError("判断请求费用预留未成功，已阻止发送")
        try:
            with httpx.Client(timeout=timeout, trust_env=self.provider != 'laya') as client:
                with span("upstream", "decision_request", model=self.model):
                    response = client.post(self.base + "/v1/systemone",
                                           headers=({"Authorization": "Bearer " + self.key} if self.key else {}),
                                           json={"model": self.model, "state": state, "questions": questions})
                    response.raise_for_status()
                    result = validate_answers(response.json(), questions)
            self.db.cache_set(cache_key, result)
            return result
        finally:
            self.db.settle_cost(billing_key, self.cost,
                               {"kind": kind, "model": self.model, "provider": self.provider, "estimated": True, "local_inference": self.provider == "laya",
                                "trial_until": str(settings.jev_trial_until) if self.provider == "jev" and settings.jev_trial_until else None})
