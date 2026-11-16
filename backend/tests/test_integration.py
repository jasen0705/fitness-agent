"""对话版下线视频摄取；历史资料保留且不会在启动时恢复视频任务。"""
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from fitness_agent.api import create_app
from fitness_agent.config import Settings


@pytest.mark.parametrize('method,path', [
    ('GET', '/api/imports/estimate'),
    ('POST', '/api/imports/estimate'),
    ('POST', '/api/imports/link/estimate'),
    ('POST', '/api/imports/link'),
    ('POST', '/api/imports/upload'),
    ('POST', '/api/jobs/old/retry'),
    ('POST', '/api/jobs/old/reorganize'),
    ('GET', '/api/jobs/old/reorganize/estimate'),
])
def test_video_endpoints_retired_without_network_or_writes(tmp_path, monkeypatch, method, path):
    """旧接口在解析参数前返回 410，保留鉴权且不联网、不记费、不改历史记录。"""
    from fitness_agent import media, pipeline

    def unexpected(*args, **kwargs):
        """入口下线后不得触发任何下载、元数据请求或视频分析。"""
        pytest.fail('retired video feature was executed')
    monkeypatch.setattr(media, 'inspect_video_link', unexpected)
    monkeypatch.setattr(pipeline, 'run_job', unexpected)
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, access_token='test'))
    old = {'id': 'old', 'status': 'queued', 'source_id': 'source', 'stage': 'acquiring'}
    app.state.db.put('jobs', 'old', deepcopy(old))
    with TestClient(app) as client:
        assert client.request(method, path, json={}).status_code == 401
        response = client.request(method, path, json={}, headers={'X-Access-Token': 'test'})
        assert response.status_code == 410 and '已移除' in response.json()['detail']
        assert app.state.db.list('jobs') == [old]
        assert not app.state.db.list('sources') and not app.state.db.cost_history()
        assert not list(tmp_path.rglob('*.mp4'))


def test_existing_evidence_still_readable_after_video_removal(tmp_path):
    """对话可继续回查原有资料和本地媒体，不依赖视频导入或分析。"""
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, access_token='test'))
    path = tmp_path/'media'/'source'/'saved.mp4'
    path.parent.mkdir(parents=True)
    path.write_bytes(b'saved-evidence' * 20)
    app.state.db.put('sources', 'source', {'id': 'source', 'title': '已保存资料', 'media_path': str(path)})
    with TestClient(app, headers={'X-Access-Token': 'test'}) as client:
        assert client.get('/api/sources/source').json()['title'] == '已保存资料'
        response = client.get('/api/media/source', headers={'Range': 'bytes=0-9'})
        assert response.status_code == 206 and response.content == path.read_bytes()[:10]
        assert not app.state.db.cost_history()
