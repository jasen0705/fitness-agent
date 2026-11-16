"""显式子任务资料选择的冻结开发者合成回放；只测上下文与来源保真，不调用模型。"""
import argparse
import hashlib
import json
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from fitness_agent.agent_runtime import AgentRuntime
from fitness_agent.agents import DELEGATE_SPEC
from fitness_agent.config import PROJECT_ROOT
from fitness_agent.context_management import (
    PERSONAL_TOOLS,
    estimate_tokens,
    fingerprint,
)
from fitness_agent.handoff_context import (
    HANDOFF_VERSION,
    delegation_spec,
    select_handoff,
)

DATASET_VERSION = "handoff-developer-context-v1"
USER_REQUEST = "请按当前任务复盘已有资料；不要开始训练、不要记录，也不要改饮食目标。"


def fixture():
    """完全合成的已读事实与有效原话，不接触真实个人数据库或密钥。"""
    memories = [{"id": f"memory-{index}", "content": f"合成偏好{index}：仅用于软件测试，保留原话来源，不代表真实用户习惯。",
                 "source_quote": f"合成偏好{index}：仅用于软件测试，保留原话来源，不代表真实用户习惯。",
                 "status": "active", "scope": "long_term", "expires_on": None, "updated_at": "2026-10-18",
                 "context": None, "source": {"role": "user", "request_id": f"synthetic-{index}", "session_id": None, "thread_id": "legacy"}}
                for index in range(30)]
    memories[0].update(content="本次最多四十分钟", source_quote="本次最多四十分钟")
    memories[1].update(content="统计只看已有记录，未知不填零", source_quote="统计只看已有记录，未知不填零")
    state = {"current_date": "2026-10-18", "timezone": "Asia/Shanghai", "memories": memories,
        "session": {"session_id": "synthetic-session", "status": "active", "revision": 2,
            "item": {"name": "合成动作", "weight_kg": 0, "reps": None}},
        "sheets": [{"id": "synthetic-sheet", "status": "draft", "revision": 1}],
        "personal_record_proposals": [{"id": "unrelated-proposal", "status": "pending"}],
        "nutrition_plan_proposals": [{"id": "nutrition-proposal", "status": "pending", "adoption_ready": True}]}
    entries = [
        ("get_profile", {"fields": ["goal"]}, {"goal": "合成目标：便于长期坚持"}),
        ("get_profile", {"fields": ["medical_notes"]}, {"medical_notes": "合成且与本题无关的身体资料，不能当作用户真实病史。"}),
        ("get_nutrition_state", {"start_date": "2026-10-01", "end_date": "2026-10-18"},
            {"summary": {"recorded_meals": 12, "protein_known_grams": 240, "all_days_complete": False}, "notice": "合成不完整记录，不能推算全天缺口。"}),
        ("get_personal_records", {"kinds": ["measurement"], "start_date": "2026-01-01", "end_date": "2026-10-18"},
            {"records": [{"id": "measurement", "revision": 1, "record": {"metric": "weight_kg", "value": 70, "estimated": False, "method": "合成方法"}}]}),
        ("get_reference_exercise", {"id": "reference"}, {"id": "reference", "name": "合成技术资料", "instructions": ["仅用于测试来源转交"]}),
        ("get_history", {"query": "合成动作"}, {"performances": [{"name": "合成动作", "weight_kg": 0, "reps": None}], "notice": "未知次数不填零"}),
    ]
    facts = [{"id": f"source-{index}", "tool": tool, "arguments": args, "result": result, "agent": "coordinator"}
             for index, (tool, args, result) in enumerate(entries, 1)]
    history = [f"合成历史用户原话{index}，仅用于测试上文是否被默认复制。" for index in range(4)]
    return state, facts, history


def automatic_packet(role, task, state, facts, users):
    """复现改动前自动共享分支，仅作为离线包尺寸对照，不作为可切回的线上模式。"""
    shared = [fact for fact in facts if role in {"training", "nutrition", "body"} or fact["tool"] not in PERSONAL_TOOLS]
    current = state if role in {"training", "nutrition", "body"} else {key: value for key, value in state.items()
        if key not in {"memories", "memory_coverage", "personal_record_proposals", "retrieval_sources"}}
    return {"user_request": USER_REQUEST, "recent_user_context": users[-4:], "task": task,
            "session_id": "synthetic-session", "current_state": current, "shared_facts": AgentRuntime.evidence(shared[-6:])}


def selected_packet(task, selection, state, facts, users):
    """使用与正式委派相同的选择器和证据压缩，当前完整要求不删改。"""
    value = select_handoff(selection, state, facts, users)
    packet = {"user_request": USER_REQUEST, "recent_user_context": value["recent_user_context"], "task": task,
        "session_id": "synthetic-session", "current_state": value["current_state"],
        "shared_facts": AgentRuntime.evidence(value["shared_facts"]), "context_selection_notice": value["manifest"]["notice"]}
    return packet, value


