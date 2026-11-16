import json

import pytest
from pydantic import ValidationError
from pydantic_settings import SettingsError

from fitness_agent.config import Settings


def test_vocabulary_from_environment_is_optional_and_parses_json(monkeypatch):
    """验证环境变量中的词汇表可选并能解析 JSON。"""
    monkeypatch.delenv("FITNESS_ASR_VOCABULARY", raising=False)
    assert Settings(_env_file=None).asr_vocabulary == {}
    monkeypatch.setenv("FITNESS_ASR_VOCABULARY", json.dumps({"深蹲": 3, "硬拉": 50}))
    assert Settings(_env_file=None).asr_vocabulary == {"深蹲": 3, "硬拉": 50}
    monkeypatch.setenv("FITNESS_ASR_VOCABULARY", "")
    assert Settings(_env_file=None).asr_vocabulary == {}


@pytest.mark.parametrize("vocabulary", [
    {"深蹲": 0}, {"深蹲": 6}, {"深蹲": 51}, {"深蹲": True}, {"深蹲": 3.0}, {"深蹲": "3"},
    {" ": 3}, ["深蹲"], {str(i): 50 for i in range(51)}, {str(i): 3 for i in range(2001)},
])
def test_invalid_vocabulary_rejected_before_provider_calls(vocabulary):
    """验证无效词汇表在调用供应商前即被拒绝。"""
    with pytest.raises(ValidationError):
        Settings(asr_vocabulary=vocabulary, _env_file=None)


def test_invalid_vocabulary_json_rejected(monkeypatch):
    """验证非法的词汇表 JSON 被拒绝。"""
    monkeypatch.setenv("FITNESS_ASR_VOCABULARY", "not-json")
    with pytest.raises(SettingsError):
        Settings(_env_file=None)
