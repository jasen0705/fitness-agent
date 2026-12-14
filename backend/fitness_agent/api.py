import hmac
import io
import secrets
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import PROJECT_ROOT, Settings
from .db import Database, now
from .domain import (
    draft_fields,
    make_plan,
    normalize_draft,
    persist_plan,
    require,
    require_active_plan,
    resolve_session_plan,
    training_setup,
    uid,
)
from .memory import (
    MemoryPlanningEdit,
    MemoryProposal,
    MemoryStatus,
    confirm_memory,
    list_memories,
    propose_memory,
    reject_memory,
    revoke_memory,
    set_memory_planning_use,
)
from .models import (
    CloneRequest,
    CompleteSession,
    Draft,
    ExerciseEdit,
    Profile,
    StartSession,
    SuggestionRequest,
    TrainingSet,
)
from .wiki import export_wiki

SESSION_COOKIE = '__Host-lianji-session'
PRIVATE_ENTRY_PAGE = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>打开练记</title><body><p id="status">正在打开你的训练空间…</p>
<script>
(async()=>{
  const key=new URLSearchParams(location.hash.slice(1)).get('enter');
  history.replaceState(null,'',location.pathname);
  if(!key){document.getElementById('status').textContent='请打开完整的私密链接。';return;}
  try{
    const response=await fetch('/api/auth/session',{method:'POST',headers:{'X-Private-Entry':key}});
    if(!response.ok)throw new Error();
    sessionStorage.removeItem('fitness-agent-access-token');
    location.replace('/');
  }catch{document.getElementById('status').textContent='暂时无法打开，请重新打开你的私密链接。';}
})();
</script></body></html>"""


def private_entry_token(access_token):
    """为私密入口派生独立凭据，不把服务端原访问密钥放进链接或 Cookie。"""
    return hmac.new(access_token.encode(), b'lianji-private-entry-v1', sha256).hexdigest()


def get_access_token(settings):
    """获取或生成个人访问令牌。"""
    if settings.access_token:
        return settings.access_token
    path = settings.data_dir / "access-token"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        try:
            with path.open("x", encoding="utf-8") as file:
                file.write(secrets.token_urlsafe(32))
        except FileExistsError:
            pass
    return path.read_text(encoding="utf-8").strip()


def public_source(source):
    """只返回来源记录中允许对外公开的字段。"""
    allowed = {"id", "kind", "url", "title", "duration_seconds", "has_audio", "sha256", "part", "created_at", "transcript"}
    return {k: v for k, v in source.items() if k in allowed}


class UploadLimitMiddleware:
    """在 multipart 解析之前统计传入字节数，防止无限文件被写入缓存。"""
    def __init__(self, app, limit):
        """保存应用实例与上传字节上限。"""
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        """校验并限制上传请求的字节数后继续处理。"""
        if scope["type"] != "http" or scope["path"] not in {"/api/personal-intakes", "/api/chat/attachments"}:
            return await self.app(scope, receive, send)
        limit, limit_message = self.limit, "视频超过上传上限"
        if scope["path"] in {"/api/personal-intakes", "/api/chat/attachments"}:
            from .personal_intakes import MAX_BYTES

            limit, limit_message = min(limit, MAX_BYTES + 1024**2), "图片或语音超过上传上限"
        headers = dict(scope.get("headers", []))
        try:
            length = int(headers.get(b"content-length", b"0"))
        except ValueError:
            return await JSONResponse({"detail": "上传大小无效"}, status_code=400)(scope, receive, send)
        if length > limit:
            return await JSONResponse({"detail": limit_message}, status_code=413)(scope, receive, send)
        received = 0

        async def bounded_receive():
            """逐块接收请求体并在超限时中止上传。"""
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise StarletteHTTPException(413, limit_message)
            return message

        return await self.app(scope, bounded_receive, send)


def create_app(settings: Settings | None = None, *, run_workers=True, frontend_dir: Path | None = None,
               require_access_code=True, observation_environment='local'):
    """构建应用，默认校验访问码；仅本机调试启动器显式关闭登录门禁。"""
    settings = settings or Settings()
    if (settings.data_dir / '.restore-incomplete').exists():
        raise ValueError('数据恢复尚未完成，禁止启动；请保留备份并改用新目录恢复')
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(settings.db_path, settings.monthly_budget, settings.warning_budget)
    access_token = get_access_token(settings) if require_access_code else None
    entry_token = private_entry_token(access_token or '')
    from .retrieval_jobs import RetrievalJobs, register_retrieval

    retrieval_jobs = RetrievalJobs(db, settings)

    @asynccontextmanager
    async def lifespan(app):
        """恢复检索状态，独立业务评审随服务启动和停机。"""
        retrieval_jobs.recover()
        if business_reviews:
            business_reviews.start()
        try:
            yield
        finally:
            if business_reviews:
                business_reviews.close()
            retrieval_jobs.executor.shutdown(wait=False, cancel_futures=True)

    app = FastAPI(title="练记 · 健身对话 Agent", version="0.2.0", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(UploadLimitMiddleware, limit=settings.max_upload_bytes + 1024 * 1024)
    app.state.db, app.state.settings = db, settings
    app.state.retrieval_jobs = retrieval_jobs
    register_retrieval(app, db, settings, retrieval_jobs, run_workers=run_workers)
    from .conversation import register_conversation
    from .external_records import register_external_records
    from .food_catalog import register_food_catalog
    from .longitudinal_context import register_longitudinal_context
    from .nutrition_planning import register_nutrition
    from .personal_intakes import register_personal_intakes
    from .personal_records import register_personal_records
    from .personal_training import register_personal_training
    from .reference_data import register_reference
    from .training_analytics import register_training_analytics
    from .training_board import register_training_board
    from .training_calendar import register_training_calendar
    from .training_programs import register_training_programs
    from .training_progression import register_training_progression
    from .training_records import register_records
    from .training_sheets import register_sheets
    from .xunji_templates import register_xunji_templates
    register_sheets(app, db)
    register_records(app, db)
    register_training_analytics(app, db)
    register_training_board(app, db)
    register_training_calendar(app, db)
    register_training_programs(app, db)
    register_longitudinal_context(app, db)
    register_training_progression(app, db)
    register_personal_training(app, db)
    register_external_records(app, db)
    register_xunji_templates(app, db)
    from .business_review import BusinessReviewWorker
    from .observability import ObservationStore, code_version, register_observability

    business_reviews = BusinessReviewWorker(db, settings) if run_workers and settings.business_review_enabled else None
    observation_store = ObservationStore(db, business_review_enabled=business_reviews is not None)
    register_observability(app, observation_store)
    register_conversation(app, db, settings, observation_store, code_version(), observation_environment)
    register_reference(app, db)
    register_personal_records(app, db)
    register_food_catalog(app)
    register_nutrition(app, db)
    register_personal_intakes(app, db, settings, run_workers=run_workers)
    from .engineering import register_engineering
    register_engineering(app, db, settings)
    from .knowledge import register_knowledge
    register_knowledge(app, db)
    from .daily_sync import register_daily_sync
    register_daily_sync(app, db, settings)

    @app.middleware("http")
    async def authenticate(request: Request, call_next):
        """按实例开关校验访问码，免码调试仍检查请求来源并设置响应头。"""
        if request.url.path.startswith("/api/"):
            provided = request.headers.get("X-Access-Token", "")
            if request.url.path.startswith("/api/media/"):
                provided = provided or request.query_params.get("token", "")
            expected = access_token
            if request.method == 'POST' and request.url.path == '/api/auth/session':
                provided, expected = request.headers.get('X-Private-Entry', ''), entry_token
            elif not provided:
                provided, expected = request.cookies.get(SESSION_COOKIE, ''), entry_token
            public_entry = request.method == 'GET' and request.url.path == '/api/auth/entry'
            if require_access_code and not public_entry and (not provided or not secrets.compare_digest(
                    provided.encode(), expected.encode())):
                return JSONResponse({"detail": "请通过你的私密入口打开练记"}, status_code=401)
            # Cookie 与兼容访问头共用来源约束，不为个人健康数据开放任意跨域。
            origin = request.headers.get("origin")
            if origin:
                from urllib.parse import urlparse
                # Vite's loopback-only proxy preserves origin during development.
                if (urlparse(origin).netloc != request.headers.get("host")
                        and origin not in settings.allowed_origins
                        and origin not in ("http://127.0.0.1:5173", "http://localhost:5173")):
                    return JSONResponse({"detail": "不允许跨站请求"}, status_code=403)
        response = await call_next(request)
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get('/api/auth/entry')
    def private_entry():
        """公开的无数据引导页；走 API 路径避开旧 PWA 缓存，凭据仅由浏览器片段提交。"""
        return HTMLResponse(PRIVATE_ENTRY_PAGE)

    @app.post('/api/auth/session')
    def remember_device():
        """私密链接通过统一鉴权后，用仅 HTTPS 发送的 HttpOnly Cookie 记住设备。"""
        response = JSONResponse({'ok': True})
        response.set_cookie(SESSION_COOKIE, entry_token, max_age=180 * 24 * 60 * 60,
                            secure=True, httponly=True, samesite='strict', path='/')
        return response

    @app.delete('/api/auth/session')
    def forget_device():
        """退出仅清除此设备的登录 Cookie，保留训练历史和浏览器草稿。"""
        response = JSONResponse({'ok': True})
        response.delete_cookie(SESSION_COOKIE, path='/', secure=True, httponly=True, samesite='strict')
        return response

    @app.get("/api/status")
    def status():
        """返回服务配置与预算状态。"""
        return {"workspace_id": sha256((access_token or '').encode()).hexdigest(),
                "configured": settings.is_configured, "missing_config": settings.missing_config,
                "chat_configured": not settings.chat_missing_config, "chat_missing_config": settings.chat_missing_config,
                "chat_coach_backend": settings.chat_coach_backend,
                "budget": db.budget_summary(), "models": {"vision": settings.vision_model, "asr": settings.asr_model,
                                                         "chat": settings.chat_model or settings.vision_model},
                "limits": {"seconds": settings.max_video_seconds, "bytes": settings.max_upload_bytes},
                "execution_mode": getattr(app.state, 'execution_mode', 'real_execution'),
                'decision': {'provider': settings.decision_provider,
                    'model': settings.laya_model if settings.decision_provider == 'laya' else settings.jev_model,
                    'enabled': settings.chat_decision_enabled, 'query_review': settings.chat_query_review,
                    'configuration_message': settings.jev_review_message if settings.decision_provider == 'jev' else '本地Laya；运行可用性以实际调用为准'},
                "demo_tasks": getattr(app.state, 'demo_tasks', [])}

    @app.get("/api/usage")
    def usage():
        """返回预算汇总与调用费用历史。"""
        return {"budget": db.budget_summary(), "calls": db.cost_history()}

    @app.get("/api/jobs")
    def jobs():
        """返回全部任务列表。"""
        return db.list("jobs")

    @app.get("/api/jobs/{job_id}")
    def job_detail(job_id: str):
        """返回指定任务的详情。"""
        return {**require(db, "jobs", job_id),
                "jev_review_available": settings.jev_review_enabled and not settings.jev_missing_config,
                "jev_review_message": settings.jev_review_message,
                "jev_review_max_cost": settings.jev_review_max_cost}

    @app.api_route("/api/imports/{path:path}", methods=["GET", "POST"])
    @app.post("/api/jobs/{job_id}/retry")
    @app.post("/api/jobs/{job_id}/reorganize")
    @app.get("/api/jobs/{job_id}/reorganize/estimate")
    def video_analysis_removed():
        """旧客户端明确收到下线状态，不解析上传、不联网、不创建或恢复视频任务。"""
        raise HTTPException(410, "视频分析功能已移除，请使用 Agent 对话；已有资料仍可引用")

    @app.put("/api/jobs/{job_id}/draft")
    def edit_draft(job_id: str, body: Draft):
        """保存用户在核对阶段编辑后的草稿。"""
        job = require(db, "jobs", job_id)
        if job["status"] != "review":
            raise HTTPException(409, "任务尚未进入核对阶段，或已经保存")
        source = require(db, "sources", job["source_id"])
        draft = normalize_draft(body, db, source, job["draft"], user_edit=True)
        return db.update("jobs", job_id, draft=draft)

    @app.post("/api/jobs/{job_id}/semantic-review")
    def semantic_review(job_id: str, body: Draft):
        """对当前编辑稿重新分流；网络请求不占写锁，并发编辑时不覆盖新版本。"""
        from .jev_review import JevReviewer
        from .video_agents import evidence_catalog

        if not settings.jev_review_enabled or settings.jev_missing_config:
            raise HTTPException(409, settings.jev_review_message)
        job = require(db, "jobs", job_id)
        if job["status"] != "review" or not job.get("draft"):
            raise HTTPException(409, "只能核对待审核的草稿")
        source = require(db, "sources", job["source_id"])
        draft = normalize_draft(body, db, source, job["draft"], user_edit=True)
        catalog = job.get("evidence_catalog") or evidence_catalog([], source.get("transcript", []), {})
        result = JevReviewer(settings, db).review(draft, catalog, source["id"])
        with db.transaction() as conn:
            current = db.read(conn, "jobs", job_id)
            if current is None or current["status"] != "review" or current.get("draft") != job["draft"]:
                raise HTTPException(409, "草稿已在其他页面变更，请刷新后重试")
            current["draft"] = result
            db.write(conn, "jobs", job_id, current)
        return current

    @app.post("/api/jobs/{job_id}/save")
    def save_draft(job_id: str):
        """将已核对的草稿持久化为训练计划。"""
        with db.transaction() as conn:
            current = db.read(conn, "jobs", job_id)
            if current is None:
                raise HTTPException(404, "记录不存在")
            if current.get("plan_id"):
                return require_active_plan(db, current["plan_id"], conn)
            if current["status"] != "review" or not current.get("draft"):
                raise HTTPException(409, "请先完成视频分析与草稿核对")
            draft = normalize_draft(current["draft"], db, require(db, "sources", current["source_id"]))
            if not draft["items"]:
                raise HTTPException(422, "没有可保存的训练动作，请补充核对结果")
            def pending(value):
                """递归检查证据待确认项，包括总览与隐藏的强度证据。"""
                if isinstance(value, dict):
                    return bool(value.get("needs_review")) or any(pending(v) for v in value.values())
                return isinstance(value, list) and any(pending(v) for v in value)
            if pending(draft):
                raise HTTPException(422, "仍有待确认项，请回看证据并完成核对后保存")
            plan = persist_plan(conn, db, make_plan(draft, "original", current["source_id"]))
            current.update(status="completed", stage="completed", plan_id=plan["id"])
            db.write(conn, "jobs", job_id, current)
        return plan

    @app.get("/api/sources/{source_id}")
    def get_source(source_id: str):
        """返回来源的公开字段信息。"""
        return public_source(require(db, "sources", source_id))

    @app.get("/api/sources/{source_id}/analysis")
    def source_analysis(source_id: str):
        """返回来源的转写、抽帧与大纲分析结果。"""
        source = require(db, "sources", source_id)
        transcript = [{key: row.get(key) for key in ("text", "start_seconds", "end_seconds")}
                      for row in source.get("transcript", [])]
        frames = [{"timestamp": frame["timestamp"], "url": f"/api/media/{source_id}/frames/{index}",
                   "region": frame.get("region")}
                  for index, frame in enumerate(source.get("frames", []))]
        return {"transcript": transcript, "frames": frames, "outline": source.get("outline", {})}

    @app.get("/api/media/{source_id}/frames/{index}")
    def get_frame(source_id: str, index: int):
        """返回指定来源的关键帧图片。"""
        source = require(db, "sources", source_id)
        frames = source.get("frames", [])
        if index < 0 or index >= len(frames):
            raise HTTPException(404, "关键帧不存在")
        path = Path(frames[index].get("path", ""))
        if (not path.is_file() or not path.resolve().is_relative_to(settings.data_dir.resolve())
                or path.suffix.lower() not in (".jpg", ".jpeg", ".png")):
            raise HTTPException(404, "关键帧尚未就绪")
        return FileResponse(path, media_type="image/png" if path.suffix.lower() == ".png" else "image/jpeg")

    @app.get("/api/media/{source_id}")
    def get_media(source_id: str):
        """返回来源对应的视频文件。"""
        source = require(db, "sources", source_id)
        path = Path(source.get("media_path") or source.get("original_path") or "")
        root = settings.data_dir.resolve()
        if not path.is_file() or not path.resolve().is_relative_to(root):
            raise HTTPException(404, "视频尚未就绪，请等待处理或补充本地文件")
        return FileResponse(path, media_type="video/mp4" if path.suffix.lower() == ".mp4" else "video/quicktime")

    @app.get("/api/plans")
    def plans(deleted: bool = False):
        """按删除状态过滤并返回训练计划列表。"""
        return [plan for plan in db.list("plans") if bool(plan.get("deleted_at")) == deleted]

    @app.get("/api/plans/{plan_id}")
    def get_plan(plan_id: str):
        """返回指定训练计划。"""
        return require_active_plan(db, plan_id)

    @app.delete("/api/plans/{plan_id}")
    def delete_plan(plan_id: str):
        """软删除指定的训练计划。"""
        with db.transaction() as conn:
            plan = db.read(conn, "plans", plan_id)
            if plan is None:
                raise HTTPException(404, "训练计划不存在")
            if not plan.get("deleted_at"):
                plan.update(deleted_at=now(), updated_at=now())
                db.write(conn, "plans", plan_id, plan)
            return {"id": plan_id, "deleted_at": plan["deleted_at"]}

    @app.post("/api/plans/{plan_id}/restore")
    def restore_plan(plan_id: str):
        """恢复已删除的训练计划。"""
        with db.transaction() as conn:
            plan = db.read(conn, "plans", plan_id)
            if plan is None:
                raise HTTPException(404, "训练计划不存在")
            if plan.get("deleted_at"):
                plan.update(deleted_at=None, updated_at=now())
                db.write(conn, "plans", plan_id, plan)
            return plan

    @app.get("/api/plans/{plan_id}/training-setup")
    def get_training_setup(plan_id: str):
        """返回训练计划的动作与预设配置。"""
        return training_setup(require_active_plan(db, plan_id), db)

    @app.post("/api/plans")
    def create_plan(body: Draft):
        """创建新的个人训练计划。"""
        data = normalize_draft(body, db, user_edit=True)
        with db.transaction() as conn:
            return persist_plan(conn, db, make_plan(data, "personal"))

    @app.put("/api/plans/{plan_id}")
    def edit_plan(plan_id: str, body: Draft):
        """编辑个人训练计划的内容。"""
        with db.transaction() as conn:
            plan = require_active_plan(db, plan_id, conn)
            if plan["kind"] != "personal":
                raise HTTPException(409, "博主原计划保持不变，请先复制为个人方案")
            data = normalize_draft(body, db, original=plan, user_edit=True)
            plan.update(data, updated_at=now())
            return persist_plan(conn, db, plan)

    @app.post("/api/plans/{plan_id}/clone")
    def clone_plan(plan_id: str, body: CloneRequest):
        """复制现有计划为个人版本。"""
        with db.transaction() as conn:
            original = require_active_plan(db, plan_id, conn)
            data = draft_fields(original)
            data["title"] = body.title or original["title"] + " · 我的版本"
            result = make_plan(data, "personal", original.get("source_id"), original["id"])
            db.write(conn, "plans", result["id"], result)
            return result

    @app.post("/api/plans/{plan_id}/suggestions")
    def suggest(plan_id: str, body: SuggestionRequest):
        """基于计划生成模型调整建议。"""
        plan = require_active_plan(db, plan_id)
        if not settings.is_configured:
            raise HTTPException(409, "请先在电脑配置模型密钥与价格，再重启服务")
        from .pipeline import suggest_plan
        try:
            proposal = suggest_plan(plan, db.get("profile", "me") or Profile().model_dump(),
                                    db.list("exercises"), body.request, db, settings)
        except (ValueError, RuntimeError) as error:
            raise HTTPException(422, str(error)) from None
        except Exception:  # noqa: BLE001 -- sanitize the remote provider's error at the API boundary
            raise HTTPException(502, "模型建议生成失败，原计划未修改；请检查配置后重试") from None
        Draft.model_validate(draft_fields(proposal))
        proposal.update(id=uid(), plan_id=plan_id, request=body.request, created_at=now())
        with db.transaction() as conn:
            require_active_plan(db, plan_id, conn)
            db.write(conn, "suggestions", proposal["id"], proposal)
        return proposal

    @app.get("/api/suggestions/{suggestion_id}")
    def get_suggestion(suggestion_id: str):
        """返回指定的模型调整建议。"""
        return require(db, "suggestions", suggestion_id)

    @app.post("/api/suggestions/{suggestion_id}/adopt")
    def adopt(suggestion_id: str):
        """采纳建议并生成新的个人计划。"""
        with db.transaction() as conn:
            current = db.read(conn, "suggestions", suggestion_id)
            if current is None:
                raise HTTPException(404, "记录不存在")
            if current.get("adopted_plan_id"):
                return require_active_plan(db, current["adopted_plan_id"], conn)
            if current.get("missing_information"):
                raise HTTPException(409, "建议还有待确认的信息，请补充资料后重新生成")
            original = require_active_plan(db, current["plan_id"], conn)
            draft = normalize_draft(draft_fields(current), db)
            if not draft["items"]:
                raise HTTPException(422, "建议没有可执行动作")
            plan = persist_plan(conn, db, make_plan(draft, "personal", original.get("source_id"), original["id"]))
            current["adopted_plan_id"] = plan["id"]
            db.write(conn, "suggestions", suggestion_id, current)
        return plan

    @app.get("/api/exercises")
    def exercises(q: str = ""):
        """按关键字搜索动作库。"""
        data = db.list("exercises")
        query = q.strip().casefold()
        return [ex for ex in data if not query or query in " ".join(
            [ex["name"], ex.get("variant", ""), ex.get("equipment", ""), *ex.get("aliases", [])]).casefold()]

    @app.put("/api/exercises/{exercise_id}")
    def edit_exercise(exercise_id: str, body: ExerciseEdit):
        """编辑动作库中的动作信息。"""
        exercise = require(db, "exercises", exercise_id)
        values = body.model_dump()
        if body.name != exercise["name"]:
            # Labels may change, while saved plans and historical snapshots keep their wording.
            values["aliases"] = list(dict.fromkeys([*body.aliases, exercise["name"]]))
        return db.update("exercises", exercise_id, **values, updated_at=now())

    @app.get("/api/profile")
    def profile():
        """返回当前用户资料。"""
        return db.get("profile", "me") or Profile().model_dump()

    @app.put("/api/profile")
    def edit_profile(body: Profile):
        """保存当前用户资料。"""
        return db.put("profile", "me", body.model_dump())

    @app.get("/api/memories")
    def memories(status: MemoryStatus | None = None):
        """管理页列出原话记忆及其当前状态，不调用模型。"""
        return list_memories(db, status)

    @app.post("/api/memories")
    def create_memory(body: MemoryProposal):
        """用户手动输入原话仍先建立候选；当次范围需由对话绑定真实上下文。"""
        from .conversation import Message

        if body.scope == "session":
            raise HTTPException(422, "当次记忆请在对应主题或训练对话中提出")
        request_id = "manual-memory-" + uid()
        message = Message(text=body.content, request_id=request_id)
        return propose_memory(db, message, body.model_dump(mode="json"), request_id)

    @app.post("/api/memories/{memory_id}/confirm")
    def accept_memory(memory_id: str):
        """用户确认后激活记忆，替换旧记忆在同一事务内完成。"""
        return confirm_memory(db, memory_id)

    @app.put("/api/memories/{memory_id}/planning-use")
    def edit_memory_planning_use(memory_id: str, body: MemoryPlanningEdit):
        """本人明确选择参与安排核对或仅供检索；Agent 没有此写工具。"""
        return set_memory_planning_use(db, memory_id, body)

    @app.post("/api/memories/{memory_id}/reject")
    def decline_memory(memory_id: str):
        """用户拒绝候选并保留来源，不修改已确认偏好。"""
        return reject_memory(db, memory_id)

    @app.post("/api/memories/{memory_id}/revoke")
    def remove_memory(memory_id: str):
        """用户撤销已确认记忆，后续模型上下文不再引用。"""
        return revoke_memory(db, memory_id)

    @app.get("/api/sessions")
    def sessions(deleted: bool = False):
        """记录与回收区分开列出，已删除训练不作为进行中或历史表现。"""
        return [session for session in db.list("sessions") if bool(session.get("deleted_at")) == deleted]

    @app.post("/api/sessions")
    def start_session(body: StartSession):
        """仅兼容已存在旧会话的重试；新训练必须经过训练单就绪检查。"""
        request = body.model_dump(exclude={"idempotency_key"})
        for entry in request["setup"]:
            if not entry.get("prescription"):
                entry.pop("prescription", None)
            if not entry.get("set_targets"):
                entry.pop("set_targets", None)
        request["setup"].sort(key=lambda entry: entry["item_id"])
        with db.transaction() as conn:
            existing = db.read(conn, "session_keys", body.idempotency_key)
            if existing:
                previous_request = existing.get("request") or {
                    "plan_id": existing["plan_id"], "choices": {}, "setup": []}
                if previous_request != request:
                    raise HTTPException(409, "此提交编号已用于不同的训练或预设")
                previous = db.read(conn, "sessions", existing["id"])
                if previous.get("deleted_at"):
                    raise HTTPException(409, "原训练记录已删除，请先恢复或重新准备训练")
                return previous
            plan = require_active_plan(db, body.plan_id, conn)
            snapshot = resolve_session_plan(plan, body.choices)
            selected_ids = {item["id"] for item in snapshot["items"]}
            setup_ids = [entry.item_id for entry in body.setup]
            if "setup" in body.model_fields_set and (
                len(setup_ids) != len(set(setup_ids)) or set(setup_ids) != selected_ids
            ):
                raise HTTPException(422, "请为本次选择的每个动作设置预设，不要包含未选择的动作")
            raise HTTPException(409, "请打开训练单，补齐参数并确认就绪后开始训练")

    def session_sets(session_id):
        """按动作和组次顺序返回会话的训练记录。"""
        return sorted([row for row in db.list("sets") if row["session_id"] == session_id],
                      key=lambda row: (row["item_id"], row["set_index"]))

    @app.get("/api/sessions/{session_id}")
    def session_detail(session_id: str):
        """返回会话详情及上次未删除记录；缺少方案归属的旧行不参与匹配。"""
        session = require(db, "sessions", session_id)
        plan = require(db, "session_plans", session_id)
        candidates = [s for s in db.list("sessions") if s.get("plan_id") == session["plan_id"] and not s.get("deleted_at")
                      and s["id"] != session_id and s["status"] == "completed" and s["created_at"] < session["created_at"]]
        previous = max(candidates, key=lambda x: x["created_at"]) if candidates else None
        return {"session": session, "plan": plan, "sets": session_sets(session_id),
                "previous_sets": session_sets(previous["id"]) if previous else [],
                "deleted_sets": [row for row in db.list("deleted_sets") if row["session_id"] == session_id]}

    @app.put("/api/sessions/{session_id}/sets/{key}")
    def save_set(session_id: str, key: str, body: TrainingSet):
        """保存单组实际表现，并从会话预设附上热身、正式或递减段的类别。"""
        if not 1 <= len(key) <= 128:
            raise HTTPException(422, "提交编号格式无效")
        require(db, "sessions", session_id)
        plan = require(db, "session_plans", session_id)
        if body.item_id not in {i["id"] for i in plan["items"]}:
            raise HTTPException(422, "动作不属于本次训练")
        row_id = f"{session_id}:{body.item_id}:{body.set_index}"
        with db.transaction() as conn:
            current = db.read(conn, "sessions", session_id)
            if current.get("deleted_at"):
                raise HTTPException(409, "训练记录已删除，请先恢复")
            if current.get("sheet_id"):
                raise HTTPException(409, "新训练请通过实际组提案及采用接口记组，可由界面或Agent完成")
            key_id = f"{session_id}:{key}"
            previous_key = db.read(conn, "set_keys", key_id)
            if previous_key and previous_key["row_id"] != row_id:
                raise HTTPException(409, "此提交编号已用于其他组")
            old = db.read(conn, "sets", row_id)
            if not old and db.read(conn, "deleted_sets", row_id):
                raise HTTPException(409, "这一组已删除，请先恢复后再修改")
            if current["status"] == "completed":
                if old and all(old.get(k) == v for k, v in body.model_dump().items()):
                    return old
                raise HTTPException(409, "训练已结束，不能继续修改记录")
            row = {"id": row_id, "session_id": session_id, **body.model_dump(),
                   "created_at": old["created_at"] if old else now(), "updated_at": now()}
            preset = next((entry for entry in current.get("setup", []) if entry["item_id"] == body.item_id), {})
            targets = preset.get("set_targets", [])
            if targets and body.set_index > len(targets):
                raise HTTPException(422, "组序号超出本次逐组预设")
            target = targets[body.set_index - 1] if targets else {}
            row.update(kind=target.get("kind", "working"), drop_parent=target.get("drop_parent"))
            db.write(conn, "sets", row_id, row)
            db.write(conn, "set_keys", key_id, {"row_id": row_id})
        return row

    @app.post("/api/sessions/{session_id}/complete")
    def complete(session_id: str, body: CompleteSession):
        """结束训练会话并保存反馈。"""
        require(db, "sessions", session_id)
        with db.transaction() as conn:
            session = db.read(conn, "sessions", session_id)
            if session.get("deleted_at"):
                raise HTTPException(409, "训练记录已删除，请先恢复")
            if session["status"] == "completed":
                return session
            session.update(status="completed", completed_at=now(), feedback=body.feedback)
            db.write(conn, "sessions", session_id, session)
            if session.get("sheet_id"):
                sheet = db.read(conn, "sheets", session["sheet_id"])
                sheet["status"] = "completed"
                db.write(conn, "sheets", sheet["id"], sheet)
            return session

    @app.get("/api/export/wiki")
    def wiki_export():
        """导出训练 Wiki 为压缩包下载。"""
        return StreamingResponse(io.BytesIO(export_wiki(db)), media_type="application/zip",
                                 headers={"Content-Disposition": 'attachment; filename="fitness-wiki.zip"'})

    @app.get('/healthz')
    def health():
        """平台健康检查仅返回存活状态，先于前端回退注册，不公开业务资料。"""
        return {'status': 'ok'}

    dist = frontend_dir or PROJECT_ROOT / "frontend" / "dist"
    static = StaticFiles(directory=dist, check_dir=False)
    if dist.is_dir():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

    @app.get("/{path:path}")
    async def frontend(path: str, request: Request):
        """直接提供 PWA 安装与更新文件，页面导航使用单页应用入口。"""
        if path.startswith("api/"):
            raise HTTPException(404, "接口不存在")
        if not (dist / "index.html").is_file():
            return JSONResponse({"detail": "请运行 scripts/setup.ps1 构建前端"}, status_code=503)
        if path == "manifest.webmanifest" or path.endswith((".png", ".js")):
            return await static.get_response(path, request.scope)
        return FileResponse(dist / "index.html", headers={"Cache-Control": "no-cache"})

    from .system_actions import bind_system_actions
    bind_system_actions(app, db)
    if settings.allowed_origins:
        # 置于鉴权外层处理 OPTIONS；真实业务请求仍必须通过原访问码和来源检查。
        app.add_middleware(CORSMiddleware, allow_origins=settings.allowed_origins,
                           allow_methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE'],
                           allow_headers=['Content-Type', 'X-Access-Token'], allow_credentials=False)
    return app
