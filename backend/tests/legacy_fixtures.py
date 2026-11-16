"""旧版本数据库夹具；仅用于验证升级后历史快照及幂等重试的兼容性。"""
from copy import deepcopy

import httpx

from fitness_agent.db import now
from fitness_agent.domain import resolve_session_plan, uid
from fitness_agent.models import StartSession


def legacy_start(client, *, json):
    """直接播种升级前的会话，绝不通过生产接口绕过新版本的就绪检查。"""
    body = StartSession.model_validate(json)
    db = client.app.state.db
    plan = db.get("plans", body.plan_id)
    snapshot = resolve_session_plan(plan, body.choices)
    request = body.model_dump(exclude={"idempotency_key"})
    for entry in request["setup"]:
        for field in ("prescription", "set_targets"):
            if not entry.get(field):
                entry.pop(field, None)
    request["setup"].sort(key=lambda entry: entry["item_id"])
    session = {"id": uid(), "plan_id": plan["id"], "plan_title": plan["title"], "status": "active",
               "created_at": now(), "completed_at": None, "feedback": "", "choices": deepcopy(body.choices),
               "setup": [entry.model_dump() for entry in body.setup]}
    db.put("sessions", session["id"], session)
    db.put("session_plans", session["id"], snapshot)
    db.put("session_keys", body.idempotency_key, {"id": session["id"], "plan_id": plan["id"], "request": request})
    return httpx.Response(200, json=session)
