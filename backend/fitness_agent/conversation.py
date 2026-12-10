"""开放式协作对话入口；确认按钮与 Agent 工具权限隔离。"""
import asyncio
import json
import re
from contextlib import suppress
from copy import deepcopy
from threading import Lock
from time import perf_counter
from typing import Literal

import httpx
from fastapi import BackgroundTasks, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import Field, model_validator
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from .agent_runtime import RUNTIME_VERSION
from .agents import FitnessAgent
from .chat_attachments import (
    MAX_CHAT_IMAGES,
    AttachmentReference,
    attachment_messages,
    configuration_version,
    observe_attachment,
    public_attachment,
    register_attachments,
    validate_send,
)
from .chat_provider import ChatProvider
from .chat_threads import context_key, fallback_title, finish_title, register_threads, validate_thread
from .db import now
from .domain import next_training_index, require, uid
from .models import StrictModel, TrainingSet
from .observability import RunObservation, active_run, error_code, span
from .training_adjustments import confirm_update, proposal_status
from .training_sheets import Revision, SetProposal, session_context


class Message(StrictModel):
    """对话请求的幂等编号可避免网络重试重复付费或重复生成草稿。"""
    text: str = Field(min_length=1, max_length=2000)
    request_id: str = Field(min_length=8, max_length=128)
    session_id: str | None = None
    thread_id: str | None = Field(default=None, min_length=1, max_length=128)
    attachment_id: str | None = Field(default=None, min_length=1, max_length=128)
    attachment_quote_id: str | None = Field(default=None, min_length=1, max_length=128)
    attachments: list[AttachmentReference] = Field(default_factory=list, max_length=MAX_CHAT_IMAGES)

    @model_validator(mode="after")
    def separate_contexts(self):
        """普通对话主题与训练会话不能混用，防止跨上下文读取或记组。"""
        if self.session_id and self.thread_id:
            raise ValueError("训练会话和普通对话不能同时指定")
        if self.attachments:
            if self.attachment_id or self.attachment_quote_id:
                raise ValueError('单附件字段与多图引用不能混用')
            if len({ref.attachment_id for ref in self.attachments}) != len(self.attachments):
                raise ValueError('同一附件不能重复发送')
            self.attachment_id = self.attachments[0].attachment_id
            self.attachment_quote_id = self.attachments[0].attachment_quote_id
        if self.attachment_quote_id and not self.attachment_id:
            raise ValueError('报价必须绑定附件')
        return self


class ReplacementProposal(Revision):
    """现场换平替只补充本次重量、次数和组数，仍需确认后执行。"""
    request_id: str = Field(min_length=8, max_length=128)
    replacement_id: str
    weight_kg: float = Field(ge=0, le=1000)
    reps: int = Field(ge=1, le=10000)
    sets: int = Field(ge=1, le=100)


class NavigationProposal(Revision):
    """无需模型的下一动作与跳过按钮，同样先建议再确认。"""
    request_id: str = Field(min_length=8, max_length=128)
    adjustment: Literal["next", "skip"]


def replacement_options(db, context):
    """从冻结的原训练单取同一槽位平替，连续替换也保持原槽位关系。"""
    sheet = require(db, "sheets", context["session"]["sheet_id"])
    current_id = context["item"].get("original_item_id", context["item"]["id"])
    current = next(i for i in sheet["plan"]["items"] if i["id"] == current_id)
    slot = current.get("alternative_to") or current["id"]
    options = [i for i in sheet["plan"]["items"] if (i["id"] == slot or i.get("alternative_to") == slot) and i["id"] != current_id]
    return sheet, options


def replacement_payload(context, replacement, weight, reps, sets):
    """确认卡包含平替身份和完整本次参数，不能把原动作重量猜成新动作重量。"""
    return {"item_id": context["item"]["id"], "replacement_id": replacement["id"],
            "replacement_name": replacement["name"] + " " + replacement.get("variant", ""),
            "weight_kg": weight, "reps": reps, "sets": sets}


def resolve_exercise(db, name, variant=""):
    """结合 Wiki 别名与历史快照查动作，保留名称、变式、器械三个维度。"""
    candidates = {}
    items = db.list("exercises") + [item for plan in db.list("session_plans") for item in plan["items"]]
    for item in items:
        labels = [item["name"], *item.get("aliases", [])]
        if name and not any(name.casefold() in label.casefold() or label.casefold() in name.casefold() for label in labels):
            continue
        if variant and variant not in (item.get("variant", "") + item["name"] + item.get("equipment", "")):
            continue
        key = (item["name"], item.get("variant", ""), item.get("equipment", ""))
        candidates[key] = {"name": key[0], "variant": key[1], "equipment": key[2]}
    return list(candidates.values())


