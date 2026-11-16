"""固定版本动作参考数据：独立保存 MIT 文字资料，不导入第三方媒体。"""
import hashlib
import json
import re
import unicodedata
from pathlib import Path
from typing import Annotated

from fastapi import HTTPException, Query
from pydantic import Field

from .db import now
from .domain import require
from .models import StrictModel

REPOSITORY = "https://github.com/hasaneyldrm/exercises-dataset"
DATASET_ID = "exercises-dataset"
MAX_FILE_BYTES = 30 * 1024 * 1024
LABELS = {
    "back": "背部", "chest": "胸部", "upper legs": "大腿", "lower legs": "小腿", "upper arms": "上臂",
    "lower arms": "前臂", "shoulders": "肩部", "waist": "腰腹", "cardio": "有氧", "neck": "颈部",
    "barbell": "杠铃", "dumbbell": "哑铃", "body weight": "徒手", "cable": "绳索", "band": "弹力带",
    "resistance band": "阻力带", "smith machine": "史密斯机", "leverage machine": "器械", "kettlebell": "壶铃",
    "ez barbell": "曲杆杠铃", "olympic barbell": "奥林匹克杠铃", "trap bar": "六角杠铃", "weighted": "负重",
    "assisted": "辅助器械", "stability ball": "健身球", "bosu ball": "波速球", "medicine ball": "药球",
    "roller": "泡沫轴", "wheel roller": "健腹轮", "rope": "绳", "hammer": "锤", "tire": "轮胎",
    "elliptical machine": "椭圆机", "stationary bike": "固定自行车", "stepmill machine": "爬楼机",
    "skierg machine": "滑雪机", "sled machine": "雪橇器械", "upper body ergometer": "上肢功率计",
    "lats": "背阔肌", "upper back": "上背", "spine": "脊柱肌群", "abs": "腹肌", "glutes": "臀肌",
    "quads": "股四头肌", "hamstrings": "腘绳肌", "calves": "小腿肌", "biceps": "肱二头肌",
    "triceps": "肱三头肌", "delts": "三角肌", "pectorals": "胸肌", "forearms": "前臂肌",
    "traps": "斜方肌", "serratus anterior": "前锯肌", "adductors": "内收肌", "abductors": "外展肌",
    "cardiovascular system": "心肺", "levator scapulae": "肩胛提肌",
}
NAME_TERMS = {"squat": "深蹲", "deadlift": "硬拉", "row": "划船", "pull-up": "引体向上", "chin-up": "反手引体",
              "pulldown": "下拉", "bench press": "卧推", "curl": "弯举", "lateral raise": "侧平举",
              "push-up": "俯卧撑", "lunge": "弓步", "leg press": "腿举", "leg extension": "腿屈伸",
              "fly": "飞鸟", "sit-up": "仰卧起坐", "crunch": "卷腹", "plank": "平板支撑"}


class ReferenceRecord(StrictModel):
    """校验原始条目与多语言文本；不把说明中的数字解析成训练组次。"""
    id: str = Field(pattern=r"^\d{1,16}$")
    name: str = Field(min_length=1, max_length=500)
    category: str = Field(min_length=1, max_length=100)
    body_part: str = Field(min_length=1, max_length=100)
    equipment: str = Field(min_length=1, max_length=100)
    target: str = Field(min_length=1, max_length=100)
    muscle_group: str = Field(max_length=200)
    secondary_muscles: list[str] = Field(max_length=30)
    instructions: dict[str, str] = Field(max_length=20)
    instruction_steps: dict[str, list[str]] = Field(default_factory=dict, max_length=20)
    image: str = Field(max_length=500)
    gif_url: str = Field(max_length=500)
    media_id: str = Field(max_length=100)
    attribution: str = Field(max_length=500)
    created_at: str = Field(max_length=100)


class ReferenceQuery(StrictModel):
    """中英文关键词及结构化筛选，查询结果有界且支持分页。"""
    query: str = Field(default="", max_length=200, description="动作名称关键词；支持中文类别词和英文名称，不要填写整句话")
    body_part: str = Field(default="", max_length=100, description="如背部/back、胸部/chest、大腿/upper legs")
    equipment: str = Field(default="", max_length=100, description="如哑铃/dumbbell、杠铃/barbell、徒手/body weight")
    target: str = Field(default="", max_length=100, description="如背阔肌/lats")
    offset: int = Field(default=0, ge=0, le=10000)
    limit: int = Field(default=20, ge=1, le=50)


def label(value):
    """显示已有分类词的中文对应，未知分类保留原文。"""
    return LABELS.get(value, value)


def bounded_file(path):
    """避免把超大或异常文件加载进内存，文件哈希随后统一校验。"""
    if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError("参考数据文件不存在或超过30MB")
    return path.read_bytes()


