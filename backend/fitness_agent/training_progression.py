"""用用户设定的双进阶规则计算下一次草稿；实际记录、核对结论和建议分开保存。"""
import json
from collections import Counter, defaultdict
from contextlib import nullcontext
from copy import deepcopy
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import Field, StrictBool, model_validator

from .context_management import fingerprint
from .db import now
from .memory import active_memories, memory_context
from .models import SetTarget, StrictModel, validate_set_targets
from .personal_records import active_body_constraints
from .training_adjustments import TrainingUpdate, create_update, pending_update, target_state
from .training_analytics import TrainingWindow, shanghai_today, window_records
from .training_sheets import clean_setup, selected

VERSION = "double-progression-v8"
Integer = Annotated[int, Field(strict=True)]
Number = Annotated[float, Field(strict=True)]
Basis = Literal["total_including_bar", "per_hand", "per_side", "machine_display", "added_load"]
Mode = Literal["auto", "repeat", "lighter"]
FALLBACK = "目标不是必须完成的承诺；动作失控或出现疼痛/不适时停止该动作，不强行凑次数。无法完成时记录实际结果，重新核对再调整。"
RIR_REPEAT_NOTICE = "RIR未知：本次仅按明确选择的repeat复用已核对实际基线，不判断进阶资格或相对强度，不在该实际基线上加重或加次数。"
ADDED_LOAD_NOTICE = "重量仅指额外负重：0kg不是总阻力为零；器械固有阻力/身体负荷未由本记录提供，不据此计算总阻力或相对强度。"


class LoadInventory(StrictModel):
    """本人列明同一器械可用的kg档位；不从器械名称推断、换口径或自动取整。"""
    equipment_key: str = Field(min_length=1, max_length=120)
    weight_basis: Basis
    weights_kg: list[Annotated[float, Field(strict=True, ge=0, le=1000)]] = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def normalize_weights(self):
        """去除器械名空白并排序以稳定版本；拒绝重复档位，不静默改写重量。"""
        self.equipment_key = self.equipment_key.strip()
        if not self.equipment_key or len(set(self.weights_kg)) != len(self.weights_kg):
            raise ValueError("请填写具体器械身份和不重复的可用重量档位")
        self.weights_kg = sorted(self.weights_kg)
        return self


class ProgressionPolicy(StrictModel):
    """用户明确设定的规则；模型无权代填或修改长期进阶阈值。"""
    revision: Integer = Field(ge=0)
    origin: Literal["local", "external"]
    rep_min: Integer = Field(ge=1, le=100)
    rep_max: Integer = Field(ge=1, le=100)
    increment_kg: Number = Field(ge=.001, le=100)
    minimum_rir: Number = Field(ge=0, le=10)
    qualifying_sessions: Integer = Field(ge=1, le=3)
    max_age_days: Integer = Field(ge=1, le=90)
    deload_after_sessions: Integer | None = Field(default=None, ge=2, le=3)
    load_inventory: LoadInventory | None = None
    absolute_added_load: StrictBool = False

    @model_validator(mode="after")
    def ordered_reps(self):
        """校验次数正序及绝对额外负重所需清单，不替本人选择规则或重量口径。"""
        if self.rep_min > self.rep_max:
            raise ValueError("次数下限不能大于上限")
        if self.absolute_added_load and (self.load_inventory is None or self.load_inventory.weight_basis != 'added_load'):
            raise ValueError('按额外负重绝对步长调整，须本人提供额外负重口径的器械可用清单')
        return self


class PerformanceReview(StrictModel):
    """用户核对某次实际记录，不改原始导入组别、不把推断写成历史事实。"""
    revision: Integer = Field(ge=0)
    item_id: str = Field(min_length=1, max_length=128)
    origin: Literal["local", "external"]
    session_id: str = Field(min_length=1, max_length=128)
    source_version: str = Field(min_length=64, max_length=64)
    working_set_ids: list[str] = Field(min_length=1, max_length=100)
    complete: StrictBool
    same_setup: StrictBool
    weight_basis: Basis
    equipment_key: str = Field(min_length=1, max_length=120)
    technique_ok: StrictBool | None
    symptoms: Literal["clear", "discomfort", "unknown"]
    minimum_rir: Number | None = Field(ge=0, le=10)

    @model_validator(mode="after")
    def distinct_rows(self):
        """拒绝重复记录编号及空器械身份，不能用重复选择凑齐组数。"""
        self.equipment_key = self.equipment_key.strip()
        if not self.equipment_key or len(set(self.working_set_ids)) != len(self.working_set_ids):
            raise ValueError("请填写具体器械身份并选择不重复的正式组")
        return self


class ReadinessEdit(StrictModel):
    """用户自行报告准备训练时的状态，仅当日有效，不是医学放行。"""
    revision: Integer = Field(ge=0)
    status: Literal["normal", "discomfort", "unknown"]
    context_version: str = Field(min_length=64, max_length=64)


class NextTrainingQuery(StrictModel):
    """计算一个训练单的下一次参数，不改计划、事实或长期规则。"""
    id: str = Field(min_length=1, max_length=128)
    mode: Mode = "auto"


