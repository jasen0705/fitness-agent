"""模型上下文投影：原始对话留档，旧事实失效，按完整轮次装配有预算的历史。"""
import hashlib
import json
from copy import deepcopy

from .chat_threads import context_key
from .db import encode, now
from .response_contracts import DECLARATION, declared_fields

CONTEXT_VERSION = "context-v15"
# shortcut: 自动候选限最近40轮，更早资料需按来源检索，不宣称无限记忆。
HISTORY_LIMIT = 40
PERSONAL_TOOLS = frozenset({"get_longitudinal_context", "get_personal_records", "get_personal_record_proposal", "get_body_constraints", "propose_personal_record", "get_profile", "search_evidence", "get_retrieval_source", "get_next_training", "propose_next_training", "get_nutrition_state", "get_nutrition_plan_proposal", "propose_nutrition_plan"})
PERSONAL_TOOLS |= {"get_training_calendar", "get_training_schedule", "get_training_nutrition_move", "propose_training_schedule", "propose_training_nutrition_move", "get_training_schedule_proposal", "prepare_training_nutrition_move"}
PERSONAL_TOOLS |= {"get_training_program", "propose_training_program", "prepare_program_training"}
PERSONAL_TOOLS |= {"get_personal_training_context", "propose_personal_training", "get_personal_training_proposal"}
PERSONAL_TOOLS |= {"read_chat_attachment", "record_meal"}
MUTABLE_TOOLS = PERSONAL_TOOLS | {"get_memories", "get_history", "get_training_summary", "get_training_state",
                                "get_training_sheet", "get_jobs", "propose_memory", "prepare_training",
                                "propose_training_update", "propose_change", "propose_record"}


def fingerprint(value):
    """派生结果绑定源内容，修改、删除、授权和算法版本变化均能使缓存失效。"""
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def estimate_tokens(messages, tools=()):
    """按HTTPX紧凑JSON的UTF-8字节估算并预留封装；保留正文空白，非实测token。"""
    payload = json.dumps({"messages": messages, "tools": list(tools)}, ensure_ascii=False,
                         allow_nan=False, separators=(",", ":"))
    return len(payload.encode("utf-8")) + 64 * (len(messages) + 1)


def referenced_tools(value):
    """递归检查委派回交的证据工具名，避免仅清理主 Agent 直接查询。"""
    if isinstance(value, list):
        return set().union(*(referenced_tools(item) for item in value)) if value else set()
    if not isinstance(value, dict):
        return set()
    names = {value["tool"]} if isinstance(value.get("tool"), str) else set()
    for child in value.values():
        if isinstance(child, (dict, list)):
            names.update(referenced_tools(child))
    return names


def personal_proposal_ids(card, field="personal_record"):
    """候选定位只保留编号，内容由用户本轮需要时再查，不随普通聊天重放。"""
    if not isinstance(card, dict):
        return []
    own = [card[field]["id"]] if card.get(field) else []
    return own + [identity for child in card.get("cards", []) for identity in personal_proposal_ids(child, field)]


def retrieval_locators(value):
    """历史只保留证据定位及版本，不为指代追问自动重放私有摘录。"""
    if isinstance(value, list):
        return [item for child in value for item in retrieval_locators(child)]
    if not isinstance(value, dict):
        return []
    own = [{key: value.get(key) for key in ("id", "collection", "source_id", "source_version", "event_date")}]
    if not all(value.get(key) for key in ("id", "collection", "source_version")):
        own = []
    return own + [item for child in value.values() if isinstance(child, (dict, list)) for item in retrieval_locators(child)]


def training_proposal_refs(card):
    """只从真实卡片层级保留训练候选定位，不从资料自由文本提取状态、标题或参数。"""
    if not isinstance(card, dict):
        return []
    proposal = card.get('proposal') or ((card.get('training_schedule') or {}).get('preview') or {}).get('training_update') or {}
    if not isinstance(proposal, dict):
        proposal = {}
    own = []
    if (proposal.get('kind') == 'training_update' and proposal.get('target') in {'sheet', 'session'}
            and all(isinstance(proposal.get(key), str) and 0 < len(proposal[key]) <= 128 for key in ('id', 'target_id'))):
        own = [{key: proposal[key] for key in ('id', 'target', 'target_id')}]
    return own + [ref for child in card.get('cards', []) for ref in training_proposal_refs(child)]


