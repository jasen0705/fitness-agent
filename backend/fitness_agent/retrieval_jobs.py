"""用户显式启动的向量索引任务；断线不重复收费，重启后等待手动重试。"""
import json
import threading
from concurrent.futures import ThreadPoolExecutor

from fastapi import HTTPException

from .chat_threads import validate_thread
from .context_management import fingerprint
from .db import encode, now
from .retrieval_provider import RetrievalProvider
from .semantic_retrieval import (
    IndexRequest,
    RetrievalConsent,
    configuration_signature,
    consent_at,
    current_consent,
    eligible_snapshot,
    index_estimate,
    update_consent,
    vector_coverage,
)


class RetrievalJobs:
    """单线程分批索引，远程调用不占 SQLite 写锁；仅保存向量与来源版本。"""

    def __init__(self, db, settings, *, provider_factory=RetrievalProvider):
        """允许测试注入离线服务，但产品接口不能指定提供商实现。"""
        self.db, self.settings, self.provider_factory = db, settings, provider_factory
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="retrieval-index")
        self.pending, self.lock = set(), threading.Lock()

    def recover(self):
        """进程重启后保留已完成批次，未定收费按预留记账，不自动重发。"""
        with self.db.transaction() as conn:
            rows = conn.execute("SELECT id,data FROM entities WHERE kind='retrieval_jobs'").fetchall()
            for row in rows:
                job = json.loads(row["data"])
                if job["status"] not in {"queued", "running"}:
                    continue
                job.update(status="interrupted", error="服务重启中断，请手动重试；已保存向量可复用", updated_at=now())
                self.db.write(conn, "retrieval_jobs", row["id"], job)
                conn.execute("UPDATE costs SET spent=reserved,reserved=0,status='settled',usage=? "
                             "WHERE key LIKE ? AND status='reserved'",
                             (encode({"kind": "embedding", "estimated": True, "interrupted": True}), f"retrieval:{row['id']}:%"))

    def submit(self, identity):
        """同一进程去重任务，不把用户刷新当作新付费请求。"""
        with self.lock:
            if identity in self.pending:
                return
            self.pending.add(identity)
        self.executor.submit(self._run, identity)

    def _run(self, identity):
        """保留失败与已付费用，未知服务错误不能把密钥或原文写入任务响应。"""
        try:
            self.run(identity)
        except Exception:  # noqa: BLE001 -- 后台边界统一隐藏供应商原始异常
            with self.db.transaction() as conn:
                job = self.db.read(conn, "retrieval_jobs", identity)
                if job and job["status"] not in {"cancelled", "completed"}:
                    job.update(status="failed", error="索引未完成；请检查授权、配置与费用后手动重试。已完成批次保留。", updated_at=now())
                    self.db.write(conn, "retrieval_jobs", identity, job)
        finally:
            with self.lock:
                self.pending.discard(identity)

    def run(self, identity):
        """每个批次收费前、写入前重新核对授权、任务状态及完整合格语料。"""
        db, settings = self.db, self.settings
        job = db.get("retrieval_jobs", identity)
        if not job or job["status"] != "queued":
            return
        request = IndexRequest.model_validate(job["request"])
        body, args = request.context(), request.evidence
        consent = current_consent(db, settings)
        if not consent["remote_index"] or consent != job["consent"] or configuration_signature(settings) != job["configuration"]:
            raise ValueError("授权或服务配置已变化")
        provider = self.provider_factory(settings, db, run_id=identity, max_cost=request.max_cost)
        try:
            items, corpus, _ = eligible_snapshot(db, body, args)
            available = vector_coverage(db, provider, items)
            pending = {fingerprint(item["quote"]): item["quote"] for item in items if item["id"] not in available}
            entries = list(pending.items())
            db.update("retrieval_jobs", identity, status="running", total=len(items), indexed=len(available), updated_at=now())
            for offset in range(0, len(entries), 10):
                if not self.valid(identity, body, args, consent, corpus):
                    raise ValueError("任务、授权或来源变化")
                batch = entries[offset:offset+10]
                vectors = provider.embed([text for _, text in batch])
                # HTTP 之后先重新同步来源，再在同一写事务比较当前表；撤回时不落库结果。
                _, latest, _ = eligible_snapshot(db, body, args)
                with db.transaction() as conn:
                    if not self.valid_at(conn, identity, consent, corpus, latest, body, args):
                        raise ValueError("返回期间授权或来源变化")
                    for (content_hash, _), vector in zip(batch, vectors, strict=True):
                        conn.execute("INSERT OR REPLACE INTO retrieval_vectors VALUES(?,?,?)",
                                     (provider.embedding_signature, content_hash, encode(vector)))
                    batch_hashes = {content_hash for content_hash, _ in batch}
                    for item in items:
                        content_hash = fingerprint(item["quote"])
                        if content_hash in batch_hashes:
                            conn.execute("INSERT OR REPLACE INTO retrieval_vector_links VALUES(?,?,?,?)",
                                         (item["id"], provider.embedding_signature, content_hash, item["source_version"]))
                    current = db.read(conn, "retrieval_jobs", identity)
                    current.update(indexed=sum(item["id"] in available or fingerprint(item["quote"]) in {h for h, _ in entries[:offset+10]} for item in items),
                                   cost=provider.spent, calls=provider.calls, updated_at=now())
                    db.write(conn, "retrieval_jobs", identity, current)
            with db.transaction() as conn:
                if not self.valid_at(conn, identity, consent, corpus, corpus, body, args):
                    raise ValueError("完成前来源或授权变化")
                current = db.read(conn, "retrieval_jobs", identity)
                current.update(status="completed", indexed=len(items), cost=provider.spent, calls=provider.calls, updated_at=now())
                db.write(conn, "retrieval_jobs", identity, current)
        finally:
            # 已发请求即使随后撤回也不能宣称免费；实际或估算费用由客户端统一入账。
            with db.transaction() as conn:
                current = db.read(conn, "retrieval_jobs", identity)
                if current:
                    current.update(cost=provider.spent, calls=provider.calls, updated_at=now())
                    db.write(conn, "retrieval_jobs", identity, current)
            provider.close()

    def valid(self, identity, body, args, consent, corpus):
        """收费前的短事务快照检查，后续网络不占锁。"""
        _, latest, _ = eligible_snapshot(self.db, body, args)
        with self.db.connect() as conn:
            return self.valid_at(conn, identity, consent, corpus, latest, body, args)

    def valid_at(self, conn, identity, consent, corpus, latest, body, args):
        """再次同步并检查在同一事务中的真实来源摘要，不信任刚才的外部观测。"""
        from .semantic_retrieval import snapshot_at

        job = self.db.read(conn, "retrieval_jobs", identity)
        _, current, _ = snapshot_at(conn, body, args)
        return bool(job and job["status"] in {"queued", "running"} and latest == corpus == current
                    and consent_at(conn, self.db, self.settings) == consent)