def last_performance(db, exercise):
    """只返回最近一次实际完成的组，不从模板或模型补造数值。"""
    sessions = sorted((s for s in db.list("sessions") if s["status"] == "completed"), key=lambda s: s["created_at"], reverse=True)
    records = db.list("sets")
    for session in sessions:
        plan = db.get("session_plans", session["id"])
        if not plan:
            continue
        ids = {item["id"] for item in plan["items"] if all(item.get(field, "") == exercise[field] for field in ("name", "variant", "equipment"))}
        rows = sorted((r for r in records if r["session_id"] == session["id"] and r["item_id"] in ids), key=lambda r: r["set_index"])
        if rows:
            return {**exercise, "date": session["created_at"], "session_id": session["id"], "sets": rows}
    return None


def find_plans(db, intent):
    """名称、来源作者与已保存动作匹配，不从博主名字生成训练内容。"""
    parts = {"腿": ["腿", "深蹲", "硬拉", "臀", "提踵"], "背": ["背", "划船", "下拉", "引体"], "胸": ["胸", "卧推", "夹胸"], "肩": ["肩", "推举", "平举"], "手臂": ["弯举", "臂屈伸", "手臂"]}
    found = []
    for plan in db.list("plans"):
        if plan.get("deleted_at"):
            continue
        source = db.get("sources", plan.get("source_id")) or {}
        title = plan["title"] + " " + str(source.get("title", "")) + " " + str(source.get("uploader", ""))
        names = " ".join(item["name"] + " " + item.get("variant", "") for item in plan["items"])
        if intent.author and intent.author not in title:
            continue
        if intent.body_part and not any(word in title + names for word in parts.get(intent.body_part, [intent.body_part])):
            continue
        if intent.query and not intent.author and not intent.body_part:
            terms = re.findall(r"[\w]+", intent.query)
            if not any(word in title + names for word in terms):
                continue
        reason = "、".join(filter(None, [f"来源或标题含 {intent.author}" if intent.author else "", f"已保存动作匹配 {intent.body_part}" if intent.body_part else "", "标题 / 动作名称匹配" if not intent.author and not intent.body_part else ""]))
        found.append({"id": plan["id"], "title": plan["title"], "kind": plan["kind"], "reason": reason})
    return found


def create_proposal(db, session_id, revision, kind, payload, request_id):
    """所有现场写入先存待确认建议，绑定会话版本并保留完整确认内容。"""
    with db.transaction() as conn:
        previous = db.read(conn, "proposals", request_id)
        if previous:
            if previous["session_id"] != session_id or previous["payload"] != payload or previous["kind"] != kind:
                raise HTTPException(409, "此请求编号已用于不同建议")
            return previous
        session = db.read(conn, "sessions", session_id)
        if not session or session["status"] != "active" or session.get("revision", 1) != revision:
            raise HTTPException(409, "训练进度已变化，请重新唤醒")
        proposal = {"id": request_id, "session_id": session_id, "revision": revision, "kind": kind, "payload": payload, "status": "pending", "created_at": now()}
        db.write(conn, "proposals", request_id, proposal)
    return proposal


