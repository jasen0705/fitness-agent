"""饮食多模态输入：真实本地解码、来源基准、确认边界、鉴权和失败重试。"""
import io
import struct
import threading
import wave
import zlib
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from fitness_agent.api import create_app
from fitness_agent.config import Settings
from fitness_agent.personal_intakes import IntakeObservation, normalize_upload, observed_meal
from fitness_agent.providers import ProviderError


def png():
    """纯色合成PNG仅作解码夹具，不作为营养视觉准确性样本。"""
    def chunk(kind, data):
        """生成标准PNG区块和校验和。"""
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>2I5B', 32, 32, 8, 2, 0, 0, 0)) + chunk(b'IDAT', zlib.compress((b'\0' + b'\x80\xb0\x70' * 32) * 32)) + chunk(b'IEND', b'')


def audio():
    """一秒静音只验证文件流程，模型转写由隔离夹具提供。"""
    output = io.BytesIO()
    with wave.open(output, 'wb') as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b'\0' * 32000)
    return output.getvalue()


@pytest.fixture
def setup(tmp_path, monkeypatch):
    """模型完全隔离，仍走正式上传、领域处理和确认接口。"""
    calls = []
    observation = {'items': [{'name': '合成牛奶', 'grams': 200.0, 'portion_basis': 'reported', 'nutrient_basis': 'per_100g',
                    'protein': 3.0, 'carbs': 5.0, 'fat': 2.0, 'observed_text': '合成标签每100克3/5/2'}], 'warnings': []}

    class FakeProvider:
        """只提供可控制响应，不作真实模型正确率证明。"""
        fail = False
        started = None
        release = None
        transcript = '我喝了合成牛奶200克'

        def __init__(self, settings, db):
            """沿用真实数据库缓存以观察重试的稳定请求键。"""
            self.db = db

        def transcribe(self, path, offset, duration, key):
            """有缓存时不重复记录外部语音调用。"""
            if cached := self.db.cache_get(key):
                return cached
            calls.append(('asr', key, str(path)))
            result = {'text': self.transcript, 'warnings': []}
            self.db.cache_set(key, result)
            return result

        def json_completion(self, prompt, schema, frames, key, max_tokens):
            """保留请求结构供断言，必要时模拟中断或并发阻塞。"""
            if cached := self.db.cache_get(key):
                return cached
            calls.append(('vision', key, prompt, frames))
            if self.started:
                self.started.set()
                assert self.release.wait(5)
            if self.fail:
                raise ProviderError('合成供应商失败')
            result = deepcopy(observation)
            self.db.cache_set(key, result)
            return result

        def close(self):
            """夹具没有外部连接需要关闭。"""

    monkeypatch.setattr('fitness_agent.personal_intakes.BailianProvider', FakeProvider)
    settings = Settings(_env_file=None, data_dir=tmp_path, access_token='intake-test', api_key='test-only',
                        vision_input_per_million=1, vision_output_per_million=2, asr_per_minute=.1)
    app = create_app(settings, run_workers=False)
    with TestClient(app) as client:
        client.headers['X-Access-Token'] = 'intake-test'
        yield app, client, calls, observation, FakeProvider


def upload(client, request='intake-test-01', filename='meal.png', content=None, **changes):
    """日期和餐次来自本人表单，不依赖模型猜测。"""
    data = {'request_id': request, 'event_date': '2026-10-17', 'meal': 'breakfast', 'notes': '合成软件验收'} | changes
    return client.post('/api/personal-intakes', data=data, files={'file': (filename, png() if content is None else content)})


def test_image_upload_analyze_edit_and_confirm_are_separate(setup):
    """上传不付费，识别不入账；本人修改并采用后才写一条可追溯事实。"""
    app, client, calls, _, _ = setup
    result = upload(client)
    assert result.status_code == 200, result.text
    source = result.json()
    assert source['status'] == 'uploaded' and source['estimate']['configured'] and calls == []
    assert 'media_name' not in source and 'request_payload' not in source
    assert client.get(f"/api/personal-intakes/{source['id']}/media").headers['content-type'].startswith('image/jpeg')
    result = client.post(f"/api/personal-intakes/{source['id']}/analyze")
    assert result.status_code == 200, result.text
    source = result.json()
    candidate = source['proposal']
    assert source['status'] == 'review' and candidate['status'] == 'pending'
    assert candidate['source_kind'] == 'image' and candidate['record']['use_for_planning'] is False
    assert candidate['record']['items'][0]['estimated'] and not app.state.db.list('nutrition_day_reviews')
    assert client.get('/api/personal-records').json()['total'] == 0
    assert len(calls) == 1 and 'timestamp' not in calls[0][3][0]
    assert 'medical_notes' not in calls[0][2] and 'weight_kg' not in calls[0][2]
    edited = candidate['record']
    edited['items'][0]['grams'] = 250
    saved = client.post(f"/api/personal-record-proposals/{candidate['id']}/confirm", json={'record': edited, 'use_for_planning': True})
    assert saved.status_code == 200, saved.text
    record = saved.json()['saved_record']
    assert record['totals']['protein']['known_grams'] == 7.5
    assert source['id'] in record['source_text'] and '未核对' in record['source_text']
    assert client.post(f"/api/personal-record-proposals/{candidate['id']}/confirm", json={'use_for_planning': True}).json()['record_id'] == record['id']
    assert client.get('/api/personal-records').json()['total'] == 1
    assert client.get(f"/api/personal-intakes/{source['id']}").json()['proposal']['status'] == 'confirmed'
    assert client.post(f"/api/personal-intakes/{source['id']}/analyze").json()['proposal']['status'] == 'confirmed' and len(calls) == 1


