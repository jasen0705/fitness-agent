import io
import json
import socket
import subprocess
from pathlib import Path

import pytest

from fitness_agent import doctor
from fitness_agent.config import Settings


@pytest.fixture
def environment(tmp_path, monkeypatch):
    """构造一个带前后端构建产物和临时目录的诊断环境。"""
    for key in list(doctor.os.environ):
        if key.startswith("FITNESS_") or key == "TMPDIR":
            monkeypatch.delenv(key)
    root = tmp_path / "project"
    dist = root / "frontend" / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html></html>", encoding="utf-8")
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    monkeypatch.setenv("TEMP", str(temporary))
    monkeypatch.setenv("TMP", str(temporary))
    monkeypatch.setattr(doctor.shutil, "which", lambda name: f"E:/tools/{name}.exe")
    settings = Settings(data_dir=root / ".data", api_key="private-test-api-key",
                        access_token="private-test-access-code", vision_input_per_million=1,
                        vision_output_per_million=2, asr_per_minute=0.1, _env_file=None)
    return root, settings


def by_id(report, check_id):
    """按编号从报告中取出对应检查项。"""
    return next(check for check in report["checks"] if check["id"] == check_id)


def test_offline_check_does_not_write_create_token_or_connect(environment, monkeypatch):
    """验证离线诊断不写文件、不创建令牌也不发起连接。"""
    root, settings = environment

    def forbidden(*args, **kwargs):
        """断言诊断程序不得写入、运行进程或连接。"""
        raise AssertionError("doctor must not write, run processes, or connect")

    before = set(root.rglob("*"))
    monkeypatch.setattr(Path, "mkdir", forbidden)
    monkeypatch.setattr(Path, "write_text", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)
    report = doctor.diagnose(settings=settings, project_root=root)
    assert report["local_ready"] is True
    assert report["model_status"] == "configured"
    assert report["network_checked"] is False
    assert by_id(report, "real_acceptance")["status"] == "pending"
    assert set(root.rglob("*")) == before
    assert not settings.data_dir.exists()
    output = doctor.format_text(report) + json.dumps(report, ensure_ascii=False)
    assert settings.api_key not in output
    assert settings.access_token not in output


def test_missing_model_configuration_is_not_local_failure(environment):
    """验证缺少模型配置不算本地失败。"""
    root, settings = environment
    missing = settings.model_copy(update={"api_key": "", **{name: None for name in doctor.PRICE_FIELDS}})
    report = doctor.diagnose(settings=missing, project_root=root)
    assert report["local_ready"] is True
    assert report["model_status"] == "pending"
    assert by_id(report, "api_key")["status"] == "pending"
    assert "付费分析保持关闭" in by_id(report, "asr_per_minute")["message"]


def test_missing_media_tool_and_frontend_are_local_errors(environment, monkeypatch):
    """验证缺少媒体工具和前端会报告为本地错误。"""
    root, settings = environment
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    monkeypatch.setenv("ProgramFiles", str(root / "absent-programs"))
    report = doctor.diagnose(settings=settings, project_root=root / "missing-build")
    assert report["local_ready"] is False
    assert by_id(report, "ffmpeg")["status"] == "error"
    assert by_id(report, "ffprobe")["status"] == "error"
    assert by_id(report, "frontend")["status"] == "error"
    assert by_id(report, "tailscale")["status"] == "warning"


def test_data_or_temporary_directory_on_c_is_rejected(environment, monkeypatch):
    """验证数据或临时目录位于 C 盘时会被拒绝。"""
    root, settings = environment
    report = doctor.diagnose(settings=settings.model_copy(update={"data_dir": Path("C:/fitness-data")}),
                             project_root=root)
    assert by_id(report, "data_directory")["status"] == "error"
    monkeypatch.setenv("TEMP", "C:/temporary")
    report = doctor.diagnose(settings=settings, project_root=root)
    assert report["local_ready"] is False
    assert by_id(report, "temp_temp")["status"] == "error"


def test_unwritable_directory_is_reported_without_write_probe(environment, monkeypatch):
    """验证不可写目录被上报且无需写入探测。"""
    root, settings = environment
    monkeypatch.setattr(doctor.os, "access", lambda path, mode: False)
    report = doctor.diagnose(settings=settings, project_root=root)
    assert report["local_ready"] is False
    assert "权限" in by_id(report, "data_directory")["message"]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1.0])
def test_nonfinite_or_negative_price_never_passes(environment, value):
    """验证非有限值或负价格绝不会通过校验。"""
    root, settings = environment
    report = doctor.diagnose(settings=settings.model_copy(update={"asr_per_minute": value}), project_root=root)
    assert report["model_status"] == "invalid"
    assert by_id(report, "asr_per_minute")["status"] == "error"
    assert "有限" in by_id(report, "asr_per_minute")["message"]


