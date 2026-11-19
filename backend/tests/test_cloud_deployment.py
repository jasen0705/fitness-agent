"""分离部署的来源、鉴权和健康检查验收，仅使用临时合成库。"""
import pytest
from fastapi.testclient import TestClient

from fitness_agent.api import SESSION_COOKIE, create_app, private_entry_token
from fitness_agent.config import Settings


@pytest.fixture
def client(tmp_path):
    """创建只接受一个合成 PWA 来源的后端，不启动任务恢复或请求模型。"""
    settings = Settings(_env_file=None, data_dir=tmp_path, access_token='private-test-token' * 2,
                        allowed_origins=['https://lianji.example'])
    return TestClient(create_app(settings, run_workers=False))


def test_local_pwa_files_do_not_fall_back_to_html(tmp_path):
    """浏览器更新所需的静态文件返回原内容，缺失文件与未知 API 都返回 404。"""
    dist = tmp_path / 'dist'
    (dist / 'assets').mkdir(parents=True)
    (dist / 'index.html').write_text('app shell', encoding='utf-8')
    for name in ('sw.js', 'workbox-build.js', 'manifest.webmanifest', 'icons/pwa-192.png'):
        resource = dist / name
        resource.parent.mkdir(exist_ok=True)
        resource.write_bytes(name.encode())
    settings = Settings(_env_file=None, data_dir=tmp_path / 'data')
    app = create_app(settings, frontend_dir=dist, run_workers=False, require_access_code=False)
    with TestClient(app) as browser:
        for path in ('sw.js', 'workbox-build.js', 'manifest.webmanifest', 'icons/pwa-192.png'):
            assert browser.get('/' + path).content == path.encode()
        assert browser.get('/missing.js').status_code == 404
        assert browser.get('/api/missing.js').status_code == 404
        page = browser.get('/board')
        assert page.text == 'app shell' and page.headers['cache-control'] == 'no-cache'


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


@pytest.fixture
def device(client):
    """使用 HTTPS 测试设备，按浏览器规则携带 Secure Cookie。"""
    client.base_url = 'https://lianji.example'
    return client


def test_private_entry_remembers_device_without_exposing_server_key(device):
    """私密入口换取安全 Cookie；后续不带访问头也能访问，JSON 不回传凭据。"""
    key = 'private-test-token' * 2
    identity = device.get('/api/status', headers={'X-Access-Token': key}).json()['workspace_id']
    response = device.post('/api/auth/session', headers={'X-Private-Entry': private_entry_token(key)})
    assert response.status_code == 200
    cookie = response.headers['set-cookie']
    assert all(part in cookie for part in ('HttpOnly', 'Secure', 'SameSite=strict', 'Path=/', 'Max-Age='))
    assert key not in cookie
    assert response.headers['cache-control'] == 'no-store'
    assert response.json() == {'ok': True}
    status = device.get('/api/status')
    assert status.status_code == 200
    assert status.json()['workspace_id'] == identity
    assert private_entry_token(key) not in status.text
    assert device.get('/api/status', headers={'X-Access-Token': 'wrong'}).status_code == 401


def test_private_entry_page_is_public_but_never_contains_credentials(device):
    """仅引导页免登录，不包含凭据，不缓存，也不能直接获得个人数据或 Cookie。"""
    response = device.get('/api/auth/entry')
    assert response.status_code == 200
    assert response.headers['content-type'].startswith('text/html')
    assert response.headers['cache-control'] == 'no-store'
    assert 'set-cookie' not in response.headers
    assert 'private-test-token' not in response.text
    assert private_entry_token('private-test-token' * 2) not in response.text
    assert device.get('/api/status').status_code == 401
    assert device.post('/api/auth/entry').status_code == 401


@pytest.mark.parametrize('entry', ['', 'invalid', '\xff'])
def test_invalid_private_entry_cannot_create_session(device, entry):
    """无效入口不能生成 Cookie，异常字符也不得触发服务器错误。"""
    response = device.post('/api/auth/session', headers=[(b'X-Private-Entry', entry.encode('latin1'))])
    assert response.status_code == 401
    assert 'set-cookie' not in response.headers
    assert device.get('/api/status').status_code == 401


def test_private_session_preserves_origin_guard_and_can_logout(device):
    """Cookie 登录不能绕过来源约束；退出清除设备授权，原头部客户端仍可使用。"""
    key = 'private-test-token' * 2
    headers = {'X-Private-Entry': private_entry_token(key)}
    assert device.post('/api/auth/session', headers={**headers, 'Origin': 'https://other.example'}).status_code == 403
    assert not device.cookies.get(SESSION_COOKIE)
    assert device.post('/api/auth/session', headers=headers).status_code == 200
    assert device.delete('/api/auth/session', headers={'Origin': 'https://other.example'}).status_code == 403
    assert device.get('/api/status').status_code == 200
    assert device.delete('/api/auth/session').status_code == 200
    assert device.get('/api/status').status_code == 401
    assert device.get('/api/status', headers={'X-Access-Token': key}).status_code == 200


def test_private_link_does_not_replace_api_header_authentication(device):
    """入口凭据仅用于会话兑换，不能直接作为原 API 访问密钥使用。"""
    entry = private_entry_token('private-test-token' * 2)
    assert device.get('/api/status', headers={'X-Access-Token': entry}).status_code == 401
    assert device.get('/api/status', headers={'X-Private-Entry': entry}).status_code == 401
