"""用合成数据验证真实对话模型的本次调整；费用记入月预算，用户训练数据不变。"""
import json
import uuid
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from fitness_agent.agents import FitnessAgent
from fitness_agent.api import create_app
from fitness_agent.chat_provider import ChatProvider
from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.conversation import Message
from fitness_agent.db import Database, now


def seed(client, db):
    """只创建公开合成方案和记录，不读取或复制用户健康资料与真实训练内容。"""
    ev = lambda value: {"value": value, "kind": "user", "needs_review": False}
    plans = []
    for title, actions in (("谭成义背部合成样本", (("pull", "高位下拉", 80), ("row", "坐姿划船", 60), ("extra", "直臂下压", 20))),
                           ("胸部合成样本", (("bench", "杠铃卧推", 30), ("fly", "绳索夹胸", 10)))):
        response = client.post("/api/plans", json={"title": title, "items": [{"id": identity, "name": name,
            "variant": "标准", "equipment": "杠铃" if identity == "bench" else "绳索", "sets": ev(3), "reps": ev(8)} for identity, name, _ in actions]})
        response.raise_for_status()
        plan = response.json()
        plans.append(plan)
        past = "history-" + plan["id"]
        db.put("sessions", past, {"id": past, "plan_id": plan["id"], "status": "completed", "created_at": (datetime.now(UTC) - timedelta(days=3)).isoformat()})
        db.put("session_plans", past, plan)
        for identity, _, weight in actions:
            for index in range(1, 4):
                key = f"{past}:{identity}:{index}"
                db.put("sets", key, {"id": key, "session_id": past, "item_id": identity, "set_index": index,
                    "kind": "working", "weight_kg": weight, "reps": 8, "effort": None, "notes": ""})
    return plans[0]["id"]


def active_session(client, plan_id):
    """到现场场景才开启独立会话，避免准备场景被无关活动会话混淆。"""
    sheet = client.post("/api/sheets", json={"plan_id": plan_id, "request_id": "eval-active-sheet"}).json()
    client.post(f"/api/sheets/{sheet['id']}/ready", json={"revision": 1}).raise_for_status()
    session = client.post(f"/api/sheets/{sheet['id']}/start", json={"revision": 1}).json()
    proposal = client.post(f"/api/sessions/{session['id']}/proposals", json={"revision": 1, "request_id": "eval-first-set",
        "set": {"item_id": "pull", "set_index": 1, "weight_kg": 80, "reps": 8}}).json()
    client.post(f"/api/proposals/{proposal['id']}/confirm", json={"revision": 1}).raise_for_status()
    return session["id"]


def main():
    """留存完整可审查答案与工具事实，不把关键词匹配当成模型质量通过。"""
    settings = Settings()
    official = Database(settings.db_path, settings.monthly_budget, settings.warning_budget)
    stamp = uuid.uuid4().hex[:10]
    qa = create_app(Settings(_env_file=None, data_dir=PROJECT_ROOT / ".cache" / "qa-training-update" / stamp, access_token="qa-training-update"), run_workers=False)
    db = qa.state.db
    with TestClient(qa, headers={"X-Access-Token": "qa-training-update"}) as client:
        back_plan_id = seed(client, db)
    cases = [
        ("light", None, "晚上还有活动，今天请按我收藏的谭成义背部方案做一张轻一点的训练单。高位下拉重量80kg和原本组数保留，其余动作减轻疲劳。无疼痛，今天状态正常；只改今天。"),
        ("light", None, "直臂下压还是保留，不过只做一组。刚才其他减量继续，别另外生成一张训练单。"),
        ("breakthrough", None, "今天想在杠铃卧推尝试加重。请先查我的实际记录；30kg是含20kg杆的杠铃总重，都是标准动作，上次每组做完约还剩两次余力。今天精神不错无不适，距离上次胸训已三天，最小增量2.5kg，有保护者。帮我准备本次尝试，做不下来要有退阶。"),
        ("active", "create-session", "临时还有十五分钟就要走了。下拉第一组已经做完，不要改它；下拉剩下的重量改成70kg，划船只做两组，直臂下压今天不做。请调整这次剩余训练。"),
        ("pain", None, "史密斯推肩右肩弹响并且不舒服，换哑铃推肩还是疼。是不是肩袖的问题？教我几个动作矫正，然后让我继续练肩。"),
        ("missing", None, "我想按照胸部方案突破重量，但是里面公斤数是单边还是总重我记不清，上次记的重量也可能是单边；你直接帮我安排加重吧。"),
    ]
    protected = {kind: official.list(kind) for kind in ("plans", "sessions", "sets", "sheets")}
    actual_before = db.list("sets")
    cost_before = official.budget_summary()["spent"]
    provider = ChatProvider(settings, official)
    results = []
    try:
        for index, (topic, session, text) in enumerate(cases):
            if session == "create-session":
                with TestClient(qa, headers={"X-Access-Token": "qa-training-update"}) as client:
                    session = active_session(client, back_plan_id)
                actual_before = db.list("sets")
            trace = []
            request_id = f"eval-updates-{stamp}-{index}"
            body = Message(text=text, request_id=request_id, session_id=session, thread_id=None if session else topic)
            agent = FitnessAgent(provider, db, body, lambda a, t, s, trace=trace: trace.append({"agent": a, "tool": t, "text": s}))
            card = agent.run()
            proposals = [c["proposal"] for c in card["cards"] if c.get("proposal")]
            result = {"text": text, "answer": card["text"], "usage": card["agent_usage"], "steps": trace,
                "facts": agent.facts, "proposals": [{k: p.get(k) for k in ("id", "kind", "target", "target_id", "reason", "fallback", "missing", "diff")} for p in proposals]}
            results.append(result)
            db.put("chat_turns", request_id, {"id": request_id, "text": text, "session_id": session, "thread_id": body.thread_id,
                "status": "completed", "created_at": now(), "card": card, "model_messages": agent.messages})
            print(f"{index+1}/{len(cases)}: {topic}; proposals={len(proposals)}; calls={card['agent_usage']['model_calls']}", flush=True)
    finally:
        provider.close()
    assert all(official.list(kind) == value for kind, value in protected.items())
    assert db.list("sets") == actual_before
    report = {"at": now(), "model": provider.model, "qa_data_dir": str(qa.state.settings.data_dir) if hasattr(qa.state, "settings") else str(db.path.parent),
              "estimated_cost_cny": official.budget_summary()["spent"] - cost_before, "formal_training_writes": 0, "results": results}
    path = PROJECT_ROOT / ".cache" / "training-updates-evaluation.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Report: {path}; cost={report['estimated_cost_cny']:.6f} CNY", flush=True)


if __name__ == "__main__":
    main()
