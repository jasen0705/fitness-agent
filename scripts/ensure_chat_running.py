"""由 pythonw 执行本机健康检查，仅异常时以无控制台方式调用现有恢复脚本。"""
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

PROJECT_ROOT = Path(__file__).resolve().parents[1]
STATUS_URL = "http://127.0.0.1:8777/api/status"


def chat_is_healthy():
    """直接读取本机状态，不经过代理、不调用模型，也不启动任何子进程。"""
    try:
        with build_opener(ProxyHandler({})).open(STATUS_URL, timeout=3) as response:
            status = json.load(response)
            return response.status == 200 and isinstance(status, dict) and {"chat_configured", "chat_coach_backend", "models"} <= status.keys()
    except (URLError, OSError, ValueError):
        return False


def run_launcher(project_root=PROJECT_ROOT):
    """只在需要恢复时运行 PowerShell，从进程创建时禁止分配控制台，输出写本机日志。"""
    log_path = project_root / ".cache/server/autostart.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    command = [str(Path(os.environ["WINDIR"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"),
        "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", str(project_root / "scripts/start-background.ps1"), "-Chat"]
    with log_path.open("a", encoding="utf-8") as log:
        log.write(f"[{datetime.now(timezone.utc).isoformat()}] Checking service recovery\n")
        log.flush()
        result = subprocess.run(command, cwd=project_root, stdin=subprocess.DEVNULL,
            stdout=log, stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW, timeout=90)
    return result.returncode


def main():
    """健康时安静退出，失败时让计划任务记录非零退出码；运行错误留在恢复日志。"""
    if chat_is_healthy():
        return 0
    try:
        return run_launcher()
    except (OSError, subprocess.TimeoutExpired) as error:
        log_path = PROJECT_ROOT / ".cache/server/autostart.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as log:
            log.write(f"[{datetime.now(timezone.utc).isoformat()}] Recovery failed: {error}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
