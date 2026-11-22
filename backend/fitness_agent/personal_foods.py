"""常吃食物和固定套餐。以本人定义的一份保存，记餐只按份数取已存版本。"""
import re
import unicodedata
from difflib import SequenceMatcher
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import Field, StringConstraints, model_validator

from .db import Database
from .models import StrictModel

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Amount = Annotated[float, Field(ge=0, le=10000, allow_inf_nan=False)]
Size = Annotated[float, Field(gt=0, le=10000, allow_inf_nan=False)]
CATALOG = "personal_foods"
VERSIONS = "personal_food_versions"


class ServingNutrition(StrictModel):
    """未提供的营养素保持空值，真实零值可以保存。"""
    protein: Amount | None = None
    carbs: Amount | None = None
    fat: Amount | None = None
    kcal: Amount | None = None


class PersonalFood(StrictModel):
    """营养值按包装标示或每份估算录入，每百克或毫升要同时给一份的大小。"""
    name: Name
    category: Literal["food", "dish"] = "food"
    serving: Name = Field(description="一份是什么，例如一盒、一勺或一份食堂套餐")
    basis: Literal["per_serving", "per_100g", "per_100ml"] = Field(
        default="per_serving", description="nutrition 中数值的基准。优先保留包装基准；已经换算到每份时选 per_serving。")
    serving_size: Size | None = Field(default=None, description=(
        "每100克/毫升时必填一份的克数/毫升数。每份模式可附份量数值，单位写在 serving 中，不再换算。"))
    nutrition: ServingNutrition
    source: Literal["label", "estimate", "manual"]
    notes: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def check_basis(self):
        """换算必须有对应单位的份量和至少一个营养值。"""
        if self.basis != "per_serving" and self.serving_size is None:
            unit = "克数" if self.basis == "per_100g" else "毫升数"
            raise ValueError(f"{self.basis} 需要在 serving_size 填写一份的{unit}")
        if all(value is None for value in self.nutrition.model_dump().values()):
            raise ValueError("请至少填写一个营养值")
        if any(value is not None and value * self.serving_factor > 10000
               for value in self.nutrition.model_dump().values()):
            raise ValueError("每份换算结果过大，请检查份量和单位")
        return self

    @property
    def serving_factor(self):
        """基准决定是否换算；每份营养可同时带有单份重量或容量。"""
        return 1 if self.basis == "per_serving" else self.serving_size / 100


class FoodEdit(PersonalFood):
    """用页面或 Agent 最近读到的版本更新常用份量。"""
    revision: int = Field(ge=1)


class LibraryReference(StrictModel):
    """记餐引用具体饮食库版本和实际吃的份数。"""
    id: str = Field(min_length=1, max_length=64)
    revision: int = Field(ge=1)
    servings: Size = 1


def name_key(name):
    """匹配全半角、大小写与多余空格，不把不同品牌或不同套餐合并。"""
    return "".join(unicodedata.normalize("NFKC", name).casefold().split())


def food_text(name):
    """忽略名称中的括号等排版差异，保留产品型号的小数点及百分号。"""
    return re.sub(r"[^\w.%]|_", "", name_key(name))


def model_names(name):
    """产品型号可与缩写食物名一起出现，例如省略型号与品名之间的包装描述。"""
    return [match.group() + name[-2:] for match in re.finditer(r"\d+\.\d+%?|\d+%", name)
            if re.fullmatch(r"[\u3400-\u9fff]{2}", name[-2:])]


def food_names(name):
    """并列使用全名、去掉字母品牌后的品名，以及带型号的常见缩写。"""
    name = food_text(name)
    return {name, re.sub(r"^[a-z]+(?=[\u3400-\u9fff])", "", name), *model_names(name)}


def personal_food_candidates(db, query, limit=8, *, sentence=False):
    """查库时完整名称优先，首轮消息另提供有限的候选供模型核对品牌和口味。"""
    key = food_text(query)
    if not key:
        return []
    matches = []
    for row in db.list(CATALOG):
        name = food_text(row["name"])
        short_names = food_names(row["name"])
        if key in short_names:
            rank = 0
        elif sentence:
            if any(len(short) >= 2 and re.search(r"(?<![\d.])" + re.escape(short), key) for short in short_names):
                rank = 1
            else:
                size = SequenceMatcher(None, key, name, autojunk=False).find_longest_match().size
                if size < 3:
                    continue
                rank = 2
        elif len(key) >= 2 and key in name:
            rank = 1
        else:
            continue
        matches.append((rank, row))
    matches.sort(key=lambda hit: (hit[0], hit[1]["name"]))
    return [{key: food[key] for key in
             ("id", "revision", "name", "serving", "basis", "serving_size", "per_serving", "source")}
            for _, food in matches[:limit]]


PORTION = re.compile(r"(?<![\d.一二两三四五六七八九十百零])(?P<qty>\d+(?:\.\d+)?|[一二两三四五六七八九十半])"
                     r"(?P<unit>毫升|ml|克|g|份|片|勺|包|盒|瓶|个|碗|杯|块)(?![a-z])")
COUNT = {**dict(zip("一二三四五六七八九十", range(1, 11))), "两": 2, "半": 0.5}


def portions(text):
    """只从显式数量取得单位和数值，质量和体积分别处理。"""
    return [(float(COUNT.get(m["qty"], m["qty"])), {"毫升": "ml", "克": "g"}.get(m["unit"], m["unit"]), m[0])
            for m in PORTION.finditer(name_key(text))]


