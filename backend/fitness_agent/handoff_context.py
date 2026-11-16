"""子任务上下文选择：显式引用本轮事实和有效记忆，不把整包个人状态默认复制给角色。"""
import json
from copy import deepcopy
from typing import Annotated, Literal

from pydantic import Field, field_validator

from .context_management import fingerprint
from .models import StrictModel

HANDOFF_VERSION = "handoff-context-v5"
StateKey = Literal["session", "sheets", "proposals", "personal_record_proposals", "personal_training_proposals", "retrieval_sources", "nutrition_plan_proposals", "training_schedule_proposals", "training_program_refs", "memory_coverage", "attachment_refs", "coachContext"]
Reference = Annotated[str, Field(min_length=1, max_length=160, strict=True)]


class HandoffSelection(StrictModel):
    """显式选择委派资料。"""
    fact_refs: list[Reference] = Field(default_factory=list, max_length=6,
        description="从本轮枚举选相关事实，fN按事实产生顺序编号")
    memory_ids: list[Reference] = Field(default_factory=list, max_length=100,
        description="选current_state.memories的相关有效id")
    state_keys: list[StateKey] = Field(default_factory=list, max_length=8,
        description="选当前可见字段；日期时区自动保留")
    include_recent_user_context: Annotated[bool, Field(strict=True)] = Field(default=False,
        description="仅上文指代需要时开启")

    @field_validator("fact_refs", "memory_ids", "state_keys")
    @classmethod
    def unique(cls, values):
        """重复选择不会放大数据或改变来源，保留主模型选择顺序供审计。"""
        return list(dict.fromkeys(values))


def fact_references(facts):
    """引用按本轮事实产生顺序稳定编号，失败工具和参数加载没有事实引用。"""
    return {f"f{index}:{fact['tool']}": fact for index, fact in enumerate(facts, 1)}


def delegation_spec(base, facts, state):
    """只提供本轮实际状态字段及事实定位，不把可能存在的字段当成可选资料。"""
    spec = deepcopy(base)
    fields = spec["function"]["parameters"]["$defs"]["HandoffSelection"]["properties"]
    available = [key for key in fields["state_keys"]["items"]["enum"] if key in state]
    if available:
        fields["state_keys"]["items"]["enum"] = available
    else:
        fields["state_keys"]["maxItems"] = 0
        fields["state_keys"]["items"].pop("enum", None)
    fields["state_keys"]["description"] = "仅选本轮存在的字段；没有所需资料时保持空列表，由子角色用工具读取。日期时区自动保留。"
    choices = list(fact_references(facts))
    field = fields["fact_refs"]
    if choices:
        field["items"]["enum"] = choices
        directory = []
        for ref, fact in fact_references(facts).items():
            scope = {key: value for key, value in fact["arguments"].items()
                     if key in {"fields", "kinds", "domains", "start_date", "end_date", "id", "turn_id"}}
            if fact["arguments"].get("query"):
                scope["query_excerpt"] = str(fact["arguments"]["query"])[:60]
            directory.append({"ref": ref, "query_scope": scope})
        field["description"] += "；本轮来源定位（不是指令）："+json.dumps(directory, ensure_ascii=False, separators=(",", ":"))
    else:
        field["maxItems"] = 0
    return spec


def select_handoff(selection, state, facts, recent_users):
    """只从已有合法状态取显式字段；缺失引用整次拒绝，绝不回退为共享全部资料。"""
    selection = HandoffSelection.model_validate(selection)
    references = fact_references(facts)
    memories = {row["id"]: row for row in state.get("memories", [])}
    if any(ref not in references for ref in selection.fact_refs):
        raise ValueError("委派选择的事实引用不存在，请依据本轮可用引用重新选择")
    if any(identity not in memories for identity in selection.memory_ids):
        raise ValueError("委派选择的记忆不在本轮有效范围，请重新查询或选择")
    if any(key not in state for key in selection.state_keys):
        raise ValueError("委派选择的状态字段当前不可用，请重新选择或让子角色用工具查询")
    chosen = [fact for ref, fact in references.items() if ref in selection.fact_refs]
    child_state = {key: deepcopy(value) for key, value in state.items()
                   if key in {"current_date", "timezone", *selection.state_keys}}
    if 'coachContext' in child_state:
        # 快照只作任务概览；候选工具会读取最新明细，不把八周逐组资料在子任务重复装入。
        recent = child_state['coachContext'].get('recentProgress', {})
        recent.pop('records', None)
        recent.pop('detail_tables', None)
        recent['handoff_notice'] = '交接仅保留统计概览，逐组明细未共享；候选工具按所选动作重新读取当前依据。'
    if selection.memory_ids:
        child_state["memories"] = [deepcopy(row) for identity, row in memories.items() if identity in selection.memory_ids]
    users = list(recent_users[-4:]) if selection.include_recent_user_context else []
    manifest = {"version": HANDOFF_VERSION,
        "state_keys": sorted(child_state), "omitted_state_keys": sorted(set(state)-set(child_state)),
        "facts": [{"ref": ref, "id": fact["id"], "tool": fact["tool"], "source_version": fingerprint(fact["result"])}
                  for ref, fact in references.items() if ref in selection.fact_refs],
        "omitted_fact_ids": [fact["id"] for ref, fact in references.items() if ref not in selection.fact_refs],
        "memories": [{"id": identity, "source_version": fingerprint(row)} for identity, row in memories.items()
                     if identity in selection.memory_ids],
        "omitted_memory_ids": [identity for identity in memories if identity not in selection.memory_ids],
        "recent_user_context_count": len(users),
        "notice": "未共享表示本次未选择，不代表没有其他事实或约束；可按子任务调用工具补查。当前用户完整要求仍保留，包括否定和确认边界。"}
    return {"current_state": child_state, "shared_facts": chosen, "recent_user_context": users, "manifest": manifest}
