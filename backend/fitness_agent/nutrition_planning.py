"""每日宏量目标、可选碳循环与实际摄入：计划候选、确认及日历快照相互分离。"""
import json
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from itertools import pairwise
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import Field, model_validator

from .chat_threads import context_key
from .context_management import fingerprint
from .db import now
from .models import StrictModel
from .personal_records import LOCAL_OWNER, public_record
from .training_analytics import shanghai_today

DayType = Literal["regular", "low", "medium", "high"]
MACROS = ("protein", "carbs", "fat")
NUTRITION_VERSION = "nutrition-calendar-v1"


class MacroTarget(StrictModel):
    """目标是克数，技术边界不是个人营养建议；热量统一由代码折算。"""
    protein: Annotated[float, Field(ge=0, le=1000, strict=True, allow_inf_nan=False)]
    carbs: Annotated[float, Field(ge=0, le=3000, strict=True, allow_inf_nan=False)]
    fat: Annotated[float, Field(ge=0, le=1000, strict=True, allow_inf_nan=False)]

    @model_validator(mode="after")
    def nonempty(self):
        """不能把全零占位符保存成可执行目标。"""
        if not self.protein+self.carbs+self.fat:
            raise ValueError("请填写实际目标，不能用全零代替未知")
        return self


class NutritionPlan(StrictModel):
    """周期以起始日为第一天，支持固定目标或一至二十八天循环。"""
    title: str = Field(min_length=1, max_length=100)
    start_date: date
    end_date: date
    cycle: list[DayType] = Field(min_length=1, max_length=28, description="按起始日重复的规则，例如high,medium,low为三天循环；不要展开为整段日期日历")
    targets: dict[DayType, MacroTarget] = Field(min_length=1, max_length=4)
    training_notes: str = Field(default="", max_length=600)

    @model_validator(mode="after")
    def consistent_cycle(self):
        """每种日型必须有目标；低中高按碳水克数区分，不强推个人固定比例。"""
        if not self.title.strip() or self.start_date > self.end_date or (self.end_date-self.start_date).days >= 366:
            raise ValueError("名称不能为空，日期需为不超过366天的正序范围")
        if not set(self.cycle) <= self.targets.keys():
            raise ValueError("周期使用的每种日型都需要三大营养素目标")
        ordered = [self.targets[k].carbs for k in ("low", "medium", "high") if k in self.targets]
        if any(a >= b for a, b in pairwise(ordered)):
            raise ValueError("低、中、高碳日的碳水目标必须依次增加")
        return self


class NutritionWindow(StrictModel):
    """完整窗口用于计算和版本绑定，展开明细有界，不受最近对话条数影响。"""
    start_date: date = Field(default_factory=shanghai_today)
    end_date: date = Field(default_factory=shanghai_today)
    limit: Annotated[int, Field(ge=1, le=31, strict=True)] = 1

    @model_validator(mode="after")
    def bounded(self):
        """支持十年历史查询，拒绝反向或无界时间窗。"""
        if self.start_date > self.end_date or (self.end_date-self.start_date).days > 3660:
            raise ValueError("请提供不超过十年的正序日期范围")
        return self


class CarbCycleCalculation(StrictModel):
    """以本人给定的平均热量和固定蛋白质、脂肪分配碳水，不估算个人能量需求。"""
    title: str = Field(default="我的碳循环", min_length=1, max_length=100)
    start_date: date
    end_date: date | None = Field(default=None, description="省略时从开始日安排一个完整循环")
    average_kcal: Annotated[float, Field(gt=0, le=20000, strict=True)]
    protein_grams: Annotated[float, Field(ge=0, le=1000, strict=True)]
    fat_grams: Annotated[float, Field(ge=0, le=1000, strict=True)]
    cycle: list[Literal["low", "medium", "high"]] = Field(min_length=1, max_length=28, description="从开始日起按训练顺序给出一个完整周期的日型，1至28天")
    carb_weights: dict[Literal["low", "medium", "high"], Annotated[float, Field(gt=0, le=10, strict=True)]] = Field(
        default_factory=lambda: {"low": 0.75, "medium": 1.0, "high": 1.25},
        description="可编辑的碳水分配权重，低<中<高；这是分配偏好，不是研究推荐比例")
    training_notes: str = Field(default="", max_length=400)

    @model_validator(mode="after")
    def feasible(self):
        """日期、日型顺序与能量余额必须能形成有效目标，未知输入不默认为零。"""
        if self.end_date is None:
            try:
                self.end_date = self.start_date + timedelta(days=len(self.cycle)-1)
            except OverflowError as error:
                raise ValueError("周期结束日期超出范围") from error
        if not self.title.strip() or self.start_date > self.end_date or (self.end_date-self.start_date).days >= 366:
            raise ValueError("名称不能为空，日期需为不超过366天的正序范围")
        if set(self.carb_weights) != {"low", "medium", "high"} or not (
            self.carb_weights["low"] < self.carb_weights["medium"] < self.carb_weights["high"]
        ):
            raise ValueError("请填写依次增加的低、中、高碳水分配权重")
        if self.average_kcal <= 4*self.protein_grams+9*self.fat_grams:
            raise ValueError("平均热量需大于蛋白质和脂肪折算热量，才能分配碳水")
        return self