class NextTrainingProposal(NextTrainingQuery):
    """候选必须引用刚读取的评估版本及训练单版本。"""
    revision: Integer = Field(ge=1)
    assessment_version: str = Field(min_length=64, max_length=64)


class CreateNextProposal(NextTrainingProposal):
    """用户界面提供幂等键；Agent 工具的键由运行器绑定。"""
    request_id: str = Field(min_length=8, max_length=128)


def policy_key(plan_id, item_id):
    """规则绑定具体方案动作，不能把同名但不同变式的规则串用。"""
    return fingerprint([plan_id, item_id])


def review_key(plan_id, item_id, origin, session_id):
    """同一次核对绑定目标动作和来源分组，外部与本地记录不会混为一条。"""
    return fingerprint([plan_id, item_id, origin, session_id])


def current_readiness(db, conn=None):
    """准备状态、有效记忆与身体限制共用读快照，跨上海日期不沿用昨日正常自述。"""
    with (nullcontext(conn) if conn is not None else db.connect()) as snapshot:
        if conn is None:
            snapshot.execute("BEGIN")
        identity = shanghai_today().isoformat()
        row = db.read(snapshot, "training_readiness", identity)
        context = memory_context(db, SimpleNamespace(session_id=None, thread_id="progression-global"), connection=snapshot)
        context["body"] = active_body_constraints(db, connection=snapshot)
    return {**(row or {"id": identity, "revision": 0, "status": "unknown"}),
            "current_context": context, "current_context_version": fingerprint(context)}


def save_versioned(db, conn, kind, identity, body, extra):
    """事务内保留修订及幂等重放，拒绝旧页面覆盖新的核对或规则。"""
    previous = db.read(conn, kind, identity)
    values = body.model_dump(exclude={"revision"})
    if previous and all(previous.get(key) == value for key, value in {**values, **extra}.items()):
        return previous
    if body.revision != (previous["revision"] if previous else 0):
        raise HTTPException(409, "设置或核对已经变化，请刷新后重试")
    value = {**values, **extra, "id": identity, "revision": body.revision + 1, "updated_at": now()}
    db.write(conn, kind, identity, value)
    db.write(conn, kind + "_revisions", identity + ":" + str(value["revision"]),
             {"before": previous, "after": value, "at": value["updated_at"]})
    return value


def source_groups(db, conn, item, origin, rows):
    """先统计全部匹配分组的同日歧义，只展开最近三个；原始组与核对仍按完整来源绑定。"""
    grouped, sessions = defaultdict(list), {}
    for row in rows:
        if row["origin"] != origin or row["exercise"] != item["name"]:
            continue
        if origin == "local" and any((row.get(field) or "") != (item.get(field) or "") for field in ("variant", "equipment")):
            continue
        identity = row["session_id"]
        if identity not in sessions:
            sessions[identity] = db.read(conn, "sessions" if origin == "local" else "external_sessions", identity)
        session = sessions[identity]
        if not session or session.get("deleted_at") or origin == "local" and session.get("status") != "completed":
            continue
        grouped[row["session_id"]].append(row)
    date_counts = Counter(records[0]["date"] for records in grouped.values())
    recent = sorted(grouped, key=lambda identity: (grouped[identity][0]["date"], identity), reverse=True)[:3]
    result = []
    for identity in recent:
        records, session = grouped[identity], sessions[identity]
        raw = [db.read(conn, "sets" if origin == "local" else "external_sets", row["id"]) for row in records]
        ordered = sorted(zip(records, raw, strict=True), key=lambda pair: (pair[1].get("set_index", pair[1].get("row_index", 0)), pair[0]["id"]))
        expected = None
        planned = []
        ambiguous = False
        if origin == "local":
            item_ids = {row.get("item_id") for row in raw}
            ambiguous = len(item_ids) != 1
            setups = [row for row in session.get("setup", []) if row["item_id"] in item_ids]
            if setups and all(row.get("sets") for row in setups):
                expected = sum(sum(t["kind"] == "working" for t in row["set_targets"]) if row.get("set_targets") else row["sets"] for row in setups)
                for setup in setups:
                    for index, target in enumerate(setup.get("set_targets") or [{"kind": "working", "weight_kg": setup.get("weight_kg"), "reps": setup.get("reps")} for _ in range(setup["sets"])], 1):
                        actual = next((r for r in raw if r["item_id"] == setup["item_id"] and r["set_index"] == index), {})
                        planned.append({"set_index": index, "kind": target["kind"], "weight_kg": target.get("weight_kg"),
                            "reps": target.get("reps") or setup.get("reps"), "actual_weight_kg": actual.get("weight_kg"), "actual_reps": actual.get("reps")})
        result.append({"origin": origin, "session_id": identity, "date": records[0]["date"],
                       "same_date_group_count": date_counts[records[0]["date"]],
                       "source_name": records[0]["source_name"], "expected_working_sets": expected,
                       "planned_vs_actual": planned, "ambiguous_items": ambiguous,
                       "records": [{**row, "set_index": actual.get("set_index", actual.get("row_index", 0))} for row, actual in ordered],
                       "source_version": fingerprint({"session": session, "records": raw})})
    return result


