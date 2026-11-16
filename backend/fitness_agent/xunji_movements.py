"""训记官方动作名的离线目录；候选只供人工核对，不替用户选名。"""
import json
from functools import cache
from pathlib import Path


@cache
def _catalog() -> tuple[str, ...]:
    """读取随项目保存的官方名单，不访问网络或数据库。"""
    path = Path(__file__).with_name("data") / "xunji_movements.json"
    return tuple(json.loads(path.read_text(encoding="utf-8"))["names"])


def movement_names() -> list[str]:
    """返回官方名称副本，调用方修改列表不会影响目录。"""
    return list(_catalog())


def movement_candidates(name: str, variant: str = "", equipment: str = "") -> list[str]:
    """按显式名称、变式和器械片段筛选至多五项候选，不做模糊匹配。"""
    query = name.strip().casefold()
    if not query:
        return []
    terms = [value.strip().casefold() for value in (name, variant, equipment) if value.strip()]
    matches = [candidate for candidate in _catalog()
               if all(term in candidate.casefold() for term in terms)]
    return sorted(matches, key=lambda candidate: (candidate.casefold() != query, len(candidate)))[:5]