def calculate_carb_cycle(args):
    """按所选日期的实际日型次数归一化；舍入后报告总量及偏差，计算本身不写入。"""
    args = CarbCycleCalculation.model_validate(args)
    count = (args.end_date-args.start_date).days+1
    kinds = [args.cycle[index % len(args.cycle)] for index in range(count)]
    weights = {kind: Decimal(str(value)) for kind, value in args.carb_weights.items()}
    protein, fat = Decimal(str(args.protein_grams)), Decimal(str(args.fat_grams))
    carbohydrate_budget = (Decimal(str(args.average_kcal))-4*protein-9*fat)*count/4
    weight_sum = sum(weights[kind] for kind in kinds)
    targets = {}
    for kind in (kind for kind in ("low", "medium", "high") if kind in args.cycle):
        carbs = (carbohydrate_budget*weights[kind]/weight_sum).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        targets[kind] = {"protein": args.protein_grams, "carbs": float(carbs), "fat": args.fat_grams}
    plan = NutritionPlan(title=args.title.strip(), start_date=args.start_date, end_date=args.end_date,
        cycle=args.cycle, targets=targets, training_notes=(args.training_notes+"\n" if args.training_notes else "")+
        "碳循环：固定每日蛋白质、脂肪，按所选日期日型权重分配碳水；平均目标 "
        f"{args.average_kcal:g} kcal/日。权重低/中/高="
        f"{args.carb_weights['low']:g}/{args.carb_weights['medium']:g}/{args.carb_weights['high']:g}。")
    rows = list(proposed_days(plan))
    total_energy = round(sum(row["target"]["macro_energy_kcal"] for row in rows), 4)
    saved_inputs = args.model_dump(mode="json", include={
        "start_date", "end_date", "cycle", "average_kcal", "protein_grams", "fat_grams", "carb_weights"})
    return {"plan": plan.model_dump(mode="json"), "days": rows, "calculation": saved_inputs,
        "summary": {"days": count, "day_counts": {kind: kinds.count(kind) for kind in ("low", "medium", "high")},
            "target_average_kcal": args.average_kcal, "average_kcal": round(total_energy/count, 4),
            "total_kcal": total_energy, "rounding_difference_kcal": round(total_energy-args.average_kcal*count, 4),
            "total_carbs_grams": round(sum(row["target"]["carbs"] for row in rows), 4)},
        "notice": "仅计算目标，不保存日历或实际摄入。蛋白质、脂肪每日固定，碳水和热量随日型变化；高低是相对本周期而言。权重为可编辑分配偏好，不代表最佳比例或更优减脂效果。"}


class CarbCyclePlan(CarbCycleCalculation):
    """保存完整周期时绑定刚读取的日期范围及饮食依据。"""
    context_version: str = Field(min_length=64, max_length=64)


class AgentCarbCyclePlan(CarbCyclePlan):
    """用本轮用户原话关联直接写入操作。"""
    source_quote: str = Field(min_length=1, max_length=2000)


class ApplyCarbCycle(CarbCyclePlan):
    """接口重试复用原回执。"""
    request_id: str = Field(min_length=8, max_length=128)