def refresh_card(db, card):
    """递归刷新协作产生的待确认卡，旧版本卡失效且不改变已保存的模型上下文。"""
    for child in card.get("cards", []):
        refresh_card(db, child)
    if card.get('personal_training'):
        from .personal_training import proposal_at

        try:
            with db.connect() as conn:
                conn.execute('BEGIN')
                card['personal_training']=proposal_at(db,conn,card['personal_training']['id'])
        except HTTPException:
            card['personal_training']={'id':card['personal_training']['id'],'status':'unavailable','adoption_ready':False}
    if card.get("training_program"):
        from .training_programs import program_view

        try:
            card["training_program"] = program_view(db,{"id":card["training_program"]["id"]})
        except HTTPException:
            card["training_program"] = {"id":card["training_program"]["id"],"status":"unavailable","adoption_ready":False}
    if card.get("personal_record"):
        current = db.get("personal_record_proposals", card["personal_record"]["id"])
        if current:
            card["personal_record"] = current
    if card.get("nutrition_plan"):
        from .nutrition_planning import proposal_status as nutrition_proposal_status

        try:
            card["nutrition_plan"] = nutrition_proposal_status(db, card["nutrition_plan"]["id"])
        except HTTPException:
            card["nutrition_plan"] = {**card["nutrition_plan"], "adoption_ready": False}
    if card.get("training_schedule"):
        from .training_calendar import schedule_proposal

        try:
            card["training_schedule"] = schedule_proposal(db, card["training_schedule"]["id"])
        except HTTPException:
            card["training_schedule"] = {**card["training_schedule"], "adoption_ready": False}
    if card.get("memory"):
        from .memory import list_memories

        current = next((row for row in list_memories(db) if row["id"] == card["memory"]["id"]), None)
        if current:
            card["memory"] = current
    if card.get("proposal"):
        proposal = db.get("proposals", card["proposal"]["id"])
        session = db.get("sessions", proposal.get("session_id")) if proposal and proposal.get("session_id") else None
        if proposal:
            if proposal["kind"] == "training_update":
                proposal["status"] = proposal_status(db, proposal)
            elif proposal["status"] == "pending" and (not session or session["status"] != "active" or session.get("revision", 1) != proposal["revision"]):
                proposal["status"] = "expired"
            card["proposal"] = proposal
            if proposal["kind"] == "record" and proposal["status"] == "confirmed":
                payload = proposal["payload"]
                key = f"{proposal['session_id']}:{payload['item_id']}:{payload['set_index']}"
                if not session or session.get("deleted_at") or not db.get("sets", key):
                    card["proposal"] = {**proposal, "status": "removed"}
    if card.get("replacement"):
        replacement = card["replacement"]
        session = db.get("sessions", replacement["session_id"])
        if not session or session["status"] != "active" or session.get("revision", 1) != replacement["revision"]:
            card.clear()
            card.update(type="notice", text="这条平替建议基于旧进度，请重新唤醒。")


def public_turn(db, turn):
    """历史、重试和流式接口共用公开字段白名单，内部消息及推理不会进入浏览器。"""
    fields = {"id", "text", "session_id", "thread_id", "status", "steps", "card", "created_at", "error", "stream_text",
              "model_attempts", "model_attempts_version", "model_attempts_complete", "attachment", "attachments", "trace_id"}
    from .engineering import public_attempts, public_card

    result = deepcopy({key: value for key, value in turn.items() if key in fields})
    if turn.get("status") == "failed" and turn.get("stream_is_draft"):
        result["stream_text"] = ""
    result.update(public_attempts(turn))
    result["retryable"] = (not turn.get("session_id") and turn.get("status") == "failed"
                           and turn.get("runtime_version") == RUNTIME_VERSION)
    refresh_card(db, result.get("card") or {})
    if result.get('card'):
        result['card'] = public_card(result['card'])
    from .chat_training_records import record_data_fallback, with_record_receipt

    card = result.get('card') or {}
    if (card.get('quality') or {}).get('status') in {'unverified', 'blocked'}:
        card['response_incomplete'] = True
        evidence = {'attachments': result['attachments']} if result.get('attachments') else result.get('attachment')
        card['text'] = record_data_fallback(card.get('cards', []), evidence, request=turn.get('text')) or card.get('text', '')
    result['card'] = with_record_receipt(result.get('card'), turn.get('attachment_record_result'), db, turn)
    return result


def sft_reply_context(card):
    """只传本轮用户可见的答复和训练回执，不传原图、历史与内部过程。"""
    card = card or {}
    return "\n\n".join(
        item["text"] for item in [card, *card.get("cards", [])]
        if item.get("text") and (item is card or item.get("type") in {"record_receipt", "record_feedback"})
    )[:3000]


