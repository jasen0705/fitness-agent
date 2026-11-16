"""无控制台自动恢复：真实检查脚本、子进程窗口行为及健康时不再拉起 PowerShell。"""
import importlib.util
import io
import json
import subprocess
import sys
from types import SimpleNamespace
from urllib.error import URLError

import pytest

from fitness_agent.config import PROJECT_ROOT

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows登录自启动专用入口')


@pytest.fixture
def helper():
    """加载正式无窗口脚本，不执行入口或读取真实服务配置。"""
    spec = importlib.util.spec_from_file_location('chat_autostart_helper', PROJECT_ROOT/'scripts/ensure_chat_running.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_healthy_service_never_creates_child_process(helper, monkeypatch):
    """健康轮询直接退出，避免每两分钟都启动一个控制台程序。"""
    monkeypatch.setattr(helper, 'chat_is_healthy', lambda: True)
    monkeypatch.setattr(helper.subprocess, 'run', lambda *args, **kwargs: pytest.fail('健康时不能启动子进程'))
    assert helper.main() == 0


@pytest.mark.parametrize('body,expected', [
    ({'chat_configured': True, 'chat_coach_backend': 'gymcoach', 'models': {}}, True),
    ({'another_application': True}, False), ([], False),
])
def test_local_probe_bypasses_proxy_and_recognizes_application(helper, monkeypatch, body, expected):
    """本机探测不走代理，其他应用返回200也不冒充练记健康。"""
    response = io.BytesIO(json.dumps(body).encode())
    response.status = 200

    def opener(handler):
        """断言正式调用传入禁用代理的处理器。"""
        assert handler.proxies == {}
        return SimpleNamespace(open=lambda url, timeout: response)

    monkeypatch.setattr(helper, 'build_opener', opener)
    assert helper.chat_is_healthy() is expected


def test_down_service_reports_unhealthy_without_dialog(helper, monkeypatch):
    """连接失败返回恢复分支，不向桌面弹出异常对话框。"""
    def fail(*args, **kwargs):
        """模拟服务未启动。"""
        raise URLError('synthetic connection refused')

    monkeypatch.setattr(helper, 'build_opener', lambda handler: SimpleNamespace(open=fail))
    assert helper.chat_is_healthy() is False


def test_launcher_uses_argument_list_and_create_no_window(helper, monkeypatch, tmp_path):
    """参数含空格仍为原值，禁止创建控制台的标志在进程创建时传入。"""
    root = tmp_path/'project with spaces'

    def run(command, **kwargs):
        """读取正式调用参数，不另写一份启动逻辑。"""
        assert command[-3:] == ['-File', str(root/'scripts/start-background.ps1'), '-Chat']
        assert kwargs['creationflags'] == subprocess.CREATE_NO_WINDOW
        assert kwargs['cwd'] == root and kwargs['stdin'] == subprocess.DEVNULL
        assert kwargs['stderr'] == subprocess.STDOUT and not kwargs.get('shell')
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(helper.subprocess, 'run', run)
    assert helper.run_launcher(root) == 0


def test_failed_recovery_logs_instead_of_raising_on_desktop(helper, monkeypatch, tmp_path):
    """恢复异常交给计划任务退出码及日志，不留下看不到的未处理异常。"""
    monkeypatch.setattr(helper, 'PROJECT_ROOT', tmp_path)
    monkeypatch.setattr(helper, 'chat_is_healthy', lambda: False)

    def fail():
        """模拟启动器丢失或拒绝启动。"""
        raise OSError('synthetic launch failure')

    monkeypatch.setattr(helper, 'run_launcher', fail)
    assert helper.main() == 1
    assert 'synthetic launch failure' in (tmp_path/'.cache/server/autostart.log').read_text(encoding='utf-8')


def test_actual_recovery_child_has_no_console_window(helper, tmp_path):
    """实际运行正式启动函数，让合成 PowerShell 子进程自查控制台句柄为0。"""
    root = tmp_path/'windowless project'
    (root/'scripts').mkdir(parents=True)
    output = root/'console-handle.txt'
    literal = str(output).replace("'", "''")
    script = """param([switch]$Chat)
Add-Type -Name ConsoleProbe -Namespace LianjiTest -MemberDefinition '[System.Runtime.InteropServices.DllImport("kernel32.dll")] public static extern System.IntPtr GetConsoleWindow();'
"""+f"[IO.File]::WriteAllText('{literal}', [LianjiTest.ConsoleProbe]::GetConsoleWindow().ToInt64().ToString())\n"
    (root/'scripts/start-background.ps1').write_text(script, encoding='utf-8-sig')
    assert helper.run_launcher(root) == 0
    assert output.read_text() == '0'


def test_actual_pythonw_entry_has_no_console(tmp_path):
    """检查虚拟环境窗口版解释器的真实跳转后进程也没有控制台。"""
    output = tmp_path/'pythonw-console.json'
    probe = tmp_path/'probe.py'
    probe.write_text("import ctypes,json\nfrom pathlib import Path\n"+
        f"Path({str(output)!r}).write_text(json.dumps({{'console':ctypes.windll.kernel32.GetConsoleWindow()}}))\n", encoding='utf-8')
    result = subprocess.run([str(PROJECT_ROOT/'.venv/Scripts/pythonw.exe'), str(probe)],
        creationflags=subprocess.CREATE_NO_WINDOW, timeout=20)
    assert result.returncode == 0 and json.loads(output.read_text())['console'] == 0