class NutritionProposal(StrictModel):
    """只生成候选或同范围续改；采用另经正式接口，界面和 Agent 均可调用。"""
    plan: NutritionPlan | None = None
    day: date | None = None
    day_type: DayType | None = None
    based_on: str | None = Field(default=None, min_length=1, max_length=128, description="连续修改时填刚读取的本主题待确认候选id；日期范围保持不变")
    context_version: str = Field(min_length=64, max_length=64)
    source_quote: str = Field(min_length=1, max_length=2000)
    reason: str = Field(min_length=1, max_length=600)

    @model_validator(mode="after")
    def one_change(self):
        """单日调整只引用现有日型数值，模型不能悄悄改成新的宏量目标。"""
        if self.plan is not None and (self.day is not None or self.day_type is not None):
            raise ValueError("新周期与单日换型不能混用")
        if self.plan is None and (self.day is None or self.day_type is None):
            raise ValueError("请提供新周期，或同时提供调整日期及日型")
        return self


class UserNutritionProposal(StrictModel):
    """用户直接设置仍先预览，确认前不覆盖已有日历。"""
    request_id: str = Field(min_length=8, max_length=128)
    plan: NutritionPlan
    reason: str = Field(default="本人设置饮食目标", min_length=1, max_length=600)


class AdoptNutrition(StrictModel):
    """用户核对时可改数值和周期，改变日期范围需要重新预览。"""
    plan: NutritionPlan | None = None


class IntakeReview(StrictModel):
    """全天记录完整性只能由本人确认，且绑定当前餐记录版本。"""
    complete: Annotated[bool, Field(strict=True)]
    meals_version: str = Field(min_length=64, max_length=64)
    revision: Annotated[int, Field(ge=0, strict=True)]


class ClearNutritionDay(StrictModel):
    """取消单日目标保留审计，不触碰实际吃过的记录。"""
    revision: Annotated[int, Field(ge=1, strict=True)]
    reason: str = Field(min_length=1, max_length=300)


def energy(target):
    """只折算三大营养素的4/4/9热量，不冒充食品标签总能量。"""
    return round(4*target["protein"]+4*target["carbs"]+9*target["fat"], 4)


def dates(start, end):
    """按自然日生成闭区间，循环不受时区时间戳漂移影响。"""
    for offset in range((end-start).days+1):
        yield start+timedelta(days=offset)


def calendar_rows(conn, start, end):
    """利用实体主键日期范围扫描，所有记录仍绑定本地单用户。"""
    return {row["id"]: json.loads(row["data"]) for row in conn.execute(
        "SELECT id,data FROM entities WHERE kind='nutrition_calendar' AND id BETWEEN ? AND ? ORDER BY id", (start, end))}


def snapshot_at(conn, db, args):
    """同一事务读目标、餐、画像与已授权限制，语义检索不能替代这些必取约束。"""
    start, end = args.start_date.isoformat(), args.end_date.isoformat()
    rows = conn.execute("SELECT * FROM personal_records WHERE owner_id=? AND kind='meal' AND deleted_at IS NULL "
                        "AND event_date BETWEEN ? AND ? ORDER BY event_date,id LIMIT 100001", (LOCAL_OWNER, start, end)).fetchall()
    if len(rows) > 100000:
        raise HTTPException(413, "餐记录超过十万条，请缩小范围")
    meals = [public_record(row) for row in rows]
    constraints = conn.execute("SELECT * FROM personal_records WHERE owner_id=? AND kind='body_status' AND deleted_at IS NULL "
        "AND event_date<=? AND json_extract(payload,'$.use_for_planning')=1 AND json_extract(payload,'$.resolved')=0 "
        "AND (json_extract(payload,'$.valid_until') IS NULL OR json_extract(payload,'$.valid_until')>=?) ORDER BY id LIMIT 101",
        (LOCAL_OWNER, end, start)).fetchall()
    profile = db.read(conn, "profile", "me") or {}
    profile = {key: profile.get(key) for key in ("goal", "weight_kg", "height_cm", "limitations", "medical_notes")}
    calendar = calendar_rows(conn, start, end)
    reviews = {row["id"]: json.loads(row["data"]) for row in conn.execute(
        "SELECT id,data FROM entities WHERE kind='nutrition_day_reviews' AND id BETWEEN ? AND ?", (start, end))}
    value = {"range": [start, end], "calendar": calendar, "meals": meals, "reviews": reviews,
             "profile": profile, "constraints": [public_record(row) for row in constraints[:100]], "constraints_truncated": len(constraints) > 100}
    return value, fingerprint([NUTRITION_VERSION, shanghai_today().isoformat(), value])