def load_inventory_check(inventory, targets, review=None):
    """精确匹配本人清单；有实际核对时还需匹配器械/口径，不取整或换算。"""
    if not inventory:
        return {"status": "not_configured"}
    if review and any(inventory[key] != review[key] for key in ("equipment_key", "weight_basis")):
        return {"status": "mismatch"}
    unavailable = [{"set_index": index, "kind": target["kind"], "weight_kg": target["weight_kg"]}
                   for index, target in enumerate(targets, 1) if target["weight_kg"] not in inventory["weights_kg"]]
    if unavailable:
        return {"status": "unavailable", "unavailable_targets": unavailable}
    return {"status": "verified", "equipment_key": inventory["equipment_key"], "weight_basis": inventory["weight_basis"]}


def training_inventories(db, value, target, conn=None):
    """按当前执行动作读取本人器械清单，供候选版本与执行入口复用；略过项不限制本次。"""
    if not value.get("plan_id"):
        return {}
    plan = selected(value) if target == "sheet" else (
        db.read(conn, "session_plans", value["id"]) if conn else db.get("session_plans", value["id"]))
    result = {}
    for item in plan["items"]:
        if item["id"] in value.get("skipped", []):
            continue
        key = policy_key(value["plan_id"], item["id"])
        policy = db.read(conn, "progression_policies", key) if conn else db.get("progression_policies", key)
        if policy and (policy.get("load_inventory") or policy.get("load_inventory_epoch")):
            result[item["id"]] = {"inventory": policy.get("load_inventory"), "epoch": policy.get("load_inventory_epoch", 0)}
    return result


def load_inventory_version(db, value, target, conn=None):
    """仅器械清单变化使一般调整候选失效，不把其他进阶条件强加给本人手动调整。"""
    inventories = training_inventories(db, value, target, conn)
    return fingerprint(inventories) if inventories else None


def validate_load_inventories(db, value, target="sheet", conn=None):
    """所有候选及就绪/开始共用可用档位检查；现场已完成组保留原值，不追溯改历史。"""
    for item_id, entry in training_inventories(db, value, target, conn).items():
        inventory = entry["inventory"]
        if not inventory:
            continue
        row = clean_setup(next(row for row in value["setup"] if row["item_id"] == item_id))
        targets = row["set_targets"] or [{"kind": "working", "weight_kg": row.get("weight_kg")} for _ in range(row.get("sets") or 0)]
        for index, weight in enumerate(targets, 1):
            if target == "session":
                identity = f"{value['id']}:{item_id}:{index}"
                completed = db.read(conn, "sets", identity) if conn else db.get("sets", identity)
                if completed:
                    continue
            if weight["weight_kg"] not in inventory["weights_kg"]:
                raise HTTPException(422, f"{item_id}第{index}组重量不在本人器械可用清单内，请核对；不能自动取整")


