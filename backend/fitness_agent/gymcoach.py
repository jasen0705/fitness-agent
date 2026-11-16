"""复用 GymCoach 的教练提示词和先装配训练上下文的流程，适配练记现有工具。"""
from datetime import date, timedelta

from .config import PROJECT_ROOT
from .context_management import fingerprint
from .training_analytics import TrainingWindow, training_analytics
from .training_context import training_for_model

UPSTREAM_COMMIT = "17f251f7bcf68289f9af893b3d71cb887f064dc7"


def coach_guidance():
    """直接加载已固定版本的上游提示词，仅替换练记不具备的字段和只读产品限制。"""
    source = (PROJECT_ROOT / "third_party/gymcoach/chat-system-prompt.ts").read_text(encoding="utf-8")
    prompt = source.split("export const CHAT_SYSTEM_PROMPT = `", 1)[1].rsplit("`;", 1)[0]
    paragraphs = prompt.split("\n\n")
    # 首段角色、第二段依数据回答和末段自由表达沿用上游；现场字段及工具权限按真实接口适配。
    return "\n\n".join([
        paragraphs[0].replace("GymCoach", "练记"),
        "You receive coachContext: current and previous week summaries, recent training data, "
        "and an optional currentSession. Ground your answers in this data and be specific. "
        "Do not invent missing data. Only ask for information that changes the user's requested decision. "
        "The coverage section defines the dates and any omitted rows; empty periods do not prove rest. "
        "Readiness is unknown unless separately supplied. The user's existing programs and execution live "
        "in Xunji; imported records can directly define the arrangement they ask to repeat. "
        "Do not require a locally saved program to use those records.",
        "When currentSession is present, use its actual item, setup and progress for in-session advice. "
        "Do not invent set targets, readiness or a saved plan. Keep it short when the trainee is between sets.",
        "Unlike the original GymCoach chat, you have the tools listed in this request. "
        "Use them for more relevant evidence or an explicitly requested action. A successful write receipt "
        "is required before saying data was saved; a proposal is not an applied change. "
        "You have owner-level business access through system_action. Execute requested saves, edits, "
        "adoption, deletion and restoration directly, using existing business validation. Do not ask "
        "the user to click a confirmation card. A request for a preview remains a preview.",
        "A one-off training recommendation does not require a saved program, workout sheet or active session. "
        "Use the relevant actual records and available constraints to answer it directly. An empty catalog "
        "only means no matching saved arrangement was found; it does not prevent advice. "
        "Discuss saving a lasting arrangement when the user asks for it, not as a prerequisite for advice. "
        "Saving an arrangement alone does not enable automatic next-set calculation: that requires "
        "configured progression rules, comparable actual performance and the relevant current-state checks.",
        "When the user asks to follow an earlier workout, retrieve that recorded workout and preserve its "
        "exercise order, sets, loads and repetitions. This is reuse of their existing external arrangement, "
        "not a request to create a new local program. Do not search local templates, create candidates "
        "or report unrelated local workflow status. Change parameters only when requested. "
        "Use personal_training only for an explicit request to manage a program locally in Lianji; "
        "an actual receipt is required before claiming a local object was saved.",
        paragraphs[-1],
        "Respond to what the user wants to accomplish now. A record table can support advice, "
        "but must not replace the advice. Keep evidence, suggestions and actual write status distinct. "
        "Reply in Chinese when the user writes Chinese; do not expose internal field names.",
    ])


def build_coach_payload(db, current_state):
    """按上游八周窗口预装同一用户的实际训练；复用本地完整统计，健康和饮食不自动读取。"""
    today = date.fromisoformat(current_state["current_date"])
    week_start = today - timedelta(days=today.weekday())
    query = TrainingWindow(start_date=week_start - timedelta(weeks=8), end_date=today, bucket="week", limit=80)
    analytics = training_analytics(db, query)
    recent = training_for_model(analytics, max_chars=12000)
    weeks = {row["start_date"]: row for row in analytics["buckets"]}
    previous = weeks.get((week_start - timedelta(weeks=1)).isoformat())
    payload = {
        "generatedAt": today.isoformat(),
        "weekCurrent": weeks.get(week_start.isoformat()),
        "weekPrevious": previous,
        "recentProgress": recent,
        "latestReadiness": None,
        "coverage": {
            "startDate": query.start_date.isoformat(), "endDate": today.isoformat(),
            "recordedSets": analytics["summary"]["recorded_sets"],
            "notice": "仅当前用户在此时间窗的实际训练。明细可能省略，完整统计不受省略影响；更早记录按需查询。",
        },
    }
    if current_state.get("session"):
        payload["currentSession"] = current_state["session"]
    payload["sourceVersion"] = fingerprint(analytics)
    return payload