def meal_version(meals):
    """完整性声明绑定当日全部餐记录，更正、追加、删除和撤权后自动失效。"""
    return fingerprint(sorted(meals, key=lambda row: row["id"]))


def day_state(day, calendar, all_meals, review, *, for_agent):
    """逐日比较只使用代码计算；未完整记录时不给精确剩余量。"""
    meals = [row for row in all_meals if not for_agent or row["record"]["use_for_planning"]]
    current_version = meal_version(all_meals)
    authorized = len(meals) == len(all_meals)
    declared = bool(review and review["complete"] and review["meals_version"] == current_version)
    complete_day = declared and authorized and day <= shanghai_today().isoformat()
    target = calendar.get("target") if calendar and calendar.get("status") == "active" else None
    actual = {}
    for macro in MACROS:
        totals = [row["totals"][macro] for row in meals]
        known = [total["known_grams"] for total in totals if total["known_grams"] is not None]
        subtotal = round(sum(known), 4) if known else None
        recorded_complete = bool(totals) and all(total["complete"] for total in totals)
        complete = complete_day and recorded_complete
        actual[macro] = {"known_grams": subtotal, "total_grams": subtotal if complete else None, "complete": complete,
                         "recorded_meals_complete": recorded_complete,
                         "remaining_grams": round(target[macro]-subtotal, 4) if target and complete else None}
    actual_energy = energy({macro: actual[macro]["total_grams"] for macro in MACROS}) if all(actual[macro]["complete"] for macro in MACROS) else None
    return {"date": day, "calendar": calendar, "target": target, "actual": actual, "recorded_meals": len(meals),
            "actual_macro_energy_kcal": actual_energy,
            "remaining_macro_energy_kcal": round(target["macro_energy_kcal"]-actual_energy, 4) if target and actual_energy is not None else None,
            "contains_estimates": any(row["totals"]["estimated_items"] for row in meals),
            "all_intake_recorded": complete_day, "review_stale": bool(review and review["complete"] and not declared),
            "has_unavailable_meals": not authorized, "meals_version": current_version,
            "review_revision": (review or {}).get("revision", 0),
            "notice": "未记录、未授权或成分未知不按零；完整性是本人声明，含估计时仍不是实测。剩余负数表示已超出目标。"}


def macro_comparison(days, macro):
    """按同日有效目标与该营养素完整摄入配对，两种统计入口共用，未知不补零。"""
    comparable=[day for day in days if day['target'] is not None and day['actual'][macro]['complete']]
    target=round(sum(day['target'][macro] for day in comparable),4)
    intake=round(sum(day['actual'][macro]['total_grams'] for day in comparable),4)
    difference=intake-target
    return {'days':len(comparable),'target_grams':target if comparable else None,'intake_grams':intake if comparable else None,
        'intake_minus_target_grams':round(difference,4) if comparable else None,
        'mean_daily_difference_grams':round(difference/len(comparable),4) if comparable else None,
        'intake_to_target_ratio':round(intake/target,6) if target else None,
        'days_with_estimates':sum(day['contains_estimates'] for day in comparable)}


