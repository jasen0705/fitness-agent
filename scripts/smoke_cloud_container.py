"""仅在 CI 的临时容器中检查合成记录和重启持久性，不调用模型。"""
import json
import struct
import sys
import time
import zlib
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def request(path, *, method='GET', data=None, authenticated=True):
    """连接 CI 回环端口，仅使用固定合成凭据。"""
    headers = {'Origin': 'https://lianji.example'}
    if authenticated:
        headers['X-Access-Token'] = 'synthetic-ci-access-token-only-32'
    if data is not None:
        headers['Content-Type'] = 'application/json'
    req = Request('http://127.0.0.1:8080' + path, method=method, headers=headers,
                  data=json.dumps(data).encode() if data is not None else None)
    with urlopen(req, timeout=5) as response:
        return json.load(response)


def main():
    """检查容器健康、未登录拒绝和持久卷内合成资料的重启保持。"""
    for attempt in range(40):
        try:
            assert request('/healthz', authenticated=False) == {'status': 'ok'}
            break
        except (URLError, ConnectionError, AssertionError):
            if attempt == 39:
                raise
            time.sleep(1)
    try:
        request('/api/status', authenticated=False)
        raise AssertionError('Unauthenticated API was accepted')
    except HTTPError as error:
        assert error.code == 401
    if '--expect-saved' in sys.argv:
        assert request('/api/profile')['goal'] == 'synthetic-persistent-goal'
    else:
        request('/api/profile', method='PUT', data={'goal': 'synthetic-persistent-goal'})
        assert request('/api/profile')['goal'] == 'synthetic-persistent-goal'
    check_image_upload()
    print('Cloud container: health, authentication and persistent synthetic record passed.')


def check_image_upload():
    """上传标准库生成的 720×4096 合成长截图，检查小内存下的解码与存储，不调用模型。"""
    def chunk(kind, data):
        """生成带 CRC 的 PNG 数据块。"""
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))

    width, height = 720, 4096
    image = (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>2I5B', width, height, 8, 2, 0, 0, 0))
             + chunk(b'IDAT', zlib.compress((b'\x00' + b'\x20\x80\x40' * width) * height))
             + chunk(b'IEND', b''))
    boundary = 'lianji-ci-boundary'
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="request_id"\r\n\r\nci-synthetic-image-1\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="synthetic.png"\r\n'
            'Content-Type: image/png\r\n\r\n').encode() + image + f'\r\n--{boundary}--\r\n'.encode()
    req = Request('http://127.0.0.1:8080/api/chat/attachments', data=body, headers={
        'Origin': 'https://lianji.example', 'X-Access-Token': 'synthetic-ci-access-token-only-32',
        'Content-Type': f'multipart/form-data; boundary={boundary}'})
    with urlopen(req, timeout=15) as response:
        assert json.load(response)['kind'] == 'image'


if __name__ == '__main__':
    main()
