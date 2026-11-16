"""普通对话的独立主题、短标题与目录；训练现场继续按训练会话隔离。"""
import re

from fastapi import HTTPException
from pydantic import Field, field_validator

from .db import now
from .models import StrictModel

LEGACY_THREAD = "legacy"
TITLE_LIMIT = 20
TITLE_PROMPT = """\n侧栏需要一个与回答正文独立的短主题标题。自然回答的内容、组织方式与工具选择仍由你决定。
只在完成最终回答后，在末尾单独附一行 <conversation-title>主题标题</conversation-title>；它是界面元数据，不是回答段落。
标题概括这次对话真正讨论的内容，通常 6–12 个汉字，最多 20 个字符；可以使用必要的动作名或数字。
不要照抄长问题，不使用固定分类、编号或 Markdown；子 Agent 的分析和中间工具调用不需要标题。"""


class ThreadCreate(StrictModel):
    """新建主题使用客户端幂等编号，不调用模型或修改训练资源。"""
    request_id: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")


class ThreadRename(StrictModel):
    """用户可以直接修改短标题；手动选择优先于仍在运行的自动标题。"""
    title: str = Field(min_length=1, max_length=TITLE_LIMIT)

    @field_validator("title", mode="before")
    @classmethod
    def clean_title(cls, value):
        """先合并换行和空白，再校验长度及纯文本边界，不静默截断手动名称。"""
        title = normalize_title(value)
        if title is None:
            raise ValueError(f"标题需为 1–{TITLE_LIMIT} 个字符的纯文本")
        return title


def normalize_title(value):
    """标题只接受短纯文本；去掉换行和包围引号，超长或含标记内容则拒绝。"""
    if not isinstance(value, str):
        return None
    title = " ".join(value.split()).strip("\"'‘’“”")
    if not title or len(title) > TITLE_LIMIT or any(c in title for c in "<>{}\x00"):
        return None
    return title


def fallback_title(text):
    """缺少模型主题时临时显示第一句的短片段，不假装进行了语义总结。"""
    sentence = re.split(r"[。！？!?;；\n\r]", text.strip(), maxsplit=1)[0]
    sentence = " ".join(sentence.split())
    title = sentence[:18] + ("…" if len(sentence) > 18 else "")
    return title or "新对话"


def separate_title(answer):
    """仅检查最后一个标题标签的尾部，兼容同行或换行，不吞掉前文中的正常标签说明。"""
    start = answer.rfind("<conversation-title>")
    if start < 0:
        return answer, None
    tail = answer[start:]
    title, closing, remainder = tail[len("<conversation-title>"):].partition("</conversation-title>")
    if closing:
        if not remainder.strip():
            return answer[:start].rstrip(), normalize_title(title)
        return answer, None
    # 截断或漏闭合的元数据不应成为用户看到的回答内容。
    return answer[:start].rstrip(), None


def finish_title(db, thread_id, title):
    """首次成功回答完成一次自动命名；手动名称与旧历史不被后台结果覆盖。"""
    if not thread_id:
        return
    with db.transaction() as conn:
        thread = db.read(conn, "chat_threads", thread_id)
        if not thread or not thread.get("title_auto_pending"):
            return
        thread["title_auto_pending"] = False
        clean = normalize_title(title)
        if clean:
            thread.update(title=clean, title_source="model")
        db.write(conn, "chat_threads", thread_id, thread)


def context_key(session_id=None, thread_id=None):
    """旧首页对话映射为一个历史主题，训练会话与普通主题使用不同上下文。"""
    return ("training", session_id) if session_id else ("chat", thread_id or LEGACY_THREAD)


def validate_thread(db, session_id=None, thread_id=None):
    """禁止训练会话和普通主题混用，并拒绝不存在的主题编号。"""
    if session_id and thread_id:
        raise HTTPException(422, "训练会话和普通对话不能同时指定")
    if thread_id and thread_id != LEGACY_THREAD and not db.get("chat_threads", thread_id):
        raise HTTPException(404, "对话不存在，请从历史记录打开或新建对话")


def thread_directory(db):
    """有实际消息的主题才进入历史，按最近发言排序；空主题仍可继续编辑和上传附件。"""
    entries = {row["id"]: {**row, "turn_count": 0} for row in db.list("chat_threads")}
    groups = {}
    for turn in db.list("chat_turns"):
        if turn.get("session_id"):
            continue
        groups.setdefault(turn.get("thread_id") or LEGACY_THREAD, []).append(turn)
    for thread_id, turns in groups.items():
        if thread_id not in entries and thread_id != LEGACY_THREAD:
            continue
        ordered = sorted(turns, key=lambda row: row.get("created_at", ""))
        entry = entries.setdefault(thread_id, {"id": thread_id, "title": "此前对话",
                                               "created_at": ordered[0]["created_at"]})
        entry.update(turn_count=len(turns), updated_at=ordered[-1]["created_at"],
                     preview=ordered[-1]["text"][:100], running=any(t["status"] == "running" for t in turns))
    return sorted((row for row in entries.values() if row["turn_count"] > 0),
                  key=lambda row: row.get("updated_at", row.get("created_at", "")), reverse=True)


def register_threads(app, db):
    """注册目录、新建和重命名接口；旧历史与所有回答正文保持原样。"""
    @app.get("/api/chat/threads")
    def threads():
        """侧栏读取独立对话主题及其最近活动。"""
        return thread_directory(db)

    @app.post("/api/chat/threads")
    def create_thread(body: ThreadCreate):
        """只建立空主题；重复请求返回同一主题，不消耗模型预算。"""
        with db.transaction() as conn:
            existing = db.read(conn, "chat_threads", body.request_id)
            if existing:
                return existing
            timestamp = now()
            return db.write(conn, "chat_threads", body.request_id, {"id": body.request_id, "title": "新对话",
                            "created_at": timestamp, "updated_at": timestamp, "turn_count": 0,
                            "title_source": "empty", "title_auto_pending": True})

    @app.patch("/api/chat/threads/{thread_id}")
    def rename_thread(thread_id: str, body: ThreadRename):
        """只修改侧栏标题，不更改对话内容或最近活动顺序；旧首页也可显式命名。"""
        with db.transaction() as conn:
            thread = db.read(conn, "chat_threads", thread_id)
            if not thread and thread_id == LEGACY_THREAD:
                thread = next((row for row in thread_directory(db) if row["id"] == LEGACY_THREAD), None)
            if not thread:
                raise HTTPException(404, "对话不存在")
            thread.update(title=body.title, title_source="manual", title_auto_pending=False)
            return db.write(conn, "chat_threads", thread_id, thread)
