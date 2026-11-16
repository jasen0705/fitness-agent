"""保留长截图文字分辨率，按同一张图片的有序局部提交视觉识别。"""
import math

from .media import MediaError, _run
from .personal_intakes import normalize_upload

TILE_HEIGHT = 1536
TILE_STEP = 1472
MAX_TILES = 8


def normalize_chat_upload(path, output, kind):
    """普通附件沿用原校验；长图按宽度保留字形，不把整张长图压到1536像素高。"""
    metadata = normalize_upload(path, output, kind)
    if kind != 'image' or metadata['height'] <= metadata['width'] * 2:
        return metadata
    width = min(metadata['width'], 1280)
    height = max(2, round(metadata['height'] * width / metadata['width'] / 2) * 2)
    tiles = max(1, math.ceil((height - (TILE_HEIGHT - TILE_STEP)) / TILE_STEP))
    if tiles > MAX_TILES:
        raise MediaError('截图过长，请分成两张发送，以保证逐组文字清晰')
    _run(['ffmpeg', '-y', '-v', 'error', '-protocol_whitelist', 'file,pipe',
          '-i', str(path), '-frames:v', '1', '-vf', f'scale={width}:{height}',
          '-map_metadata', '-1', str(output)], timeout=30)
    return {**metadata, 'normalized_width': width, 'normalized_height': height, 'detail_tiles': tiles}


def image_count(source):
    """报价按实际图片数预留：普通图一张，长图包括总览和全部局部。"""
    return 1 + source.get('detail_tiles', 0)


def image_frames(path, source):
    """只从已校验的本机图片生成裁片；重叠仅用于读跨边界行，不增加训练组数。"""
    if not source.get('detail_tiles'):
        return [{'path': str(path), 'max_side': 1536}]
    overview = path.with_name('overview.jpg')
    _run(['ffmpeg', '-y', '-v', 'error', '-i', str(path), '-frames:v', '1', '-vf',
          'scale=1536:1536:force_original_aspect_ratio=decrease', str(overview)], timeout=30)
    result = [{'path': str(overview), 'max_side': 1536}]
    for index in range(source['detail_tiles']):
        y = index * TILE_STEP
        height = min(TILE_HEIGHT, source['normalized_height'] - y)
        tile = path.with_name(f'detail-{index}.jpg')
        _run(['ffmpeg', '-y', '-v', 'error', '-i', str(path), '-frames:v', '1', '-vf',
              f"crop={source['normalized_width']}:{height}:0:{y}", str(tile)], timeout=30)
        result.append({'path': str(tile), 'max_side': 1536})
    return result