def register_retrieval(app, db, settings, jobs, *, run_workers=True):
    """复用应用鉴权；Agent 工具没有修改授权、启动索引或取消任务的入口。"""

    @app.get("/api/retrieval/status")
    def status():
        """仅返回非秘密配置状态、用户授权和最近任务，不公开任何密钥。"""
        provider = jobs.provider_factory(settings, db)
        try:
            return {"consent": current_consent(db, settings), "embedding_configured": provider.configured("embedding"),
                    "rerank_configured": provider.configured("rerank"), "embedding_model": settings.embedding_model,
                    "rerank_model": settings.rerank_model, "dimensions": settings.embedding_dimensions,
                    "jobs": db.list("retrieval_jobs")[:20], "max_chunks": 5000}
        finally:
            provider.close()

    @app.put("/api/retrieval/consent")
    def consent(body: RetrievalConsent):
        """只有用户设置动作可授权远程处理，关闭会清理派生缓存。"""
        return update_consent(db, settings, body)

    def validate_scope(body):
        """界面范围必须指向真实存在的自有对话或训练。"""
        body.context()
        validate_thread(db, body.session_id, body.thread_id)
        if body.session_id and not db.get("sessions", body.session_id):
            raise HTTPException(404, "训练会话不存在")

    @app.post("/api/retrieval/estimate")
    def estimate(body: IndexRequest):
        """可在开通前预览候选数量和费用，不发送任何远程请求。"""
        validate_scope(body)
        return index_estimate(db, settings, body, provider_factory=jobs.provider_factory)

    @app.post("/api/retrieval/jobs")
    def start(body: IndexRequest):
        """幂等请求只创建一次，重试失败任务须显式用新编号。"""
        validate_scope(body)
        identity = fingerprint(["retrieval-index", body.request_id])
        request = body.model_dump(mode="json")
        previous = db.get("retrieval_jobs", identity)
        if previous:
            if previous["request"] != request:
                raise HTTPException(409, "请求编号已用于不同索引参数")
            return previous
        estimate = index_estimate(db, settings, body, provider_factory=jobs.provider_factory)
        with db.transaction() as conn:
            previous = db.read(conn, "retrieval_jobs", identity)
            if previous:
                if previous["request"] != request:
                    raise HTTPException(409, "请求编号已用于不同索引参数")
                return previous
            consent = consent_at(conn, db, settings)
            if not consent["remote_index"]:
                raise HTTPException(409, "请先在设置中主动开启远程索引")
            if not estimate["configured"] or estimate["estimated_max_cost"] is None:
                raise HTTPException(409, "向量服务尚未配置完整")
            if estimate["estimated_max_cost"] > body.max_cost:
                raise HTTPException(409, "本次费用上限小于保守估计，请缩小语料或调整费用上限")
            job = {"id": identity, "request": request, "consent": consent, "configuration": configuration_signature(settings),
                   "status": "queued", "total": estimate["total"], "indexed": estimate["indexed"],
                   "cost": 0, "calls": 0, "created_at": now(), "updated_at": now()}
            db.write(conn, "retrieval_jobs", identity, job)
        if run_workers:
            jobs.submit(identity)
        return job

    @app.post("/api/retrieval/jobs/{identity}/cancel")
    def cancel(identity: str):
        """取消阻止后续批次；正在发送的供应商请求无法撤回且可能已经收费。"""
        with db.transaction() as conn:
            job = db.read(conn, "retrieval_jobs", identity)
            if not job:
                raise HTTPException(404, "索引任务不存在")
            if job["status"] in {"queued", "running"}:
                job.update(status="cancelled", updated_at=now())
                db.write(conn, "retrieval_jobs", identity, job)
        return job
