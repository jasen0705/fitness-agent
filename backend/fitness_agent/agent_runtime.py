"""LangGraph 对话运行时：模型、工具批次和委派回交分别检查点化。"""
import hashlib
import json
import time
from copy import deepcopy
from datetime import date
from typing import TypedDict

from fastapi import HTTPException
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from .agent_guidance import load_guidance, role_guidance
from .agent_harness import AgentHarness, HarnessBlocked
from .agent_tools import CATALOG, READ_ONLY_TOOLS, READ_TOOLS
from .agents import DELEGATE_SPEC, SPECIALISTS, Delegation, visible_stream_text
from .answer_quality import parse_review, review_context_guidance, review_messages
from .chat_threads import separate_title
from .chat_training_records import record_data_fallback
from .context_management import estimate_tokens, fingerprint
from .db import BudgetExceeded
from .handoff_context import delegation_spec, fact_references, select_handoff
from .model_observations import observe_model_call
from .observability import active_run, error_code, span
from .providers import ConfigurationError, ProviderError
from .query_review import QueryReviewBlocked
from .response_contracts import contract_issue
from .system_actions import RECEIPT_TOOLS
from .tool_loading import LoadTools, validated_tools, visible_specs
from .training_programs import PROGRAM_TOOLS, program_view

RUNTIME_VERSION = 69

DEFAULT_PRELOADED_TOOLS = (
    "get_history",
    "get_training_state",
    "get_body_constraints",
    "get_nutrition_state",
    "record_meal",
    "search_foods",
    "get_memories",
)

REVIEW_CARDS = frozenset({
    "plan_confirm", "training_update", "proposal", "replacement", "nutrition_plan", "training_schedule",
    "training_program", "personal_training", "personal_record", "memory",
})


def initial_coordinator_tools(mode, decision):
    """首轮输入估算和运行共用目录，决策选出的工具仍受协调角色权限约束。"""
    allowed = AgentHarness.frame_tools({"agent": "coordinator"})
    selected = (decision or {}).get("preloaded_tools") or (DEFAULT_PRELOADED_TOOLS if mode == "progressive" else ())
    return allowed, [name for name in selected if name in allowed]


class RunState(TypedDict):
    """仅保存可序列化的数据；连接、回调和密钥不进入检查点。"""
    request: dict
    query_review_mode: str
    answer_review: dict
    frames: list[dict]
    calls: int
    tool_count: int
    delegate_count: int
    facts: list[dict]
    cards: list[dict]
    card_keys: list[str]
    evidence_count: int
    current_state: dict
    message_offset: int
    thread_title: str | None
    answer: str
    messages: list[dict]
    quality: dict
    trace: list[dict]
    context_manifest: dict