def assess_item(item, row, policy, sources, mode, *, maintain_load=False):
    """核对实际、来源口径及本人规则；零额外量与未知总阻力分开，维持及身体门禁保持。"""
    gaps = []
    targets = deepcopy(clean_setup(row)["set_targets"]) or [
        {"kind": "working", "weight_kg": row.get("weight_kg"), "reps": row.get("reps"), "drop_parent": None}
        for _ in range(row.get("sets") or 0)]
    working = [t for t in targets if t["kind"] == "working"]
    if not policy:
        return {"status": "needs_input", "gaps": ["请先明确次数区间、重量步长和进阶条件"], "decision": None}
    if not working or row.get("duration_seconds"):
        gaps.append("本阶段只计算有明确正式组的计次动作；计时或纯热身请手动安排")
    if not sources:
        gaps.append("没有这一来源类型下可匹配的已完成实际记录")
    latest = sources[0] if sources else None
    deload_after = policy.get("deload_after_sessions")
    needed = sources[:max(policy["qualifying_sessions"], deload_after or 0)]
    reviewed = []
    for index, source in enumerate(needed):
        review = source.get("review")
        selected_ids = set((review or {}).get("working_set_ids", []))
        actual = [r for r in source["records"] if r["id"] in selected_ids]
        issues = []
        if source["ambiguous_items"]:
            issues.append("同次训练包含多个同名动作环节，不能合并成一组进阶依据")
        if not review or review.get("source_version") != source["source_version"]:
            issues.append("缺少有效的原记录核对，或记录已更正")
        elif not review["complete"] or not review["same_setup"]:
            issues.append("尚未确认正式组完整、且与本次为相同动作变式和器械设置")
        if not review or review["technique_ok"] is not True or review["symptoms"] != "clear":
            issues.append("动作质量或该次无不适情况未确认")
        if mode != "repeat" and (not review or review["minimum_rir"] is None):
            issues.append("最低剩余次数 RIR 未提供，不能从重量次数或 RPE 换算")
        if len(actual) != len(working) or source["expected_working_sets"] is not None and len(actual) != source["expected_working_sets"]:
            issues.append("实际正式组与原执行预设/本次组数不一致，不用漏记组判定达标")
        if any(r["weight_kg"] is None or r["reps"] is None or r["duration_seconds"] is not None for r in actual):
            issues.append("实际重量、次数缺失或包含计时记录")
        if review and any(r.get("weight_basis") not in (None, review["weight_basis"]) for r in actual):
            issues.append("实际记录已确认的重量口径与本次核对不同，请更正依据，不换算成另一种口径")
        if actual and (len({r["weight_kg"] for r in actual}) != 1 or actual[0]["weight_kg"] is None
            or actual[0]["weight_kg"] == 0 and (not review or review['weight_basis'] != 'added_load')):
            issues.append("仅支持等重正式组；零重量须本人核对为额外负重0kg，其他零口径或组间变重请手动安排")
        if policy.get('absolute_added_load') and (not review or review['weight_basis'] != 'added_load'):
            issues.append('本人绝对步长规则仅用于额外负重，不能套用于另一种重量口径')
        if (shanghai_today() - date.fromisoformat(source["date"])).days > policy["max_age_days"]:
            issues.append("记录超过你设置的可沿用天数，需要重新建立近期基线")
        if source.get("same_date_group_count", sum(s["date"] == source["date"] for s in sources)) > 1:
            issues.append("同日有多个同名来源分组，可能重复或不同训练，先核对身份")
        source["eligibility_gaps"] = issues
        reviewed.append((source, review, actual, issues))
        # 最近一次缺口阻止全部安排；更早一次不足只阻止加重，不妨碍保守重复。
        if index == 0:
            gaps.extend(issues)
    if gaps:
        return {"status": "needs_input", "gaps": list(dict.fromkeys(gaps)), "decision": None}
    last_review, actual = reviewed[0][1:3]
    base_weight = actual[0]["weight_kg"]
    absolute_added = bool(policy.get('absolute_added_load')) and last_review['weight_basis'] == 'added_load'
    increase_history = reviewed[:policy["qualifying_sessions"]]
    sufficient = len(increase_history) == policy["qualifying_sessions"] and all(not issues for _, _, _, issues in increase_history)
    consistent = sufficient and all(review["weight_basis"] == last_review["weight_basis"] and review["equipment_key"] == last_review["equipment_key"]
        and all(r["weight_kg"] == base_weight and r["reps"] >= policy["rep_max"] for r in records)
        and review["minimum_rir"] is not None and review["minimum_rir"] >= policy["minimum_rir"] for _, review, records, _ in increase_history)
    deload_sessions = 0
    for _, review, records, issues in reviewed[:deload_after or 0]:
        # 只数从最近一次起连续可比的完整训练；未知、更正、成功或器械/口径/重量变化会断开。
        if issues or review["minimum_rir"] is None:
            break
        same_setup = review["weight_basis"] == last_review["weight_basis"] and review["equipment_key"] == last_review["equipment_key"]
        same_weight = all(record["weight_kg"] == base_weight for record in records)
        below_minimum = any(record["reps"] < policy["rep_min"] for record in records)
        if not same_setup or not same_weight or not below_minimum:
            break
        deload_sessions += 1
    automatic_deload = mode == "auto" and not maintain_load and deload_after is not None and deload_sessions >= deload_after
    decision, reason = "repeat", "保持最近实际正式组，不把未达标或缺少前次依据视为加重信号"
    weights = [base_weight] * len(working)
    reps = [min(r["reps"], policy["rep_max"]) for r in actual]
    if mode == "lighter" or automatic_deload:
        if base_weight < policy["increment_kg"] or base_weight == policy["increment_kg"] and not absolute_added:
            return {"status": "needs_input", "gaps": ["减轻步长会降到零或负值，请调整规则或手动填写"], "decision": None}
        weights = [round(base_weight-policy["increment_kg"], 6)] * len(working)
        if automatic_deload:
            decision = "deload"
            reason = f"按本人启用的规则：最近连续 {deload_after} 次可比正式训练均有组低于次数下限 {policy['rep_min']}，降低一个已设重量步长，次数不加码；不代表已判断疲劳或病因"
        else:
            decision, reason = "lighter", "按你选择的减轻模式降低一个已设定重量步长，次数不加码"
    elif mode == "auto" and maintain_load:
        decision, reason = "maintain", "按本人已启用的阶段维持设置，沿用最近已核对实际重量和次数（不超过当前次数上限），不自动加重、加次数或回退；到期需按当日状态重新评估，不追赶进度"
    elif mode == "auto" and consistent:
        if base_weight == 0 and not absolute_added:
            return {'status':'needs_input','gaps':['零额外负重无法计算相对步长；需本人明确绝对步长及同器械可用清单，或明确选择重复后重新评估'],'decision':None}
        if not absolute_added and policy["increment_kg"] / base_weight > .1:
            return {"status": "needs_input", "gaps": ["已设步长超过基线的 10%，本阶段不自动加重，请重新核对步长"], "decision": None}
        weights = [round(base_weight+policy["increment_kg"], 6)] * len(working)
        reps = [policy["rep_min"]] * len(working)
        decision, reason = "increase_weight", f"最近 {len(increase_history)} 次完整正式组同重量达到区间上限，且满足你设置的余力条件；增加一个步长并回到次数下限"
    elif mode == "auto" and last_review["minimum_rir"] >= policy["minimum_rir"] and all(r["reps"] >= policy["rep_min"] for r in actual) and any(r["reps"] < policy["rep_max"] for r in actual):
        reps = [min(r["reps"]+1, policy["rep_max"]) for r in actual]
        decision, reason = "increase_reps", "最近正式组达到区间下限且满足余力条件，保持重量，每组最多增加一次至区间上限"
    for target, weight, count in zip(working, weights, reps, strict=True):
        target.update(weight_kg=weight, reps=count)
    if any(weight > 1000 for weight in weights):
        return {"status": "needs_input", "gaps": ["结果超出支持的重量范围"], "decision": None}
    try:
        validate_set_targets(len(targets), [SetTarget.model_validate(target) for target in targets])
    except ValueError:
        return {"status": "needs_input", "gaps": ["调整与现有热身/递减链不兼容，请手动核对逐组安排"], "decision": None}
    equipment_check = load_inventory_check(policy.get("load_inventory"), targets, last_review)
    if equipment_check["status"] in {"mismatch", "unavailable"}:
        gap = ("可用重量清单与最近核对的器械身份或重量口径不一致，请本人重新核对，不能跨器械套用"
               if equipment_check["status"] == "mismatch" else
               "逐组目标存在未提供或不在本人器械可用清单内的重量，不能生成执行候选；请核对清单/步长，或明确选择重复、减轻后重新评估，不自动向上或向下取整")
        return {"status": "needs_input", "decision": None, "gaps": [gap], "equipment_check": equipment_check}
    result = {"status": "ready", "gaps": [], "decision": decision, "reason": reason,
            "equipment_check": equipment_check,
            "baseline_date": latest["date"], "weight_basis": last_review["weight_basis"],
            "next_targets": targets, "qualified_sessions": len(increase_history) if consistent else 0,
            "calculation": {"baseline_source": {"origin": latest["origin"], "session_id": latest["session_id"],
                "source_version": latest["source_version"], "working_set_ids": [r["id"] for r in actual]},
                "baseline_weight_kg": base_weight, "weight_delta_kg": weights[0] - base_weight,
                "next_weight_kg": weights[0], "baseline_reps": [r["reps"] for r in actual], "next_reps": reps}}
    if mode == "repeat" and last_review["minimum_rir"] is None:
        result["warnings"] = [RIR_REPEAT_NOTICE]
    if last_review['weight_basis'] == 'added_load':
        result.setdefault('warnings', []).append(ADDED_LOAD_NOTICE)
        if absolute_added:
            result['reason'] += '；按本人额外负重绝对步长及可用档位核对，不计算总阻力百分比'
    if deload_after is not None:
        result["deload_sessions"] = deload_sessions
    return result


