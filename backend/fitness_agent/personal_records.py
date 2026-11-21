"""个人饮食与身体账本：界面与 Agent 共用事实写入、日期索引、修订与软删除。"""
import hashlib
import json
import math
import re
from contextlib import nullcontext
from datetime import date
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import Field, field_validator, model_serializer, model_validator
from pydantic.json_schema import SkipJsonSchema

from .db import encode, now
from .food_catalog import MACROS, FoodReference, food_detail
from .models import StrictModel
from .personal_foods import LibraryReference, ServingNutrition, bind_meal_servings, register_personal_foods
from .training_analytics import TrainingWindow, shanghai_today

LOCAL_OWNER = "local"
RecordKind = Literal["meal", "measurement", "body_status"]
MacroValue = Annotated[float, Field(ge=0, le=100, strict=True)]


class FoodPortion(StrictModel):
    """份量和每百克成分分别记录；未知份量不推断为零，模型估计有独立身份。"""
    name: str = Field(min_length=1, max_length=150, description="记录食物名逐字沿用用户原话，food_ref的生熟等完整库名称另存来源，不把库显示名替换成用户原话")
    grams: Annotated[float, Field(gt=0, le=100000, strict=True, description="可食部分克数；按包装、照片或常用份量估算也填这里")] | None = None
    portion_description: str = Field(default="", max_length=200)
    protein_per_100g: MacroValue | None = None
    carbs_per_100g: MacroValue | None = None
    fat_per_100g: MacroValue | None = None
    nutrition_source: str = Field(default="", max_length=300, description="成分来源与份量估算依据")
    estimated: Annotated[bool, Field(strict=True)] = True
    food_ref: FoodReference | None = None
    library_ref: LibraryReference | None = None
    # 网页修订可带回只读快照，写入时从库重建；Agent 参数只需展示引用和份数。
    per_serving: SkipJsonSchema[ServingNutrition | None] = None

    @model_validator(mode="after")
    def verified_food_reference(self):
        """食物库关联由服务端重验；冲突拒绝，通用成分不冒充本人食物的实测值。"""
        if self.per_serving is not None and self.library_ref is None:
            raise ValueError("每份快照需要关联饮食库条目")
        if self.library_ref is not None and self.food_ref is not None:
            raise ValueError("请选择一种食物来源")
        if self.food_ref is not None:
            item = food_detail(self.food_ref.id, self.food_ref.version)
            for key in MACROS:
                supplied, actual = getattr(self, key), item[key]
                if supplied is not None and (actual is None or not math.isclose(supplied, actual, abs_tol=1e-6)):
                    raise ValueError('成分与关联食物库条目不同，请重新选择，或先解除关联再手工修改')
                setattr(self, key, actual)
            self.nutrition_source, self.estimated = item['nutrition_source'], True
        return self

    @model_serializer(mode="wrap")
    def serialize_reference(self, handler):
        """未关联时保持原序列化形状，旧幂等请求不因新增可选字段失效。"""
        result = handler(self)
        if self.food_ref is None:
            result.pop('food_ref', None)
        if self.library_ref is None:
            result.pop('library_ref', None)
        if self.per_serving is None:
            result.pop('per_serving', None)
        return result

    @field_validator("name")
    @classmethod
    def meaningful_name(cls, value):
        """空白不能作为可核对的食物名称。"""
        if not value.strip():
            raise ValueError("食物名称不能为空")
        return value.strip()


class MealRecord(StrictModel):
    """已摄入食物，不等于目标；数值可来自标签或估计，保留原始来源。"""
    kind: Literal["meal"] = "meal"
    event_date: date
    meal: Literal["breakfast", "lunch", "dinner", "snack", "other"] = "other"
    items: list[FoodPortion] = Field(min_length=1, max_length=40)
    notes: str = Field(default="", max_length=1500)
    use_for_planning: Annotated[bool, Field(strict=True)] = True


class MeasurementRecord(StrictModel):
    """保存用户报告的实测或估计值，单位绑定字段名，不自动更新当前资料。"""
    kind: Literal["measurement"] = "measurement"
    event_date: date
    metric: Literal["weight_kg", "height_cm", "waist_cm", "chest_cm", "hip_cm", "arm_cm", "thigh_cm", "body_fat_percent"]
    value: Annotated[float, Field(gt=0, le=1000, strict=True)]
    method: str = Field(default="", max_length=300)
    estimated: Annotated[bool, Field(strict=True)] = False
    use_for_planning: Annotated[bool, Field(strict=True)] = True

    @model_validator(mode="after")
    def metric_range(self):
        """只校验单位允许范围，不把测量值解释成诊断。"""
        if self.metric == "body_fat_percent" and self.value > 100:
            raise ValueError("体脂百分比不能超过 100")
        if self.metric == "height_cm" and self.value > 300:
            raise ValueError("请检查身高单位，应为厘米")
        return self


