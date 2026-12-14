from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, StrictInt, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]
QWEN_ASR_MODEL = "qwen-audio-3.0-asr-flash"
# Only models using this HTTP protocol, final timestamp shape, and duration billing.
SUPPORTED_ASR_MODELS = frozenset({QWEN_ASR_MODEL, "fun-asr-flash-2026-06-15"})


class Settings(BaseSettings):
    """应用配置：从环境变量与 .env 读取的模型、预算与路径设置。"""

    model_config = SettingsConfigDict(
        env_prefix="FITNESS_", env_file=PROJECT_ROOT / ".env", env_file_encoding="utf-8", extra="ignore",
        env_ignore_empty=True,
    )
    data_dir: Path = PROJECT_ROOT / ".data"
    api_key: str = ""
    api_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    asr_api_url: str = "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"
    vision_model: str = "qwen3.8-flash"
    chat_model: str | None = None
    chat_api_key: str = ""
    chat_api_base_url: str | None = None
    chat_input_per_million: float | None = Field(default=None, ge=0)
    chat_output_per_million: float | None = Field(default=None, ge=0)
    chat_thinking: bool = False
    chat_reasoning_effort: Literal["low", "high", "max"] = "low"
    chat_max_output_tokens: int = Field(default=2400, ge=256, le=32768)
    video_text_max_output_tokens: int = Field(default=32768, ge=4096, le=65536)
    chat_max_calls: int = Field(default=12, ge=3, le=20)
    chat_context_budget_tokens: int = Field(default=64000, ge=16384, le=262144)
    chat_review_enabled: bool = True
    business_review_enabled: bool = False
    chat_review_mode: Literal['always', 'high_risk', 'off'] = 'high_risk'
    chat_optimistic_stream: bool = True
    chat_review_model: str | None = None
    chat_review_input_per_million: float | None = Field(default=None, ge=0)
    chat_review_output_per_million: float | None = Field(default=None, ge=0)
    sft_reply_preview_enabled: bool = False
    chat_coach_backend: Literal['standard', 'gymcoach'] = 'standard'
    chat_tool_mode: Literal['full', 'progressive'] = 'progressive'
    chat_query_review: Literal['off', 'jev', 'decision'] = 'off'
    chat_decision_enabled: bool = False
    decision_provider: Literal['laya', 'jev'] = 'laya'
    laya_api_base_url: str = 'http://127.0.0.1:8811'
    laya_api_key: str = ''
    laya_model: str = 'multilingual'
    embedding_api_base_url: str | None = None
    embedding_api_key: str = ""
    embedding_model: str = "text-embedding-v4"
    embedding_dimensions: Literal[64, 128, 256, 512, 768, 1024, 1536, 2048] = 1024
    embedding_input_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    rerank_api_url: str = "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
    rerank_api_key: str = ""
    rerank_model: str = "gte-rerank-v2"
    rerank_input_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    jev_review_enabled: bool = True
    jev_api_key: str = ""
    jev_api_base_url: str = "https://api.typesafe.ai"
    jev_model: str = "jev-latest"
    jev_review_threshold: float = Field(default=0.10, gt=0, le=1, allow_inf_nan=False)
    jev_cost_per_call: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    jev_trial_until: date | None = None
    asr_model: str = QWEN_ASR_MODEL
    asr_vocabulary: dict[str, StrictInt] = Field(default_factory=dict, max_length=2000)
    vision_input_per_million: float | None = Field(default=None, ge=0)
    vision_output_per_million: float | None = Field(default=None, ge=0)
    asr_per_minute: float | None = Field(default=None, ge=0)
    monthly_budget: float = Field(default=100, gt=0)
    warning_budget: float = Field(default=80, ge=0)
    max_video_seconds: int = Field(default=3600, gt=0)
    max_upload_bytes: int = Field(default=2 * 1024**3, gt=0)
    max_review_rounds: int = Field(default=2, ge=0, le=2)
    access_token: str = ""
    allowed_origins: list[str] = Field(default_factory=list)

    @field_validator('allowed_origins')
    @classmethod
    def validate_allowed_origins(cls, value: list[str]) -> list[str]:
        """云端只接受明确配置的 HTTPS 前端来源；本机开发可使用回环地址。"""
        for origin in value:
            parsed = urlparse(origin)
            local = parsed.scheme == 'http' and parsed.hostname in {'localhost', '127.0.0.1'}
            if (not parsed.netloc or (parsed.scheme != 'https' and not local)
                    or parsed.username or parsed.password or '*' in origin
                    or parsed.path or parsed.query or parsed.fragment):
                raise ValueError('allowed_origins 必须是无路径的明确 HTTPS 来源，本机可用 HTTP 回环地址')
        return value

    @field_validator("asr_vocabulary")
    @classmethod
    def validate_asr_vocabulary(cls, value: dict[str, int]) -> dict[str, int]:
        """校验 ASR 热词非空且权重合法（1–5 或 50，超级热词最多 50 个）。"""
        if any(not word.strip() or weight not in {1, 2, 3, 4, 5, 50} for word, weight in value.items()):
            raise ValueError("热词不能为空，权重必须是 1–5 或 50")
        if sum(weight == 50 for weight in value.values()) > 50:
            raise ValueError("超级热词最多 50 个")
        return value

    @property
    def effective_asr_vocabulary(self) -> dict[str, int]:
        """返回实际生效的热词：仅千问 ASR 模型使用自定义热词。"""
        return self.asr_vocabulary if self.asr_model == QWEN_ASR_MODEL else {}

    def model_post_init(self, context):
        """初始化后把相对路径的 data_dir 解析为绝对路径。"""
        if not self.data_dir.is_absolute():
            self.data_dir = (PROJECT_ROOT / self.data_dir).resolve()

    @property
    def db_path(self) -> Path:
        """主数据库文件路径。"""
        return self.data_dir / "app.sqlite3"

    @property
    def checkpoint_path(self) -> Path:
        """检查点数据库文件路径。"""
        return self.data_dir / "checkpoints.sqlite3"

    @property
    def missing_config(self) -> list[str]:
        """列出缺失的必需配置项对应的环境变量名。"""
        fields = ("api_key", "vision_input_per_million", "vision_output_per_million", "asr_per_minute")
        return [f"FITNESS_{key.upper()}" for key in fields if getattr(self, key) in (None, "")]

    @property
    def is_configured(self) -> bool:
        """是否已完成必需配置。"""
        return not self.missing_config

    @property
    def jev_missing_config(self) -> list[str]:
        """JEV 独立配置，尚未接通时保留原人工流程，不借用其他模型密钥。"""
        missing = [f"FITNESS_{key.upper()}" for key in ("jev_api_key", "jev_cost_per_call")
                   if getattr(self, key) in (None, "")]
        if self.jev_trial_expired:
            missing.append("FITNESS_JEV_TRIAL_UNTIL（试用已到期）")
        return missing

    @property
    def jev_trial_expired(self) -> bool:
        """按北京时间包含截止日，次日零点起停止新的试用请求。"""
        return self.jev_trial_until is not None and datetime.now(timezone(timedelta(hours=8))).date() > self.jev_trial_until

    @property
    def jev_review_message(self) -> str:
        """向页面说明可用状态与试用期限，不暴露任何密钥。"""
        if self.jev_trial_expired:
            return f"JEV 试用已于 {self.jev_trial_until} 到期，已停止新请求，请继续人工核对"
        if not self.jev_review_enabled:
            return "JEV 核对已关闭"
        if self.jev_missing_config:
            return "JEV 尚未配置，当前保留原人工核对流程"
        return f"JEV 使用试用额度至 {self.jev_trial_until}；本地零元记账不代表未消耗额度。" if self.jev_trial_until else ""

    @property
    def jev_review_max_cost(self) -> float:
        """完整配置后按最多八批预估；未接通时不增加原流程预算。"""
        return 8 * self.jev_cost_per_call if self.jev_review_enabled and not self.jev_missing_config else 0

    @property
    def chat_missing_config(self) -> list[str]:
        """单独列出对话模型缺项；只有同服务同模型才能继承视频单价。"""
        same_host = urlparse(self.chat_api_base_url or self.api_base_url).netloc == urlparse(self.api_base_url).netloc
        same_model = same_host and (self.chat_model or self.vision_model) == self.vision_model
        missing = []
        if not (self.chat_api_key or (self.api_key if same_host else "")):
            missing.append("FITNESS_CHAT_API_KEY")
        for side in ("input", "output"):
            rate = getattr(self, f"chat_{side}_per_million")
            if rate is None and same_model:
                rate = getattr(self, f"vision_{side}_per_million")
            if rate is None:
                missing.append(f"FITNESS_CHAT_{side.upper()}_PER_MILLION")
        return missing