class AgentRuntime:
    """共享预算与证据，隔离各 Agent 消息；确定性工具仍控制所有写入权限。"""

    def __init__(self, runner):
        """复用项目现有 provider 和工具，不再增加模型 SDK 或另一套计费逻辑。"""
        self.runner = runner
        self.harness = AgentHarness(runner)
        graph = StateGraph(RunState)
        for name, node in (("prepare_model", self.prepare_model), ("model", self.model),
                           ("tool", self.tool), ("finish", self.finish), ("review", self.review), ("revise", self.revise)):
            graph.add_node(name, node)
            graph.add_conditional_edges(name, self.route)
        graph.add_conditional_edges(START, self.route)
        self.graph = graph

    @staticmethod
    def route(state):
        """按尚未完成的工作调度，不按用户问题关键词分类或指定回答模板。"""
        if not state["frames"]:
            if state["quality"]["status"] == "pending":
                return "review"
            if state["quality"]["status"] == "needs_revision":
                return "revise"
            return END
        frame = state["frames"][-1]
        if frame.get("done"):
            return "finish"
        if frame.get("pending"):
            return "tool"
        return "model" if frame.get("prepared") else "prepare_model"

    def restore(self, state):
        """每个节点从检查点恢复共享状态，避免进程重启后计数和卡片丢失。"""
        state = deepcopy(state)
        runner = self.runner
        for key in ("calls", "tool_count", "delegate_count", "facts", "current_state", "message_offset", "thread_title", "quality", "trace", "context_manifest"):
            setattr(runner, key, state[key])
        reference = state["current_state"].get("current_date")
        runner.tools.reference_date = date.fromisoformat(reference) if reference else None
        runner.tools.cards = state["cards"]
        runner.tools.card_keys = set(state["card_keys"])
        runner.tools.evidence_count = state["evidence_count"]
        return state

    def save(self, state):
        """回写共享结果，并保留现有对话历史接口所需的主 Agent 内部消息。"""
        runner = self.runner
        for key in ("calls", "tool_count", "delegate_count", "facts", "thread_title", "quality", "trace", "context_manifest"):
            state[key] = getattr(runner, key)
        state.update(cards=runner.tools.cards, card_keys=sorted(runner.tools.card_keys),
                     evidence_count=runner.tools.evidence_count)
        if state["frames"]:
            state["messages"] = state["frames"][0]["messages"][state["message_offset"]:]
        runner.messages = state["messages"]
        runner.persist(runner.messages)
        return state

    def invoke(self, messages):
        """已完成请求直接复用；失败请求从最后节点续接，检查点同步落在业务数据库旁。"""
        runner = self.runner
        runner.context_manifest.update(model_attempts=[], model_attempts_version=1)
        config = {"configurable": {"thread_id": f"fitness-chat-v{RUNTIME_VERSION}:{runner.body.request_id}"},
                  "recursion_limit": 160}
        selected = {item["id"] for item in runner.context_manifest["selected"]}
        history = [{"id": group["id"], "count": len(group["messages"])} for group in runner.history_candidates if group["id"] in selected]
        mode = runner.provider.settings.chat_tool_mode
        _, loaded = initial_coordinator_tools(mode, runner.current_state.get("decision_routing"))
        initial = {"request": runner.body.model_dump(), "query_review_mode": runner.provider.settings.chat_query_review,
                   "answer_review": {"mode": runner.review_mode, "model": runner.provider.settings.chat_review_model
                                     if runner.review_enabled else None},
                   "frames": [{"agent": "coordinator", "messages": messages,
                   "history_groups": history, "rounds": runner.execution_limit, "round": 0,
                   "tool_mode": mode, "loaded_tools": loaded}],
                   "calls": 0, "tool_count": 0, "delegate_count": 0,
                   "facts": deepcopy(runner.facts), "cards": [], "card_keys": [], "evidence_count": 0, "current_state": runner.current_state,
                   "message_offset": runner.message_offset, "thread_title": None, "answer": "", "messages": [],
                   "quality": runner.quality, "trace": deepcopy(runner.trace), "context_manifest": runner.context_manifest}
        path = runner.db.path.with_name("chat-checkpoints.sqlite3")
        with SqliteSaver.from_conn_string(str(path)) as saver:
            graph = self.graph.compile(checkpointer=saver)
            saved = graph.get_state(config)
            if saved.values:
                if saved.values["request"] != initial["request"]:
                    raise ValueError("对话请求编号已用于不同内容")
                if saved.next and saved.values.get("query_review_mode") != initial["query_review_mode"]:
                    raise ValueError("查询语义核对模式已变化，请发送新问题；已保存卡片保留")
                if saved.next and saved.values.get("answer_review") != initial["answer_review"]:
                    raise ValueError("回答复查设置已变化，请发送新问题；已保存卡片保留")
                if saved.next and saved.values['context_manifest'].get('coach_backend', 'standard') != initial['context_manifest']['coach_backend']:
                    raise ValueError('教练对话后端已变化，请发送新问题；已保存记录保留')
                if saved.next and saved.values['current_state'].get('decision_routing') != initial['current_state'].get('decision_routing'):
                    # 耗时和缓存身份可变化，只校验决定实际首轮工具的后端、模型和集合。
                    fields = ('provider', 'model', 'preloaded_tools')
                    old = saved.values['current_state'].get('decision_routing') or {}
                    new = initial['current_state'].get('decision_routing') or {}
                    if any(old.get(key) != new.get(key) for key in fields):
                        raise ValueError('决策模型或工具选择已变化，请发送新问题；已保存记录保留')
                self.restore(saved.values)
                own_write = saved.values['current_state'].get('_business_write_checkpoint')
                if saved.next and not own_write and self.revisions(saved.values["current_state"], saved.values['cards']) != self.revisions(initial["current_state"], saved.values['cards']):
                    raise ValueError("相关训练状态已变化，请发送新问题；已生成的卡片保留")
                if saved.next:
                    self.check_versions(saved.values)
                state = graph.invoke(None, config, durability="sync") if saved.next else saved.values
            else:
                state = graph.invoke(initial, config, durability="sync")
        self.save(self.restore(state))
        keep_buffered = runner.review_enabled and not runner.provider.settings.chat_optimistic_stream
        if runner.stream and (keep_buffered or state["quality"]["status"] in {"revised", "blocked", "unverified"}):
            runner.stream(state["answer"])
        return state["answer"]

    @staticmethod
    def revisions(context, cards=()):
        """外部状态改变则拒绝续接；本轮候选造成的前继/头变化交给卡片门禁重验。"""
        owned, pending, nutrition_predecessors, schedule_predecessors = [], list(cards), set(), set()
        while pending:
            card = pending.pop()
            pending.extend(card.get('cards', []))
            if (card.get('nutrition_plan') or {}).get('based_on'):
                nutrition_predecessors.add(card['nutrition_plan']['based_on'])
            if (card.get("training_schedule") or {}).get("based_on"):
                schedule_predecessors.add(card["training_schedule"]["based_on"])
            proposal = card.get('proposal') or ((card.get('training_schedule') or {}).get('preview') or {}).get('training_update') or {}
            if proposal.get('kind') == 'training_update' and proposal.get('target') in {'sheet', 'session'} and proposal.get('target_id'):
                owned.append(proposal)
        predecessors = {(row.get('request') or row.get('continuation') or {}).get('based_on') for row in owned}
        targets = {(row['target'], row['target_id']) for row in owned}
        rows = [context["session"]] if context.get("session") else []
        rows += context.get("sheets", [])
        result = [{k: row.get(k) for k in ("id", "session_id", "status", "revision")} for row in rows]
        result += [{'pending_update_id': row.get('pending_update_id')} for row in rows
            if ('sheet', row.get('id')) not in targets and ('session', row.get('session_id')) not in targets]
        result += [{'proposal': {key: row.get(key) for key in ('id', 'kind', 'status', 'target', 'target_id', 'session_id')}}
            for row in context.get('proposals', []) if row['id'] not in predecessors]
        result += [{'nutrition_proposal': {key: row.get(key) for key in ('id', 'status', 'adoption_ready')}}
            for row in context.get('nutrition_plan_proposals', []) if row['id'] not in nutrition_predecessors]
        result += [{"schedule_proposal": {key: row.get(key) for key in ("id", "status", "adoption_ready")}}
            for row in context.get("training_schedule_proposals", []) if row["id"] not in schedule_predecessors]
        result += [{k: row.get(k) for k in ("id", "status", "updated_at")} for row in context.get("memories", [])]
        if context.get('response_contract'):
            result.append({'response_contract': context['response_contract']})
        if context.get('coachContext'):
            result.append({'coach_context_version': context['coachContext'].get('sourceVersion')})
        return result

    def check_versions(self, state):
        """补查本轮新建立或读过的对象；中断期间人工编辑、采用或撤回后禁止用旧事实续接。"""
        from .training_progression import assess_next_training, progression_observation

        writes = [(index, fact['result']) for index, fact in enumerate(state['facts'])
            if fact['tool'] in RECEIPT_TOOLS and fact['result'].get('write') and fact['result'].get('status') == 'succeeded']
        checkpoint = state.get('current_state', {}).get('_business_write_checkpoint')
        if writes or checkpoint:
            from .system_actions import business_version

            index, receipt = writes[-1] if writes else (-1, {})
            expected = checkpoint['version'] if checkpoint else receipt['business_version']
            if business_version(self.runner.db) != expected:
                raise ValueError('Agent执行后业务数据已有变化，请读取当前状态，不重复旧写入')
            # 写入前已核对旧证据；自己的成功写入使旧快照过期，之后读取的事实仍逐项验证。
            if checkpoint:
                prior_ids = {fact['id'] for fact in self.runner.facts[:checkpoint['fact_count']]}
                remaining_facts = [fact for fact in state['facts'] if fact['id'] not in prior_ids]
            else:
                remaining_facts = state['facts'][index+1:]
            state = {**state, 'facts': remaining_facts, 'cards': []}
        objects = []
        nutrition_replacements = {card['nutrition_plan']['based_on']: card['nutrition_plan']['id'] for card in state['cards']
            if (card.get('nutrition_plan') or {}).get('based_on')}
        schedule_replacements = {card["training_schedule"]["based_on"]: card["training_schedule"]["id"] for card in state["cards"]
            if (card.get("training_schedule") or {}).get("based_on")}
        program_replacements = {fact["result"]["based_on"]: fact["result"]["id"] for fact in state["facts"]
            if fact["tool"] == "propose_training_program" and fact["result"].get("based_on")}
        personal_replacements={fact['result']['based_on']:fact['result']['id'] for fact in state['facts']
            if fact['tool']=='propose_personal_training' and fact['result'].get('based_on')}
        for fact in state["facts"]:
            result, name = fact["result"], fact["tool"]
            if name == 'read_chat_attachment':
                from .chat_attachments import read_saved_attachment, validate_attachment_media

                validate_attachment_media(self.runner.db, self.runner.provider.settings, self.runner.body, result)
                if result.get('turn_id') and fingerprint(read_saved_attachment(self.runner.db,
                        self.runner.provider.settings, self.runner.body, result['turn_id'])) != fingerprint(result):
                    raise ValueError('附件历史识别已变化，请重新核对')
            if name=='get_personal_training_context':
                from .personal_training import get_context

                if get_context(self.runner.db,self.runner.body,fact['arguments'])['context_version']!=result['context_version']:
                    raise ValueError('个人训练上下文已变化，请重新核对')
            personal = (result.get('current_proposal', {}) if name == 'get_personal_training_context' else result
                if name in {'propose_personal_training','get_personal_training_proposal'} else {})
            if personal.get('id'):
                from .personal_training import read_proposal

                current=read_proposal(self.runner.db,self.runner.body,{'id':personal['id']})
                if current['status']=='superseded' and current.get('replaced_by')==personal_replacements.get(personal['id']):
                    continue
                if current['status']!=personal['status'] or personal['status']=='pending' and not current['adoption_ready']:
                    raise ValueError('个人训练候选或依据已变化，请重新读取')
            if name in PROGRAM_TOOLS:
                identity = result.get("program_id") or result.get("id")
                if not identity and program_view(self.runner.db,{},self.runner.body)["programs"] != result["programs"]:
                    raise ValueError("训练周期目录已变化，请发送新问题")
                if identity:
                    current = program_view(self.runner.db, {"id":identity}, self.runner.body)
                    if current["type"] == "proposal":
                        if current.get("replaced_by") == program_replacements.get(identity) and current["status"] == "superseded":
                            continue
                        if current["status"] != result["status"] or result["status"] == "pending" and not current["adoption_ready"]:
                            raise ValueError("周期候选或依据已变化，请发送新问题")
                    program_current,program_result = current.get("program",current),result.get("program",result)
                    if program_current.get("type")=="program" and program_current["context_version"] != program_result["context_version"]:
                        program_id = program_current["id"]
                        own_preparation = any(row["tool"] == "prepare_program_training" and row["result"].get("program_id") == program_id
                            and row["result"].get("before_context_version") == program_result["context_version"]
                            and row["result"].get("context_version") == program_current["context_version"] for row in state["facts"])
                        if not own_preparation:
                            raise ValueError("训练周期或实际完成依据已变化，请发送新问题")
                    if name == "prepare_program_training":
                        objects.append(("sheets",result["sheet_id"],{"revision":result["revision"]}))
            if name in {"get_training_schedule", "get_training_nutrition_move", "get_training_calendar"}:
                from .training_calendar import schedule_state, training_calendar

                current = (training_calendar(self.runner.db, fact["arguments"]) if name == "get_training_calendar" else
                    schedule_state(self.runner.db, fact["arguments"], swap=name == "get_training_nutrition_move", message=self.runner.body,
                                   reference_date=self.runner.tools.reference_date))
                if current["context_version"] != result["context_version"]:
                    raise ValueError("排期、饮食或适用依据已变化，请发送新问题")
                if current.get("current_proposal") != result.get("current_proposal"):
                    previous, latest = result.get("current_proposal") or {}, current.get("current_proposal") or {}
                    predecessor = previous.get("id") if previous.get("status") == "pending" else None
                    owned = latest.get("id") and any((card.get("training_schedule") or {}).get("id") == latest.get("id")
                        and card["training_schedule"].get("sheet_id") == result["id"]
                        and card["training_schedule"].get("based_on") == predecessor for card in state["cards"])
                    if not owned or not latest.get("adoption_ready"):
                        raise ValueError("本主题排期候选已变化，请重新读取当前候选")
            if name in {"propose_training_schedule", "propose_training_nutrition_move", "prepare_training_nutrition_move", "get_training_schedule_proposal"}:
                from .training_calendar import schedule_proposal

                current = schedule_proposal(self.runner.db, result["id"], self.runner.body)
                if schedule_replacements.get(result["id"]) and current["status"] == "superseded" and current.get("replaced_by") == schedule_replacements[result["id"]]:
                    continue
                if current["status"] != result["status"] or result["status"] == "pending" and not current["adoption_ready"]:
                    raise ValueError("排期候选或依据已变化，请发送新问题")
            if name == "get_longitudinal_context":
                from .longitudinal_context import longitudinal_context

                if longitudinal_context(self.runner.db, fact["arguments"])["context_version"] != result["context_version"]:
                    raise ValueError("长期摘要来源、授权或业务日期已变化，请发送新问题")
            if name == "get_profile":
                profile = self.runner.db.get("profile", "me") or {}
                if {key: profile.get(key) for key in fact["arguments"]["fields"]} != result:
                    raise ValueError("本轮读取的个人资料已变化，请发送新问题")
            if name == "get_nutrition_state":
                from .nutrition_planning import nutrition_state

                if nutrition_state(self.runner.db, fact["arguments"])["context_version"] != result["context_version"]:
                    raise ValueError("饮食目标、记录或适用限制已变化，请发送新问题")
            if name == "get_training_summary":
                from .training_analytics import training_analytics

                if training_analytics(self.runner.db, fact["arguments"]) != result:
                    raise ValueError("训练统计来源已变化，请发送新问题")
            if name in {"propose_nutrition_plan", "get_nutrition_plan_proposal"}:
                from .nutrition_planning import proposal_status

                current = proposal_status(self.runner.db, result["id"], self.runner.body)
                if nutrition_replacements.get(result['id']) and current['status'] == 'superseded' and current.get('replaced_by') == nutrition_replacements[result['id']]:
                    continue
                if current["status"] != result["status"] or result["status"] == "pending" and not current["adoption_ready"]:
                    raise ValueError("饮食候选或依据已变化，请发送新问题")
            assessment = progression_observation(fact)
            if assessment:
                current = assess_next_training(self.runner.db,
                    {"id":assessment["sheet_id"],"mode":assessment["mode"]}, self.runner.body)
                if current["assessment_version"] != assessment["assessment_version"]:
                    raise ValueError("进阶依据、规则或当前状态已变化，请发送新问题")
            if name in {"search_evidence", "get_retrieval_source"}:
                from .retrieval import read_evidence, search_evidence

                if name == "search_evidence" and result.get("binding"):
                    from .semantic_retrieval import validate_hybrid_result

                    validate_hybrid_result(self.runner.db, self.runner.provider.settings, self.runner.body, fact["arguments"], result)
                    continue
                try:
                    current = (search_evidence(self.runner.db, self.runner.body, fact["arguments"]) if name == "search_evidence" else
                               read_evidence(self.runner.db, self.runner.body, fact["arguments"]))
                except HTTPException as error:
                    raise ValueError("检索来源已变化或不可用，请发送新问题") from error
                if (current.get("items") != result.get("items") if name == "search_evidence" else current != result):
                    raise ValueError("检索来源已变化或不可用，请发送新问题")
            if name in {"get_personal_records", "get_body_constraints"}:
                from .personal_records import active_body_constraints, query_personal_records

                current = (active_body_constraints(self.runner.db) if name == "get_body_constraints" else
                           query_personal_records(self.runner.db, fact["arguments"], for_agent=True))
                if current != result:
                    raise ValueError("饮食或身体记录已变化，请发送新问题")
            if name in {"prepare_training", "get_training_sheet"}:
                objects.append(("sheets", result.get("id"), result))
            elif name == "get_training_state" and result.get("session_id"):
                objects.append(("sessions", result["session_id"], result))
            elif name == "get_memories":
                from .memory import active_memories

                current = {row["id"]: row for row in active_memories(self.runner.db, self.runner.body, fact["arguments"])}
                if result.get("memories", []) != list(current.values()):
                    raise ValueError("记忆状态已变化，请发送新问题")
        for card in state["cards"]:
            if card.get("personal_record"):
                previous = card["personal_record"]
                current = self.runner.db.get("personal_record_proposals", previous["id"])
                if not current or current["status"] != previous["status"]:
                    raise ValueError("个人记录候选状态已变化，请发送新问题；已生成的卡片保留")
            if card.get("memory"):
                from .memory import list_memories

                current = next((row for row in list_memories(self.runner.db) if row["id"] == card["memory"]["id"]), None)
                if not current or current["status"] != card["memory"]["status"]:
                    raise ValueError("记忆状态已变化，请发送新问题")
            if card.get("sheet"):
                objects.append(("sheets", card["sheet_id"], card["sheet"]))
            if card.get("proposal"):
                proposal = card["proposal"]
                current = self.runner.db.get("proposals", proposal["id"])
                from .training_adjustments import proposal_status

                status = proposal_status(self.runner.db, current) if current and current.get('kind') == 'training_update' else (current or {}).get('status')
                if not current or status != proposal["status"]:
                    raise ValueError("相关建议状态已变化，请发送新问题；已生成的卡片保留")
                if current.get('kind') == 'training_update' and status == 'pending':
                    head = self.runner.db.get('adjustment_heads', current['target']+':'+current['target_id']) or {}
                    if head.get('id') != current['id']:
                        raise ValueError('候选已不是当前版本，请发送新问题；已生成的卡片保留')
                if proposal.get("target"):
                    objects.append(("sheets" if proposal["target"] == "sheet" else "sessions",
                                    proposal["target_id"], {"revision": proposal["revision"]}))
        for kind, identity, previous in objects:
            current = self.runner.db.get(kind, identity)
            if not current or any(previous.get(field) != current.get(field)
                                  for field in ("status", "revision") if field in previous):
                raise ValueError("相关训练状态已变化，请发送新问题；已生成的卡片保留")

    def prepare_model(self, state):
        """先由 Harness 检查边界并预留调用，再将稳定编号落盘供中断续接。"""
        state = self.restore(state)
        frame = state["frames"][-1]
        from .training_progression import missing_progression_answer

        missing = missing_progression_answer(self.runner.facts, state["current_state"].get("response_contract") if frame["agent"] == "coordinator" else None)
        if missing:
            frame.update(done=True, answer=missing)
            return self.save(state)
        specs = visible_specs(self.harness.frame_tools(frame), frame.get('tool_mode', 'full'), frame.get('loaded_tools', [])) + ([delegation_spec(DELEGATE_SPEC, self.runner.facts, self.runner.current_state)] if frame["agent"] == "coordinator" else [])
        self.trim_history(state, frame, specs)
        self.harness.prepare_model(state["frames"][-1])
        return self.save(state)

    def trim_history(self, state, frame, tools):
        """工具结果增长时只移出完整旧轮次，保留系统、本轮状态/问题/工具配对并修正持久化偏移。"""
        runner = self.runner
        while frame.get("history_groups") and estimate_tokens(frame["messages"], tools) + runner.provider.settings.chat_max_output_tokens > runner.provider.settings.chat_context_budget_tokens:
            group = frame["history_groups"].pop(0)
            del frame["messages"][1:1+group["count"]]
            state["message_offset"] -= group["count"]
            runner.message_offset = state["message_offset"]
            runner.context_manifest.setdefault("runtime_omitted_turn_ids", []).append(group["id"])

    def context_allowed(self, agent, key, messages, tools=(), *, output_tokens=None):
        """每个实际调用入口记录预算估算；协调、专职、复查与修订使用相同边界。"""
        runner = self.runner
        estimated = estimate_tokens(messages, tools)
        output_tokens = runner.provider.settings.chat_max_output_tokens if output_tokens is None else output_tokens
        runner.context_manifest.setdefault("model_inputs", []).append({"agent": agent,
            "estimated_tokens": estimated, "tool_count": len(tools), "request_key": key,
            "output_reserved_tokens": output_tokens,
            "tool_names": [tool['function']['name'] for tool in tools],
            "tool_schema_estimated_tokens": estimate_tokens([], tools) - estimate_tokens([], [])})
        return estimated + output_tokens <= runner.provider.settings.chat_context_budget_tokens

    def model(self, state):
        """保留原生消息续接，允许主 Agent 的正文先作为流式草稿显示。"""
        state = self.restore(state)
        runner, frame = self.runner, state["frames"][-1]
        main = frame["agent"] == "coordinator"
        allowed = self.harness.frame_tools(frame)
        delegation = [delegation_spec(DELEGATE_SPEC, runner.facts, runner.current_state)] if main and not frame["final"] else []
        specs = [] if frame["final"] else visible_specs(allowed, frame.get('tool_mode', 'full'), frame.get('loaded_tools', [])) + delegation
        output_tokens = runner.provider.settings.chat_max_output_tokens
        context_budget = runner.provider.settings.chat_context_budget_tokens
        if (specs and frame["round"] == 1 and frame.get("tool_mode") == "full"
                and estimate_tokens(frame["messages"], specs) + output_tokens > context_budget):
            smaller = visible_specs(allowed, "progressive", frame.get("loaded_tools", [])) + delegation
            if estimate_tokens(frame["messages"], smaller) + output_tokens <= context_budget:
                frame["tool_mode"] = "progressive"
                specs = smaller
                if main:
                    runner.context_manifest["tool_mode"] = "progressive"
        bounded = getattr(runner.provider, 'complete_bounded', None)
        if bounded:
            available = runner.provider.settings.chat_context_budget_tokens - estimate_tokens(frame['messages'], specs)
            if available >= min(2400, output_tokens):
                output_tokens = min(output_tokens, available)
        within_budget = self.context_allowed(frame["agent"], frame["request_key"], frame["messages"], specs, output_tokens=output_tokens)
        if not within_budget and specs and runner.facts:
            reason = "工具目录与已有结果已占满本轮上下文；停止扩展工具，依据已取得的原文回答，明确尚未证实的部分；仅按成功回执说明已准备的待确认候选，无回执不得声称完成，不能将待确认说成已采用"
            closing = {"role": "user", "content": reason}
            available = runner.provider.settings.chat_context_budget_tokens - estimate_tokens([*frame['messages'], closing])
            if bounded and available >= min(2400, runner.provider.settings.chat_max_output_tokens):
                output_tokens = min(runner.provider.settings.chat_max_output_tokens, available)
            if available >= output_tokens:
                frame.update(final=True, harness_stop=reason)
                frame["messages"].append(closing)
                specs = []
                within_budget = self.context_allowed(frame["agent"], frame["request_key"], frame["messages"], output_tokens=output_tokens)
                runner.trace.append({"agent": frame["agent"], "tool": "context_finalize", "success": True,
                                     "reason": "保留已有原文与约束，在预算内关闭工具并收尾"})
        if not within_budget:
            message = ('本轮处理未完成：上下文不足，已停止继续调用模型。' +
                ('已经返回的结果保留在对话中，未完成操作不视为成功。' if runner.tools.cards else
                 '本轮没有返回候选；已读取的工具结果保留，训练记录仍可查询。'))
            frame.update(done=True, prepared=False, answer=message, error=message)
            runner.trace.append({"agent": frame["agent"], "tool": "context_budget", "success": False,
                                 "error": "输入估算与输出预留超过上下文预算"})
            return self.save(state)
        runner.step(frame["agent"], "model", "整理回答" if frame["final"] else "判断需要查询或协作的内容")
        raw_text = ""

        def delta(chunk):
            """过滤标题元数据；原始推理和子 Agent 草稿不公开。"""
            nonlocal raw_text
            raw_text += chunk
            runner.stream(visible_stream_text(raw_text))

        previous_delta = getattr(runner.provider, "on_text_delta", None)
        stream_answer = main and (not runner.review_enabled or runner.provider.settings.chat_optimistic_stream)
        # 同批工具的返回值尚未发给模型，不能算作模型已读取的本轮依据。
        frame['observed_fact_count'] = len(runner.facts)
        if runner.stream:
            runner.provider.on_text_delta = delta if stream_answer else None
            if main:
                runner.stream("")
        try:
            try:
                frame['callable_tools'] = [tool['function']['name'] for tool in specs]
                frame['handoff_fact_refs'] = list(fact_references(runner.facts)) if main and not frame['final'] else []
                with observe_model_call(runner, frame['agent'], 'generation', frame):
                    response = (bounded(frame["messages"], specs, frame["request_key"], output_tokens)
                        if bounded and output_tokens < runner.provider.settings.chat_max_output_tokens
                        else runner.provider.complete(frame["messages"], specs, frame["request_key"]))
            except BudgetExceeded:
                if not specs or not runner.facts:
                    raise
                self.check_versions(state)
                reason = "继续附带工具目录的费用预留不足；停止扩展工具，只根据已有证据回答，保留未知和未完成项，不声称已建立尚不存在的候选。回答仍需证据核验。"
                closing = [*frame["messages"], {"role": "user", "content": reason}]
                key = frame["request_key"] + ":budget-final"
                if not self.context_allowed(frame["agent"], key, closing):
                    raise
                frame.update(final=True, harness_stop=reason, messages=closing)
                with observe_model_call(runner, frame['agent'], 'budget_final', frame):
                    response = runner.provider.complete(closing, [], key)
                runner.trace.append({"agent": frame["agent"], "tool": "budget_finalize", "success": True,
                                     "reason": "保留证据、关闭工具，在原费用预算和输出额度内只读收尾"})
        except (ConfigurationError, ProviderError) as error:
            if main:
                raise
            frame.update(done=True, error=str(error), answer="")
            return self.save(state)
        finally:
            if runner.stream:
                runner.provider.on_text_delta = previous_delta
        answer, title = separate_title(response.get("content") or "")
        response["content"] = answer
        frame["messages"].append(response)
        frame.update(prepared=False, pending=deepcopy(response.get("tool_calls") or []))
        # 加载参数仍消耗全局模型调用额度，但不能挤占子任务读取、提案和收尾的业务轮次。
        if not main and frame.get('tool_mode', 'full') == 'progressive' and frame['pending'] and all(
                call.get('function', {}).get('name') == 'load_tools' for call in frame['pending']):
            frame['round'] = max(0, frame['round'] - 1)
        if not frame["pending"]:
            frame.update(done=True, answer=answer or "暂未形成回答，请补充关键条件。")
            if main and runner.generate_title:
                runner.thread_title = title
            if runner.stream and stream_answer and (not runner.review_enabled or answer != visible_stream_text(raw_text)):
                runner.stream(answer)
        else:
            if answer:
                runner.step(frame["agent"], "summary", "继续查询所需资料" if runner.review_enabled else answer)
            if main and runner.stream:
                runner.stream("")
        return self.save(state)

    def tool(self, state):
        """只合并连续只读工具的检查点，写入、加载和委派仍单独提交。"""
        state = self.restore(state)
        frame = state["frames"][-1]
        while True:
            read_only = frame["pending"][0]["function"]["name"] in READ_ONLY_TOOLS
            blocked = self.execute_tool(state, frame)
            if (not read_only or blocked or frame.get("harness_stop") or not frame["pending"]
                    or frame["pending"][0]["function"]["name"] not in READ_ONLY_TOOLS):
                return self.save(state)

    def execute_tool(self, state, frame):
        """校验并执行一个原生工具请求，按顺序回填结果，返回是否触发 Harness 拦截。"""
        name = frame["pending"][0]["function"]["name"]
        safe_name = name if name in CATALOG or name in {'load_tools', 'delegate'} else 'unknown_tool'
        with span('tool', safe_name, agent=frame['agent'], frame=frame) as observation:
            return self._execute_tool(state, frame, observation)

    def _execute_tool(self, state, frame, observation):
        """让已捕获的业务失败也能进入调用链，同时保留原工具返回和副作用。"""
        runner = self.runner
        call = frame["pending"][0]
        name = call["function"]["name"]
        key = hashlib.sha256((frame["request_key"] + call["id"]).encode()).hexdigest()[:32]
        args = {}
        blocked = False
        try:
            args = json.loads(call["function"]["arguments"])
            if name == "delegate" and frame["agent"] == "coordinator":
                request = Delegation.model_validate(args)
                args = request.model_dump()
            elif name == 'load_tools':
                args = LoadTools.model_validate(args).model_dump()
            self.harness.check_tool(frame, name, args)
            if name == 'load_tools':
                loaded = validated_tools(args['names'], self.harness.frame_tools(frame))
                if frame.get("operation") == "training_nutrition_move":
                    loaded = list(dict.fromkeys(["prepare_training_nutrition_move", *loaded]))
                if frame.get("operation") == "training_program":
                    loaded = list(dict.fromkeys([*sorted(PROGRAM_TOOLS), *loaded]))
                frame['loaded_tools'] = loaded
                runner.tool_count += 1
                runner.step(frame['agent'], 'load_tools', f'准备了{len(loaded)}项工具参数，这一步不执行业务')
                runner.trace.append({'agent': frame['agent'], 'tool': 'load_tools', 'args': args, 'success': True,
                                     'kind': 'tool_loading', 'loaded_tools': loaded})
                self.append_result(frame, call, {'loaded_tools': loaded,
                    'notice': '当前集合已替换，完整参数在下一次请求提供；加载未读取或写入业务。system_action可直接执行正式业务操作，无需界面确认。'})
                return False
            if name == "delegate" and frame["agent"] == "coordinator":
                spec = SPECIALISTS[request.agent]
                if not set(request.context.fact_refs) <= set(frame.get("handoff_fact_refs", [])):
                    raise ValueError("本次模型请求未提供所选事实引用，请先读取结果再委派")
                retained = {group["id"] for group in frame.get("history_groups", [])}
                history = [group for group in runner.history_candidates if group["id"] in retained][-4:]
                users = [next((m["content"] for m in group["messages"] if m["role"] == "user"), "") for group in history]
                handoff = select_handoff(request.context, state["current_state"], runner.facts, users)
                handoff["manifest"]["history"] = [{key: group[key] for key in ("id", "source_version")}
                                                     for group in history] if request.context.include_recent_user_context else []
                self.check_versions({"facts": handoff["shared_facts"], "cards": [], "current_state": state['current_state']})
                if request.context.memory_ids:
                    from .memory import active_memories

                    current_memories = {row["id"]: row for row in active_memories(runner.db, runner.body, {"limit": 100})}
                    if any(current_memories.get(row["id"]) != row for row in handoff["current_state"]["memories"]):
                        raise ValueError("委派选择的记忆已变化或不再可用，请发送新问题")
                runner.delegate_count += 1
                runner.step(spec.name, "delegate", spec.label + "：" + request.task)
                runner.trace.append({"agent": "coordinator", "tool": "delegate", "args": request.model_dump(),
                                     "route": spec.name, "reason": request.reason or request.task, "success": True})
                # 明确选择不解除工具权限；完整当前要求保留，避免丢失否定与确认条件。
                runner.context_manifest.setdefault("handoffs", []).append({"agent": spec.name, "operation":request.operation, "task": request.task,
                    **handoff["manifest"]})
                guidance = role_guidance(spec.name) + "\n" + spec.instruction
                if request.operation == "training_program":
                    guidance += "\n" + load_guidance("training_program")
                child_messages = [{"role": "system", "content": guidance},
                                  {"role": "user", "content": json.dumps({"user_request": runner.body.text,
                                   "recent_user_context": handoff["recent_user_context"], "task": request.task, "session_id": runner.body.session_id,
                                   "current_state": handoff["current_state"], "shared_facts": self.evidence(handoff["shared_facts"]),
                                   "operation":request.operation,
                                   "context_selection_notice": handoff["manifest"]["notice"]}, ensure_ascii=False)}]
                state["frames"].append({"agent": spec.name, "messages": child_messages, "round": 0,
                                        "tool_mode": 'full' if request.operation == 'personal_training' else frame.get('tool_mode', 'full'), "operation":request.operation,
                                        # 专项工具直接提供参数；系统执行入口仍可按需加载，事实校验保持。
                                        "loaded_tools": sorted(self.harness.frame_tools({'agent': spec.name, 'operation': request.operation}))
                                            if request.operation == 'personal_training' else [*sorted(PROGRAM_TOOLS),"get_next_training","propose_next_training"]
                                            if request.operation == "training_program" else ["prepare_training_nutrition_move"] if request.operation == "training_nutrition_move" else [],
                                        "rounds": min((6 if request.operation == "training_program" else self.harness.child_rounds) + (frame.get('tool_mode', 'full') == 'progressive'), runner.execution_limit - runner.calls - 1),
                                        "first_fact": len(runner.facts), "observation_delegate": runner.delegate_count})
                if (run := active_run.get()) is not None:
                    run.delegate(state["frames"][-1])
                return False
            runner.tool_count += 1
            runner.step(frame["agent"], name, CATALOG[name][1].split("；", 1)[0])
            started = time.monotonic()
            if name == 'propose_personal_training':
                from .personal_training import PersonalContextMismatch, PersonalTrainingProposal, query_for

                proposal = PersonalTrainingProposal.model_validate(args)
                query = query_for(proposal).model_dump(mode='json')
                observed = runner.facts[frame.get('first_fact', 0):frame.get('observed_fact_count', 0)]
                if not any(fact['tool'] == 'get_personal_training_context'
                    and fact['result'].get('query') == query
                    and fact['result'].get('context_version') == proposal.context_version for fact in observed):
                    raise PersonalContextMismatch(query)
            from .system_actions import is_write_action

            writing = (name in RECEIPT_TOOLS and name != 'system_action'
                or name == 'system_action' and args.get('mode') == 'execute' and is_write_action(args.get('action', '')))
            checkpoint_write = writing or (state['current_state'].get('_business_write_checkpoint')
                and name not in RECEIPT_TOOLS and name not in READ_ONLY_TOOLS)
            if checkpoint_write:
                self.check_versions(state)
            result = runner.tools.invoke(name, args, key)
            if observation is not None:
                observation["operation"] = "write" if writing else "read" if name in READ_ONLY_TOOLS else "prepare"
                if result.get("error"):
                    observation.update(status="error", error_code="tool_result_error")
            if name == 'get_history' and frame['agent'] == 'coordinator' and args.get('show_records') is True and result.get('performances'):
                card_key = 'history:' + json.dumps(args, sort_keys=True)
                runner.tools.add_card(card_key, {'type': 'stat', 'text': '', 'show_training_records': True,
                                                'performances': result['performances']})
            if name == 'record_training_attachment':
                runner.current_state.setdefault('attachment', {})['record_result'] = result
            runner.trace.append({"agent": frame["agent"], "tool": name, "args": args, "success": not bool(result.get("error")),
                                 "latency_ms": round((time.monotonic() - started) * 1000, 2)})
            runner.facts.append({"id": key, "agent": frame["agent"], "tool": name, "arguments": args, "result": result})
            if not result.get('error') and checkpoint_write:
                from .system_actions import business_version

                state['current_state']['_business_write_checkpoint'] = {'version': business_version(runner.db), 'fact_count': len(runner.facts)}
            if name == "get_longitudinal_context":
                includes_training = 'training' in result['scope']['domains']
                show_records = frame['agent'] == 'coordinator' and args.get('show_records') is True
                if not includes_training or show_records:
                    runner.tools.add_card('longitudinal:' + result['context_version'], {
                        'type': 'longitudinal_context', 'text': '', 'show_training_records': show_records,
                        'longitudinal_context': {'id': result['context_version'], 'arguments': result['scope']}})
                runner.context_manifest.setdefault("longitudinal_sources", []).append({
                    "context_version": result["context_version"], "scope": result["scope"],
                    "effective_range": result["effective_range"], "sources": {
                        domain: {field: source[field] for field in ("records", "source_digest")}
                        for domain, source in result["sources"].items()}})
            if name in {"search_evidence", "get_retrieval_source"}:
                for item in result.get("items", [result] if name == "get_retrieval_source" else []):
                    runner.context_manifest.setdefault("retrieval_sources", []).append({field: item.get(field)
                        for field in ("id", "source_id", "source_version", "collection", "event_date")})
                    runner.context_manifest["retrieval_sources"][-1]["reason"] = "current_scope_filtered_source"
            runner.step(frame["agent"], "result", CATALOG[name][1].split("；", 1)[0]
                        + ("未完成，请查看限制" if result.get("error") else "已完成"))
        except (ValidationError, ValueError, KeyError, HTTPException) as error:
            if observation is not None:
                observation.update(status="error", error_code=error_code(error))
            from .personal_training import PersonalContextMismatch

            detail = error.detail if isinstance(error, HTTPException) else "工具参数格式无效" if isinstance(error, ValidationError) else str(error)
            result = {"error": detail}
            if isinstance(error, PersonalContextMismatch):
                result['recovery'] = {'tool': 'get_personal_training_context', 'arguments': error.query,
                    'notice': '先核对这些动作符合本人原话，再按此精确窗口读取；收到结果后绑定返回query/context_version提交，不能同批预填。'}
            if isinstance(error, ValidationError):
                # 只回传字段路径和错误类型，供模型按原schema修正，不回显输入值、上下文或原始错误正文。
                result["validation_issues"] = [{"path": ".".join(map(str, issue["loc"])), "type": issue["type"]}
                    for issue in error.errors(include_input=False, include_context=False, include_url=False)[:5]]
            runner.trace.append({"agent": frame["agent"], "tool": name, "args": args, "success": False, "error": detail})
            if isinstance(error, QueryReviewBlocked):
                result["query_review"] = error.report
                runner.trace[-1]["query_review"] = error.report
            if isinstance(error, HarnessBlocked):
                blocked = True
                runner.step(frame["agent"], "blocked", "执行保护：" + detail)
        self.append_result(frame, call, result)
        return blocked

    @staticmethod
    def evidence(facts, *, for_review=False):
        """证据最多占帧字符上限的一半；超额给重查定位，最终仍受模型上下文预算检查。"""
        packets, remaining, seen = [], AgentHarness.shared_evidence_chars, set()
        for fact in facts:
            from .retrieval import evidence_for_model

            packet = {k: fact[k] for k in ("id", "tool", "arguments")}
            candidate_seen = set(seen)
            result = evidence_for_model(fact["result"], candidate_seen) if fact["tool"] == "search_evidence" else fact["result"]
            if not for_review and fact["tool"] in {"propose_next_training", "propose_training_update"}:
                from .training_adjustments import proposal_for_model

                result = proposal_for_model(result)
            if not for_review and fact["tool"] in {"propose_personal_training", "get_personal_training_proposal"}:
                from .personal_training import personal_proposal_for_model

                result = personal_proposal_for_model(result)
            if fact["tool"] == "get_longitudinal_context" and "context_version" in result:
                from .longitudinal_context import longitudinal_evidence

                identity = ("longitudinal:"+result["context_version"], result["version"])
                result = longitudinal_evidence(result, summary_seen=identity in candidate_seen)
                candidate_seen.add(identity)
            if fact['tool'] in RECEIPT_TOOLS:
                from .system_actions import result_for_model

                result = result_for_model(result)
            if fact["tool"] == "get_nutrition_state" and "context_version" in result:
                from .nutrition_planning import nutrition_for_model

                result = nutrition_for_model(result)
            if fact["tool"] == "get_training_summary":
                from .training_context import training_for_model

                result = training_for_model(result, max_chars=min(9000, remaining))
            if fact['tool'] == 'get_history':
                from .training_context import history_for_model

                result = history_for_model(result, max_chars=min(9000, remaining))
            if fact['tool'] == 'get_personal_training_context':
                from .personal_training import context_for_model

                result = context_for_model(result)
            size = len(json.dumps(result, ensure_ascii=False))
            if size <= remaining:
                packet["result"] = result
                remaining -= size
                seen = candidate_seen
            else:
                packet["omitted"] = "结果过长；按工具名与参数重新查询原始证据，不把子 Agent 转述当原文"
            packets.append(packet)
        return packets

    @staticmethod
    def append_result(frame, call, result):
        """每个工具请求都补齐原生结果消息，超出上下文的结果明确报缺口。"""
        from .retrieval import evidence_for_model

        if call.get("function", {}).get("name") in {"propose_personal_training", "get_personal_training_proposal"}:
            from .personal_training import personal_proposal_for_model

            result = personal_proposal_for_model(result)
            if call['function']['name'] == 'get_personal_training_proposal' and result.get('plan'):
                context_calls = {item['id'] for message in frame['messages'] if message['role'] == 'assistant'
                    for item in message.get('tool_calls', []) if item['function']['name'] == 'get_personal_training_context'}
                for message in reversed(frame['messages']):
                    if message['role'] == 'tool' and message.get('tool_call_id') in context_calls:
                        try:
                            previous = json.loads(message['content']).get('current_proposal')
                        except (ValueError, AttributeError):
                            continue
                        if previous == result:
                            # 原始事实不变；仅相同帧已保留的完整候选以原生工具消息定位替代重复正文。
                            result = {key: result[key] for key in ('id', 'status', 'adoption_ready')} | {
                                'same_as': {'tool_call_id': message['tool_call_id'], 'path': 'current_proposal'}}
                            break

        if call.get("function", {}).get("name") in {"propose_next_training", "propose_training_update"}:
            from .training_adjustments import proposal_for_model

            result = proposal_for_model(result)
        if call.get("function", {}).get("name") == "search_evidence":
            seen = set()
            for message in frame["messages"]:
                if message["role"] != "tool":
                    continue
                try:
                    previous = json.loads(message["content"])
                    if isinstance(previous, dict):
                        seen.update((item["id"], item["source_version"]) for item in previous.get("items", [])
                                    if isinstance(item, dict) and item.get("quote") and item.get("id") and item.get("source_version"))
                except (ValueError, TypeError):
                    continue
            result = evidence_for_model(result, seen)
        if call.get("function", {}).get("name") == "get_nutrition_state" and "context_version" in result:
            from .nutrition_planning import nutrition_for_model

            result = nutrition_for_model(result)
        if call.get('function', {}).get('name') == 'get_personal_training_context' and 'context_version' in result:
            from .personal_training import context_for_model

            result = context_for_model(result)
        remaining = max(2000, AgentHarness.context_chars - len(json.dumps(frame["messages"], ensure_ascii=False)))
        if call.get('function', {}).get('name') == 'get_history':
            from .training_context import history_for_model

            result = history_for_model(result, max_chars=min(9000, remaining))
        if call.get("function", {}).get("name") == "get_training_summary":
            from .training_context import training_for_model

            result = training_for_model(result, max_chars=min(9000, remaining))
        if call.get('function', {}).get('name') in RECEIPT_TOOLS:
            from .system_actions import result_for_model

            result = result_for_model(result, max_chars=min(9000, remaining))
        encoded = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        # 整单原始核对和子任务回交共用有界证据额度，其余工具保持原消息上限。
        limit = AgentHarness.shared_evidence_chars if call.get("function", {}).get("name") in {"get_next_training", "prepare_program_training", "get_personal_training_context", "delegate"} else 22000
        if len(encoded) > min(limit, remaining):
            encoded = json.dumps({"error": "结果过多，请使用关键词或分页缩小查询", "truncated": True}, ensure_ascii=False)
        frame["messages"].append({"role": "tool", "tool_call_id": call["id"], "content": encoded})
        frame["pending"].pop(0)

    def should_review(self, state):
        """只有写入、候选、输出契约或已读取的身体限制触发分级复查。"""
        runner = self.runner
        if not runner.review_enabled:
            return False
        if runner.review_mode == "always":
            return True
        return bool(
            state["current_state"].get("response_contract")
            or any(card["type"] in REVIEW_CARDS for card in runner.tools.cards)
            or any(fact["tool"] not in READ_ONLY_TOOLS or
                   (fact["tool"] == "get_body_constraints" and fact["result"].get("constraints"))
                   for fact in runner.facts)
        )

    def finish(self, state):
        """子 Agent 回交可核对证据，主 Agent 回交最终答案；共享计数不会在委派时重置。"""
        state = self.restore(state)
        runner, child = self.runner, state["frames"].pop()
        if not state["frames"]:
            from .training_progression import missing_progression_answer

            missing = missing_progression_answer(runner.facts, state["current_state"].get("response_contract"))
            state["answer"] = missing or child["answer"]
            if missing:
                runner.quality.update(status="blocked", issues=[{"claim": "下一次进阶安排", "reason": "必要信息未完成核对，已保留明确缺项", "evidence_id": None}])
                runner.trace.append({"agent": "coordinator", "tool": "progression_guard", "success": False, "reason": "进阶依据未齐，只返回可核对缺项"})
            elif child.get('error'):
                runner.quality.update(status='blocked', issues=[{'claim': '本轮处理', 'reason': child['error'], 'evidence_id': None}])
            else:
                review_required = self.should_review(state)
                runner.quality["status"] = "pending" if review_required else "not_required"
                issue = contract_issue(state['answer'], state['current_state'].get('response_contract'))
                if issue and not review_required:
                    runner.quality.update(status='blocked', issues=[issue])
                    state['answer'] = '本次回答未满足约定的JSON格式。业务写入状态以实际执行回执为准，回答格式失败不会回滚已完成操作。'
                    runner.trace.append({'agent': 'coordinator', 'tool': 'response_contract', 'success': False})
            self.sync_answer(state)
        else:
            if (run := active_run.get()) is not None:
                observation = run.delegate(child)
                if child.get("error"):
                    observation.update(status="degraded", error_code="delegate_incomplete")
                run.end(observation)
            facts = runner.facts[child["first_fact"]:]
            result = {"agent": SPECIALISTS[child["agent"]].label, "answer": child["answer"],
                      "verified_summaries": [{"tool": f["tool"], "arguments": f["arguments"], "summary": f["result"]["summary"]}
                                             for f in facts if "summary" in f["result"] and f["result"].get("kind") != "training_update"],
                      "evidence": self.evidence(facts),
                      "notice": "子 Agent 分析与实际执行回执分别提供；已完成写入无需再点确认，候选本身不等于生效"}
            if child.get("error"):
                result.update(error=child["error"], notice="子 Agent 中断，不代表资料已查证；已有证据仍可核对")
                runner.trace.append({"agent": child["agent"], "tool": "delegate_result", "success": False, "error": child["error"]})
            parent = state["frames"][-1]
            self.append_result(parent, parent["pending"][0], result)
            runner.step(parent["agent"], "result", "协作未完成，请查看限制" if child.get("error") else "协作已完成")
        return self.save(state)

    def review(self, state):
        """独立上下文复查公开候选，最多两次检查与一次修订，共享原调用预算。"""
        state = self.restore(state)
        runner = self.runner
        if runner.calls >= runner.max_calls:
            return self.unverified(state, "核验额度不足")
        # 已完成检查点前崩溃时，原生 provider 会按相同请求与上下文复用缓存。
        packet = self.review_packet(state)
        key = f"{runner.body.request_id}:review:{runner.quality['review_calls']}"
        previous_delta = getattr(runner.provider, "on_text_delta", None)
        runner.provider.on_text_delta = None
        runner.step("reviewer", "review", "核对回答、原始证据及操作状态")
        runner.calls += 1
        runner.quality["review_calls"] += 1
        try:
            messages = review_messages(packet)
            output_tokens = runner.provider.settings.chat_max_output_tokens
            bounded = getattr(runner.provider, 'complete_review_bounded', None)
            available = runner.provider.settings.chat_context_budget_tokens - estimate_tokens(messages)
            if bounded and available >= min(2400, output_tokens):
                output_tokens = min(output_tokens, available)
            if not self.context_allowed("reviewer", key, messages, output_tokens=output_tokens):
                raise ValueError("核验上下文预算不足")
            review_call = getattr(runner.provider, "complete_review", None)
            with observe_model_call(runner, 'reviewer', 'review'):
                response = (bounded(messages, key, output_tokens) if bounded and output_tokens < runner.provider.settings.chat_max_output_tokens
                    else review_call(messages, key) if review_call else runner.provider.complete(messages, [], key))
            from .answer_quality import evidence_identifiers

            verdict = parse_review(response, evidence_identifiers(packet))
            issue = contract_issue(state['answer'], state['current_state'].get('response_contract'))
            if issue:
                verdict = {'status': 'block' if verdict['status'] == 'block' else 'revise',
                    'issues': [issue, *verdict['issues']][:8]}
                runner.trace.append({'agent': 'reviewer', 'tool': 'response_contract', 'success': False})
            candidate_check = packet.get('candidate_answer_check')
            if candidate_check and (not candidate_check['candidate_current'] or any(not row['matched'] for row in candidate_check['fields'].values())):
                verdict = {'status': 'block' if verdict['status'] == 'block' else 'revise', 'issues': [{
                    'claim': '候选参数摘要', 'reason': '本地核对发现参数与当前持久化候选不符或候选已失效；请按candidate_answer_check核对，不得自行采用。',
                    'evidence_id': candidate_check['evidence_id']}, *verdict['issues']][:8]}
        except (ProviderError, ConfigurationError, ValueError):
            return self.unverified(state, "核验服务未完成或返回无效结果")
        finally:
            runner.provider.on_text_delta = previous_delta
        runner.quality["issues"] = verdict["issues"]
        runner.trace.append({"agent": "reviewer", "tool": "review", "success": True, "verdict": verdict["status"]})
        if verdict["status"] == "pass":
            runner.quality["status"] = "revised" if runner.quality["revision_count"] else "passed"
        elif verdict["status"] == "revise" and not runner.quality["revision_count"] and runner.calls + 2 <= runner.max_calls:
            runner.quality["status"] = "needs_revision"
        else:
            runner.quality["status"] = "blocked"
            only_summaries = bool(runner.tools.cards) and all(card["type"] == "longitudinal_context" for card in runner.tools.cards)
            state["answer"] = ("这次文字回答仍有依据缺口。已查到的记录汇总可在下方核对；未作训练或饮食安排。" if only_summaries else
                               "回答中的依据或执行条件仍有缺口，这次没能完成分析。你可以让我重新分析同一问题，或补充希望优先解决的部分。")
            state['answer'] = record_data_fallback(runner.tools.cards, state['current_state'].get('attachment'),
                                                   request=runner.body.text, facts=runner.facts) or state['answer']
        self.sync_answer(state)
        return self.save(state)

    def unverified(self, state, reason):
        """核验失败时收起未核实正文，不假称已通过，也不自动采用候选。"""
        runner = self.runner
        runner.quality.update(status="unverified", issues=[{"claim": "回答核验", "reason": reason, "evidence_id": None}])
        only_summaries = bool(runner.tools.cards) and all(card["type"] == "longitudinal_context" for card in runner.tools.cards)
        state["answer"] = ("这次文字回答未完成证据核验。已查到的记录汇总可在下方核对；未作训练或饮食安排。" if only_summaries else
                           "这次分析没能完成，暂时无法给出可靠结论。你可以让我重新分析同一问题，或补充希望优先解决的部分。")
        state['answer'] = record_data_fallback(runner.tools.cards, state['current_state'].get('attachment'),
                                               request=runner.body.text, facts=runner.facts) or state['answer']
        runner.trace.append({"agent": "reviewer", "tool": "review", "success": False, "error": reason})
        self.sync_answer(state)
        return self.save(state)

    def revise(self, state):
        """根据复查问题只修订正文，不调用工具、不改动训练或记忆。"""
        state = self.restore(state)
        runner = self.runner
        if runner.calls + 2 > runner.max_calls:
            return self.unverified(state, "修订与再次核验额度不足")
        packet = {**self.review_packet(state), "issues": runner.quality["issues"]}
        messages = [{"role": "system", "content": role_guidance("coordinator") + "\n围绕本轮完整request修订回答，仅改有依据的问题；保留仍有效的结论、证据和有针对性的追问。不把判断或建议改成记录清单，也不把记录查询改成建议。修订是本次内部过程，不对用户说上一条答错了。没有写入权限；缺口保持缺失。只输出给用户的正文。"+review_context_guidance(packet)},
                    {"role": "user", "content": json.dumps(packet, ensure_ascii=False, separators=(',', ':'))}]
        runner.step("coordinator", "revise", "根据证据缺口修订回答")
        previous_delta = getattr(runner.provider, "on_text_delta", None)
        runner.provider.on_text_delta = None
        runner.calls += 1
        try:
            output_tokens = runner.provider.settings.chat_max_output_tokens
            bounded = getattr(runner.provider, 'complete_bounded', None)
            available = runner.provider.settings.chat_context_budget_tokens - estimate_tokens(messages)
            if bounded and available >= min(2400, output_tokens):
                output_tokens = min(output_tokens, available)
            if not self.context_allowed("revision", f"{runner.body.request_id}:revision", messages, output_tokens=output_tokens):
                raise ValueError("修订上下文预算不足")
            with observe_model_call(runner, 'coordinator', 'revision'):
                response = (bounded(messages, [], f"{runner.body.request_id}:revision", output_tokens)
                    if bounded and output_tokens < runner.provider.settings.chat_max_output_tokens
                    else runner.provider.complete(messages, [], f"{runner.body.request_id}:revision"))
            if response.get("tool_calls") or not response.get("content", "").strip():
                raise ValueError("修订必须仅含公开正文")
            state["answer"] = separate_title(response["content"])[0]
            runner.quality.update(status="pending", revision_count=1)
        except (ProviderError, ConfigurationError, ValueError):
            return self.unverified(state, "修订未完成")
        finally:
            runner.provider.on_text_delta = previous_delta
        self.sync_answer(state)
        return self.save(state)

    def review_packet(self, state):
        """追问复查保留历史只读证据和公开对话，最新有效记忆覆盖旧观测。"""
        runner = self.runner
        calls, prior = {}, []
        conversation = []
        for message in runner.previous:
            if message["role"] == "assistant":
                calls.update({call["id"]: call["function"] for call in message.get("tool_calls") or []})
            if message["role"] in {"user", "assistant"} and not message.get("tool_calls"):
                conversation.append({"role": message["role"], "content": (message.get("content") or "")[:2000]})
            function = calls.get(message.get("tool_call_id")) if message["role"] == "tool" else None
            if function and function["name"] in READ_TOOLS:
                try:
                    args, result = json.loads(function["arguments"]), json.loads(message["content"])
                except (ValueError, TypeError):
                    continue
                if isinstance(result, dict) and result.get("requires_refresh"):
                    continue
                identity = "prior-" + hashlib.sha256(json.dumps({"tool": function["name"], "args": args, "result": result},
                                                        ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:32]
                prior.append({"id": identity, "tool": function["name"], "arguments": args, "result": result})
        from .answer_quality import candidate_answer_check, review_cards

        evidence = self.evidence(runner.facts, for_review=True)
        packet = {"request": runner.body.text, "answer": state["answer"], "current_state": state["current_state"],
                "cards": review_cards(runner.tools.cards, evidence=evidence), "evidence": evidence, "execution_trace": runner.trace,
                "prior_evidence": self.evidence(prior[-8:]), "conversation": conversation[-8:]}
        check = candidate_answer_check(runner.db, state['current_state'].get('response_contract'), state['answer'], runner.tools.cards, runner.facts)
        if check:
            packet['candidate_answer_check'] = check
        return packet

    @staticmethod
    def sync_answer(state):
        """历史只保存最终可公开的回答，未通过的候选不作为下轮事实继续传播。"""
        for message in reversed(state["messages"]):
            if message["role"] == "assistant" and not message.get("tool_calls"):
                if message.get("content") != state["answer"]:
                    message.pop("reasoning_content", None)
                message["content"] = state["answer"]
                return
        state["messages"].append({"role": "assistant", "content": state["answer"]})
