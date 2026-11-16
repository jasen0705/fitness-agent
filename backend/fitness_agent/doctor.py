"""离线诊断；绝不创建应用、令牌、目录或发起网络请求。"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import sys
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import ValidationError
from pydantic_settings import SettingsError

from .config import PROJECT_ROOT, QWEN_ASR_MODEL, SUPPORTED_ASR_MODELS, Settings

EXPECTED_DRIVE = "E:"
PRICE_FIELDS = ("vision_input_per_million", "vision_output_per_million", "asr_per_minute")
STATUS_LABELS = {"ok": "通过", "warning": "提示", "error": "需修复", "pending": "待验证"}
KNOWN_CONFIG_FIELDS = frozenset(Settings.model_fields)


def _check(check_id, category, status, message, *next_steps):
    """构造一条结构化的诊断检查结果。"""
    return {"id": check_id, "category": category, "status": status,
            "message": message, "next_steps": list(next_steps)}


def _directory_check(check_id: str, path: Path, *, expected_drive: str = EXPECTED_DRIVE) -> dict:
    """检查最近存在的上级目录，而不创建任何写盘测试文件。"""
    action = "将目录配置在 E 盘；先在项目目录执行 . .\\scripts\\environment.ps1。"
    try:
        resolved = path.resolve()
        if resolved.drive.upper() != expected_drive.upper():
            return _check(check_id, "local", "error", "目录解析后不在 E 盘。", action)
        target = resolved
        while not target.exists() and target.parent != target:
            target = target.parent
        if not target.is_dir():
            return _check(check_id, "local", "error", "配置路径或其上级被普通文件占用。",
                          "改用 E 盘上的目录路径，保留已有文件。")
        if not os.access(target, os.R_OK | os.W_OK | os.X_OK):
            return _check(check_id, "local", "error", "目录的基础读写权限检查未通过。",
                          "为当前账户提供该目录的读写权限，或改用本人可写的 E 盘目录。")
        if not resolved.exists():
            return _check(check_id, "local", "warning", "位于 E 盘；目录尚未创建，上级权限检查通过。",
                          "正常启动时会创建应用目录；doctor 不创建目录或访问码。")
        return _check(check_id, "local", "ok", "位于 E 盘，基础读写权限检查通过；未执行写盘探测。")
    except (OSError, ValueError, RuntimeError):
        return _check(check_id, "local", "error", "无法检查目录位置或权限。", action)


def _safe_configuration_errors(error: ValidationError) -> list[str]:
    """将配置校验错误转换为脱敏的中文提示。"""
    reasons = {
        "float_parsing": "必须填写有效数字",
        "int_parsing": "必须填写有效整数",
        "greater_than_equal": "数值低于允许下限",
        "greater_than": "数值必须大于允许下限",
        "less_than_equal": "数值超过允许上限",
        "finite_number": "必须填写有限数字，不能使用 NaN 或 Infinity",
        "string_type": "必须填写文本",
        "path_type": "必须填写有效目录路径",
    }
    messages = []
    for item in error.errors(include_input=False, include_context=False, include_url=False):
        first = (item.get("loc") or (None,))[0]
        field = f"FITNESS_{first.upper()}" if first in KNOWN_CONFIG_FIELDS else "配置字段"
        messages.append(f"{field}：{reasons.get(item['type'], '格式无效，请检查配置')}。")
    return messages


def _url_check(field: str, value: str) -> dict:
    """校验模型服务地址的格式与域名。"""
    label = f"FITNESS_{field.upper()}"
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.port not in (None, 443)):
            raise ValueError
        if not re.fullmatch(r"[A-Za-z0-9.-]+", parsed.hostname):
            raise ValueError
    except ValueError:
        return _check(field, "model", "error", f"{label} 地址格式无效。",
                      f"按百炼账号区域设置 {label}：使用 HTTPS，不在地址中放密钥、查询参数或账户信息。")
    if not parsed.hostname.endswith(".aliyuncs.com"):
        return _check(field, "model", "warning", f"{label} 格式合理，但不是默认百炼服务域名。",
                      f"手动确认 {label} 对应受信任的兼容服务；doctor 不连接该地址。")
    return _check(field, "model", "ok", f"{label} 格式合理；尚未验证接口可访问性。")


def _model_checks(settings: Settings) -> list[dict]:
    """检查模型密钥、价格与型号配置并返回结果列表。"""
    result = []
    if settings.api_key.strip():
        result.append(_check("api_key", "model", "ok", "已填写 API Key；未显示内容或验证账号权限。"))
    else:
        result.append(_check("api_key", "model", "pending", "尚未填写 FITNESS_API_KEY；本地手动使用不受影响。",
                             "需要分析真实视频时，在项目 .env 填入本人百炼 API Key；不要放进网页或报告。"))
    for field in PRICE_FIELDS:
        price = getattr(settings, field)
        label = f"FITNESS_{field.upper()}"
        if price is None:
            result.append(_check(field, "model", "pending", f"尚未填写 {label}，付费分析保持关闭。",
                                 f"核对账号实际价格后，在项目 .env 填写 {label}。"))
        elif not math.isfinite(price) or price < 0:
            result.append(_check(field, "model", "error", f"{label} 必须是有限的非负数。",
                                 f"修正 {label}；不能使用 NaN、Infinity 或负数。"))
        else:
            result.append(_check(field, "model", "ok", f"{label} 已填写有效数字；单价需本人核实。"))
    for field in ("monthly_budget", "warning_budget"):
        if not math.isfinite(getattr(settings, field)):
            result.append(_check(field, "model", "error", f"FITNESS_{field.upper()} 必须是有限数字。",
                                 "在项目 .env 修正预算，不能使用 NaN 或 Infinity。"))
    if settings.warning_budget > settings.monthly_budget:
        result.append(_check("warning_budget", "model", "warning", "提醒阈值大于月预算，提醒可能无法提前触发。",
                             "把 FITNESS_WARNING_BUDGET 设为不超过 FITNESS_MONTHLY_BUDGET 的数值。"))
    for field in ("vision_model", "asr_model"):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}", getattr(settings, field)):
            result.append(_check(field, "model", "error", f"FITNESS_{field.upper()} 模型名称格式无效。",
                                 f"从本人百炼控制台复制正确模型名到 FITNESS_{field.upper()}。"))
        else:
            result.append(_check(field, "model", "ok", f"FITNESS_{field.upper()} 格式合理；账号可用性尚未实测。"))
    supported_asr = settings.asr_model in SUPPORTED_ASR_MODELS
    result.append(_check("asr_compatibility", "model", "ok" if supported_asr else "error",
                         "ASR 型号已适配当前接口、时间戳和按时长计费。" if supported_asr else
                         "当前 ASR 型号尚未适配，不能使用现有接口或套用每分钟单价。",
                         *([] if supported_asr else ["将 FITNESS_ASR_MODEL 设为 qwen-audio-3.0-asr-flash 或 fun-asr-flash-2026-06-15。"])))
    if settings.asr_vocabulary:
        enabled = settings.asr_model == QWEN_ASR_MODEL
        result.append(_check("asr_vocabulary", "model", "ok" if enabled else "warning",
                             "已配置即时热词；将用于语音识别并区分缓存，词表内容不在报告中显示。" if enabled else
                             "已配置即时热词，但当前型号不会发送该词表。",
                             *([] if enabled else ["需要即时热词时使用 qwen-audio-3.0-asr-flash；Fun-ASR 保持原请求方式。"])))
    result.extend(_url_check(field, getattr(settings, field)) for field in ("api_base_url", "asr_api_url"))
    return result


def diagnose(*, settings: Settings | None = None, project_root: Path = PROJECT_ROOT) -> dict:
    """只返回经过白名单和脱敏的事实，所有检查均离线且只读。"""
    checks = []
    python_ok = sys.version_info[:2] >= (3, 12)
    checks.append(_check("python", "local", "ok" if python_ok else "error",
                         "Python 版本满足 3.12 或以上要求。" if python_ok else "Python 版本低于 3.12。",
                         *([] if python_ok else ["使用本项目 .venv\\Scripts\\python.exe 运行诊断。"])))
    checks.append(_directory_check("project_directory", project_root))
    for command in ("ffmpeg", "ffprobe"):
        available = bool(shutil.which(command))
        checks.append(_check(command, "local", "ok" if available else "error",
                             f"已在 PATH 找到 {command}；未执行媒体处理。" if available else f"PATH 中没有 {command}。",
                             *([] if available else ["将已有 FFmpeg 的 bin 目录加入 PATH，重新打开终端再检查。"])))
    dist = project_root / "frontend" / "dist"
    built = (dist / "index.html").is_file() and (dist / "assets").is_dir()
    checks.append(_check("frontend", "local", "ok" if built else "error",
                         "前端构建文件已存在；未验证页面实际渲染。" if built else "前端构建缺失或不完整。",
                         *([] if built else ["运行 .\\scripts\\setup.ps1，或进入 frontend 执行 npm run build。"])))

    # Do not call tempfile.gettempdir(): it may create files while selecting a candidate.
    for name in ("TMPDIR", "TEMP", "TMP"):
        value = os.environ.get(name)
        if value:
            checks.append(_directory_check(f"temp_{name.lower()}", Path(value)))
        elif name != "TMPDIR":
            checks.append(_check(f"temp_{name.lower()}", "local", "error", f"当前进程未设置 {name}。",
                                 "先执行 . .\\scripts\\environment.ps1，让临时文件和包缓存留在 E 盘。"))
    if settings is None:
        try:
            settings = Settings()
        except ValidationError as error:
            checks.append(_check("configuration", "local", "error",
                                 "配置无法加载：" + " ".join(_safe_configuration_errors(error)),
                                 "修正上述 .env 字段后重新诊断；报告不会显示原始配置内容。"))
        except SettingsError:
            checks.append(_check("configuration", "local", "error",
                                 "配置无法加载；请检查 FITNESS_ASR_VOCABULARY 是否为有效 JSON 对象。",
                                 "热词示例：FITNESS_ASR_VOCABULARY='{" + '"深蹲":3' + "}'；不使用时留空或填写 {}。"))
        except (OSError, ValueError, RuntimeError):
            checks.append(_check("configuration", "local", "error", "无法加载配置文件或环境变量。",
                                 "检查项目 .env 的 UTF-8 编码、读取权限和字段格式；不要分享原始配置文件。"))
    if settings is not None:
        checks.append(_directory_check("data_directory", settings.data_dir))
        checks.extend(_model_checks(settings))
    else:
        checks.append(_check("model_configuration", "model", "pending", "配置加载失败，尚不能判断模型字段是否齐全。"))

    tailscale = shutil.which("tailscale")
    program_files = os.environ.get("ProgramFiles")
    if not tailscale and program_files:
        tailscale = (Path(program_files) / "Tailscale" / "tailscale.exe").is_file()
    checks.append(_check("tailscale", "remote", "ok" if tailscale else "warning",
                         "找到 Tailscale；尚未检查登录、Serve 或手机连接。" if tailscale
                         else "未找到 Tailscale；电脑本地使用不受影响。",
                         "需要手机私人访问时，由本人安装或登录 Tailscale，并按 README 启用 Serve；不要启用 Funnel。"))
    checks.append(_check("real_acceptance", "remote", "pending",
                         "模型权限、平台下载、识别准确性与手机移动网络均未通过本命令验证。",
                         "按 docs/acceptance.md 用本人五条真实收藏逐项验收；先核实模型价格，不自动换用付费模型。"))
    local_ready = not any(check["category"] == "local" and check["status"] == "error" for check in checks)
    model_checks = [check for check in checks if check["category"] == "model"]
    model_status = "invalid" if any(check["status"] == "error" for check in model_checks) else (
        "pending" if any(check["status"] == "pending" for check in model_checks) else "configured")
    return {"schema_version": 1, "local_ready": local_ready, "model_status": model_status,
            "network_checked": False, "checks": checks,
            "next_steps": list(dict.fromkeys(step for check in checks for step in check["next_steps"]))}


def format_text(report: dict) -> str:
    """将诊断报告格式化为可读的中文文本。"""
    model_labels = {"configured": "已填写，账号可用性待实测", "pending": "待配置", "invalid": "需修正"}
    lines = ["练记 · 离线环境诊断（不联网、不调用模型、不创建访问码）",
             (f"本地运行条件：{'通过静态检查' if report['local_ready'] else '需要修复'}；"
              f"模型配置：{model_labels[report['model_status']]}。")]
    lines.extend(f"[{STATUS_LABELS[check['status']]}] {check['id']}：{check['message']}"
                 for check in report["checks"])
    if report["next_steps"]:
        lines.append("下一步：")
        lines.extend(f"{index}. {step}" for index, step in enumerate(report["next_steps"], 1))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """运行离线诊断并输出结果与退出码。"""
    # Windows redirected stdout otherwise uses the system code page, corrupting JSON/Chinese output.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="练记离线环境诊断，不发网络或付费请求。")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出经过脱敏的检查结果")
    args = parser.parse_args(argv)
    report = diagnose()
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else format_text(report))
    if not report["local_ready"]:
        return 1
    return 0 if report["model_status"] == "configured" else 2


if __name__ == "__main__":
    raise SystemExit(main())