def test_same_upload_is_idempotent_and_conflicting_metadata_cannot_replace_source(setup):
    """相同编号重试不会覆盖来源，另一日期/内容必须新建输入。"""
    _, client, calls, _, _ = setup
    first = upload(client).json()
    assert upload(client).json()['id'] == first['id']
    assert upload(client, event_date='2026-10-18').status_code == 409
    assert upload(client, content=b'other').status_code == 409
    assert len(client.get('/api/personal-intakes').json()['items']) == 1 and calls == []


@pytest.mark.parametrize('filename,content,status', [('bad.txt', b'hi', 422), ('empty.png', b'', 422), ('bad.png', b'<svg/>', 422),
    ('source.wav', b'#EXTM3U\nhttp://127.0.0.1/private', 422), ('large.png', b'x' * (10 * 1024**2 + 1), 413)],
    ids=['unsupported', 'empty', 'invalid-image', 'playlist', 'size-limit'])
def test_upload_rejects_empty_wrong_large_and_playlists_without_model(setup, filename, content, status):
    """边界失败清理本轮临时文件，不能触发模型或访问素材里的地址。"""
    app, client, calls, _, _ = setup
    assert upload(client, filename=filename, content=content).status_code == status
    assert not list((app.state.settings.data_dir / 'personal-intakes').glob('upload-*')) and calls == []
    assert not app.state.db.list('personal_intakes')


def test_audio_preserves_transcript_and_retries_only_failed_stage(setup):
    """ASR已完成而结构化失败时保留原文，重试复用同一ASR缓存键。"""
    _, client, calls, _, provider = setup
    source = upload(client, filename='spoken.wav', content=audio()).json()
    assert source['duration_seconds'] == 1
    provider.fail = True
    failed = client.post(f"/api/personal-intakes/{source['id']}/analyze").json()
    assert failed['status'] == 'failed' and failed['transcript'] == '我喝了合成牛奶200克' and failed['proposal'] is None
    provider.fail = False
    retried = client.post(f"/api/personal-intakes/{source['id']}/analyze").json()
    assert retried['status'] == 'review' and retried['proposal']['source_kind'] == 'audio'
    assert '自动转写' in retried['proposal']['source_quote']
    assert len([row for row in calls if row[0] == 'asr']) == 1
    assert len({row[1] for row in calls if row[0] == 'vision'}) == 1


@pytest.mark.parametrize('basis,reference,expected', [('per_100g', None, 3), ('per_serving', 30.0, 10),
    ('per_serving', None, None), ('per_100ml', None, None), ('unknown', None, None), ('model_per_100g', None, 3)])
def test_nutrient_basis_controls_conversion_and_unknowns(basis, reference, expected):
    """不能把毫升、未知份克数或营养基准猜成每百克；标签机器识别仍是估计。"""
    result = IntakeObservation(items=[{'name': '合成食物', 'grams': 250.0, 'portion_basis': 'unknown',
        'nutrient_basis': basis, 'reference_grams': reference, 'protein': 3.0}])
    record, warnings = observed_meal({'kind': 'image', 'event_date': '2026-10-17', 'meal': 'other'}, result)
    item = record['items'][0]
    assert item['grams'] is None and item['protein_per_100g'] == expected and item['carbs_per_100g'] is None and item['estimated']
    if expected is None:
        assert warnings


def test_invalid_nutrient_sum_is_not_saved_as_real_composition():
    """矛盾数值不靠候选身份放行到错误算术，保留食物并要求核对。"""
    result = IntakeObservation(items=[{'name': '合成食物', 'nutrient_basis': 'per_100g', 'protein': 70.0, 'carbs': 50.0}])
    record, warnings = observed_meal({'kind': 'image', 'event_date': '2026-10-17', 'meal': 'other'}, result)
    assert record['items'][0]['protein_per_100g'] is None and warnings


@pytest.mark.parametrize('numbers,expected', [((6.0, 10.0, 4.0), (None, None, None)), ((3.0, 5.0, 2.0), (3, 5, 2))])
def test_live_regression_never_double_scales_literal_per_100g_values(numbers, expected):
    """真实调用曾将200克总量冒充每百克；冲突留空而非再次乘二或擅自纠正。"""
    text = '早餐喝了牛奶200克，包装标签每100克蛋白质3克、碳水化合物5克、脂肪2克'
    result = IntakeObservation(items=[{'name': '牛奶', 'grams': 200.0, 'portion_basis': 'reported',
        'nutrient_basis': 'per_100g', 'observed_text': text, **dict(zip(('protein', 'carbs', 'fat'), numbers, strict=True))}])
    record, warnings = observed_meal({'kind': 'audio', 'event_date': '2026-10-17', 'meal': 'other', 'transcript': text, 'notes': ''}, result)
    item = record['items'][0]
    assert tuple(item[key+'_per_100g'] for key in ('protein', 'carbs', 'fat')) == expected
    assert len(warnings) == (3 if expected[0] is None else 0)