class LiveTurn:
    """同一进程共享最新公开快照；后台线程更新，SSE 读者各自接收通知。"""

    def __init__(self, turn, observation=None):
        """保存可以直接发送的公开字段，不在内存保留内部模型消息。"""
        self.observation = observation
        self._text_revision, self._final_text = 0, ""
        self._lock = Lock()
        self._readers = set()
        self._status, self._base = '', ''
        self._text, self._draft = turn.get('stream_text', ''), False
        self._closed = False
        self.publish(turn)

    def _notify(self):
        """持锁通知所有读者；仅事件循环线程操作 asyncio.Event。"""
        for loop, changed in self._readers:
            with suppress(RuntimeError):  # 进程关闭时，读者的事件循环可能已经退出。
                loop.call_soon_threadsafe(changed.set)

    def publish(self, turn):
        """步骤、卡片或状态变化时编码一次固定字段，正文的逐字更新仅替换字符串。"""
        base = json.dumps({key: value for key, value in turn.items() if key != 'stream_text'},
                          ensure_ascii=False, allow_nan=False)[:-1]
        status = turn['status']
        with self._lock:
            text = self._text if status == 'running' else turn.get('stream_text', '')
            if (status, base, text) != (self._status, self._base, self._text):
                self._status, self._base, self._text = status, base, text
                if status == 'completed':
                    self._final_text = (turn.get('card') or {}).get('text') or ''
                    self._text_revision += 1
                self._notify()

    def update_text(self, text, draft):
        """同一轮内保留最新可见正文；重复快照无需再次唤醒浏览器。"""
        with self._lock:
            if (text, draft) != (self._text, self._draft):
                if text != self._text:
                    self._text_revision += 1
                self._text, self._draft = text, draft
                self._notify()

    def draft(self):
        """读取供重连和步骤落盘使用的正文及草稿标志。"""
        with self._lock:
            return self._text, self._draft

    def close(self):
        """写终态失败时也结束订阅，让客户端重连读取数据库的真实状态。"""
        with self._lock:
            self._closed = True
            self._notify()

    async def events(self, *, replay_only=False):
        """先发最新快照，等待推送或心跳；断开只移除当前读者。"""
        changed = asyncio.Event()
        reader = asyncio.get_running_loop(), changed
        with self._lock:
            self._readers.add(reader)
        previous = None
        try:
            while True:
                changed.clear()
                with self._lock:
                    snapshot = self._status, self._base, self._text
                    closed = self._closed
                    revision, final_text = self._text_revision, self._final_text
                status, base, text = snapshot
                if snapshot != previous:
                    previous = snapshot
                    if self.observation:
                        self.observation.observe_sse(text if status == 'running' else final_text, revision, final=status != 'running')
                    yield 'event: turn\ndata: ' + base + ', "stream_text": ' + json.dumps(text, ensure_ascii=False) + '}\n\n'
                if status != 'running':
                    yield 'event: done\ndata: {}\n\n'
                    return
                if replay_only or closed:
                    return
                try:
                    await asyncio.wait_for(changed.wait(), timeout=15)
                except TimeoutError:
                    yield ': keep-alive\n\n'
        finally:
            with self._lock:
                self._readers.discard(reader)