def nutrition_state(db, args, *, for_agent=True):
    """窗口统计全量计算并按同日目标/完整摄入配对；明细有界，不外推缺失日期。"""
    args = NutritionWindow.model_validate(args)
    with db.connect() as conn:
        snapshot, version = snapshot_at(conn, db, args)
        plans = {}
        for row in snapshot["calendar"].values():
            identity = row.get("plan_id")
            if identity and identity not in plans and len(plans) < 20:
                plans[identity] = db.read(conn, "nutrition_plans", identity)
    grouped = {}
    for meal in snapshot["meals"]:
        grouped.setdefault(meal["record"]["event_date"], []).append(meal)
    days = [day_state(day.isoformat(), snapshot["calendar"].get(day.isoformat()), grouped.get(day.isoformat(), []),
                      snapshot["reviews"].get(day.isoformat()), for_agent=for_agent) for day in dates(args.start_date, args.end_date)]
    summary = {"days": len(days), "target_days": sum(bool(day["target"]) for day in days),
               "intake_declared_complete_days": sum(day["all_intake_recorded"] for day in days)}
    for macro in MACROS:
        targets = [day["target"][macro] for day in days if day["target"]]
        known = [day["actual"][macro]["known_grams"] for day in days if day["actual"][macro]["known_grams"] is not None]
        comparison=macro_comparison(days,macro)
        summary[macro] = {"target_grams": round(sum(targets), 4) if targets else None,
                          "known_intake_grams": round(sum(known), 4) if known else None,
                          "fully_comparable_days": comparison['days'],"comparison":comparison}
    return {"range": args.model_dump(mode="json"), "context_version": version, "version": NUTRITION_VERSION,
            "days": days[:args.limit], "days_truncated": len(days) > args.limit, "summary": summary,
            "plans": list(plans.values()), "profile": snapshot["profile"], "constraints": snapshot["constraints"],
            "plans_truncated": len({row.get("plan_id") for row in snapshot["calendar"].values() if row.get("plan_id")}) > 20,
            "constraints_truncated": snapshot["constraints_truncated"],
            "notice": "目标与实际分开；高低碳不代表碳循环更优。只有本人采用才改变日历，摄入完整性不能由模型代确认。actual.complete表示全天可比较；recorded_meals_complete才表示已纳入餐的份量/成分齐全，两者不能混同。has_unavailable_meals表示未授权餐被排除，不推断其内容；补餐或勾选记全不会解除未授权，不能承诺这样就能算全天差额，也不证明估计更准确。remaining_grams为null时，全天摄入可能低于也可能高于目标，不能断言还有缺口、未达标或已经超标；只能报告目标和已知摄入小计。comparison仅同日完整且有目标样本；差值=摄入-目标，ratio是样本总量比，非达标天数率。报告样本/窗口及估计，不外推；无样本/零分母时比例未知。"}


def nutrition_for_model(result):
    """不传声明版本及重复空值；无可比样本的比较对象置空，完整原始事实仍留作复查。"""
    value = {key: item for key, item in result.items() if key != "days"}
    value['notice']=("actual.complete才是全天可比，recorded_meals_complete仅已纳入餐成分完整。未记全/未授权/未知不按零；"
        "remaining_grams=null时不能断言还有缺口、未达标或超标。补餐/记全不解除授权，也不保证更准确。"
        "comparison仅同日有目标完整样本，差值为摄入-目标、比例为总量比；报告样本/窗口及估计，不外推或当达标率。"
        "无样本或零分母时比例未知。采用成功才改目标，记全须本人明确声明；碳循环不默认更优。")
    value['summary']={**result['summary']}
    for macro in MACROS:
        if result['summary'][macro]['fully_comparable_days']==0:
            value['summary'][macro]={**result['summary'][macro],'comparison':None}
    value["days"] = []
    for day in result["days"]:
        current = {key: day[key] for key in ("date", "target", "recorded_meals", "all_intake_recorded", "contains_estimates", "review_stale", "has_unavailable_meals")}
        if day["calendar"]:
            current["calendar"] = {key: day["calendar"][key] for key in ("plan_id", "revision", "day_type", "status")}
        current["actual"] = day["actual"] if day["recorded_meals"] else "未记录，全天摄入与差额未知，不能按零"
        value["days"].append(current)
    return value


def proposed_days(plan):
    """由周期和起点确定每天目标，模型不能单独返回与周期矛盾的日历。"""
    for offset, day in enumerate(dates(plan.start_date, plan.end_date)):
        kind = plan.cycle[offset % len(plan.cycle)]
        target = plan.targets[kind].model_dump()
        yield {"date": day.isoformat(), "day_type": kind, "cycle_offset": offset % len(plan.cycle),
               "target": {**target, "macro_energy_kcal": energy(target)}}