def assess_next_training(db, query, body=None, conn=None):
    """同快照区分当前预设、历史实际与下一次目标，并绑定版本；评估不等于采用。"""
    query = NextTrainingQuery.model_validate(query)
    with nullcontext(conn) if conn is not None else db.connect() as snapshot:
        if conn is None:
            snapshot.execute("BEGIN")
        sheet = target_state(db, "sheet", query.id, snapshot)
        plan = selected(sheet)
        # shortcut: 单人近一年窗口扫描；源量或延迟明显增长后改为按动作索引取源。
        rows = window_records(db, TrainingWindow(start_date=shanghai_today()-timedelta(days=364), end_date=shanghai_today()), connection=snapshot)
        readiness = current_readiness(db, snapshot)
        maintenance = [{"memory_id": row["id"], "expires_on": row["expires_on"],
                        "planning_revision": row["planning_revision"], "source_quote": row["source_quote"]}
                       for row in readiness["current_context"]["memories"]
                       if row["scope"] == "stage" and row.get("maintain_load") is True]
        constraints = readiness["current_context"]["body"]
        memories = active_memories(db, body, {"limit": 100}, connection=snapshot, planning_only=True) if body is not None else []
        reports = []
        dependencies = []
        for item in plan["items"]:
            if item.get("stage") == "warmup":
                continue
            policy = db.read(snapshot, "progression_policies", policy_key(sheet["plan_id"], item["id"]))
            sources = source_groups(db, snapshot, item, policy["origin"] if policy else "local", rows)
            for source in sources:
                source["review"] = db.read(snapshot, "performance_reviews", review_key(sheet["plan_id"], item["id"], source["origin"], source["session_id"]))
            row = next(row for row in sheet["setup"] if row["item_id"] == item["id"])
            dependencies.append({"item": {key: item.get(key) for key in ("id", "name", "variant", "equipment")},
                "policy": policy, "sources": [{key: source.get(key) for key in ("origin", "session_id", "source_version", "review", "same_date_group_count")} for source in sources]})
            result = assess_item(item, row, policy, sources, query.mode, maintain_load=bool(maintenance))
            reports.append({"item_id": item["id"], "name": item["name"], "variant": item.get("variant", ""),
                            "equipment": item.get("equipment", ""), "policy": policy, "sources": sources,
                            "current_setup": {key: value for key, value in clean_setup(row).items()
                                if key in {"sets", "reps", "weight_kg", "set_targets"}}, **result})
        global_gaps = []
        if readiness["status"] != "normal":
            global_gaps.append("本日准备状态未明确正常，或报告了不适；先核对当前情况，不生成执行候选")
        if constraints.get("constraints") or constraints.get("truncated"):
            global_gaps.append("存在当前授权身体限制，需要结合具体限制另行安排，不自动推进负荷")
        if readiness.get("context_version") != readiness["current_context_version"]:
            global_gaps.append("请先核对当前有效记忆和身体资料，再报告本日准备状态")
        if readiness["current_context"].get("memory_coverage", {}).get("truncated"):
            global_gaps.append("当前有效记忆超出已核对覆盖范围，需要先整理约束")
        if not reports:
            global_gaps.append("没有支持进阶的计次正式动作")
        status = "ready" if not global_gaps and all(r["status"] == "ready" for r in reports) else "needs_input"
        if global_gaps:
            for report in reports:
                report.pop("next_targets", None)
                report.pop("calculation", None)
                report["status"] = "needs_input"
        dependency_version = fingerprint({"version": VERSION, "dependencies": dependencies, "readiness": readiness, "constraints": constraints})
        previous = next((audit["progression"]["assessment"] for audit in reversed(sheet.get("adjustments", [])) if audit.get("progression")), None)
        needs_reconfirmation = bool(previous and previous.get("dependency_version") != dependency_version)
        has_changes = status == "ready" and (needs_reconfirmation or any(clean_setup(next(row for row in sheet["setup"] if row["item_id"] == report["item_id"]))["set_targets"] != report["next_targets"] for report in reports))
        payload = {"version": VERSION, "sheet_id": sheet["id"], "sheet_revision": sheet["revision"], "mode": query.mode,
                   "readiness": readiness, "constraints": constraints, "items": reports, "gaps": global_gaps, "status": status, "has_changes": has_changes,
                   "dependency_version": dependency_version, "needs_reconfirmation": needs_reconfirmation}
        if maintenance:
            payload["maintenance"] = maintenance
        payload["assessment_version"] = fingerprint({"assessment": payload, "sheet": sheet})
        head = db.read(snapshot, "adjustment_heads", "sheet:" + sheet["id"])
        pending = db.read(snapshot, "proposals", head["id"]) if head else None
        if pending and pending["status"] == "pending" and pending["revision"] == sheet["revision"] and (
                not pending.get("progression") or pending["progression"]["assessment"]["dependency_version"] == dependency_version):
            payload["pending"] = {key: pending.get(key) for key in ("id", "status", "revision", "target", "target_id", "reason", "fallback", "diff")}
        # 当次记忆绑定主题；它参与 Agent 解释而不改变可供界面复算的评估摘要。
        if memories:
            payload["memories_to_reconcile"] = memories
        payload["notice"] = "候选基于已记录实际组及用户核对，不保证安全、恢复或未来表现；未改计划/记录。重量口径按核对说明，热身递减保持本次草稿原值。" + FALLBACK
        return payload


