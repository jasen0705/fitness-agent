"""常吃食物和固定套餐。以本人定义的一份保存，记餐只按份数取已存版本。"""
import unicodedata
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
