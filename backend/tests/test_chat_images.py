"""真实解码及裁片尺寸验证，不调用模型。"""
import json
import struct
import zlib

from fitness_agent.chat_images import image_count, image_frames, normalize_chat_upload
from fitness_agent.media import _run


def test_long_image_keeps_text_resolution_and_quotes_every_tile(tmp_path):
    """3600像素长图保留原高度，裁片覆盖到末尾，报价计入总览和三张局部。"""
    def chunk(kind, content):
        """生成独立PNG夹具，避免测试依赖个人文件或额外图像库。"""
        return struct.pack('!I', len(content)) + kind + content + struct.pack('!I', zlib.crc32(kind + content))
    path, output = tmp_path/'long.png', tmp_path/'media.jpg'
    path.write_bytes(b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('!2I5B', 800, 3600, 8, 2, 0, 0, 0))
                     + chunk(b'IDAT', zlib.compress((b'\0' + b'\xff'*2400)*3600)) + chunk(b'IEND', b''))
    source = normalize_chat_upload(path, output, 'image')
    assert source['normalized_height'] == 3600 and source['detail_tiles'] == 3
    frames = image_frames(output, source)
    assert image_count(source) == len(frames) == 4
    streams = [json.loads(_run(['ffprobe', '-v', 'error', '-show_streams', '-of', 'json', frame['path']]).stdout)['streams'][0] for frame in frames]
    sizes = [(stream['width'], stream['height']) for stream in streams]
    assert sizes[1:] == [(800, 1536), (800, 1536), (800, 656)]