def create_next_training(db, args, request_id, user_request):
    """锁内重算并保留未知余力提示，只建待确认候选，采用仍由本人操作。"""
    args = NextTrainingProposal.model_validate(args)
    with db.transaction() as conn:
        existing = db.read(conn, "proposals", request_id)
        if existing:
            if (existing.get("progression") or {}).get("request") != args.model_dump():
                raise HTTPException(409, "此请求编号已用于不同候选")
            return existing
        report = assess_next_training(db, {"id": args.id, "mode": args.mode}, conn=conn)
        if args.revision != report["sheet_revision"] or args.assessment_version != report["assessment_version"]:
            raise HTTPException(409, "记录、规则、核对或本日状态已变化，请重新评估")
        if report["status"] != "ready":
            raise HTTPException(422, "还有必要信息或限制待核对，不能生成执行候选")
        if not report["has_changes"]:
            raise HTTPException(422, "当前训练单已是这一安排，无需重复生成候选")
        if pending_update(db, "sheet", args.id, conn):
            raise HTTPException(409, "已有待确认调整，请先处理；连续修改沿用当前候选")
        changes = []
        for item in report["items"]:
            working = [target for target in item["next_targets"] if target["kind"] == "working"]
            patch = {"item_id": item["item_id"], "sets": len(item["next_targets"]), "set_targets": item["next_targets"], "weight_kg": working[0]["weight_kg"]}
            if len({target["reps"] for target in working}) == 1:
                patch["reps"] = working[0]["reps"]
            changes.append(patch)
        uncertainty = ''.join(dict.fromkeys(warning for item in report['items'] for warning in item.get('warnings', [])))
        update = TrainingUpdate(target="sheet", id=args.id, revision=args.revision, changes=changes,
            reason="；".join(item["name"] + "：" + item["reason"] for item in report["items"])[:1500], fallback=FALLBACK + uncertainty)
        candidate = create_update(db, update, request_id, user_request, transaction=conn, allow_noop=report["needs_reconfirmation"])
        candidate["progression"] = {"request": args.model_dump(), "assessment": report}
        db.write(conn, "proposals", request_id, candidate)
        return candidate


def progression_is_current(db, proposal, conn=None):
    """更正、删组、撤权、规则或准备状态变化均使未采用候选失效。"""
    lineage = proposal.get("progression")
    if not lineage:
        return True
    try:
        query = {key: lineage["request"][key] for key in ("id", "mode")}
        current = assess_next_training(db, query, conn=conn)
        return current["assessment_version"] == lineage["request"]["assessment_version"]
    except (HTTPException, ValueError, KeyError):
        return False