def create_proposal_at(conn, db, plan, identity, reason, *, message=None, origin="manual", expected_version=None, source_quote="", based_on=None):
    """预览与候选绑定同一权威版本，确认前不改任何目标或实际记录。"""
    args = NutritionWindow(start_date=plan.start_date, end_date=plan.end_date)
    snapshot, version = snapshot_at(conn, db, args)
    if expected_version is not None and expected_version != version:
        raise HTTPException(409, "饮食依据已变化，或查询日期与候选范围不一致；请先重读整个拟安排范围")
    if snapshot["constraints_truncated"]:
        raise HTTPException(409, "适用身体限制未完整取得，请缩小日期范围后再准备候选")
    payload = {"plan": plan.model_dump(mode="json"), "reason": reason, "origin": origin, "context_version": version, "source_quote": source_quote}
    if based_on:
        payload['based_on'] = based_on
    previous = db.read(conn, "nutrition_plan_proposals", identity)
    if previous:
        if previous["request_payload"] != payload:
            raise HTTPException(409, "请求编号已用于不同候选或旧依据，请刷新后重新预览")
        return previous
    calendar = list(proposed_days(plan))
    proposal = {"id": identity, "status": "pending", **payload, "request_payload": payload, "created_at": now(), "saved_plan_id": None,
                "source_thread_id": getattr(message, "thread_id", None), "source_session_id": getattr(message, "session_id", None),
                "preview": {"days": calendar[:14], "total_days": len(calendar),
                            "replaces_days": sum(bool(snapshot["calendar"].get(day["date"], {}).get("target")) for day in calendar)}}
    return db.write(conn, "nutrition_plan_proposals", identity, proposal)


def propose_nutrition(db, message, args):
    """同事务验证并替代本主题有效前继；只准备今日/未来候选，不改变日历或实际餐。"""
    args = NutritionProposal.model_validate(args)
    if args.source_quote not in message.text:
        raise HTTPException(422, "候选来源必须来自本轮用户原话")
    identity = "nutrition-proposal:"+fingerprint([message.request_id, context_key(message.session_id, message.thread_id), args.model_dump(mode="json")])[:32]
    with db.transaction() as conn:
        plan, origin = args.plan, "model_proposed"
        if plan is None:
            day = db.read(conn, "nutrition_calendar", args.day.isoformat())
            saved = db.read(conn, "nutrition_plans", day["plan_id"]) if day and day.get("plan_id") else None
            if not saved or args.day_type not in saved["plan"]["targets"]:
                raise HTTPException(409, "这天没有可复用的已采用日型目标，请先设置该类型")
            original = saved["plan"]
            plan = NutritionPlan.model_validate({**original, "start_date": args.day, "end_date": args.day, "cycle": [args.day_type]})
            origin = "adopted_targets_day_change"
        if plan.start_date < shanghai_today():
            raise HTTPException(422, "Agent 不能补造或覆盖过去目标；历史更正请由本人在界面明确设置")
        previous = None
        if args.based_on and not db.read(conn, 'nutrition_plan_proposals', identity):
            previous = db.read(conn, 'nutrition_plan_proposals', args.based_on)
            if not previous or context_key(previous['source_session_id'], previous['source_thread_id']) != context_key(message.session_id, message.thread_id):
                raise HTTPException(404, '当前主题没有这条饮食候选')
            if previous['status'] != 'pending' or previous['context_version'] != args.context_version:
                raise HTTPException(409, '原候选已失效、已采用或依据已变化，请读取当前状态后重新准备')
            original = NutritionPlan.model_validate(previous['plan'])
            if (original.start_date, original.end_date) != (plan.start_date, plan.end_date):
                raise HTTPException(422, '连续修改须保留原候选日期范围；其他日期请创建新安排')
        candidate = create_proposal_at(conn, db, plan, identity, args.reason, message=message, origin=origin,
            expected_version=args.context_version, source_quote=args.source_quote, based_on=args.based_on)
        if previous:
            db.write(conn, 'nutrition_plan_proposals', previous['id'], {**previous, 'status': 'superseded', 'replaced_by': candidate['id']})
        return candidate


def proposal_status(db, identity, body=None):
    """候选按原对话隔离，已采用不等于其所有日期仍是当前有效目标。"""
    with db.connect() as conn:
        proposal = db.read(conn, "nutrition_plan_proposals", identity)
        if not proposal or body is not None and context_key(body.session_id, body.thread_id) != context_key(proposal["source_session_id"], proposal["source_thread_id"]):
            raise HTTPException(404, "当前上下文没有这条饮食候选")
        plan = NutritionPlan.model_validate(proposal["plan"])
        _, version = snapshot_at(conn, db, NutritionWindow(start_date=plan.start_date, end_date=plan.end_date))
        return {**proposal, "adoption_ready": proposal["status"] == "pending" and version == proposal["context_version"],
                "notice": "已采用是历史操作状态；当天当前目标应重新查询。依据变化后需重新预览，不能沿用旧候选。"}


