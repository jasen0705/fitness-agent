"""主 Agent 与专职子 Agent：共享真实工具数据，由模型按需协作及综合回答。"""
import json
import sqlite3
from dataclasses import dataclass
from typing import Literal

from fastapi import HTTPException
from pydantic import Field, model_validator

from .agent_guidance import load_guidance, role_guidance
from .agent_tools import CATALOG, READ_TOOLS, AgentTools
from .chat_threads import TITLE_PROMPT
from .context_management import estimate_tokens, history_groups, pack_history
from .handoff_context import HandoffSelection, delegation_spec
from .models import StrictModel
from .system_actions import SYSTEM_TOOLS
from .training_adjustments import pending_update

BASE_PROMPT = load_guidance("core")


@dataclass(frozen=True)
class AgentSpec:
    """子 Agent 只声明专长及工具权限，不限制它能回答的少数问题句式。"""
    name: str
    label: str
    instruction: str
    tools: frozenset[str]


SPECIALISTS = {
    "knowledge": AgentSpec("knowledge", "资料子 Agent",
        "擅长动作资料与方案逻辑，按任务检索证据；需要管理资料时可直接执行系统业务操作。一般知识与来源陈述分开。", READ_TOOLS | SYSTEM_TOOLS),
    "history": AgentSpec("history", "历史子 Agent",
        "擅长分析实际训练记录，比较同变式表现并保留来源；用户要求更正、删除或恢复记录时可直接执行系统业务操作。", READ_TOOLS | SYSTEM_TOOLS),
    "training": AgentSpec("training", "训练子 Agent",
        "擅长结合实际记录分析训练。沿用训记训练保留原动作组次，不默认新建本地方案。用户要求保存、采用、就绪或开始本地安排时可直接完成，以真实回执说明状态。", frozenset(CATALOG)-{"apply_carb_cycle", "record_meal", "record_training_attachment", "propose_nutrition_plan", "get_training_nutrition_move", "propose_training_nutrition_move", "prepare_training_nutrition_move", "read_chat_attachment"}),
    "nutrition": AgentSpec("nutrition", "饮食子 Agent",
        "结合饮食记录与目标分析营养。安排前读取对应范围及适用限制；按用户任务直接保存饮食记录、宏量/碳循环、单日目标或联合改期，无需界面二次确认。草稿与实际生效分开。", READ_TOOLS | SYSTEM_TOOLS | {"apply_carb_cycle", "record_meal", "propose_personal_record", "propose_nutrition_plan", "get_training_nutrition_move", "propose_training_nutrition_move", "prepare_training_nutrition_move"}),
    "body": AgentSpec("body", "身体状态子 Agent",
        "核对测量趋势与用户身体报告，保留来源日期；按要求直接记录或更正，不把身体描述改写成诊断。", READ_TOOLS | SYSTEM_TOOLS | {"propose_personal_record"}),
}


class Delegation(StrictModel):
    """指定子任务与共享资料。"""
    agent: Literal["knowledge", "history", "training", "nutrition", "body"]
    operation: Literal["general", "training_nutrition_move", "training_program", "personal_training"] = Field(default="general",
        description="仅明确在练记本地新建/续改个人方案时用training+personal_training；沿用训记记录和普通分析用general或直接查历史。多周本地周期用training_program；联合改期用nutrition+training_nutrition_move。")
    task: str = Field(min_length=1, max_length=2000)
    reason: str = Field(default="", max_length=300, description="此次需要专职调查的原因；简单问题无需委派")
    context: HandoffSelection = Field(default_factory=HandoffSelection)

    @model_validator(mode="after")
    def valid_operation(self):
        """业务范围只能缩小所属角色权限，不允许把营养操作交给其他角色。"""
        if self.operation == "training_nutrition_move" and self.agent != "nutrition":
            raise ValueError("联合改期任务必须委派nutrition")
        if self.operation in {"training_program", "personal_training"} and self.agent != "training":
            raise ValueError("训练周期及个人方案任务必须委派training")
        return self


