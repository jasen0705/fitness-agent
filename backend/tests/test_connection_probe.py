"""连接脚本只做离线协议和密钥保护测试，不消耗模型额度。"""
import importlib.util
from datetime import date

import httpx
import pytest

from fitness_agent.config import PROJECT_ROOT, Settings


@pytest.fixture
def probe(monkeypatch):
    """加载手动脚本并注入合成配置，避免读取本人密钥、试用设置或发出外网请求。"""
    spec = importlib.util.spec_from_file_location('connection_probe', PROJECT_ROOT/'scripts/check_model_connections.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    settings = Settings(_env_file=None, chat_api_base_url='https://api.deepseek.com',
        chat_api_key='CHAT-PRIVATE', chat_model='deepseek-flash', jev_api_base_url='https://api.typesafe.ai',
        jev_api_key='JEV-PRIVATE', api_key='VISION-PRIVATE', jev_trial_until=None)
    monkeypatch.setattr(module, 'Settings', lambda: settings)
    return module, settings


def test_preview_sends_no_request_or_keys(probe, monkeypatch, capsys):
    """预览不创建网络客户端，配置存在不冒充真实连接成功。"""
    module, _ = probe

    def forbidden(**kwargs):
        """任何误触网络客户端的路径都让离线测试失败。"""
        raise AssertionError('preview must not create HTTP client')

    monkeypatch.setattr(module.httpx, 'Client', forbidden)
    assert module.main([]) == 0
    output = capsys.readouterr().out
    assert '预览模式未发送请求' in output and 'HTTP 200' not in output
    assert 'PRIVATE' not in output


def test_chat_402_and_jev_200_are_separate_and_errors_redact_keys(probe, monkeypatch, capsys):
    """一次主对话失败仍测试JEV；两种协议与密钥分别发送，错误回显中的密钥被遮盖。"""
    module, _ = probe
    calls = []

    def handle(request):
        """模拟独立服务返回，不将可用JEV伪装为主对话恢复。"""
        calls.append(request.url.host)
        if request.url.host == 'api.deepseek.com':
            assert request.url.path == '/chat/completions'
            assert request.headers['authorization'] == 'Bearer CHAT-PRIVATE'
            return httpx.Response(402, json={'error': {'message': '余额不足 CHAT-PRIVATE'}})
        assert request.url.path == '/v1/systemone'
        assert request.headers['authorization'] == 'Bearer JEV-PRIVATE'
        return httpx.Response(200, json={'model': 'synthetic-jev',
            'answers': {'connection_marker': {'type': 'noul', 'noul': .99}}})

    real_client = module.httpx.Client
    monkeypatch.setattr(module.httpx, 'Client', lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs))
    assert module.main(['--live']) == 1
    assert calls == ['api.deepseek.com', 'api.typesafe.ai']
    output = capsys.readouterr().out
    assert 'HTTP 402' in output and '有效JEV响应' in output and 'HTTP 200' in output
    assert 'PRIVATE' not in output and '[密钥已隐藏]' in output


@pytest.mark.parametrize('body', [{'choices': []}, {'answers': {}, 'model': 'synthetic-jev'}])
def test_http_200_with_invalid_protocol_is_not_success(probe, monkeypatch, capsys, body):
    """HTTP200但缺少回答或语义字段时明确失败，不生成假绿灯。"""
    module, _ = probe
    real_client = module.httpx.Client
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    monkeypatch.setattr(module.httpx, 'Client', lambda **kwargs: real_client(transport=transport, **kwargs))
    service = 'chat' if 'choices' in body else 'jev'
    assert module.main(['--service', service, '--live']) == 1
    assert '响应结构或内容无效' in capsys.readouterr().out


def test_missing_key_is_not_borrowed_from_other_provider(probe, capsys):
    """跨服务无主对话密钥时不能偷用视觉密钥。"""
    module, settings = probe
    settings.chat_api_key = ''
    assert module.main(['--service', 'chat']) == 1
    assert '缺少此服务的密钥' in capsys.readouterr().out


def test_expired_jev_trial_sends_no_request(probe, monkeypatch, capsys):
    """本地试用截止约束仍生效，不能用诊断脚本绕过已到期设置。"""
    module, settings = probe
    settings.jev_trial_until = date(2020, 1, 1)

    def forbidden(**kwargs):
        """过期时创建HTTP客户端也视为失败。"""
        raise AssertionError('expired trial must not create HTTP client')

    monkeypatch.setattr(module.httpx, 'Client', forbidden)
    assert module.main(['--service', 'jev', '--live']) == 1
    assert '试用期已到期，未发送请求' in capsys.readouterr().out


def test_network_failure_is_bounded_and_does_not_echo_credentials(probe, monkeypatch, capsys):
    """连接失败只报告异常类型，不回显可能含凭据的异常正文，也不自动重试。"""
    module, _ = probe
    calls = []

    def handle(request):
        """合成连接错误中包含私有串，验证不会原样输出。"""
        calls.append(request)
        raise httpx.ConnectError('JEV-PRIVATE', request=request)

    real_client = module.httpx.Client
    monkeypatch.setattr(module.httpx, 'Client', lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs))
    assert module.main(['--service', 'jev', '--live']) == 1 and len(calls) == 1
    output = capsys.readouterr().out
    assert 'ConnectError' in output and 'PRIVATE' not in output