def assessment_for_agent(report):
    """保留当前预设、决策与实际组的独立来源；页面表单和重复元数据留在卡片中。"""
    result = {key: report[key] for key in ("version", "sheet_id", "sheet_revision", "mode", "assessment_version", "status", "has_changes", "gaps", "notice")}
    if report.get("pending"):
        result["pending"] = report["pending"]
    result["readiness"] = {key: report["readiness"].get(key) for key in ("id", "status", "revision")}
    result["constraints"] = report["constraints"]
    if report.get("maintenance"):
        result["maintenance"] = report["maintenance"]
    if report.get("memories_to_reconcile"):
        result["memories_to_reconcile"] = report["memories_to_reconcile"]
    result["items"] = []
    for item in report["items"]:
        value = {key: item.get(key) for key in ("item_id", "name", "variant", "equipment", "status", "decision", "reason", "gaps", "weight_basis", "current_setup", "next_targets", "calculation", "qualified_sessions", "policy")}
        if item.get("equipment_check"):
            value["equipment_check"] = item["equipment_check"]
        if "deload_sessions" in item:
            value["deload_sessions"] = item["deload_sessions"]
        if item.get("policy"):
            # 计划/动作定位已在外层；保留全部规则值及修订号，内部哈希和更新时间留在权威记录。
            value["policy"] = {key: field for key, field in item["policy"].items()
                if key not in {"id", "plan_id", "item_id", "updated_at", "load_inventory_epoch"} and (key not in {"deload_after_sessions", "load_inventory"} or field is not None)}
        if item.get("calculation"):
            # 实际基线始终来自首个已核对来源，模型用下标引用，避免重复整份来源定位。
            value["calculation"] = {key: field for key, field in item["calculation"].items() if key != "baseline_source"}
            value["calculation"]["baseline_source_index"] = 0
        if item.get("warnings"):
            value["warnings"] = list(item["warnings"])
        value["sources"] = []
        policy = item.get("policy") or {}
        source_count = max(policy.get("qualifying_sessions", 1), policy.get("deload_after_sessions") or 0)
        for source in item["sources"][:source_count]:
            source_value = {key: source.get(key) for key in ("origin", "session_id", "date", "source_version", "expected_working_sets", "review", "planned_vs_actual", "eligibility_gaps", "same_date_group_count")}
            if source.get("review"):
                # 来源定位已在外层；保留本人核对的全部业务字段，省去重复定位和更新时间。
                source_value["review"] = {key: source["review"].get(key) for key in ("revision", "working_set_ids", "complete", "same_setup", "weight_basis", "equipment_key", "technique_ok", "symptoms", "minimum_rir", "verified_by")}
            source_value["records"] = [{key: row.get(key) for key in ("id", "set_index", "kind", "weight_kg", "reps")} for row in source["records"]]
            # 对照表的实际值若与原组唯一匹配，只引用该原组；计划值及不匹配原文保持。
            source_value["planned_vs_actual"] = []
            for row in source.get("planned_vs_actual", []):
                indices = [index for index, actual in enumerate(source_value["records"]) if
                    all(actual[key] == row.get(key) for key in ("set_index", "kind"))
                    and all(key in row and row[key] == actual[field] for key, field in
                        (("actual_weight_kg", "weight_kg"), ("actual_reps", "reps")))]
                source_value["planned_vs_actual"].append({key: field for key, field in row.items()
                    if key not in {"actual_weight_kg", "actual_reps", "set_index", "kind"}} | {"actual_record_index": indices[0]}
                    if len(indices) == 1 else dict(row))
            value["sources"].append(source_value)
        result["items"].append(value)
    result["notice"] += "对照表actual_record_index从0引用同源records的kind、set_index和实际重量/次数，计划重量次数仍单列。"
    return result


def progression_observation(fact):
    """读取独立查询或周期准备中真实返回的评估，不伪造工具调用或沿用无版本结果。"""
    result = fact.get("result", {})
    if not isinstance(result, dict):
        return None
    if fact.get("tool") == "prepare_program_training":
        result = result.get("load_assessment", {})
    elif fact.get("tool") != "get_next_training":
        return None
    return result if isinstance(result, dict) and result.get("assessment_version") else None


def missing_progression_answer(facts, contract=None):
    """缺项时只返回权威缺项；约定JSON保留形状，执行目标留null，不让模型补造参数。"""
    latest = {}
    for fact in facts:
        report = progression_observation(fact)
        if report:
            latest[report["sheet_id"]] = report
    blocked = [report for report in latest.values() if report.get("status") == "needs_input"]
    if not blocked:
        return None
    if contract:
        value = dict.fromkeys(contract["fields"])
        if "status" in value:
            value["status"] = "needs_input"
        unavailable = [item["equipment_check"]["unavailable_targets"] for report in blocked for item in report["items"]
                       if item.get("equipment_check", {}).get("status") == "unavailable"]
        if "unavailable_weight_kg" in value and len(unavailable) == 1:
            weights = {target["weight_kg"] for target in unavailable[0]}
            if len(weights) == 1:
                value["unavailable_weight_kg"] = next(iter(weights))
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    gaps = []
    for report in blocked:
        gaps.extend(report["gaps"])
        for item in report["items"]:
            gaps.extend(item["name"].replace("\n", " ") + "：" + gap for gap in item["gaps"])
    return ("这次还不能生成下一次执行安排，需要先核对：\n\n" +
            "\n".join("- " + gap for gap in dict.fromkeys(gaps)) +
            "\n\n请打开训练单中的“参考历史，安排下一次”核对上述信息。不记得的内容保持未知；补充后重新评估是否足够，不能保证补一个数就可执行。历史与草稿保留，尚未采用、开始或写入实际表现。")