class BodyStatusRecord(StrictModel):
    """用户自述或提供的资料；用于建议需明确选择，不代表专业结论已核实。"""
    kind: Literal["body_status"] = "body_status"
    event_date: date
    category: Literal["history", "posture", "current_limitation", "professional_note"]
    content: str = Field(min_length=1, max_length=1500)
    valid_until: date | None = None
    resolved: Annotated[bool, Field(strict=True)] = False
    source_description: str = Field(default="", max_length=300)
    use_for_planning: Annotated[bool, Field(strict=True)] = False

    @field_validator("content")
    @classmethod
    def meaningful_content(cls, value):
        """保留原话内容，拒绝仅有空白的身体描述。"""
        if not value.strip():
            raise ValueError("身体描述不能为空")
        return value.strip()

    @model_validator(mode="after")
    def valid_period(self):
        """结束日期不早于报告日期；到期与本人确认已解除分别保存。"""
        if self.valid_until is not None and self.valid_until < self.event_date:
            raise ValueError("适用结束日期不能早于开始日期")
        return self


PersonalPayload = Annotated[MealRecord | MeasurementRecord | BodyStatusRecord, Field(discriminator="kind")]


class NewPersonalRecord(StrictModel):
    """用户直接录入通过幂等编号防重，不接受外部用户身份或审核凭据。"""
    request_id: str = Field(min_length=8, max_length=128)
    record: PersonalPayload
    source_text: str = Field(default="", max_length=4000)


class PersonalRecordEdit(StrictModel):
    """修订保留原始来源和全量前后快照，拒绝过期页面覆盖。"""
    revision: Annotated[int, Field(ge=1, strict=True)]
    record: PersonalPayload
    reason: str = Field(default="", max_length=500)


class PersonalRevision(StrictModel):
    """软删除和恢复绑定当前实际版本。"""
    revision: Annotated[int, Field(ge=1, strict=True)]


class PersonalRecordQuery(TrainingWindow):
    """默认只查询饮食和测量，身体状况必须明确指定类型。"""
    kinds: list[RecordKind] = Field(default_factory=lambda: ["meal", "measurement"], min_length=1, max_length=3)
    include_deleted: bool = False


class PersonalProposal(StrictModel):
    """识别候选必须引用本轮用户原话；参数校验不代表内容已被确认。"""
    record: PersonalPayload
    source_quote: str = Field(min_length=1, max_length=3000)


def meal_totals(record):
    """代码按份量计算三大营养素；部分已知与整餐完整值分别返回。"""
    items = record["items"]
    result = {"items": len(items), "estimated_items": sum(item["estimated"] for item in items)}
    energies = [item["per_serving"]["kcal"] * item["library_ref"]["servings"] for item in items
                if item.get("library_ref") and item["per_serving"].get("kcal") is not None]
    if energies:
        result["known_energy_kcal"] = round(sum(energies), 4)
    for macro in ("protein", "carbs", "fat"):
        known = []
        for item in items:
            if item.get("library_ref"):
                amount = item["per_serving"][macro]
                if amount is not None:
                    known.append(amount * item["library_ref"]["servings"])
            elif item["grams"] is not None and item[f"{macro}_per_100g"] is not None:
                known.append(item["grams"] * item[f"{macro}_per_100g"] / 100)
        subtotal = round(sum(known), 4)
        result[macro] = {"known_grams": subtotal if known else None, "complete": len(known) == len(items),
                         "known_items": len(known), "total_grams": subtotal if len(known) == len(items) else None}
    return result


def public_record(row):
    """只输出本人的公开业务字段；原始来源不因修改最新值而被覆盖。"""
    result = {key: row[key] for key in ("id", "revision", "created_at", "updated_at", "deleted_at", "source_text")}
    result["record"] = json.loads(row["payload"])
    if result["record"]["kind"] == "meal":
        result["totals"] = meal_totals(result["record"])
    return result