def prefer_meal_library(db, items, source):
    """Agent漏查时只自动关联同名产品或明确型号，并用原消息的份量换算。"""
    reported = portions(source)
    amounts = {(qty, unit) for qty, unit, _ in reported}
    foods = db.list(CATALOG)
    revised = []
    for item in items:
        if not isinstance(item, dict) or item.get("library_ref") or item.get("estimated", True) is not True:
            revised.append(item)
            continue
        key = food_text(item.get("name")) if isinstance(item.get("name"), str) else ""
        matches = [food for food in foods if key and key in food_names(food["name"])]
        description = item.get("portion_description", "")
        if len(matches) != 1 or not isinstance(description, str):
            revised.append(item)
            continue
        food = matches[0]
        compatible = [(qty, unit, label) for qty, unit, label in portions(description)
                      if (qty, unit) in amounts and qty > 0]
        serving = portions(food["serving"])
        unit = {"per_100ml": "ml", "per_100g": "g"}.get(food["basis"])
        sizes = [(food["serving_size"], unit)] if unit else [
            (qty, kind) for qty, kind, _ in serving if kind in {"g", "ml"}]
        physical = {qty / size for size, unit in sizes for qty, kind, _ in compatible if size and kind == unit}
        serving_counts = [(qty, kind) for qty, kind, _ in serving if kind not in {"g", "ml"}]
        counts = {qty for qty, kind, _ in compatible if kind == "份"}
        if len(serving_counts) == 1:
            size, kind = serving_counts[0]
            if size:
                counts |= {qty / size for qty, candidate, _ in compatible if candidate == kind}
        quantities = physical or counts
        clean = {**item, "grams": next((qty for qty, kind, _ in compatible if kind == "g"), None),
                 "protein_per_100g": None, "carbs_per_100g": None, "fat_per_100g": None}
        clean.pop("food_ref", None)
        quantity = next(iter(quantities)) if len(quantities) == 1 else None
        if quantity is not None and 0 < quantity <= 10000:
            clean["library_ref"] = {"id": food["id"], "revision": food["revision"], "servings": quantity}
        else:
            clean["portion_description"] = "、".join(dict.fromkeys(label for _, _, label in compatible))
            clean["nutrition_source"] = f"个人饮食库已有「{food['name']}」，当前份量未能换算，营养未计"
        revised.append(clean)
    return revised


def register_personal_foods(app, db):
    """菜单、手工录入和 Agent 共用目录与版本。"""
    def save(food, identity=None, revision=None):
        """在同一事务保存当前条目和只读版本，完全相同的创建可重试。"""
        fields = food.model_dump(exclude={"revision"})
        with db.transaction() as conn:
            old = db.read(conn, CATALOG, identity) if identity else None
            if identity and old is None:
                raise HTTPException(404, "饮食库中找不到这条食物")
            if old and old["revision"] != revision:
                raise HTTPException(409, "这条食物已更新，请重新打开后编辑")
            for row in db.list(CATALOG, connection=conn):
                if row["id"] != identity and name_key(row["name"]) == name_key(food.name):
                    if not identity and all(row[k] == v for k, v in fields.items()):
                        return row
                    raise HTTPException(409, "已有同名食物，请编辑原条目或用不同名称区分")
            factor = food.serving_factor
            per_serving = {k: None if v is None else round(v * factor, 6)
                           for k, v in fields["nutrition"].items()}
            row = {**fields, "id": identity or uuid4().hex, "revision": (revision or 0) + 1,
                   "per_serving": per_serving}
            db.write(conn, VERSIONS, f"{row['id']}:{row['revision']}", row)
            return db.write(conn, CATALOG, row["id"], row)

    @app.get("/api/nutrition/foods")
    def list_personal_foods(query: str = ""):
        """检索本人的饮食库；留空列出全部常用食物和固定套餐。"""
        key = name_key(query)
        return {"foods": [row for row in db.list(CATALOG) if key in name_key(row["name"])]}

    @app.post("/api/nutrition/foods")
    def add_personal_food(body: PersonalFood):
        """将本人常吃的食物或固定菜品存入饮食库，仅入库不会记作已吃。"""
        return save(body)

    @app.put("/api/nutrition/foods/{identity}")
    def edit_personal_food(identity: str, body: FoodEdit):
        """更新饮食库条目，过去的餐次仍按当时那一版统计。"""
        return save(body, identity, body.revision)


def bind_meal_servings(conn, record):
    """把库引用展开成记餐快照，按数据库版本取值，忽略外部抄写的营养数字。"""
    if record["kind"] != "meal":
        return
    for item in record["items"]:
        ref = item.get("library_ref")
        if not ref:
            continue
        food = Database.read(conn, VERSIONS, f"{ref['id']}:{ref['revision']}")
        if not food:
            raise HTTPException(422, "饮食库条目或版本不存在，请重新选择")
        qty = ref["servings"]
        source = {"label": "包装标签", "estimate": "每份估算", "manual": "手动填写"}[food["source"]]
        item.update(name=food["name"], grams=None, protein_per_100g=None, carbs_per_100g=None,
                    fat_per_100g=None, portion_description=f"{qty:g} 份（每份：{food['serving']}）",
                    nutrition_source=f"个人饮食库 · {source}", estimated=food["source"] == "estimate",
                    per_serving=food["per_serving"])