def import_reference_dataset(db, directory):
    """哈希、版本、字段和唯一编号全部通过才原子入库，不修改用户动作或计划。"""
    root = Path(directory).resolve()
    manifest = json.loads(bounded_file(root / "manifest.json").decode("utf-8-sig"))
    commit = manifest.get("commit", "")
    if manifest.get("repository") != REPOSITORY or not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ValueError("参考库来源或固定版本无效")
    contents = {}
    for name in ("LICENSE", "NOTICE.md", "data/exercises.schema.json", "data/exercises.json"):
        path = (root / name).resolve()
        if not path.is_relative_to(root):
            raise ValueError("参考文件必须位于导入目录内")
        raw = bounded_file(path)
        if hashlib.sha256(raw).hexdigest() != manifest.get("files", {}).get(name):
            raise ValueError("参考数据文件哈希不一致")
        contents[name] = raw
    if "MIT License" not in contents["LICENSE"].decode("utf-8"):
        raise ValueError("未找到已核查的文字资料许可证")
    values = json.loads(contents["data/exercises.json"])
    if not isinstance(values, list) or not 1 <= len(values) <= 10000:
        raise ValueError("参考数据数量异常")
    records = [ReferenceRecord.model_validate(row) for row in values]
    if len({row.id for row in records}) != len(records):
        raise ValueError("参考动作编号重复")
    metadata = {"id": DATASET_ID, "repository": REPOSITORY, "commit": commit, "count": len(records),
                "data_sha256": manifest["files"]["data/exercises.json"], "text_license": "MIT",
                "copyright": "Copyright (c) 2026 Hasan Emir Yıldırım", "media_enabled": False,
                "imported_at": now(), "status": "ready"}
    written = 0
    with db.transaction() as conn:
        valid_ids = set()
        for row in records:
            entity_id = DATASET_ID + ":" + row.id
            valid_ids.add(entity_id)
            entry = {"id": entity_id, "dataset_id": DATASET_ID, "original_id": row.id,
                     "name": row.name, "body_part": row.body_part, "category": row.category,
                     "equipment": row.equipment, "target": row.target, "muscle_group": row.muscle_group,
                     "secondary_muscles": row.secondary_muscles,
                     "instructions": {lang: row.instructions.get(lang, "") for lang in ("zh", "en")},
                     "instruction_steps": {lang: row.instruction_steps.get(lang, []) for lang in ("zh", "en")},
                     "name_terms": [zh for en, zh in NAME_TERMS.items()
                                    if re.search(r"(?<![a-z])" + re.escape(en) + r"s?(?![a-z])", row.name.casefold())],
                     "verified": False, "reference_only": True, "source_url": REPOSITORY + "/blob/" + commit + "/data/exercises.json",
                     "text_license": "MIT", "copyright": metadata["copyright"], "commit": commit,
                     "media_enabled": False, "media_attribution": row.attribution}
            if db.read(conn, "reference_exercises", entity_id) != entry:
                db.write(conn, "reference_exercises", entity_id, entry)
                written += 1
        # 此命名空间只属于参考数据，更新不会删除视频 Wiki 或用户建立的动作。
        old = conn.execute("SELECT id FROM entities WHERE kind='reference_exercises'").fetchall()
        for row in old:
            if row["id"].startswith(DATASET_ID + ":") and row["id"] not in valid_ids:
                conn.execute("DELETE FROM entities WHERE kind='reference_exercises' AND id=?", (row["id"],))
        db.write(conn, "datasets", DATASET_ID, metadata)
    return {**metadata, "written": written}


def matches_filter(actual, wanted):
    """分类筛选接受原文或中文标签，拒绝模糊匹配到另一器械。"""
    return not wanted or wanted.casefold() in {actual.casefold(), label(actual).casefold()}


def reference_summary(row):
    """返回目录需要的分类与出处；完整操作步骤通过详情按需读取。"""
    return {**{key: row[key] for key in ("id", "name", "body_part", "equipment", "target", "source_url", "text_license", "verified")},
            "body_part_label": label(row["body_part"]), "equipment_label": label(row["equipment"]),
            "target_label": label(row["target"]), "name_terms": row.get("name_terms", [])}


def search_reference(db, args):
    """中文多词可以连续输入，既查名称分类，也查原始中文说明；结果不代表替换等价。"""
    query = unicodedata.normalize("NFKC", args.query).casefold().strip()
    rows = db.list("reference_exercises")
    matched = []
    for row in rows:
        if not all(matches_filter(row[field], getattr(args, field)) for field in ("body_part", "equipment", "target")):
            continue
        searchable = " ".join([row["name"], *row.get("name_terms", []),
                    *[row[field] + " " + label(row[field]) for field in ("body_part", "equipment", "target")], row["instructions"].get("zh", "")]).casefold()
        terms = query.split()
        if query and not any(char.isspace() for char in query):
            known = sorted(set(LABELS.values()) | set(NAME_TERMS.values()), key=len, reverse=True)
            remainder, terms = query, []
            for term in known:
                if term in remainder:
                    terms.append(term)
                    remainder = remainder.replace(term, " ")
            terms.extend(remainder.split())
        if all(term in searchable for term in terms):
            matched.append(row)
    matched.sort(key=lambda r: r["original_id"])
    return {"total": len(matched), "library_total": len(rows), "offset": args.offset, "limit": args.limit,
            "items": [reference_summary(row) for row in matched[args.offset:args.offset + args.limit]],
            "facets": {field: [{"value": value, "label": label(value)} for value in sorted({r[field] for r in rows})]
                       for field in ("body_part", "equipment", "target")},
            "dataset": db.get("datasets", DATASET_ID), "notice": "独立参考资料，未经个人核对；同肌群不等于动作可以平替"}


def register_reference(app, db):
    """提供鉴权后可读的参考库接口，网页无法覆盖或混入用户 Wiki。"""
    @app.get("/api/reference-exercises")
    def search(args: Annotated[ReferenceQuery, Query()]):
        """分类、名称与中文讲解检索，按页发送目录。"""
        return search_reference(db, args)

    @app.get("/api/reference-exercises/{exercise_id}")
    def detail(exercise_id: str):
        """保留固定版本和许可证的详情，不返回未授权第三方媒体地址。"""
        row = require(db, "reference_exercises", exercise_id)
        if row["dataset_id"] != DATASET_ID:
            raise HTTPException(404, "参考动作不存在")
        return {**row, **reference_summary(row)}