def validate_preparation_sources(db, sheet, conn):
    """就绪/开始核对器械清单及已采用进阶来源；原记录和旧审计保持原样。"""
    validate_load_inventories(db, sheet, conn=conn)
    from .personal_training import validate_sheet

    validate_sheet(db,conn,sheet)
    previous = next((audit["progression"] for audit in reversed(sheet.get("adjustments", [])) if audit.get("progression")), None)
    if previous:
        current = assess_next_training(db, {"id": sheet["id"], "mode": previous["request"]["mode"]}, conn=conn)
        if current["status"] != "ready" or current["dependency_version"] != previous["assessment"].get("dependency_version"):
            raise HTTPException(409, "进阶依据或本日状态已变化，请在‘参考历史，安排下一次’重新核对并采用")


def register_training_progression(app, db):
    """规则、身体准备与历史核对只允许用户接口写入，不授予模型事实写权限。"""
    @app.get("/api/training-readiness")
    def readiness():
        """返回仅今天有效的用户自述状态。"""
        return current_readiness(db)

    @app.put("/api/training-readiness")
    def edit_readiness(body: ReadinessEdit):
        """用户修改当天状态并留下版本，模型不能代替报告。"""
        with db.transaction() as conn:
            if body.context_version != current_readiness(db, conn)["current_context_version"]:
                raise HTTPException(409, "当前记忆或身体资料已变化，请重新核对")
            return save_versioned(db, conn, "training_readiness", shanghai_today().isoformat(), body, {})

    @app.get("/api/sheets/{sheet_id}/next-training")
    def preview(sheet_id: str, mode: Mode = "auto"):
        """训练单和 Agent 共用进阶计算，没有模型费用。"""
        return assess_next_training(db, {"id": sheet_id, "mode": mode})

    @app.put("/api/sheets/{sheet_id}/progression/{item_id}")
    def edit_policy(sheet_id: str, item_id: str, body: ProgressionPolicy):
        """仅允许为当前选中的正式动作保存规则，不跨方案套用。"""
        with db.transaction() as conn:
            sheet = target_state(db, "sheet", sheet_id, conn)
            item = next((item for item in selected(sheet)["items"] if item["id"] == item_id), None)
            if not item or item.get("stage") == "warmup":
                raise HTTPException(422, "规则需要当前选中的正式动作")
            previous = db.read(conn, "progression_policies", policy_key(sheet["plan_id"], item_id))
            if "load_inventory" not in body.model_fields_set:
                body = ProgressionPolicy.model_validate({**body.model_dump(), "load_inventory": (previous or {}).get("load_inventory")})
            inventory = body.load_inventory.model_dump() if body.load_inventory else None
            epoch = (previous or {}).get("load_inventory_epoch", 0)
            if inventory != (previous or {}).get("load_inventory"):
                epoch += 1
            # 关闭后保留世代，防止清单清除/恢复时旧一般候选重新变成可采用。
            extra = {"plan_id": sheet["plan_id"], "item_id": item_id, **({"load_inventory_epoch": epoch} if epoch else {})}
            return save_versioned(db, conn, "progression_policies", policy_key(sheet["plan_id"], item_id), body,
                                  extra)

    @app.put("/api/sheets/{sheet_id}/performance-review")
    def edit_review(sheet_id: str, body: PerformanceReview):
        """核对绑定当前来源内容，更正后旧核对不会继续作为加重依据。"""
        with db.transaction() as conn:
            report = assess_next_training(db, {"id": sheet_id}, conn=conn)
            item = next((item for item in report["items"] if item["item_id"] == body.item_id), None)
            source = next((s for s in item["sources"] if s["origin"] == body.origin and s["session_id"] == body.session_id), None) if item else None
            if not source or source["source_version"] != body.source_version:
                raise HTTPException(409, "来源已变化或不属于当前匹配范围，请重新读取")
            known_work = {r["id"] for r in source["records"] if r["kind"] == "working"}
            available = {r["id"] for r in source["records"] if r["kind"] in ("working", "unknown")}
            if not set(body.working_set_ids) <= available or not known_work <= set(body.working_set_ids):
                raise HTTPException(422, "不能剔除已标注正式组或把热身/递减算作正式组")
            sheet = db.read(conn, "sheets", sheet_id)
            return save_versioned(db, conn, "performance_reviews", review_key(sheet["plan_id"], body.item_id, body.origin, body.session_id), body,
                                  {"plan_id": sheet["plan_id"], "verified_by": "user"})

    @app.post("/api/sheets/{sheet_id}/next-training/proposal")
    def propose(sheet_id: str, body: CreateNextProposal):
        """建立可调整候选，禁止路径与训练单编号不一致。"""
        if body.id != sheet_id:
            raise HTTPException(422, "训练单编号不一致")
        return create_next_training(db, body.model_dump(exclude={"request_id"}), body.request_id, "用户核对历史后请求下一次候选")