def proposal_for_agent(proposal):
    """模型只取一次计划和必要状态；原卡保留全量预览与幂等快照，不重复挤占上下文。"""
    result = {key: proposal[key] for key in ("id", "status", "plan", "adopted_plan", "reason", "origin", "context_version",
                                           "saved_plan_id", "adoption_ready", "notice", "based_on", "replaced_by") if key in proposal}
    result["preview"] = {key: proposal["preview"][key] for key in ("total_days", "replaces_days")}
    return result


def calendar_write(conn, db, day, after, reason):
    """目标变化与完整前后审计同事务写入，历史实际餐始终独立。"""
    before = db.read(conn, "nutrition_calendar", day)
    revision = (before or {}).get("revision", 0)+1
    after = {**after, "date": day, "revision": revision, "updated_at": now()}
    db.write(conn, "nutrition_calendar", day, after)
    db.write(conn, "nutrition_calendar_revisions", f"{day}:{revision}",
             {"id": f"{day}:{revision}", "date": day, "revision": revision, "before": before, "after": after, "reason": reason, "at": now()})
    return after


def adopt_nutrition_at(conn, db, identity, body):
    """同一事务采用候选，复用版本校验、日历修订和幂等保护。"""
    proposal = db.read(conn, "nutrition_plan_proposals", identity)
    if not proposal:
        raise HTTPException(404, "饮食候选不存在")
    plan = body.plan or NutritionPlan.model_validate(proposal["plan"])
    if proposal["status"] == "confirmed":
        if body.plan and body.plan.model_dump(mode="json") != proposal["adopted_plan"]:
            raise HTTPException(409, "候选已按另一份核对内容采用，请创建新候选")
        return proposal
    if proposal["status"] != "pending":
        raise HTTPException(409, "饮食候选已被替代或取消")
    original = NutritionPlan.model_validate(proposal["plan"])
    if (plan.start_date, plan.end_date) != (original.start_date, original.end_date):
        raise HTTPException(422, "改变日期范围需要重新预览")
    _, version = snapshot_at(conn, db, NutritionWindow(start_date=plan.start_date, end_date=plan.end_date))
    if version != proposal["context_version"]:
        raise HTTPException(409, "饮食、目标或身体依据已变化，请重新预览后采用")
    plan_id = "nutrition-plan:"+fingerprint(identity)[:32]
    db.write(conn, "nutrition_plans", plan_id, {"id": plan_id, "plan": plan.model_dump(mode="json"),
             "origin": proposal["origin"], "source_proposal_id": identity, "adopted_at": now()})
    for day in proposed_days(plan):
        calendar_write(conn, db, day["date"], {**day, "status": "active", "plan_id": plan_id}, proposal["reason"])
    proposal.update(status="confirmed", saved_plan_id=plan_id, adopted_plan=plan.model_dump(mode="json"))
    return db.write(conn, "nutrition_plan_proposals", identity, proposal)