def _row(conn, identity):
    """所有访问绑定本地本人身份，模型或客户端不能传入 owner_id。"""
    row = conn.execute("SELECT * FROM personal_records WHERE owner_id=? AND id=?", (LOCAL_OWNER, identity)).fetchone()
    if row is None:
        raise HTTPException(404, "个人记录不存在")
    return row


def active_meal_refs(db, identities, *, limit=3, include_deleted=False):
    """从本主题成功回执中刷新餐次定位，过滤已撤权、删除或不存在的记录。"""
    refs = []
    with db.connect() as conn:
        for identity in identities:
            row = conn.execute("SELECT id,event_date,revision,json_extract(payload,'$.meal') AS meal "
                               "FROM personal_records WHERE owner_id=? AND id=? AND kind='meal' "
                               "AND (? OR deleted_at IS NULL) AND json_extract(payload,'$.use_for_planning')=1",
                               (LOCAL_OWNER, identity, include_deleted)).fetchone()
            if row is not None:
                refs.append(dict(row))
                if len(refs) == limit:
                    break
    return refs


def _create(conn, body):
    """同一幂等请求只生成一条事实；修订后重试原请求仍返回当前版本。"""
    payload = body.record.model_dump(mode="json")
    bind_meal_servings(conn, payload)
    original = encode(payload)
    previous = conn.execute("SELECT * FROM personal_records WHERE owner_id=? AND request_id=?",
                            (LOCAL_OWNER, body.request_id)).fetchone()
    if previous:
        if previous["original_payload"] != original or previous["source_text"] != body.source_text:
            raise HTTPException(409, "请求编号已用于其他内容，请刷新后重试")
        return public_record(previous)
    identity, at = uuid4().hex, now()
    conn.execute("INSERT INTO personal_records(id,owner_id,kind,event_date,payload,original_payload,source_text,"
                 "request_id,revision,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,1,?,?)",
                 (identity, LOCAL_OWNER, payload["kind"], payload["event_date"], original, original,
                  body.source_text, body.request_id, at, at))
    return public_record(_row(conn, identity))


def create_personal_record(db, body):
    """仅用户界面直接调用；Agent 不能绕过候选确认调用此函数。"""
    body = NewPersonalRecord.model_validate(body)
    with db.transaction() as conn:
        return _create(conn, body)


def query_personal_records(db, args, for_agent=False):
    """按日期和类型取得完整统计与有限明细；不允许模型读取未授权用于建议的记录。"""
    args = PersonalRecordQuery.model_validate(args)
    where = ["owner_id=?", "event_date BETWEEN ? AND ?", f"kind IN ({','.join('?' for _ in args.kinds)})"]
    params = [LOCAL_OWNER, args.start_date.isoformat(), args.end_date.isoformat(), *args.kinds]
    if not args.include_deleted or for_agent:
        where.append("deleted_at IS NULL")
    if for_agent:
        where.append("json_extract(payload,'$.use_for_planning')=1")
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM personal_records WHERE " + " AND ".join(where) +
                            " ORDER BY event_date DESC,created_at DESC LIMIT 100001", params).fetchall()
    if len(rows) > 100000:
        raise HTTPException(413, "记录超过十万条，请缩小日期范围")
    records = [public_record(row) for row in rows]
    if args.query:
        records = [row for row in records if args.query.casefold() in encode(row["record"]).casefold()]
    meals = [row for row in records if row["record"]["kind"] == "meal" and not row["deleted_at"]]
    nutrition = {}
    for macro in ("protein", "carbs", "fat"):
        known = [row["totals"][macro]["known_grams"] for row in meals if row["totals"][macro]["known_grams"] is not None]
        nutrition[macro] = {"known_grams": round(sum(known), 4) if known else None,
                            "recorded_meals_complete": bool(meals) and all(row["totals"][macro]["complete"] for row in meals)}
    return {"range": args.model_dump(mode="json"), "total": len(records), "records": records[:args.limit],
            "truncated": len(records) > args.limit, "nutrition": nutrition, "recorded_meals": len(meals),
            "notice": "仅为已记录且允许使用的资料。缺餐、缺份量和缺成分不按零；已记餐完整不代表全天摄入完整。身体描述为用户提供，未作专业核实。"}


