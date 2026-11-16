import hashlib
import json
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

RM_PATTERN = re.compile(
    r"\d+(?:\.\d+)?(?:\s*[-—–到至~～]\s*\d+(?:\.\d+)?)?\s*R\s*M(?![a-z])", re.IGNORECASE,
)
SET_COUNT_PATTERN = re.compile(r"(?:\d+|[一二三四五六七八九十百两]+)\s*(?:组|sets?\b)", re.IGNORECASE)


class StrictModel(BaseModel):
    """严格模式基类：禁止多余字段，且不允许无穷值。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class InspectionRegion(StrictModel):
    """原始画面上的归一化裁剪框，坐标从左上角起算。"""
    x: float = Field(ge=0, lt=1)
    y: float = Field(ge=0, lt=1)
    width: float = Field(gt=0, le=1)
    height: float = Field(gt=0, le=1)

    @model_validator(mode="after")
    def within_frame(self):
        """拒绝越界区域，避免实际取景与模型请求不一致。"""
        if self.x + self.width > 1 or self.y + self.height > 1:
            raise ValueError("裁剪区域不能超出原始画面")
        return self


class InspectionView(StrictModel):
    """一次视觉检查的取景，可用多个真实时间点比较姿势或动作过程。"""
    timestamps: list[Annotated[float, Field(ge=0)]] = Field(min_length=1, max_length=4)
    region: InspectionRegion | None = None


class SemanticReview(StrictModel):
    """机器核对凭据与人工确认分开，风险只用于分流，不代表真实错误率。"""
    status: Literal["passed", "review", "unverified"]
    risk: float | None = Field(default=None, ge=0, le=1)
    threshold: float = Field(gt=0, le=1)
    model: str
    reason: str
    evidence_hash: str


def evidence_hash(value: dict) -> str:
    """绑定证据内容，编辑或变更来源后旧的机器核对自动失效。"""
    data = {k: v for k, v in value.items() if k not in ("reviewed", "needs_review", "semantic_review")}
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


class Evidence(StrictModel):
    """证据：来自视频或用户的一段佐证，包含类型、来源、时间范围与原文引用。"""
    value: str | int | float
    kind: Literal["explicit", "observed", "inferred", "user"]
    source_id: str | None = None
    start_seconds: float | None = Field(default=None, ge=0)
    end_seconds: float | None = Field(default=None, ge=0)
    quote: str | None = None
    needs_review: bool = False
    reviewed: bool = False
    semantic_review: SemanticReview | None = None
    scope: Literal["prescription", "creator_actual", "example", "teaching", "opinion", "unknown"] | None = None
    origin: Literal["speech", "subtitle", "visual"] | None = None
    basis: list[str] = Field(default_factory=list, max_length=30)

    @field_validator("semantic_review")
    @classmethod
    def local_review_only(cls, value, info: ValidationInfo):
        """整理模型不能自行签发机器审核凭据。"""
        if value is not None and (info.context or {}).get("model_generated"):
            raise ValueError("机器核对状态只能由 JEV 核对器写入")
        return value

    @model_validator(mode="after")
    def valid_range(self):
        """校验时间与核对凭据；未被本人或机器核对通过的推断仍需复核。"""
        if self.end_seconds is not None and self.start_seconds is None:
            raise ValueError("结束时间需要开始时间")
        if self.end_seconds is not None and self.end_seconds < self.start_seconds:
            raise ValueError("结束时间不能早于开始时间")
        review = self.semantic_review
        if review and review.evidence_hash != evidence_hash(self.model_dump()):
            self.semantic_review = review = None
            self.needs_review = True
        passed = review and review.status == "passed" and review.risk is not None and review.risk < review.threshold
        if self.kind == "inferred" and not self.reviewed and not passed:
            self.needs_review = True
        return self


class VideoClip(StrictModel):
    """同一动作的一个来源片段，不把再次示范变成新的训练动作。"""
    source_id: str | None = None
    start_seconds: float = Field(ge=0)
    end_seconds: float | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def ordered(self):
        """拒绝倒置的示范片段。"""
        if self.end_seconds is not None and self.end_seconds < self.start_seconds:
            raise ValueError("示范片段时间倒置")
        return self


class WorkoutItem(StrictModel):
    """训练动作条目：训练方案中的单个动作及其处方参数（组数、次数、时长等）。"""

    id: str = ""
    name: str = Field(min_length=1, max_length=150)
    variant: str = ""
    equipment: str = ""
    aliases: list[str] = Field(default_factory=list)
    cues: list[Evidence] = Field(default_factory=list)
    role: Literal["main", "alternative", "reference"] = "main"
    stage: Literal["preparation", "warmup", "working", "teaching"] | None = None
    source_notes: list[Evidence] = Field(default_factory=list, max_length=40)
    demonstrations: list[VideoClip] = Field(default_factory=list, max_length=40)
    alternative_to: str | None = None
    relationship: Evidence | None = None
    intensity: Evidence | None = None
    sets: Evidence | None = None
    reps: Evidence | None = None
    duration_seconds: Evidence | None = None
    rest_seconds: Evidence | None = None
    rationale: Evidence | None = None
    group: str | None = None
    start_seconds: float | None = Field(default=None, ge=0)
    end_seconds: float | None = Field(default=None, ge=0)
    exercise_id: str | None = None
    source_id: str | None = None

    @field_validator("sets", "reps", "duration_seconds", "rest_seconds", mode="before")
    @classmethod
    def missing_prescription(cls, value):
        """把无数值且无引用的空处方证据归为缺失，仍校验其类型、时间和未知字段。"""
        if isinstance(value, dict) and "value" in value and value["value"] is None and not value.get("quote"):
            Evidence.model_validate({**value, "value": ""})
            return None
        return value

    @model_validator(mode="after")
    def valid_range(self):
        """校验时间范围与主/替代动作关系，并把误识别的 RM 处方转成强度证据。"""
        if self.end_seconds is not None and self.start_seconds is None:
            raise ValueError("结束时间需要开始时间")
        if self.end_seconds is not None and self.end_seconds < self.start_seconds:
            raise ValueError("动作结束时间不能早于开始时间")
        if self.role == "main" and self.alternative_to is not None:
            raise ValueError("主训练动作不能同时指向替代动作")
        # Window analysis may recognize a replacement before global IDs exist.
        # normalize_draft validates every reference before plans can be saved.
        if self.sets:
            value = str(self.sets.value)
            quote = self.sets.quote or ""
            rm = RM_PATTERN.search(value)
            quote_rm = RM_PATTERN.search(quote)
            # Keep genuine "3 组，5RM" prescriptions, but do not turn 5RM into 5 sets.
            if rm or (quote_rm and not SET_COUNT_PATTERN.search(quote)):
                intensity = self.sets.model_copy(deep=True)
                intensity.value = rm.group() if rm else quote_rm.group()
                intensity.needs_review = True
                if self.intensity is None:
                    self.intensity = intensity
                elif intensity not in self.cues:
                    self.cues.append(intensity)
                self.sets = None
        return self


class WorkoutCombination(StrictModel):
    """组合整体的轮次与有序动作，区别于某个组件的次数。"""
    id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=150)
    kind: Literal["superset", "circuit", "sequence"]
    item_ids: list[str] = Field(min_length=2, max_length=20)
    sets: Evidence | None = None
    evidence: Evidence


class Draft(StrictModel):
    """训练方案草稿：标题、动作列表以及概览/强度等整体证据。"""

    title: str = Field(min_length=1, max_length=200)
    items: list[WorkoutItem] = Field(default_factory=list, max_length=100)
    notes: list[str] = Field(default_factory=list)
    overview: list[Evidence] = Field(default_factory=list)
    intensity: list[Evidence] = Field(default_factory=list)
    summary: str = Field(default="", max_length=1500)
    video_kind: Literal["workout", "training_log", "tutorial", "mixed"] | None = None
    combinations: list[WorkoutCombination] = Field(default_factory=list, max_length=20)
    issues: list[Evidence] = Field(default_factory=list, max_length=30)

class LinkImport(StrictModel):
    """链接导入请求：待解析的文本及其分集编号。"""

    text: str = Field(min_length=1, max_length=5000)
    part: int | None = Field(default=None, ge=1, le=1000)


class ImportSample(StrictModel):
    """浏览器本地视频元数据仅用于预估；正式上传仍由 ffprobe 校验，不能绕过预算。"""
    duration_seconds: float = Field(gt=0, allow_inf_nan=False)
    size_bytes: int = Field(gt=0)
    width: int = Field(gt=0, le=32768)
    height: int = Field(gt=0, le=32768)
    has_audio: bool | None = None


class Profile(StrictModel):
    """用户资料：训练经验、目标、身体数据与限制条件。"""

    experience: str = ""
    goal: str = ""
    height_cm: float | None = Field(default=None, gt=0, le=300)
    weight_kg: float | None = Field(default=None, gt=0, le=500)
    equipment: list[str] = Field(default_factory=list)
    available_minutes: int | None = Field(default=None, gt=0, le=1440)
    limitations: str = ""
    medical_notes: str = ""


class ExerciseEdit(StrictModel):
    """动作编辑请求：名称、别名、备注与是否已核实。"""

    name: str = Field(min_length=1, max_length=150)
    aliases: list[str] = Field(default_factory=list)
    notes: str = ""
    verified: bool = False


class SetTarget(StrictModel):
    """单组预设：递减段指向前面的正式组，重量与实际完成记录独立保存。"""

    kind: Literal["warmup", "working", "drop"] = "working"
    weight_kg: float | None = Field(default=None, ge=0, le=1000)
    reps: int | None = Field(default=None, ge=1, le=10000)
    drop_parent: int | None = Field(default=None, ge=1, le=100)


def validate_set_targets(sets, targets, allow_warmup=False):
    """校验总组数和递减链；只有明确的热身环节允许全部为热身组。"""
    if not targets:
        return
    if len(targets) != sets:
        raise ValueError("逐组预设数量必须与总组数一致（包含热身、正式和递减）")
    if not any(row.kind == "working" for row in targets) and not (allow_warmup and all(row.kind == "warmup" for row in targets)):
        raise ValueError("至少保留一组正式组")
    for index, row in enumerate(targets):
        if row.kind != "drop":
            if row.drop_parent is not None:
                raise ValueError("只有递减组可以指定所属正式组")
            continue
        parent = row.drop_parent
        if parent is None or parent > index or targets[parent - 1].kind != "working":
            raise ValueError("递减组必须接在所属正式组之后")
        previous = targets[index - 1]
        if index != parent and (previous.kind != "drop" or previous.drop_parent != parent):
            raise ValueError("同一正式组的递减段必须连续")
        if row.weight_kg is None or previous.weight_kg is None or row.weight_kg >= previous.weight_kg:
            raise ValueError("递减组重量必须逐段降低，且不能为负数")


class SessionSetup(StrictModel):
    """本次训练预设：保留可编辑的次数 / RM 处方，和数字次数分开保存。"""

    item_id: str
    sets: int = Field(ge=1, le=100)
    reps: int | None = Field(default=None, ge=1, le=10000)
    weight_kg: float | None = Field(default=None, ge=0, le=1000)
    duration_seconds: int | None = Field(default=None, gt=0, le=86400)
    cue_notes: str = Field(default="", max_length=2000)
    prescription: str = Field(default="", max_length=200)
    set_targets: list[SetTarget] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def has_performance(self, info: ValidationInfo):
        """保留 RM 原文与独立热身动作，递减段仍必须依附正式组。"""
        self.prescription = self.prescription.strip()
        if self.reps is None and self.duration_seconds is None and not self.prescription:
            raise ValueError("请设置本次训练的次数 / RM 或持续时间")
        validate_set_targets(self.sets, self.set_targets, bool(info.context and info.context.get("allow_warmup")))
        return self


class StartSession(StrictModel):
    """开始训练请求：计划、幂等键、平替选择与各动作的设置。"""

    plan_id: str
    idempotency_key: str = Field(min_length=8, max_length=128)
    choices: dict[str, str] = Field(default_factory=dict)
    setup: list[SessionSetup] = Field(default_factory=list, max_length=100)


class TrainingSet(StrictModel):
    """实际训练记录：某动作某一组的表现数据与备注。"""

    item_id: str
    set_index: int = Field(ge=1, le=100)
    weight_kg: float | None = Field(default=None, ge=0, le=1000)
    reps: int | None = Field(default=None, ge=1, le=10000)
    duration_seconds: int | None = Field(default=None, gt=0, le=86400)
    effort: float | None = Field(default=None, ge=0, le=10)
    notes: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def has_performance(self):
        """校验必须填写实际次数或持续时间之一。"""
        if self.reps is None and self.duration_seconds is None:
            raise ValueError("请填写实际次数或持续时间")
        return self


class CompleteSession(StrictModel):
    """完成训练请求：包含整体反馈。"""

    feedback: str = Field(default="", max_length=5000)


class SuggestionRequest(StrictModel):
    """建议请求：自然语言描述的训练调整诉求。"""

    request: str = Field(min_length=1, max_length=2000)


class CloneRequest(StrictModel):
    """克隆请求：可选的新标题。"""

    title: str | None = Field(default=None, min_length=1, max_length=200)
