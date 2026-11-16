"""分离部署的来源、鉴权和健康检查验收，仅使用临时合成库。"""
import pytest
from fastapi.testclient import TestClient

from fitness_agent.api import create_app
from fitness_agent.config import Settings


@pytest.fixture
def client(tmp_path):
    """创建只接受一个合成 PWA 来源的后端，不启动任务恢复或请求模型。"""
    settings = Settings(_env_file=None, data_dir=tmp_path, access_token='private-test-token' * 2,
                        allowed_origins=['https://lianji.example'])
    return TestClient(create_app(settings, run_workers=False))


def test_pwa_preflight_and_authenticated_read(client):
    """预检不需要访问码，实际读取必须同时满足来源与访问码。"""
    headers = {'Origin': 'https://lianji.example'}
    response = client.options('/api/status', headers={**headers,
        'Access-Control-Request-Method': 'GET', 'Access-Control-Request-Headers': 'X-Access-Token'})
    assert response.status_code == 200
    assert response.headers['access-control-allow-origin'] == 'https://lianji.example'
    response = client.get('/api/status', headers=headers)
    assert response.status_code == 401
    assert response.headers['access-control-allow-origin'] == 'https://lianji.example'
    response = client.get('/api/status', headers={**headers, 'X-Access-Token': 'private-test-token' * 2})
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'


def test_unlisted_origin_is_rejected(client):
    """其他域名即使带有效码也不能绕过原有来源检查。"""
    response = client.get('/api/status', headers={'Origin': 'https://other.example',
                                                 'X-Access-Token': 'private-test-token' * 2})
    assert response.status_code == 403
    assert 'access-control-allow-origin' not in response.headers


@pytest.mark.parametrize('origin', ['*', 'https://*.vercel.app', 'https://lianji.example/path',
                                   'http://public.example', 'https://user:password@lianji.example'])
def test_origins_must_be_exact(origin):
    """云端来源必须是精确 HTTPS 地址，不允许通配或路径混淆。"""
    with pytest.raises(ValueError):
        Settings(_env_file=None, allowed_origins=[origin])


def test_cloud_entry_requires_private_configuration(monkeypatch, tmp_path):
    """云端入口拒绝缺失凭据，健康检查不公开任何业务资料。"""
    from fitness_agent import cloud

    settings = Settings(_env_file=None, data_dir=tmp_path, allowed_origins=['https://lianji.example'])
    monkeypatch.setattr(cloud, 'Settings', lambda: settings)
    with pytest.raises(ValueError, match='FITNESS_ACCESS_TOKEN'):
        cloud.create_cloud_app()
    settings.access_token = 'private-test-token' * 2
    client = TestClient(cloud.create_cloud_app())
    assert client.get('/healthz').json() == {'status': 'ok'}
    assert client.get('/api/status').status_code == 401
