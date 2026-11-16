"""按职责加载项目业务规范；不根据用户关键词决定对话路由。"""
from pathlib import Path

GUIDANCE_ROOT = Path(__file__).resolve().parents[2] / "skills" / "agent"
GUIDANCE_NAMES = frozenset({"core", "knowledge", "history", "training", "nutrition", "body", "memory", "training_program", "training_feedback"})


def load_guidance(name):
    """只读固定目录内的已知规范，长度有界；规则不赋予工具或写入权限。"""
    if name not in GUIDANCE_NAMES:
        raise ValueError("未知业务规范")
    text = (GUIDANCE_ROOT / f"{name}.md").read_text(encoding="utf-8")
    if len(text) > 12000:
        raise ValueError("业务规范过长，请精简后再加载")
    return text.strip()


def role_guidance(agent):
    """角色由主 Agent 按任务选择，业务知识与运行器代码分别维护。"""
    return load_guidance("core") + "\n\n" + load_guidance(agent if agent in {"knowledge", "history", "training", "nutrition", "body"} else "memory")