def register_nutrition(app, db):
    """鉴权由主应用统一执行；采用、完整性声明和取消仅存在于用户接口。"""

    @app.get("/api/nutrition")
    def state(start_date: date | None = None, end_date: date | None = None):
        """用户看自己的完整记录；Agent 另走受授权过滤的只读工具。"""
        return nutrition_state(db, {"start_date": start_date or shanghai_today(), "end_date": end_date or start_date or shanghai_today(), "limit": 31}, for_agent=False)

    @app.post("/api/nutrition/carb-cycling/calculate")
    def calculate(body: CarbCycleCalculation):
        """页面与 Agent 使用同一计算；错误目标返回输入错误，不创建半成品日历。"""
        try:
            return calculate_carb_cycle(body)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/nutrition/carb-cycling/apply")
    def apply_cycle(body: ApplyCarbCycle):
        """把评估后的训练日型直接写入饮食日历，计算与采用一次完成。"""
        try:
            calculated = calculate_carb_cycle(body.model_dump(exclude={"context_version", "request_id"}))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        plan = NutritionPlan.model_validate(calculated["plan"])
        identity = "nutrition-cycle:"+fingerprint(body.request_id)[:32]
        with db.transaction() as conn:
            previous = db.read(conn, "nutrition_plan_proposals", identity)
            if previous:
                if previous["plan"] != calculated["plan"] or previous["context_version"] != body.context_version:
                    raise HTTPException(409, "请求编号已用于不同的周期或饮食依据")
            else:
                if plan.start_date < shanghai_today():
                    raise HTTPException(422, "新训练周期应从今天或未来开始")
                create_proposal_at(conn, db, plan, identity, "按训练周期分配碳水",
                                   origin="carb_cycle", expected_version=body.context_version)
            adopted = adopt_nutrition_at(conn, db, identity, AdoptNutrition())
        return {"status": adopted["status"], "saved_plan_id": adopted["saved_plan_id"],
                "plan": calculated["plan"], "summary": calculated["summary"]}

    @app.post("/api/nutrition/proposals")
    def preview(body: UserNutritionProposal):
        """手动设置也先准备可核对预览，幂等请求不覆盖旧内容。"""
        with db.transaction() as conn:
            identity = "nutrition-manual:"+fingerprint(body.request_id)[:32]
            return create_proposal_at(conn, db, body.plan, identity, body.reason)

    @app.get("/api/nutrition/proposals/{identity}")
    def detail(identity: str):
        """返回当前候选及是否仍能采用，不把旧卡当作有效目标。"""
        return proposal_status(db, identity)

    @app.post("/api/nutrition/proposals/{identity}/confirm")
    def confirm(identity: str, body: AdoptNutrition):
        """采用同时写不可变计划与逐日版本；旧依据、日期范围变化或冲突均不覆盖。"""
        with db.transaction() as conn:
            return adopt_nutrition_at(conn, db, identity, body)

    @app.post("/api/nutrition/proposals/{identity}/reject")
    def reject(identity: str):
        """取消未采用候选不改已有日历，也不删除历史记录。"""
        with db.transaction() as conn:
            proposal = db.read(conn, "nutrition_plan_proposals", identity)
            if not proposal:
                raise HTTPException(404, "饮食候选不存在")
            if proposal["status"] == "confirmed":
                raise HTTPException(409, "已采用目标请在对应日期管理")
            if proposal['status'] != 'pending':
                return proposal
            proposal["status"] = "rejected"
            return db.write(conn, "nutrition_plan_proposals", identity, proposal)

    @app.post("/api/nutrition/days/{day}/intake-review")
    def intake_review(day: date, body: IntakeReview):
        """仅本人能声明当天摄入已记全，源记录变化后旧声明自动失效。"""
        if day > shanghai_today():
            raise HTTPException(422, "未来日期不能确认为已完整摄入")
        with db.transaction() as conn:
            snapshot, _ = snapshot_at(conn, db, NutritionWindow(start_date=day, end_date=day))
            if body.meals_version != meal_version(snapshot["meals"]):
                raise HTTPException(409, "当天餐记录已变化，请刷新后核对")
            if body.complete and not snapshot["meals"]:
                raise HTTPException(422, "尚无餐记录，不能把未记录确认为零摄入")
            previous = db.read(conn, "nutrition_day_reviews", day.isoformat()) or {}
            if body.revision != previous.get("revision", 0):
                raise HTTPException(409, "当天完整性声明已变化，请刷新后重新核对")
            after = {"date": day.isoformat(), **body.model_dump(), "revision": previous.get("revision", 0)+1, "at": now()}
            db.write(conn, "nutrition_day_reviews", day.isoformat(), after)
        return nutrition_state(db, {"start_date": day, "end_date": day}, for_agent=False)

    @app.post("/api/nutrition/days/{day}/clear")
    def clear(day: date, body: ClearNutritionDay):
        """单日目标可取消并留审计，不把目标删除当作实际摄入删除。"""
        with db.transaction() as conn:
            previous = db.read(conn, "nutrition_calendar", day.isoformat())
            if not previous:
                raise HTTPException(404, "当天没有目标")
            if body.revision != previous["revision"]:
                raise HTTPException(409, "当天目标已变化，请刷新")
            return calendar_write(conn, db, day.isoformat(), {**previous, "status": "cancelled", "target": None}, body.reason)

    @app.get("/api/nutrition/days/{day}/revisions")
    def revisions(day: date):
        """查看采用/调整/取消前后目标，原始计划及实际餐仍可独立回查。"""
        with db.connect() as conn:
            return [json.loads(row["data"]) for row in conn.execute(
                "SELECT data FROM entities WHERE kind='nutrition_calendar_revisions' AND json_extract(data,'$.date')=? "
                "ORDER BY json_extract(data,'$.revision') DESC LIMIT 100", (day.isoformat(),))]