def project_turn(turn):
    """移除历史推理与过期观测，个人记录轮次不自动重放其原话、参数和旧分析。"""
    from .system_actions import RECEIPT_TOOLS

    messages = deepcopy(turn.get("model_messages") or [
        {"role": "user", "content": turn.get("text", "")},
        {"role": "assistant", "content": (turn.get("card") or {}).get("text", "")}])
    calls, names, locators, latest_locators = {}, set(), retrieval_locators(turn.get("card")), []
    schedule_sheets, saved_personal_records = [], []
    personal_action = False
    carb_cycle_calculation = None
    for message in messages:
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            calls[call.get("id")] = function.get("name")
            names.add(function.get("name"))
        if message.get("role") == "tool":
            try:
                result = json.loads(message.get("content") or "null")
                names.update(referenced_tools(result))
                tool = calls.get(message.get("tool_call_id"))
                packets = result.get("evidence", []) if tool == "delegate" and isinstance(result, dict) else [{"tool": tool, "result": result}]
                if not isinstance(packets, list):
                    packets = []
                for packet in packets:
                    if not isinstance(packet, dict):
                        continue
                    name, value = packet.get("tool"), packet.get("result")
                    if not isinstance(value, dict):
                        continue
                    action = value.get('action')
                    if name == "search_foods" and value.get("personal_foods"):
                        personal_action = True
                    if name == "calculate_carb_cycle" and isinstance(value.get("calculation"), dict):
                        carb_cycle_calculation = value["calculation"]
                    if name in RECEIPT_TOOLS and isinstance(action, str) and ' /api/personal-records' in action:
                        personal_action = True
                        saved = value.get('result')
                        if (value.get('write') and value.get('status') == 'succeeded' and isinstance(saved, dict)
                                and isinstance(saved.get('id'), str) and action in {
                                    'POST /api/personal-records', 'PUT /api/personal-records/{identity}'}):
                            saved_personal_records.append(saved['id'])
                    if name in {"get_training_schedule", "get_training_nutrition_move"} and isinstance(value.get("id"), str):
                        schedule_sheets.append(value["id"])
                    if name == "get_training_calendar":
                        schedule_sheets.extend(row["id"] for row in value.get("items", []) if isinstance(row, dict) and isinstance(row.get("id"), str))
                current_locators = retrieval_locators(result)
                locators.extend(current_locators)
                if current_locators:
                    latest_locators = current_locators
            except (ValueError, TypeError):
                pass
    proposal_ids = personal_proposal_ids(turn.get("card"))
    nutrition_ids = personal_proposal_ids(turn.get("card"), "nutrition_plan")
    schedule_ids = personal_proposal_ids(turn.get("card"), "training_schedule")
    program_ids = personal_proposal_ids(turn.get("card"), "training_program")
    personal_training_ids = personal_proposal_ids(turn.get("card"), "personal_training")
    schedule_sheets = list(dict.fromkeys(reversed(schedule_sheets)))[:3][::-1]
    training_refs = training_proposal_refs(turn.get('card'))
    unique_locators = {}
    for item in latest_locators or locators:
        unique_locators.pop(item["id"], None)
        unique_locators[item["id"]] = item
    locators = list(unique_locators.values())[-20:]
    summary_ids = personal_proposal_ids(turn.get("card"), "longitudinal_context")
    attachment = turn.get('attachment') or {}
    attachment_ref = {'turn_id': turn['id'], 'kind': attachment.get('kind')} if attachment.get('id') else None
    private = bool(personal_action or attachment_ref or names & PERSONAL_TOOLS or proposal_ids or nutrition_ids or schedule_ids or schedule_sheets or summary_ids or training_refs or program_ids or personal_training_ids)
    if private:
        messages = [{"role": "user", "content": encode({"historical_turn_id": turn["id"],
                      **({'attachment_ref': attachment_ref} if attachment_ref else {}),
                      **({"carb_cycle_calculation": carb_cycle_calculation} if carb_cycle_calculation else {}),
                      "personal_proposal_ids": proposal_ids,
                      "nutrition_proposal_ids": nutrition_ids,
                      "schedule_proposal_ids": schedule_ids, "schedule_sheet_ids": schedule_sheets,
                      **({"training_program_ids":program_ids} if program_ids else {}),
                      **({"personal_training_proposal_ids":personal_training_ids} if personal_training_ids else {}),
                      "training_proposal_refs": training_refs,
                      "retrieval_sources": locators,
                      "notice": ("附件原话与旧分析不自动重放；需要时用read_chat_attachment按turn_id读取已保存的识别文字，不重新发送媒体。" if attachment_ref else
                          "本轮涉及个人记录或训练候选，原话、工具参数和旧分析不自动重放。训练候选只保留对象定位，不代表当前状态；按目标编号重新读取最新授权数据。")})},
                    {"role": "assistant", "content": "个人记录相关历史内容已从模型上下文收起；原始对话仍可由用户回查。"}]
    else:
        for message in messages:
            message.pop("reasoning_content", None)
            if message.get("role") == "tool":
                name = calls.get(message.get("tool_call_id"))
                if name == 'load_tools':
                    message['content'] = encode({'tool': 'load_tools', 'requires_refresh': True,
                        'notice': '历史加载只属于当时的请求；当前工具以本次实际提供的参数集合为准，不能沿用旧加载。'})
                if name in MUTABLE_TOOLS or name == "delegate" and names & MUTABLE_TOOLS:
                    try:
                        result = json.loads(message.get("content") or "null")
                    except (ValueError, TypeError):
                        result = {}
                    locator = {key: result[key] for key in ("id", "session_id", "target", "target_id")
                               if isinstance(result, dict) and key in result}
                    message["content"] = encode({**locator, "requires_refresh": True,
                        "tool": name, "notice": "历史观测已失效，请重新查询。旧数值、状态和结论不代表当前事实。"})
            elif message.get("role") == "assistant" and not message.get("tool_calls") and names & MUTABLE_TOOLS:
                message["content"] = "这条历史结论依赖可变记录，当前数值、状态与授权需重新查询；不能直接沿用。"
    return {"id": turn["id"], "created_at": turn.get("created_at", ""), "messages": messages,
            "source_version": fingerprint({"version": CONTEXT_VERSION, "turn": turn}),
            "private_projection": private, "invalidated_tools": sorted(names & MUTABLE_TOOLS),
            "attachment_ref": attachment_ref,
            "shown_meal_ids": (turn.get('card') or {}).get('shown_meal_ids', []),
            "saved_personal_record_ids": saved_personal_records,
            "personal_proposal_ids": proposal_ids, "nutrition_proposal_ids": nutrition_ids, "retrieval_sources": locators,
            "schedule_proposal_ids": schedule_ids, "schedule_sheet_ids": schedule_sheets,
            **({"training_program_ids":program_ids} if program_ids else {}),
            **({"personal_training_proposal_ids":personal_training_ids} if personal_training_ids else {}),
            "training_proposal_refs": training_refs,
            "has_response_declaration": bool(DECLARATION.search(turn.get('text', ''))),
            "response_fields": declared_fields(turn.get('text', ''))}


