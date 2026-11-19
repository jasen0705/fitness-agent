"""截图中的降重阶段附属于主组，组数与负荷分别计算。"""
import re
import unicodedata
from collections import defaultdict


def _set_number(label):
    """统一截图里的主组号写法，保留动作与场次边界。"""
    match = re.fullmatch(r"(?:第\s*)?([1-9][0-9]*)(?:\s*组)?", unicodedata.normalize("NFKC", label or "").strip())
    return int(match[1]) if match else None


def attach_drop_stages(rows):
    """只连接明确标出主组、可唯一定位的阶段；没有归属的阶段保留为排除项。"""
    parents, children = defaultdict(list), defaultdict(list)
    excluded = []
    for row in rows:
        raw = row["raw"]
        key = (row["date"], row["session"], row["exercise"])
        label = unicodedata.normalize("NFKC", raw.get("set_label") or "").strip()
        stage = re.fullmatch(r"d\s*([1-9][0-9]*)", label, re.IGNORECASE)
        if stage or raw.get("parent_set_label"):
            parent = _set_number(raw.get("parent_set_label"))
            if stage and parent and not row["errors"] and not row["unit_inferred"]:
                children[(*key, parent)].append((int(stage[1]), row))
            else:
                excluded.append({**raw, "reason": "递减阶段的主组或实际数值读不清"})
        else:
            parents[(*key, _set_number(label))].append(row)
    for key, stages in children.items():
        candidates = parents.get(key, [])
        numbers = sorted(number for number, _ in stages)
        if len(candidates) == 1 and not candidates[0]["errors"] and numbers == list(range(1, len(stages) + 1)):
            candidates[0]["drop_stages"] = [drop_stage(row) for _, row in sorted(stages)]
        else:
            excluded.extend({**row["raw"], "reason": "递减阶段无法唯一连接到主组，或阶段编号不完整"}
                            for _, row in stages)
    return sorted((row for values in parents.values() for row in values), key=lambda row: row["row_index"]), excluded


def drop_stage(row):
    """保存原始阶段及单位，阶段不占独立组号。"""
    return {key: row.get(key) for key in ("weight", "weight_kg", "unit", "reps", "raw", "raw_text", "source_row")}


def set_volume(row):
    """逐段相加，未知重量或次数不补零；没有任何可计算的阶段时返回空值。"""
    values = [part["weight_kg"] * part["reps"] for part in (row, *row.get("drop_stages", []))
              if part.get("weight_kg") is not None and part.get("reps") is not None]
    return sum(values) if values else None