def test_invalid_settings_reports_field_without_pydantic_input(environment, monkeypatch):
    """验证非法设置会上报字段名且不暴露原始输入。"""
    root, _ = environment
    secret = "never-print-this-secret-input"
    monkeypatch.setattr(doctor, "Settings", lambda: Settings(vision_input_per_million=secret, _env_file=None))
    report = doctor.diagnose(project_root=root)
    output = doctor.format_text(report) + json.dumps(report)
    assert report["local_ready"] is False
    assert "FITNESS_VISION_INPUT_PER_MILLION" in output
    assert "input_value" not in output
    assert secret not in output
    assert "Traceback" not in output


def test_url_with_embedded_credentials_is_redacted(environment):
    """验证 URL 中内嵌的凭据会被脱敏。"""
    root, settings = environment
    credential = "secret-in-url"
    settings = settings.model_copy(update={"api_base_url": f"https://user:{credential}@example.com/v1"})
    report = doctor.diagnose(settings=settings, project_root=root)
    assert by_id(report, "api_base_url")["status"] == "error"
    assert credential not in doctor.format_text(report)
    assert credential not in json.dumps(report)


@pytest.mark.parametrize("model,valid", [
    ("qwen-audio-3.0-asr-flash", True), ("fun-asr-flash-2026-06-15", True),
    ("qwen-audio-3.1-asr-flash", False), ("qwen-audio-3.0-asr-flash-filetrans", False),
    ("qwen-audio-3.0-asr-flash-streaming", False), ("fun-asr-flash-8k-realtime", False),
])
def test_asr_model_compatibility_is_not_just_name_syntax(environment, model, valid):
    """验证 ASR 模型兼容性判断不只看名称格式。"""
    root, settings = environment
    settings.asr_model = model
    report = doctor.diagnose(settings=settings, project_root=root)
    assert report["model_status"] == ("configured" if valid else "invalid")
    assert by_id(report, "asr_compatibility")["status"] == ("ok" if valid else "error")


@pytest.mark.parametrize("model,status", [
    ("qwen-audio-3.0-asr-flash", "ok"), ("fun-asr-flash-2026-06-15", "warning"),
])
def test_vocabulary_diagnostics_explain_applicability_without_showing_words(environment, model, status):
    """验证词汇表诊断说明适用性但不显示词汇本身。"""
    root, settings = environment
    settings.asr_model = model
    settings.asr_vocabulary = {"private-vocabulary-term": 3}
    report = doctor.diagnose(settings=settings, project_root=root)
    assert by_id(report, "asr_vocabulary")["status"] == status
    assert "private-vocabulary-term" not in json.dumps(report)


@pytest.mark.parametrize("value", ["private-invalid-json", '{"private-term":99}'])
def test_invalid_vocabulary_reports_safe_field_name(environment, monkeypatch, value):
    """验证无效词汇表只上报安全的字段名。"""
    root, _ = environment
    monkeypatch.setenv("FITNESS_ASR_VOCABULARY", value)
    monkeypatch.setattr(doctor, "Settings", lambda: Settings(_env_file=None))
    report = doctor.diagnose(project_root=root)
    output = doctor.format_text(report) + json.dumps(report)
    assert report["local_ready"] is False
    assert "FITNESS_ASR_VOCABULARY" in output
    assert "private-" not in output
    assert "Traceback" not in output


@pytest.mark.parametrize("local_ready,model_status,exit_code", [
    (True, "configured", 0), (False, "configured", 1), (True, "pending", 2), (True, "invalid", 2),
])
def test_json_cli_exit_codes_and_machine_readable_output(monkeypatch, capsys, local_ready, model_status, exit_code):
    """验证 JSON 命令行输出的退出码与机器可读格式。"""
    report = {"schema_version": 1, "local_ready": local_ready, "model_status": model_status,
              "network_checked": False, "checks": [], "next_steps": ["在 E 盘检查配置。"]}
    monkeypatch.setattr(doctor, "diagnose", lambda: report)
    assert doctor.main(["--json"]) == exit_code
    assert json.loads(capsys.readouterr().out) == report


def test_json_cli_uses_utf8_even_when_parent_stream_uses_legacy_encoding(monkeypatch):
    """验证即使父流使用旧编码，JSON 命令行仍输出 UTF-8。"""
    report = {"local_ready": True, "model_status": "configured", "message": "离线诊断"}
    monkeypatch.setattr(doctor, "diagnose", lambda: report)
    output = io.BytesIO()
    stream = io.TextIOWrapper(output, encoding="cp1252")
    monkeypatch.setattr(doctor.sys, "stdout", stream)
    assert doctor.main(["--json"]) == 0
    stream.flush()
    assert json.loads(output.getvalue().decode("utf-8")) == report