DELEGATE_SPEC = {"type": "function", "function": {"name": "delegate",
    "description": "需要专门调查或复杂分析时委派。沿用训记已有安排可直接读取实际历史，不为此查本地方案或新建候选。只有明确要求在练记本地新建/续改个人方案时，才用training+personal_training。knowledge=资料，history=复杂表现比较，training=训练分析，nutrition=饮食目标及差额，body=身体记录。简单任务不必委派。",
    "parameters": Delegation.model_json_schema()}}


def visible_stream_text(text):
    """流式正文隐藏完整标题元数据及尚未收齐的标签前缀，避免逐字泄露界面字段。"""
    marker = "<conversation-title>"
    position = text.find(marker)
    if position >= 0:
        return text[:position].rstrip()
    for length in range(min(len(marker) - 1, len(text)), 0, -1):
        if text.endswith(marker[:length]):
            return text[:-length]
    return text


class FitnessAgent:
    """有界协作运行器：主 Agent 选择工具，子 Agent 回交结果，执行权限由代码控制。"""

    def __init__(self, provider, db, body, step, persist=None, stream=None):
        """共享调用预算、历史和待确认卡；新主题标题复用主 Agent 的首次自然回答。"""
        self.provider, self.db, self.body, self.step = provider, db, body, step
        self.persist = persist or (lambda messages: None)
        self.stream = stream
        self.calls, self.tool_count, self.delegate_count = 0, 0, 0
        self.max_calls = provider.settings.chat_max_calls
        self.coach_backend = provider.settings.chat_coach_backend
        self.review_mode = (provider.settings.chat_review_mode
                            if provider.settings.chat_review_enabled and self.coach_backend != 'gymcoach' else 'off')
        self.review_enabled = self.review_mode != 'off'
        self.execution_limit = max(1, self.max_calls - 3) if self.review_enabled else self.max_calls
        self.quality = {"status": "not_required", "issues": [], "review_calls": 0, "revision_count": 0}
        self.trace = []
        self.previous = self.history()
        users = [m["content"] for m in self.previous if m["role"] == "user"] + [body.text]
        self.tools = AgentTools(db, body, users, provider.settings, billing=getattr(provider, "db", db))
        self.messages = []
        self.facts = []
        thread = db.get("chat_threads", body.thread_id) if body.thread_id and not body.session_id else None
        self.generate_title = bool(thread and thread.get("title_auto_pending"))
        self.thread_title = None

    def current_context(self):
        """刷新当前会话及历史关联卡的状态，临时观测不写回旧对话或混入其他主题。"""
        from .conversation import refresh_card
        from .personal_foods import personal_food_candidates
        from .training_analytics import shanghai_today

        context = {"current_date": shanghai_today().isoformat(), "timezone": "Asia/Shanghai"}
        foods = personal_food_candidates(self.db, self.body.text, sentence=True)
        if foods:
            context["personal_food_candidates"] = foods
        attachment_refs = [group['attachment_ref'] for group in self.history_candidates if group.get('attachment_ref')]
        if attachment_refs:
            context['attachment_refs'] = attachment_refs[-10:]
        saved_ids = [identity for group in self.history_candidates for identity in group.get('saved_personal_record_ids', [])]
        if saved_ids:
            from .personal_records import active_meal_refs

            refs = active_meal_refs(self.db, dict.fromkeys(reversed(saved_ids)))
            if refs:
                context['recent_meal_refs'] = refs
        from .chat_meals import shown_meal_ids

        shown = shown_meal_ids(self.history_candidates)
        if shown:
            from .personal_records import active_meal_refs

            refs = {row['id']: row for row in active_meal_refs(self.db, shown, limit=len(shown))}
            context['shown_meal_numbers'] = [{'number': number, **refs[identity]} if identity in refs
                else {'number': number, 'unavailable': True} for number, identity in enumerate(shown, start=1)]
        sheet_ids, proposal_ids, calls = [], [], {}
        private_training_ids, private_sheet_ids = set(), set()
        from .training_calendar import schedule_proposal

        schedule_ids = [identity for group in self.history_candidates for identity in group.get("schedule_proposal_ids", [])]
        for identity in list(dict.fromkeys(reversed(schedule_ids)))[:3]:
            try:
                candidate = schedule_proposal(self.db, identity, self.body)
                context.setdefault("training_schedule_proposals", []).append({key: candidate.get(key)
                    for key in ("id", "sheet_id", "status", "adoption_ready", "swap_nutrition")})
                sheet_ids.append(candidate["sheet_id"])
                private_sheet_ids.add(candidate["sheet_id"])
            except HTTPException:
                continue
        for group in self.history_candidates:
            sheet_ids.extend(group.get("schedule_sheet_ids", []))
            private_sheet_ids.update(group.get("schedule_sheet_ids", []))
            for ref in group.get('training_proposal_refs', []):
                proposal_ids.append(ref['id'])
                if group['private_projection']:
                    private_training_ids.add(ref['id'])
            for message in group['messages']:
                if message["role"] == "assistant":
                    calls = {c["id"]: c["function"]["name"] for c in message.get("tool_calls") or []}
                name = calls.get(message.get("tool_call_id")) if message["role"] == "tool" else None
                if name not in {"prepare_training", "get_training_sheet", "propose_training_update", "propose_change", "propose_record"}:
                    continue
                try:
                    result = json.loads(message["content"])
                except (ValueError, TypeError):
                    continue
                if not isinstance(result, dict):
                    continue
                identity = result.get("id") if name in {"prepare_training", "get_training_sheet"} else result.get("proposal", result).get("id")
                if identity:
                    (sheet_ids if name in {"prepare_training", "get_training_sheet"} else proposal_ids).append(identity)
        if self.body.session_id:
            try:
                state = self.tools.invoke("get_training_state", {}, "current-state")
                context["session"] = {k: state.get(k) for k in ("session_id", "status", "revision", "item", "setup", "next_index", "active_index")}
                context["session"]["pending_update_id"] = ((state.get("training") or {}).get("pending") or {}).get("id")
            except (HTTPException, ValueError) as error:
                context["session"] = {"error": error.detail if isinstance(error, HTTPException) else str(error)}
        for identity in list(dict.fromkeys(reversed(proposal_ids)))[:3]:
            proposal = self.db.get("proposals", identity)
            if proposal and (identity not in private_training_ids or proposal.get('kind') == 'training_update'):
                card = {"proposal": proposal}
                refresh_card(self.db, card)
                context.setdefault("proposals", []).append({k: card["proposal"].get(k) for k in ("id", "kind", "status", "target", "target_id", "session_id")})
                if proposal.get("target") == "sheet":
                    sheet_ids.append(proposal["target_id"])
                    if identity in private_training_ids:
                        private_sheet_ids.add(proposal['target_id'])
        for identity in list(dict.fromkeys(reversed(sheet_ids)))[:3]:
            sheet = self.db.get("sheets", identity)
            plan = self.db.get('plans', sheet.get('plan_id')) if sheet else None
            if sheet and not sheet.get('deleted_at') and plan and not plan.get('deleted_at'):
                candidate = pending_update(self.db, "sheet", identity)
                fields = ('id', 'status', 'revision', 'session_id') + (() if identity in private_sheet_ids else ('title',))
                context.setdefault("sheets", []).append({**{k: sheet.get(k) for k in fields},
                    "pending_update_id": candidate["id"] if candidate else None})
        from .memory import memory_context

        context.update(memory_context(self.db, self.body))
        identities = [identity for group in self.history_candidates for identity in group["personal_proposal_ids"]]
        for identity in list(dict.fromkeys(reversed(identities)))[:3]:
            proposal = self.db.get("personal_record_proposals", identity)
            if proposal:
                context.setdefault("personal_record_proposals", []).append({key: proposal.get(key)
                    for key in ("id", "status", "record_id")})
        sources = {}
        for group in self.history_candidates:
            for item in group["retrieval_sources"]:
                sources.pop(item["id"], None)
                sources[item["id"]] = item
        if sources:
            context["retrieval_sources"] = list(sources.values())[-6:]
        from .nutrition_planning import proposal_status

        nutrition_ids = [identity for group in self.history_candidates for identity in group.get("nutrition_proposal_ids", [])]
        for identity in list(dict.fromkeys(reversed(nutrition_ids)))[:3]:
            try:
                candidate = proposal_status(self.db, identity, self.body)
                context.setdefault("nutrition_plan_proposals", []).append({key: candidate[key] for key in ("id", "status", "adoption_ready")})
            except HTTPException:
                continue
        program_ids = [identity for group in self.history_candidates for identity in group.get("training_program_ids",[])]
        if program_ids:
            context["training_program_refs"] = [{"id":identity} for identity in list(dict.fromkeys(reversed(program_ids)))[:3]]
        from .personal_training import read_proposal

        personal_training_ids = [identity for group in self.history_candidates for identity in group.get("personal_training_proposal_ids", [])]
        for identity in list(dict.fromkeys(reversed(personal_training_ids)))[:3]:
            try:
                candidate = read_proposal(self.db, self.body, {"id": identity})
                context.setdefault("personal_training_proposals", []).append({key: candidate[key] for key in ("id", "status", "adoption_ready")})
            except HTTPException:
                continue
        return context

    def history(self):
        """先投影最近完整轮次以提取关联定位；正式模型输入在 run 中按总预算选择。"""
        self.history_candidates = history_groups(self.db, self.body)
        return [message for group in self.history_candidates for message in group["messages"]]

    def run(self):
        """主 Agent 获得本轮新状态后自由整合，临时状态不持久化为下一轮旧事实。"""
        context = {"session_id": self.body.session_id, "thread_id": self.body.thread_id, "request_id": self.body.request_id}
        self.current_state = self.current_context()
        if self.coach_backend == 'gymcoach':
            from .gymcoach import build_coach_payload

            try:
                self.current_state['coachContext'] = build_coach_payload(self.db, self.current_state)
            except (HTTPException, ValueError, sqlite3.Error) as error:
                # 预装失败不伪造空历史；仍可由已有工具补查，原来的对话、附件与记录路径继续可用。
                self.current_state['coachContext'] = {'error': '训练上下文预装失败，请按本轮需要查询训练工具'}
                self.trace.append({'agent': 'coordinator', 'tool': 'coach_context', 'success': False,
                                   'error': str(error)})
        if self.body.attachment_id:
            from .chat_attachments import attachment_evidence

            attachment = attachment_evidence(self.db, self.body)
            self.current_state['attachment'] = attachment
            self.facts.append({'id': 'attachment:'+self.body.request_id, 'agent': 'knowledge',
                               'tool': 'read_chat_attachment', 'arguments': {'turn_id': self.body.request_id}, 'result': attachment})
            self.trace.append({'agent': 'knowledge', 'tool': 'read_chat_attachment',
                               'args': {'turn_id': self.body.request_id}, 'success': True})
        from .response_contracts import response_contract

        contract = response_contract(self.body.text, self.history_candidates, self.body.request_id)
        if contract:
            self.current_state['response_contract'] = contract
        from .decision_routing import route_decision

        if self.provider.settings.chat_decision_enabled:
            from .observability import span

            with span('stage', 'decision_route', agent='coordinator') as observation:
                decision = route_decision(self)
                if observation is not None and decision is not None and decision['status'] == 'unavailable':
                    observation.update(status='degraded', error_code='decision_unavailable')
        else:
            decision = None
        if decision is not None:
            self.current_state['decision_routing'] = decision
            self.trace.append({'agent': 'coordinator', 'tool': 'decision_route', 'success': decision['status'] != 'unavailable',
                'args': {'names': decision['preloaded_tools']}, 'latency_ms': decision['duration_ms'],
                'reason': f"{decision['provider']} · {decision['status']} · 仅预加载工具参数",
                'decision': {key: decision.get(key) for key in ('provider', 'model', 'status', 'cache_hit', 'preloaded_tools')}})
            self.step('coordinator', 'decision_route', f"{decision['provider']}意图判断完成，保留原工具权限" if decision['status'] != 'unavailable' else '决策服务不可用，继续由主Agent理解')
        observations = [{"role": "user", "content": json.dumps({"current_state": self.current_state}, ensure_ascii=False)}] if self.current_state else []
        attachment = self.current_state.get('attachment', {})
        has_training = any(value.get('observation', {}).get('training') is not None
                           for value in attachment.get('attachments') or [attachment])
        feedback = load_guidance('training_feedback') if self.coach_backend != 'gymcoach' and has_training else ''
        guidance = role_guidance('coordinator')
        if self.coach_backend == 'gymcoach':
            from .gymcoach import coach_guidance

            guidance = coach_guidance() + '\n\n练记业务与执行规则：\n' + guidance
        system = {"role": "system", "content": guidance + '\n' + feedback +
                    "\n你是主 Agent，负责理解完整需求、选择必要协作和整合答案。工具不需要固定调用顺序。\n本次上下文：" + json.dumps(context)
                    + (TITLE_PROMPT if self.generate_title else "")}
        from .agent_runtime import AgentRuntime, initial_coordinator_tools
        from .tool_loading import visible_specs

        current = {"role": "user", "content": self.body.text}
        mode = self.provider.settings.chat_tool_mode
        allowed, loaded = initial_coordinator_tools(mode, decision)
        coordinator_tools = visible_specs(allowed, mode, loaded) + [
            delegation_spec(DELEGATE_SPEC, self.facts, self.current_state)]
        fixed = estimate_tokens([system, *observations, current], coordinator_tools)
        available = max(0, self.provider.settings.chat_context_budget_tokens - self.provider.settings.chat_max_output_tokens - fixed)
        growth_reserve = min(8192, available)
        self.previous, self.context_manifest = pack_history(self.history_candidates, available-growth_reserve,
                                                         growth_reserve=growth_reserve)
        self.tools.user_messages = [m["content"] for m in self.previous if m["role"] == "user"] + [self.body.text]
        self.message_offset = 1 + len(self.previous) + len(observations)
        messages = [system, *self.previous, *observations, current]
        self.context_manifest.update(input_estimated_tokens=estimate_tokens(messages, coordinator_tools),
                                     budget=self.provider.settings.chat_context_budget_tokens,
                                     tool_mode=self.provider.settings.chat_tool_mode,
                                     coach_backend=self.coach_backend)
        self.step("coordinator", "理解问题", "结合当前问题、此前对话及真实工具结果")
        answer = AgentRuntime(self).invoke(messages)
        from .chat_meals import numbered_meal_table

        table, shown_ids = numbered_meal_table(self.facts) if self.quality['status'] not in {'blocked', 'unverified'} else ('', [])
        return {"type": "answer", "text": f'{answer}\n\n{table}' if table else answer, "cards": self.tools.cards,
                **({'shown_meal_ids': shown_ids} if shown_ids else {}),
                "response_incomplete": self.quality['status'] in {'blocked', 'unverified'},
                "agent_usage": {"model_calls": self.calls, "tool_calls": self.tool_count, "delegations": self.delegate_count},
                "quality": self.quality, "trace": self.trace, "context_manifest": self.context_manifest}