def evaluate():
    """金标选择由开发者冻结，逐字段保真；不伪装成模型自动分类或任务正确率。"""
    state, facts, users = fixture()
    cases = [
        ("training-goal", "training", "结合已设目标解释本次时间安排", {"fact_refs": ["f1:get_profile"], "memory_ids": ["memory-0", "memory-1"], "state_keys": ["session"]}),
        ("nutrition-summary", "nutrition", "只复盘已记录宏量，不安排目标", {"fact_refs": ["f3:get_nutrition_state"], "memory_ids": ["memory-1"]}),
        ("body-measurement", "body", "核对测量来源和方法", {"fact_refs": ["f4:get_personal_records"]}),
        ("knowledge-source", "knowledge", "解释已检索的一条技术资料", {"fact_refs": ["f5:get_reference_exercise"]}),
        ("minimal-control", "knowledge", "一般概念说明的空包开销对照", {}),
    ]
    expected_sources = {"training-goal": ["source-1"], "nutrition-summary": ["source-3"],
                        "body-measurement": ["source-4"], "knowledge-source": ["source-5"], "minimal-control": []}
    rows = []
    for identity, role, task, selection in cases:
        case_state = state if identity != "minimal-control" else {key: state[key] for key in ("current_date", "timezone")}
        case_facts = facts if identity != "minimal-control" else []
        case_users = users if identity != "minimal-control" else []
        old = automatic_packet(role, task, case_state, case_facts, case_users)
        packet, value = selected_packet(task, selection, case_state, case_facts, case_users)
        required_facts = [row for row in case_facts if row["id"] in expected_sources[identity]]
        required_memories = [row for row in case_state.get("memories", []) if row["id"] in selection.get("memory_ids", [])]
        actual_facts = {row["id"]: row.get("result") for row in packet["shared_facts"]}
        checks = {"current_request_with_negation_preserved": packet["user_request"] == USER_REQUEST,
            "required_facts_identical": all(actual_facts.get(row["id"]) == row["result"] for row in required_facts),
            "required_memories_verbatim": required_memories == packet["current_state"].get("memories", []),
            "no_unspecified_facts": set(actual_facts) == set(expected_sources[identity]),
            "no_automatic_history": packet["recent_user_context"] == [],
            "no_unrelated_medical_note": "与本题无关的身体资料" not in json.dumps(packet, ensure_ascii=False)}
        before = estimate_tokens([{"role": "user", "content": json.dumps(old, ensure_ascii=False)}])
        after = estimate_tokens([{"role": "user", "content": json.dumps(packet, ensure_ascii=False)}])
        rows.append({"id": identity, "role": role, "selection": selection, "gold_checks": checks,
            "all_gold_checks_passed": all(checks.values()), "automatic_handoff_estimate": before,
            "selected_handoff_estimate": after, "handoff_only_reduction_percent": round((before-after)/before*100, 2),
            "manifest": value["manifest"]})
    old_facts = deepcopy(facts)
    old_facts.append({"id": "source-7", "tool": "get_jobs", "arguments": {}, "result": {"jobs": []}, "agent": "coordinator"})
    before_old = automatic_packet("training", "核对更早的目标", state, old_facts, users)
    after_old, _ = selected_packet("核对更早的目标", {"fact_refs": ["f1:get_profile"]}, state, old_facts, users)
    earlier_source = {"automatic_includes_required_source": any(row["id"] == "source-1" for row in before_old["shared_facts"]),
                      "selected_includes_required_source": any(row["id"] == "source-1" for row in after_old["shared_facts"]),
                      "reduction_percent": None, "notice": "默认最近六条会丢掉第七条之前的相关来源；覆盖不同时不计算可比节省百分比。"}
    base = deepcopy(DELEGATE_SPEC)
    base["function"]["parameters"]["properties"].pop("context")
    base["function"]["parameters"].pop("$defs")
    schema_before = estimate_tokens([], [base])
    schema_after = estimate_tokens([], [delegation_spec(DELEGATE_SPEC, facts, state)])
    return {"dataset_version": DATASET_VERSION, "handoff_version": HANDOFF_VERSION, "independent_test_set": False,
        "selection_method": "developer_frozen_not_model_predictions", "model_calls": 0, "spent_cny": 0,
        "dataset_sha256": fingerprint([state, facts, users, cases]), "cases": rows, "older_source_coverage": earlier_source,
        "coordinator_schema_control": {"without_selection_estimate": schema_before, "with_selection_estimate": schema_after,
            "added_estimate": schema_after-schema_before,
            "notice": "同一工具移除新增context字段的结构对照，不是历史模型token实测；未把主模型参数增长藏在子包节省中。"},
        "limits": ["只比较委派用户数据包的UTF-8保守估算；不是端到端模型输入、真实费用、准确率或延迟改善",
            "选择由开发者冻结，未证明模型总能正确选择；空包新增说明有负收益，保留负值",
            "主模型初始仍可见最多100条有效原话；未实现全局任务画像选择、自动文字摘要或完整历史回放",
            "当前完整用户要求仍传给子角色以保留否定，不声称对该原话做了医疗内容隔离",
            "选定字段是本轮状态快照，执行仍用原工具核对版本；不是数据库与远程模型的原子事务"]}


def main():
    """保存可重复的无密钥、无私人数据库合成报告；没有真实调用开关。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = evaluate()
    report["source_sha256"] = {name: hashlib.sha256((PROJECT_ROOT/name).read_bytes()).hexdigest() for name in (
        "backend/fitness_agent/handoff_context.py", "backend/fitness_agent/agent_runtime.py", "backend/fitness_agent/agents.py",
        "scripts/evaluate_handoff_context.py", "skills/agent/core.md")}
    output = args.output or PROJECT_ROOT/".cache/handoff-context-evaluations"/uuid4().hex/"report.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    print(json.dumps({"report": str(output), "cases": [{key: row[key] for key in (
        "id", "automatic_handoff_estimate", "selected_handoff_estimate", "handoff_only_reduction_percent", "all_gold_checks_passed")} for row in report["cases"]],
        "schema_added_estimate": report["coordinator_schema_control"]["added_estimate"]}, ensure_ascii=False))
    return int(not all(row["all_gold_checks_passed"] for row in report["cases"]))


if __name__ == "__main__":
    raise SystemExit(main())