def test_empty_recognition_and_rejection_never_write_actual_meals(setup):
    """非食物不产生占位餐；取消候选不会改变事实。"""
    _, client, _, observation, _ = setup
    source = upload(client).json()
    observation['items'] = []
    result = client.post(f"/api/personal-intakes/{source['id']}/analyze").json()
    assert result['status'] == 'no_match' and result['proposal'] is None
    assert client.get('/api/personal-records').json()['total'] == 0


def test_no_match_retry_reuses_paid_response_without_fabricating_a_meal(setup):
    """明确重试相同输入仍复用缓存，不能为第二次点击编出示例食物。"""
    _, client, calls, observation, _ = setup
    observation['items'] = []
    source = upload(client).json()
    for _ in range(2):
        result = client.post(f"/api/personal-intakes/{source['id']}/analyze").json()
        assert result['status'] == 'no_match' and result['proposal'] is None
    assert len(calls) == 1 and client.get('/api/personal-records').json()['total'] == 0


def test_audio_vocabulary_change_cannot_replay_transcript_from_another_request(setup):
    """热词属于ASR请求，改热词后不能把旧转写当成新请求完成。"""
    app, client, calls, _, provider = setup
    source = upload(client, filename='spoken.wav', content=audio()).json()
    provider.fail = True
    assert client.post(f"/api/personal-intakes/{source['id']}/analyze").json()['status'] == 'failed'
    app.state.settings.asr_vocabulary = {'牛奶': 5}
    provider.fail = False
    assert client.post(f"/api/personal-intakes/{source['id']}/analyze").json()['status'] == 'review'
    assert len([row for row in calls if row[0] == 'asr']) == 2


def test_long_transcript_preserves_qualifiers_without_cutting_a_false_quote(setup):
    """长来源完整留档，候选仅保留定位，不能截掉末尾否定后冒充原话。"""
    _, client, _, _, provider = setup
    provider.transcript = '合成牛奶' + '补充资料。'*600 + '但这并不是已经吃过的记录。'
    source = upload(client, filename='long-words.wav', content=audio()).json()
    result = client.post(f"/api/personal-intakes/{source['id']}/analyze").json()
    assert result['status'] == 'review' and result['transcript'] == provider.transcript
    quote = result['proposal']['source_quote']
    assert '不作截断摘抄' in quote and source['id'] in quote and '补充资料' not in quote


def test_authentication_and_budget_block_before_provider(setup):
    """来源媒体同样鉴权，预算不够不能先转写再假装免费失败。"""
    app, client, calls, _, _ = setup
    source = upload(client).json()
    app.state.db.monthly_budget = .001
    assert client.post(f"/api/personal-intakes/{source['id']}/analyze").status_code == 409
    assert not calls
    client.headers.clear()
    for path in ('/api/personal-intakes', f"/api/personal-intakes/{source['id']}", f"/api/personal-intakes/{source['id']}/media"):
        assert client.get(path).status_code == 401


def test_concurrent_analyze_requests_share_one_execution(setup):
    """第二次点击只返回处理中状态，不创建第二次模型调用或候选。"""
    app, client, calls, _, provider = setup
    source = upload(client).json()
    provider.started, provider.release = threading.Event(), threading.Event()
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(client.post, f"/api/personal-intakes/{source['id']}/analyze")
            assert provider.started.wait(5)
            second = client.post(f"/api/personal-intakes/{source['id']}/analyze")
            assert second.json()['status'] == 'processing'
            provider.release.set()
            assert first.result(5).json()['status'] == 'review'
    finally:
        provider.release.set()
    assert len(calls) == 1 and len(app.state.db.list('personal_record_proposals')) == 1


def test_audio_limit_checked_before_remote_call(tmp_path):
    """超过两分钟的音频在本机探测阶段拒绝。"""
    path = tmp_path / 'long.wav'
    with wave.open(str(path), 'wb') as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b'\0' * (16000 * 2 * 121))
    with pytest.raises(RuntimeError, match='120'):
        normalize_upload(path, tmp_path / 'out.wav', 'audio')


def test_request_limit_runs_before_multipart_parser_even_with_forged_size(setup):
    """不能先把任意大饮食文件写入multipart缓存再执行10MB校验。"""
    app, client, calls, _, _ = setup
    response = client.post('/api/personal-intakes', content=b'x', headers={'Content-Length': str(12*1024**2)})
    assert response.status_code == 413
    response = client.post('/api/personal-intakes', content=b'x' * (12*1024**2),
        headers={'Content-Length': '0', 'Content-Type': 'multipart/form-data; boundary=limited'})
    assert response.status_code == 413
    assert not calls and not (app.state.settings.data_dir/'personal-intakes').exists()