def active_body_constraints(db, *, connection=None):
    """直取当前授权有效身体限制，可复用调用方快照，不依赖RAG命中。"""
    day = shanghai_today().isoformat()
    with (nullcontext(connection) if connection is not None else db.connect()) as conn:
        rows = conn.execute("SELECT * FROM personal_records WHERE owner_id=? AND kind='body_status' "
                            "AND deleted_at IS NULL AND event_date<=? AND json_extract(payload,'$.use_for_planning')=1 "
                            "AND json_extract(payload,'$.resolved')=0 AND (json_extract(payload,'$.valid_until') IS NULL "
                            "OR json_extract(payload,'$.valid_until')>=?) ORDER BY event_date DESC LIMIT 101",
                            (LOCAL_OWNER, day, day)).fetchall()
    return {"constraints": [public_record(row) for row in rows[:100]], "truncated": len(rows) > 100,
            "notice": "用户提供的当前适用状况，不是医学诊断或执行授权；有截断时需缩小查询，不得宣称已掌握全部限制。"}


def propose_personal_record(db, message, args):
    """只建候选；记录值要有本轮原话依据，模型食物成分始终标为估计。"""
    args = PersonalProposal.model_validate(args)
    if args.source_quote not in message.text:
        raise HTTPException(422, "记录来源必须来自本轮用户原话")
    record = args.record.model_dump(mode="json")
    if record["kind"] == "measurement":
        numbers = {float(x) for x in re.findall(r"\d+(?:\.\d+)?", args.source_quote)}
        if record["value"] not in numbers:
            raise HTTPException(422, "测量数值必须出现在用户报告中")
        if record["method"] and record["method"] not in args.source_quote:
            record["method"] = ""
    elif record["kind"] == "body_status":
        if record["content"] not in args.source_quote:
            raise HTTPException(422, "身体描述只能使用用户原话，不能写入模型诊断")
        record.update(use_for_planning=False, source_description="用户本轮自述，未经专业核实")
    else:
        for item in record["items"]:
            if item.get('food_ref') and item['name'] not in args.source_quote:
                catalog_name = food_detail(item['food_ref']['id'], item['food_ref']['version'])['name']
                quoted_name, separator, _ = catalog_name.partition('（')
                if item['name'] == catalog_name and separator and quoted_name in args.source_quote:
                    # 只移出已核实库译名的显示后缀，原话名称必须仍能逐字定位，不做模糊匹配。
                    item['name'] = quoted_name
            if item["name"] not in args.source_quote:
                raise HTTPException(422, "食物名称必须能在用户原话中核对")
            item["estimated"] = True
            if not item.get('food_ref') and any(item.get(f"{macro}_per_100g") is not None for macro in ("protein", "carbs", "fat")):
                item["nutrition_source"] = "模型提出的估计成分，待核对"
    payload = {"record": record, "source_quote": args.source_quote, "request_id": message.request_id}
    identity = "personal-proposal:" + hashlib.sha256(encode(payload).encode()).hexdigest()[:32]
    with db.transaction() as conn:
        previous = db.read(conn, "personal_record_proposals", identity)
        if previous:
            return previous
        proposal = {"id": identity, "status": "pending", "record": record, "source_quote": args.source_quote,
                    "created_at": now(), "record_id": None, "source_request_id": message.request_id,
                    "source_thread_id": message.thread_id, "source_session_id": message.session_id}
        db.write(conn, "personal_record_proposals", identity, proposal)
    return proposal


class AdoptPersonalProposal(StrictModel):
    """仅用户确认接口可以选择后续建议使用范围。"""
    use_for_planning: Annotated[bool, Field(strict=True)]
    record: PersonalPayload | None = None