def register_conversation(app, db, settings, observations, version, environment):
    """注册对话、待确认记录与确认按钮接口，后台模型与确认接口隔离。"""
    register_threads(app, db)
    register_attachments(app, db, settings)
    active, active_lock = {}, Lock()
    # 重启不自动重新付费；新运行时由用户显式续接检查点，旧请求只能重新发送。
    for turn in db.list("chat_turns"):
        if turn.get("status") == "running":
            instruction = "请点击继续处理" if turn.get("runtime_version") == RUNTIME_VERSION else "请重新发送"
            db.update("chat_turns", turn["id"], status="failed", error=f"服务重启中断，{instruction}；已保存训练不受影响")

    def visible_turn(turn):
        """启用试用后，在有正文的完成轮次提供按需入口。"""
        result = public_turn(db, turn)
        if result['status'] == 'running':
            with active_lock:
                live = active.get(result['id'])
            if live:
                result['stream_text'] = live.draft()[0]
        if settings.sft_reply_preview_enabled and result["status"] == "completed" and sft_reply_context(result.get("card")):
            result["sft_preview"] = True
        return result

    @app.post("/api/chat/{turn_id}/sft-preview")
    def preview_reply(turn_id: str):
        """调用本机微调模型生成文字，不执行工具或改写正式答复。"""
        if not settings.sft_reply_preview_enabled:
            raise HTTPException(404, "SFT 试用未开启")
        turn = visible_turn(require(db, "chat_turns", turn_id))
        if not turn.get("sft_preview"):
            raise HTTPException(409, "这条对话还没有可试用的答复")
        context = sft_reply_context(turn["card"])
        try:
            response = httpx.post("http://127.0.0.1:8879/preview", timeout=32, trust_env=False,
                                  json={"question": turn["text"], "context": context})
            response.raise_for_status()
            answer = response.json()["text"]
            if isinstance(answer, str) and answer.strip():
                return {"text": answer}
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            pass
        raise HTTPException(503, "电脑上的 SFT 暂时不可用或正在处理另一条回复，请稍后重试。")

    @app.get("/api/chat")
    def history(session_id: str | None = None, thread_id: str | None = None):
        """返回可见回答并刷新所有确认卡，内部模型上下文及思考字段不对外提供。"""
        validate_thread(db, session_id, thread_id)
        turns = sorted((turn for turn in db.list("chat_turns")
                        if context_key(turn.get("session_id"), turn.get("thread_id")) == context_key(session_id, thread_id)),
                       key=lambda turn: turn.get("created_at", ""))[-50:]
        return [visible_turn(turn) for turn in turns]

    @app.get("/api/chat/{turn_id}/stream")
    async def stream_turn(turn_id: str):
        """运行中订阅内存，重连到终态只读一次已保存快照。"""
        with active_lock:
            live = active.get(turn_id)
        replay_only = False
        if live is None:
            turn = await run_in_threadpool(lambda: visible_turn(require(db, 'chat_turns', turn_id)))
            with active_lock:
                live = active.get(turn_id)
            if live is None:
                # 如果请求刚提交而后台通道尚未登记，发出当前快照后交由客户端重连。
                live, replay_only = LiveTurn(turn), True
        record = BackgroundTask(observations.update_sse, live.observation) if live.observation else None
        return StreamingResponse(live.events(replay_only=replay_only), media_type="text/event-stream", headers={
            "Cache-Control": "no-cache", "X-Accel-Buffering": "no",
        }, background=record)

    def respond(body, live):
        """运行开放式协作并保存回答；短主题复用首次成功输出，不额外调用模型。"""
        def step(agent, tool, text):
            """记录实际发生的模型、委派或工具步骤，不显示内部思考。"""
            turn = db.get("chat_turns", body.request_id)
            current, draft = live.draft()
            turn = db.update('chat_turns', body.request_id, stream_text=current, stream_is_draft=draft,
                             steps=[*turn['steps'], {'agent': agent, 'tool': tool, 'text': text}])
            live.publish(visible_turn(turn))
        def persist(messages):
            """保存内部续接消息及公开卡片快照，硬中断后仍可找回已生成卡片。"""
            from .engineering import tool_result_summaries

            partial = {"type": "answer", "text": "处理中生成的卡片已保留，未自动采用或执行。",
                       "cards": deepcopy(runner.tools.cards)} if runner.tools.cards else deepcopy(recorded)
            turn = db.update("chat_turns", body.request_id, model_messages=deepcopy(messages), card=partial,
                             run_trace=deepcopy(runner.trace), run_context=deepcopy(runner.context_manifest),
                             run_usage={"model_calls": runner.calls, "tool_calls": runner.tool_count, "delegations": runner.delegate_count},
                             run_tool_results=tool_result_summaries(runner.facts))
            live.publish(visible_turn(turn))

        def stream(text):
            """服务商分片直接通知内存订阅者，数据库只在步骤、检查点及终态更新。"""
            live.update_text(text, runner.review_enabled)
        provider, runner, recorded, terminal = None, None, None, None
        observation = live.observation
        token = active_run.set(observation)
        outcome, failure = 'failed', None
        try:
            if body.attachment_id:
                with span('stage', 'attachment_recognition', agent='knowledge'):
                    observe_attachment(db, settings, body, step)
            factory = getattr(app.state, 'chat_provider_factory', None)
            provider = factory(settings, db, body) if factory else ChatProvider(settings, db)
            runner = FitnessAgent(provider, db, body, step, persist, stream)
            with span('agent', 'coordinator', agent='coordinator') as main:
                card = runner.run()
                if main is not None and (card.get('quality') or {}).get('status') in {'blocked', 'unverified'}:
                    main.update(status='degraded', error_code='answer_' + card['quality']['status'])
            terminal = db.update("chat_turns", body.request_id, status="completed", card=card, stream_text="")
            finish_title(db, body.thread_id, runner.thread_title)
            outcome = 'degraded' if main and main['status'] == 'degraded' else 'completed'
        except Exception as error:  # noqa: BLE001 -- 不把远程异常或密钥暴露到界面
            failure = error_code(error)
            receipt = db.get('chat_turns', body.request_id).get('attachment_record_result')
            recorded = receipt['card'] if receipt else None
            if recorded is not None:
                # 写入和分析是独立结果，模型失败不能丢掉已提交的记账回执或诱发重复写入。
                fallback = {**recorded, 'text': recorded['text'] + '\n\n训练分析这次暂时没生成，识别结果和上面的记录状态都已保留。'}
                runtime = {'run_trace': deepcopy(runner.trace), 'run_context': deepcopy(runner.context_manifest),
                           'run_usage': {'model_calls': runner.calls, 'tool_calls': runner.tool_count,
                                         'delegations': runner.delegate_count}} if runner else {}
                terminal = db.update('chat_turns', body.request_id, status='completed', card=fallback, stream_text='',
                                     feedback_status='unavailable', **runtime)
                finish_title(db, body.thread_id, None)
                outcome = 'degraded'
                with span('stage', 'saved_record_fallback') as fallback_span:
                    fallback_span.update(status='degraded', error_code=failure)
                return
            message = error.detail if isinstance(error, HTTPException) else str(error) if isinstance(error, (ValueError, RuntimeError)) else "对话服务失败，请检查配置后重试"
            partial = {"type": "answer", "text": "回答处理中断；下方卡片已保留，未自动采用或执行。", "cards": runner.tools.cards} if runner and runner.tools.cards else None
            runtime = {'run_trace': deepcopy(runner.trace), 'run_context': deepcopy(runner.context_manifest),
                       'run_usage': {"model_calls": runner.calls, "tool_calls": runner.tool_count, "delegations": runner.delegate_count}} if runner else {}
            current, draft = live.draft()
            terminal = db.update('chat_turns', body.request_id, status='failed', error=message, card=partial,
                                 stream_text=current, stream_is_draft=draft, **runtime)
        finally:
            active_run.reset(token)
            try:
                observations.save(observation, observation.finish(outcome, failure))
                if terminal is not None:
                    live.publish(visible_turn(terminal))
            finally:
                live.close()
                with active_lock:
                    if active.get(body.request_id) is live:
                        active.pop(body.request_id)
                if provider:
                    provider.close()

    def start_response(tasks, body, turn, observation):
        """登记通道后再启动后台任务，发送、重试及订阅共用同一轮状态。"""
        result = public_turn(db, turn)
        live = LiveTurn(result, observation)
        with active_lock:
            active[turn['id']] = live
        tasks.add_task(respond, body, live)
        return result

    @app.post("/api/chat")
    def send(body: Message, tasks: BackgroundTasks):
        """新对话只在普通主题执行，已保存的请求仍可按原编号重读。"""
        started = perf_counter()
        with db.transaction() as conn:
            validate_thread(db, body.session_id, body.thread_id)
            existing = db.read(conn, "chat_turns", body.request_id)
            if existing:
                if (existing["text"] != body.text or context_key(existing.get("session_id"), existing.get("thread_id")) != context_key(body.session_id, body.thread_id)
                        or existing.get('attachment_id') != body.attachment_id or existing.get('attachment_quote_id') != body.attachment_quote_id
                        or existing.get('attachment_refs', []) != [ref.model_dump() for ref in body.attachments]):
                    raise HTTPException(409, "对话请求编号已被使用")
                return visible_turn(existing)
            if body.session_id:
                raise HTTPException(410, "训练中的对话入口已移除，请在「对话」页发送")
            if any(t.get("status") == "running" and context_key(t.get("session_id"), t.get("thread_id")) == context_key(body.session_id, body.thread_id) for t in db.list("chat_turns")):
                raise HTTPException(409, "当前对话尚在处理，请等待完成后继续")
            turn = {"id": body.request_id, "text": body.text, "session_id": body.session_id, "thread_id": body.thread_id,
                    "status": "running", "steps": [], "stream_text": "", "card": None, "created_at": now(),
                    "runtime_version": RUNTIME_VERSION, "execution_mode": getattr(app.state, 'execution_mode', 'real_execution')}
            if body.attachment_id:
                sources = [validate_send(db, settings, message, offline=getattr(app.state, 'execution_mode', '') == 'scripted_offline')
                           for message in attachment_messages(body)]
                if len(sources) > 1 and any(source['kind'] != 'image' for source, _, _ in sources):
                    raise HTTPException(422, '多附件消息只支持图片；语音请单独发送')
                if sum(cost for _, _, cost in sources) > db.budget_summary()['remaining']:
                    raise HTTPException(409, '剩余预算不足以识别本轮附件，未发送附件')
                for _, quote, _ in sources:
                    if quote:
                        db.write(conn, 'chat_attachment_quotes', quote['id'], {**quote, 'turn_id': body.request_id})
                source = sources[0][0]
                turn.update(attachment_id=source['id'], attachment_quote_id=body.attachment_quote_id,
                            attachment_configuration=configuration_version(settings), attachment=public_attachment(source),
                            attachments=[public_attachment(value) for value, _, _ in sources],
                            attachment_refs=[ref.model_dump() for ref in body.attachments])
            observation = RunObservation(turn, version, environment, started)
            turn['trace_id'] = observation.trace_id
            db.write(conn, "chat_turns", body.request_id, turn)
            if body.thread_id:
                thread = db.read(conn, "chat_threads", body.thread_id)
                if thread:
                    if not thread.get("turn_count") and thread.get("title_source") != "manual":
                        thread.update(title=fallback_title(body.text), title_source="fallback")
                    thread["updated_at"] = turn["created_at"]
                    thread["turn_count"] = thread.get("turn_count", 0) + 1
                    db.write(conn, "chat_threads", thread["id"], thread)
        return start_response(tasks, body, turn, observation)

    @app.post("/api/chat/{turn_id}/retry")
    def retry(turn_id: str, tasks: BackgroundTasks):
        """显式续接最后失败节点；完成或运行中的重复点击不启动第二次执行。"""
        started = perf_counter()
        with db.transaction() as conn:
            turn = db.read(conn, "chat_turns", turn_id)
            if not turn:
                raise HTTPException(404, "对话不存在")
            if turn["status"] != "failed":
                return visible_turn(turn)
            if turn.get("session_id"):
                raise HTTPException(410, "训练中的对话入口已移除，请在「对话」页发送")
            if turn.get("runtime_version") != RUNTIME_VERSION:
                raise HTTPException(409, "这条旧对话没有可续接检查点，请发送新问题")
            context = context_key(turn.get("session_id"), turn.get("thread_id"))
            if any(other["id"] != turn_id and context_key(other.get("session_id"), other.get("thread_id")) == context
                   and (other["status"] == "running" or other.get("created_at", "") > turn["created_at"])
                   for other in db.list("chat_turns")):
                raise HTTPException(409, "该主题已有后续消息，请发送新问题以使用最新上下文")
            observation = RunObservation(turn, version, environment, started)
            turn.update(status="running", error=None, stream_text="", trace_id=observation.trace_id)
            db.write(conn, "chat_turns", turn_id, turn)
        references = {'attachments': turn['attachment_refs']} if turn.get('attachment_refs') else {
            'attachment_id': turn.get('attachment_id'), 'attachment_quote_id': turn.get('attachment_quote_id')}
        body = Message(text=turn['text'], request_id=turn_id, session_id=turn.get('session_id'),
                       thread_id=turn.get('thread_id'), **references)
        return start_response(tasks, body, turn, observation)

    @app.post("/api/sessions/{session_id}/proposals")
    def propose(session_id: str, body: SetProposal):
        """大号记组按钮先生成建议，下一次确认按钮才提交记录。"""
        if body.set.weight_kg is None:
            raise HTTPException(422, "请填写实际重量，徒手填 0")
        return create_proposal(db, session_id, body.revision, "record", body.set.model_dump(), body.request_id)

    @app.post("/api/sessions/{session_id}/replacement")
    def propose_replacement(session_id: str, body: ReplacementProposal):
        """用户在小卡片补齐平替参数后生成待确认建议，不修改原训练单。"""
        context = session_context(db, session_id)
        _, options = replacement_options(db, context)
        replacement = next((i for i in options if i["id"] == body.replacement_id), None)
        if not replacement:
            raise HTTPException(422, "请选择该动作已保存的平替")
        return create_proposal(db, session_id, body.revision, "replace", replacement_payload(context, replacement, body.weight_kg, body.reps, body.sets), body.request_id)

    @app.post("/api/sessions/{session_id}/navigation")
    def propose_navigation(session_id: str, body: NavigationProposal):
        """快捷按钮不依赖模型可用性，确认边界与对话建议一致。"""
        context = session_context(db, session_id)
        return create_proposal(db, session_id, body.revision, body.adjustment, {"item_id": context["item"]["id"], "set_index": context["next_index"]}, body.request_id)

    @app.post("/api/proposals/{proposal_id}/confirm")
    def confirm(proposal_id: str, body: Revision):
        """原子确认当前版本的记录或小调整，旧提议与重复确认不可重复写入。"""
        with db.transaction() as conn:
            proposal = db.read(conn, "proposals", proposal_id)
            if not proposal:
                raise HTTPException(404, "建议不存在")
            if proposal["kind"] == "training_update":
                return confirm_update(db, conn, proposal, body.revision)
            if proposal["status"] == "confirmed":
                return db.read(conn, "sessions", proposal["session_id"])
            session = db.read(conn, "sessions", proposal["session_id"])
            if session["status"] != "active" or body.revision != proposal["revision"] or session.get("revision", 1) != body.revision:
                raise HTTPException(409, "进度已变化，此建议已失效，请重新生成")
            plan = db.read(conn, "session_plans", session["id"])
            index = session.get("active_index", 0)
            item = plan["items"][index]
            payload, kind = proposal["payload"], proposal["kind"]
            if payload["item_id"] != item["id"]:
                raise HTTPException(409, "当前动作已变化")
            setup = next(row for row in session["setup"] if row["item_id"] == item["id"])
            if kind in ("record", "weight", "reps"):
                set_index = payload["set_index"]
                if not set_index or not 1 <= set_index <= setup["sets"]:
                    raise HTTPException(422, "组序号超出预设")
                target = setup["set_targets"][set_index - 1]
                row_id = f"{session['id']}:{item['id']}:{set_index}"
                previous = db.read(conn, "sets", row_id)
                if previous:
                    raise HTTPException(409, "这一组已经记录，请先撤销后再修改")
                if kind == "record":
                    record = TrainingSet.model_validate(payload).model_dump()
                    record.update(id=row_id, session_id=session["id"], created_at=now(), updated_at=now(), kind=target["kind"], drop_parent=target.get("drop_parent"))
                    session.setdefault("undo_stack", []).append({"row_id": row_id, "previous": previous, "active_index": index})
                    db.write(conn, "sets", row_id, record)
                    completed = {(row["item_id"], n) for row in session["setup"] for n in range(1, row["sets"] + 1)
                                 if db.read(conn, "sets", f"{session['id']}:{row['item_id']}:{n}")}
                    session["active_index"] = next_training_index(plan, session, completed)
                else:
                    field = "weight_kg" if kind == "weight" else "reps"
                    target[field] = payload[field]
            elif kind in ("next", "skip"):
                if kind == "skip":
                    session.setdefault("skipped", []).append(item["id"])
                session["active_index"] = (index + 1) % len(plan["items"])
            elif kind == "replace":
                sheet = db.read(conn, "sheets", session["sheet_id"])
                replacement = next(i for i in sheet["plan"]["items"] if i["id"] == payload["replacement_id"])
                # 已记录动作保留在快照供历史追溯；后面插入本次替换，不伪造原训练单。
                replacement = deepcopy(replacement)
                replacement["original_item_id"] = replacement["id"]
                replacement["id"] = uid()
                replacement["role"] = "main"
                replacement["alternative_to"] = None
                plan["items"].insert(index + 1, replacement)
                for group in plan.get("combinations", []):
                    group["item_ids"] = [replacement["id"] if identity == item["id"] else identity
                                         for identity in group["item_ids"]]
                preset = deepcopy(next(row for row in sheet["setup"] if row["item_id"] == payload["replacement_id"]))
                preset["item_id"] = replacement["id"]
                preset.update(weight_kg=payload["weight_kg"], reps=payload["reps"], sets=payload["sets"])
                preset["set_targets"] = [{"kind": "working", "weight_kg": preset["weight_kg"], "reps": preset["reps"]} for _ in range(preset["sets"])]
                session["setup"].append(preset)
                session.setdefault("skipped", []).append(item["id"])
                session["active_index"] = index + 1
                db.write(conn, "session_plans", session["id"], plan)
            session["revision"] = session.get("revision", 1) + 1
            db.write(conn, "sessions", session["id"], session)
            proposal["status"] = "confirmed"
            db.write(conn, "proposals", proposal_id, proposal)
        return session

    @app.post("/api/proposals/{proposal_id}/reject")
    def reject(proposal_id: str, body: Revision):
        """取消整张训练的待确认建议，不改变训练参数，重复取消仍返回同一状态。"""
        with db.transaction() as conn:
            proposal = db.read(conn, "proposals", proposal_id)
            if not proposal or proposal["kind"] != "training_update":
                raise HTTPException(404, "本次调整不存在")
            if proposal["status"] == "rejected":
                return proposal
            if body.revision != proposal["revision"] or proposal_status(db, proposal, conn) != "pending":
                raise HTTPException(409, "此调整已确认或失效，请读取最新状态")
            proposal["status"] = "rejected"
            db.write(conn, "proposals", proposal_id, proposal)
        return proposal