def history_groups(db, body):
    """过滤删除、未来及无效时间后取有界候选，实际进入模型的完整轮次由预算决定。"""
    kind, identity = context_key(body.session_id, body.thread_id)
    cutoff = now()
    time_filters = " AND ".join(f"(json_extract(data,'$.{field}') IS NULL OR "
                                f"julianday(json_extract(data,'$.{field}'))<=julianday(?))"
                                for field in ("created_at", "updated_at", "completed_at"))
    with db.connect() as conn:
        rows = conn.execute("SELECT data FROM entities WHERE kind='chat_turns' AND id<>? "
                            "AND json_extract(data,'$.status')='completed' AND json_extract(data,'$.deleted_at') IS NULL AND " + time_filters + " AND " +
                            ("json_extract(data,'$.session_id')=?" if kind == "training" else
                             "json_extract(data,'$.session_id') IS NULL AND coalesce(json_extract(data,'$.thread_id'),'legacy')=?") +
                            " ORDER BY json_extract(data,'$.created_at') DESC,id DESC LIMIT ?",
                            (body.request_id, cutoff, cutoff, cutoff, identity, HISTORY_LIMIT)).fetchall()
    return [project_turn(json.loads(row["data"])) for row in reversed(rows)]


def pack_history(groups, budget, *, growth_reserve=0):
    """为最近完整轮次按需借用工具增长预留；仍守实际调用上限，不剪断配对或绕过投影。"""
    requested_budget = max(0, budget)
    growth_reserve = max(0, growth_reserve)
    budget = requested_budget
    if groups:
        latest_size = estimate_tokens(groups[-1]['messages'])
        if latest_size <= requested_budget + growth_reserve:
            budget = max(requested_budget, latest_size)
    selected, omitted, total = [], [], 0
    for group in reversed(groups):
        size = estimate_tokens(group["messages"])
        if total + size <= max(0, budget):
            selected.insert(0, group)
            total += size
        else:
            omitted.append(group["id"])
    messages = [message for group in selected for message in group["messages"]]
    manifest = {"version": CONTEXT_VERSION, "count_method": "utf8_compact_json_bytes_with_envelope_estimate",
                "candidate_limit": HISTORY_LIMIT, "candidate_count": len(groups),
                "history_budget": budget, "history_estimated_tokens": total,
                "history_reserve_reclaimed": budget-requested_budget,
                "tool_growth_reserve": growth_reserve-(budget-requested_budget),
                "selected": [{key: group[key] for key in ("id", "source_version", "private_projection", "invalidated_tools")}
                             for group in selected], "omitted_turn_ids": omitted}
    for source in manifest["selected"]:
        source["reason"] = "recent_complete_turn_after_projection"
    return messages, manifest