def register_personal_records(app, db):
    """鉴权由应用统一提供，界面与 Agent 共用事实写入、版本和恢复规则。"""
    register_personal_foods(app, db)

    @app.post("/api/personal-records")
    def create(body: NewPersonalRecord):
        """明确录入一次事实，重试不累加。"""
        return create_personal_record(db, body)

    @app.get("/api/personal-records")
    def listing(start_date: date | None = None, end_date: date | None = None,
                kind: RecordKind | None = None, include_deleted: bool = False, limit: int = 100):
        """本人界面可显式查看敏感记录和可恢复删除记录。"""
        from pydantic import ValidationError

        values = {"include_deleted": include_deleted, "limit": limit}
        if start_date is not None:
            values["start_date"] = start_date
        if end_date is not None:
            values["end_date"] = end_date
        if kind:
            values["kinds"] = [kind]
        try:
            return query_personal_records(db, PersonalRecordQuery.model_validate(values))
        except ValidationError as error:
            raise HTTPException(422, "请检查日期范围和记录上限") from error

    @app.put("/api/personal-records/{identity}")
    def edit(identity: str, body: PersonalRecordEdit):
        """完整修订同类记录并保存历史；原始来源保持不变。"""
        with db.transaction() as conn:
            old = _row(conn, identity)
            if old["deleted_at"] or old["revision"] != body.revision:
                raise HTTPException(409, "记录状态已变化，请刷新")
            if old["kind"] != body.record.kind:
                raise HTTPException(422, "记录类型不能通过更正改变")
            _revise(conn, old, body.record.model_dump(mode="json"), None, body.reason)
            return public_record(_row(conn, identity))

    @app.post("/api/personal-records/{identity}/{operation}")
    def lifecycle(identity: str, operation: Literal["delete", "restore"], body: PersonalRevision):
        """软删除与恢复保留审计；过期版本不能覆盖另一页面。"""
        with db.transaction() as conn:
            old = _row(conn, identity)
            if old["revision"] != body.revision:
                raise HTTPException(409, "记录状态已变化，请刷新")
            if bool(old["deleted_at"]) == (operation == "delete"):
                return public_record(old)
            _revise(conn, old, json.loads(old["payload"]), now() if operation == "delete" else None, operation)
            return public_record(_row(conn, identity))

    @app.get("/api/personal-records/{identity}/revisions")
    def revisions(identity: str):
        """当前记录与历史快照的读取同样受本人身份约束。"""
        with db.connect() as conn:
            _row(conn, identity)
            rows = conn.execute("SELECT before_payload,after_payload,reason,at,revision FROM personal_record_revisions "
                                "WHERE record_id=? AND owner_id=? ORDER BY revision DESC LIMIT 100", (identity, LOCAL_OWNER))
            return {"revisions": [{**dict(row), "before_payload": json.loads(row["before_payload"]),
                                   "after_payload": json.loads(row["after_payload"])} for row in rows]}

    @app.post("/api/personal-record-proposals/{identity}/confirm")
    def confirm(identity: str, body: AdoptPersonalProposal):
        """一个事务中确认候选与写入事实；重复确认返回同一记录。"""
        with db.transaction() as conn:
            proposal = db.read(conn, "personal_record_proposals", identity)
            if not proposal:
                raise HTTPException(404, "记录候选不存在")
            if proposal["status"] == "confirmed":
                return {**proposal, "saved_record": public_record(_row(conn, proposal["record_id"]))}
            if proposal["status"] != "pending":
                raise HTTPException(409, "候选已取消")
            if body.record is not None and body.record.kind != proposal["record"]["kind"]:
                raise HTTPException(422, "核对时不能改变记录类型")
            record = {**(body.record.model_dump(mode="json") if body.record else proposal["record"]),
                      "use_for_planning": body.use_for_planning}
            saved = _create(conn, NewPersonalRecord(request_id=identity, record=record, source_text=proposal["source_quote"]))
            proposal.update(status="confirmed", record_id=saved["id"], record=saved["record"])
            db.write(conn, "personal_record_proposals", identity, proposal)
            return {**proposal, "saved_record": saved}

    @app.post("/api/personal-record-proposals/{identity}/reject")
    def reject(identity: str):
        """取消尚未采用的候选，不删除任何已确认事实。"""
        with db.transaction() as conn:
            proposal = db.read(conn, "personal_record_proposals", identity)
            if not proposal:
                raise HTTPException(404, "记录候选不存在")
            if proposal["status"] == "confirmed":
                raise HTTPException(409, "候选已采用，请在记录中管理")
            proposal["status"] = "rejected"
            db.write(conn, "personal_record_proposals", identity, proposal)
            return proposal


def _revise(conn, old, payload, deleted_at, reason):
    """同一事务更新当前事实与修订快照，避免更正与统计状态分离。"""
    before = public_record(old)
    bind_meal_servings(conn, payload)
    revision, at = old["revision"] + 1, now()
    conn.execute("UPDATE personal_records SET payload=?,event_date=?,revision=?,updated_at=?,deleted_at=? "
                 "WHERE owner_id=? AND id=?", (encode(payload), payload["event_date"], revision, at, deleted_at, LOCAL_OWNER, old["id"]))
    after = public_record(_row(conn, old["id"]))
    conn.execute("INSERT INTO personal_record_revisions VALUES(?,?,?,?,?,?,?)",
                 (old["id"], LOCAL_OWNER, revision, encode(before), encode(after), reason, at))
