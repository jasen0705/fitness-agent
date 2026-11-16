"""向量与重排的受控 HTTP 客户端：先预留费用、严格校验响应，不保存原文缓存。"""
import math
from urllib.parse import urlparse
from uuid import uuid4

import httpx

from .context_management import fingerprint
from .db import encode
from .providers import ConfigurationError, ProviderError


def service_key(settings, endpoint, explicit):
    """只有同一 HTTPS 来源才复用视频密钥；跨主机或端口必须独立配置。"""
    try:
        parsed, original = urlparse(endpoint), urlparse(settings.api_base_url)
        # 读取 port 也会校验越界、非数字端口，不能把无效配置变成状态接口的 500。
        _ = parsed.port, original.port
    except ValueError as error:
        raise ConfigurationError("语义服务地址无效") from error
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ConfigurationError("语义服务地址必须是无凭证、查询参数及片段的 HTTPS 地址")
    return explicit or (settings.api_key if (parsed.scheme, parsed.netloc) == (original.scheme, original.netloc) else "")


def unit_vector(values, dimensions):
    """拒绝空向量、维度漂移、布尔及非有限值；归一化后点积就是精确余弦相似度。"""
    try:
        if not isinstance(values, list) or len(values) != dimensions or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in values):
            raise ProviderError("向量服务返回无效维度或数值")
        norm = math.sqrt(math.fsum(v*v for v in values))
    except (OverflowError, ValueError) as error:
        raise ProviderError("向量服务返回溢出数值") from error
    if not math.isfinite(norm) or norm <= 0:
        raise ProviderError("向量服务返回无效零向量")
    return [v/norm for v in values]


