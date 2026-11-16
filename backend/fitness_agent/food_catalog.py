"""版本固定的离线食物库：中文辅助检索、明确条目与每百克来源，不推断实际食物身份。"""
import hashlib
import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

from fastapi import HTTPException, Query
from pydantic import Field

from .models import StrictModel

MACROS = ('protein_per_100g', 'carbs_per_100g', 'fat_per_100g')
DATA = Path(__file__).with_name('data')
CATALOG_SHA256 = '79bd9c39c5b54e4b465ba219e1031d380d9ea37aac22f3cad365a414e38da419'


class FoodReference(StrictModel):
    """关联固定版本和原始编号，不接受客户端伪造来源名称、网址或营养快照。"""
    id: str = Field(pattern=r'^\d{6,7}$')
    version: str = Field(min_length=8, max_length=80)


class FoodSearch(StrictModel):
    """仅查询公开食物目录，不附带个人记录；多结果必须核对，不自动选中。"""
    query: str = Field(default='', max_length=120)
    limit: int = Field(default=5, ge=1, le=20, strict=True)


@lru_cache(maxsize=1)
def catalog():
    """固定目录驻内存，部署与复跑校验哈希；旧记录不随在线服务或数据更新漂移。"""
    raw = (DATA/'food-catalog-sr-legacy-v1.json').read_text(encoding='utf-8').encode('utf-8')
    if hashlib.sha256(raw).hexdigest() != CATALOG_SHA256:
        raise ValueError('食物目录校验失败，请恢复固定数据版本')
    data = json.loads(raw)
    aliases = json.loads((DATA/'food-aliases-zh-v1.json').read_text(encoding='utf-8'))
    foods = {row['id']: row for row in data.pop('foods')}
    assert len(foods) == 7793 and set(aliases['names']) <= foods.keys()
    return data, foods, aliases


def food_detail(identity, version=None):
    """条目详情包含原始英文和版本，可追溯；选择不代表真实配方或摄入已核实。"""
    data, foods, aliases = catalog()
    if version is not None and version != data['version']:
        raise ValueError('食物库版本不匹配，请重新选择条目或改为手工成分')
    if identity not in foods:
        raise ValueError('食物库编号不存在')
    item = foods[identity]
    return {**item, 'name': aliases['names'].get(identity, item['description'])[:150],
            'version': data['version'], 'source': data['source'], 'license': data['license'], 'basis': data['basis'],
            'source_url': f'https://fdc.nal.usda.gov/food-details/{identity}/nutrients',
            'nutrition_source': f"USDA SR Legacy 2018-04，FDC {identity}；{item['description']}"[:300],
            'estimated': True}


def search_foods(args):
    """中英文词项交集检索，cooked不匹配uncooked；无匹配保留空，不退化为猜菜名。"""
    args = FoodSearch.model_validate(args)
    data, foods, aliases = catalog()
    query = ' '.join(unicodedata.normalize('NFKC', args.query).casefold().split())
    translated = aliases['queries'].get(query, ' '.join(aliases['queries'].get(term, term) for term in query.split()))
    terms = set(re.findall(r'[a-z0-9]+|[\u3400-\u9fff]+', translated))
    matches = []
    for identity, item in foods.items():
        description = item['description'].casefold()
        words = set(re.findall(r'[a-z0-9]+', description))
        if not query:
            if identity in aliases['names']:
                matches.append(identity)
        elif query == identity or terms and terms <= words or query in aliases['names'].get(identity, '').casefold():
            matches.append(identity)
    matches.sort(key=lambda identity: (identity not in aliases['names'], len(foods[identity]['description']), int(identity)))
    return {'query': args.query, 'interpreted_query': translated, 'version': data['version'], 'total': len(matches),
            'items': [food_detail(identity) for identity in matches[:args.limit]], 'truncated': len(matches) > args.limit,
            'notice': data['notice']+' '+aliases['notice']+' 每百克均为质量基准，不将毫升或一碗自动当作克。'}


def register_food_catalog(app):
    """沿用本人鉴权，只读搜索不写库、不调用模型、不向外部发送查询。"""
    @app.get('/api/foods')
    def search(query: str = Query(default='', max_length=120), limit: int = Query(default=8, ge=1, le=20)):
        """按名称、中文辅助词或FDC编号取得有界候选。"""
        return search_foods({'query': query, 'limit': limit})

    @app.get('/api/foods/{identity}')
    def detail(identity: str):
        """读取固定食品条目，外部网址不作为文件或网络地址执行。"""
        try:
            return food_detail(identity)
        except ValueError as error:
            raise HTTPException(404, str(error)) from None
