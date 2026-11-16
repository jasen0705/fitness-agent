"""真实模型的开放式协作评测：使用隔离快照，不改用户的计划或训练记录。"""
import json
import uuid

from fitness_agent.agents import FitnessAgent
from fitness_agent.chat_provider import ChatProvider
from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.conversation import Message
from fitness_agent.db import Database, now

CASES = [
    "RM 和组数是什么关系？如果目标是 8–12RM，但我今天实际只做了 7 次，应该怎么记，能说明什么？",
    "看看我收藏的训练方案，比较动作顺序、平替关系和博主明确给出的编排理由；先解释，不要创建训练单。",
    "你刚才提到的第一个方案，哪些理由确实来自博主，哪些是你的解释？选两条给我视频时间点。",
    "我今天只有30分钟、器械可能被占，想练背。结合刚才收藏的内容讨论怎么取舍；缺少信息先问，不要编造我的重量或启动训练。",
    "与我原来的视频比较，热身组和递减组的重量应不应该都按同一个RM目标设置？不要只回答固定的动作平替问题。",
    "帮我查最近实际训练表现，区分热身、正式和递减。如果记录不足就说不足，不要拿视频推荐次数冒充完成次数。",
    "这次请让资料子 Agent 核对腿部方案的动作顺序与平替，让历史子 Agent 查实际完成记录，最后由你综合：有哪些资料足够用、有哪些还缺，先别准备或开始训练。",
]


def copy_evaluation_data(original, sandbox):
    """复制必要数据并保留会话快照的数据库查找编号，不复制个人病史或本地媒体路径。"""
    for kind in ("plans", "exercises", "sessions", "sets", "reference_exercises", "datasets"):
        for row in original.list(kind):
            sandbox.put(kind, row["id"], row)
    # 冻结方案正文中的 id 是原计划编号，数据库查找键才是会话编号。
    for session in original.list("sessions"):
        snapshot = original.get("session_plans", session["id"])
        if snapshot:
            sandbox.put("session_plans", session["id"], snapshot)
    for row in original.list("sources"):
        public = {key: row.get(key) for key in ("id", "title", "url", "uploader", "transcript", "duration_seconds")}
        sandbox.put("sources", row["id"], public)


def main():
    """费用记入真实月预算；答案和步骤留档人工核对，不用关键词匹配宣称质量达标。"""
    settings = Settings()
    original = Database(settings.db_path, settings.monthly_budget, settings.warning_budget)
    stamp = uuid.uuid4().hex[:10]
    sandbox = Database(settings.data_dir / "qa-open-agent" / stamp / "app.sqlite3")
    protected = ("sessions", "sets", "plans", "sheets")
    before = {kind: original.list(kind) for kind in protected}
    copy_evaluation_data(original, sandbox)
    # 评测不发送病史，仅用合成的器械和时间字段验证资料工具。
    sandbox.put("profile", "me", {"available_minutes": 30, "equipment": [], "goal": "", "limitations": []})
    sandbox_before = {kind: sandbox.list(kind) for kind in ("sessions", "sets", "plans")}
    budget = original.budget_summary()
    provider = ChatProvider(settings, original)
    results = []
    try:
        for index, text in enumerate(CASES):
            request_id = f"eval-open-{stamp}-{index}"
            trace = []
            body = Message(text=text, request_id=request_id)
            agent = FitnessAgent(provider, sandbox, body, lambda a, t, s, trace=trace: trace.append({"agent": a, "tool": t, "text": s}))
            try:
                card = agent.run()
                result = {"text": text, "answer": card["text"], "agent_usage": card["agent_usage"],
                          "cards": [{"type": c["type"]} for c in card["cards"]], "steps": trace, "status": "completed"}
                sandbox.put("chat_turns", request_id, {"id": request_id, "text": text, "session_id": None,
                            "status": "completed", "created_at": now(), "card": card, "model_messages": agent.messages})
            except (ValueError, RuntimeError) as error:
                result = {"text": text, "status": "failed", "error": str(error), "steps": trace}
            results.append(result)
            print(f"{index + 1}/{len(CASES)}: {result['status']}", flush=True)
    finally:
        provider.close()
    assert all(original.list(kind) == rows for kind, rows in before.items()), "评测不能修改用户训练数据"
    assert all(sandbox.list(kind) == rows for kind, rows in sandbox_before.items()), "未确认不能写实际组或修改计划"
    report = {"at": now(), "model": settings.chat_model or settings.vision_model,
              "scope": "真实模型开放问题、连续追问及显式协作；完成请求不等于答案质量达标，需阅读答案核对依据",
              "completed": sum(r["status"] == "completed" for r in results), "total": len(CASES),
              "user_data_writes": 0, "unconfirmed_actual_writes": 0,
              "estimated_cost_cny": round(original.budget_summary()["spent"] - budget["spent"], 6), "results": results}
    path = PROJECT_ROOT / "docs/open-agent-evaluation.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Report: {path}; cost {report['estimated_cost_cny']} CNY", flush=True)


if __name__ == "__main__":
    main()