class RetrievalProvider:
    """一个检索/索引运行共享费用上限，费用仍纳入原月账本；不隐式重试收费请求。"""

    def __init__(self, settings, db, *, run_id=None, max_cost=.1, client=None):
        """绑定显式预算与服务器配置，模型和浏览器不能指定密钥、收费地址。"""
        if isinstance(max_cost, bool) or not isinstance(max_cost, (int, float)) or not math.isfinite(max_cost) or max_cost <= 0:
            raise ValueError("语义操作预算必须为有限正数")
        self.settings, self.db = settings, db
        self.run_id, self.max_cost = run_id or uuid4().hex, max_cost
        self.client = client or httpx.Client(timeout=httpx.Timeout(60, connect=15), follow_redirects=False)
        self.owned = client is None
        self.spent, self.calls, self.tokens = 0., 0, 0

    def close(self):
        """仅关闭自己创建的连接池。"""
        if self.owned:
            self.client.close()

    @property
    def embedding_signature(self):
        """索引绑定模型、端点与维度，轮换密钥不会把同用户向量误当新模型。"""
        return fingerprint([self.settings.embedding_api_base_url or self.settings.api_base_url,
                            self.settings.embedding_model, self.settings.embedding_dimensions, "unit-vector-v1"])

    @property
    def rerank_signature(self):
        """重排缓存绑定真实服务与模型，不把不同模型的分数混用。"""
        return fingerprint([self.settings.rerank_api_url, self.settings.rerank_model])

    def configured(self, kind):
        """配置不全时不发请求，状态接口只返回缺项名称。"""
        s = self.settings
        endpoint = (s.embedding_api_base_url or s.api_base_url) if kind == "embedding" else s.rerank_api_url
        try:
            key = service_key(s, endpoint, s.embedding_api_key if kind == "embedding" else s.rerank_api_key)
        except ConfigurationError:
            return False
        price = s.embedding_input_per_million if kind == "embedding" else s.rerank_input_per_million
        return bool(key and price is not None)

    def request(self, kind, endpoint, key, payload, price, token_bound):
        """先执行运行/月预算检查，响应失败按预留保守记账，原文与密钥不进入错误信息。"""
        if not key or price is None:
            raise ConfigurationError("请先配置语义服务密钥及每百万输入 token 的人民币价格")
        estimate = token_bound * price / 1_000_000
        if self.spent + estimate > self.max_cost + 1e-9:
            raise ProviderError("本次语义操作费用上限不足，未发送新请求")
        billing = "retrieval:" + self.run_id + ":" + uuid4().hex
        if self.db.reserve_cost(billing, estimate) is False:
            raise ProviderError("语义请求已经预留，未重复付费")
        self.calls += 1
        cost, usage = estimate, {"kind": kind, "model": payload["model"], "estimated": True, "run_id": self.run_id}
        try:
            response = self.client.post(endpoint, headers={"Authorization": "Bearer " + key}, json=payload)
            if response.status_code >= 400:
                raise ProviderError("语义服务请求失败，请核对服务配置或稍后重试")
            result = response.json()
            if not isinstance(result, dict) or not isinstance(result.get("usage", {}), dict):
                raise ProviderError("语义服务返回无效响应对象")
            tokens = result.get("usage", {}).get("total_tokens")
            if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens >= 0:
                cost = tokens*price/1_000_000
                if not math.isfinite(cost):
                    cost = estimate
                else:
                    usage.update(estimated=False, total_tokens=tokens)
                    self.tokens += tokens
            return result
        except (httpx.HTTPError, ValueError, TypeError, OverflowError) as error:
            raise ProviderError("语义服务连接或响应无效，未采用部分结果") from error
        finally:
            self.db.settle_cost(billing, cost, usage)
            self.spent += cost

    def embed(self, texts):
        """批次按 v4 通用兼容接口最多十条，返回顺序由 index 严格恢复。"""
        if not isinstance(texts, list) or not 1 <= len(texts) <= 10 or any(not isinstance(text, str) or not text.strip() or len(text.encode()) > 8000 for text in texts):
            raise ValueError("每批向量输入需为一至十条非空、最多8000字节原文")
        s = self.settings
        base = s.embedding_api_base_url or s.api_base_url
        key = service_key(s, base, s.embedding_api_key)
        payload = {"model": s.embedding_model, "input": texts, "dimensions": s.embedding_dimensions, "encoding_format": "float"}
        result = self.request("embedding", base.rstrip("/")+"/embeddings", key, payload, s.embedding_input_per_million, len(encode(payload).encode())+256)
        data = result.get("data")
        if not isinstance(data, list) or len(data) != len(texts):
            raise ProviderError("向量服务返回缺失或多余条目")
        ordered = {}
        for item in data:
            index = item.get("index") if isinstance(item, dict) else None
            if isinstance(index, bool) or not isinstance(index, int) or index not in range(len(texts)) or index in ordered:
                raise ProviderError("向量服务返回无效输入索引")
            ordered[index] = unit_vector(item.get("embedding"), s.embedding_dimensions)
        return [ordered[index] for index in range(len(texts))]

    def rerank(self, query, documents, top_n):
        """只对过滤后的候选排序，严格校验原索引与有限分数，不允许模型补造出处。"""
        if (not isinstance(query, str) or not query.strip() or len(query) > 200 or not isinstance(documents, list)
                or not 1 <= len(documents) <= 40 or isinstance(top_n, bool) or not isinstance(top_n, int)
                or not 1 <= top_n <= len(documents)
                or any(not isinstance(text, str) or not text.strip() or len(text.encode()) > 8000 for text in documents)):
            raise ValueError("重排候选需为一至四十条，并提供有效返回数量")
        s = self.settings
        key = service_key(s, s.rerank_api_url, s.rerank_api_key)
        payload = {"model": s.rerank_model, "input": {"query": query, "documents": documents},
                   "parameters": {"top_n": top_n, "return_documents": False}}
        bound = sum(len(text.encode()) for text in documents)+len(query.encode())*len(documents)+1024
        result = self.request("rerank", s.rerank_api_url, key, payload, s.rerank_input_per_million, bound)
        output = result.get("output")
        items = output.get("results") if isinstance(output, dict) else None
        if not isinstance(items, list) or len(items) != top_n:
            raise ProviderError("重排返回的候选数量不完整")
        ordered, seen = [], set()
        for item in items:
            index, score = (item.get("index"), item.get("relevance_score")) if isinstance(item, dict) else (None, None)
            if isinstance(index, bool) or not isinstance(index, int) or index not in range(len(documents)) or index in seen or isinstance(score, bool) or not isinstance(score, (float, int)) or not 0 <= score <= 1 or not math.isfinite(score):
                raise ProviderError("重排返回无效索引或分数")
            seen.add(index)
            ordered.append((index, float(score)))
        return sorted(ordered, key=lambda pair: (-pair[1], pair[0]))
