"""将固定USDA SR Legacy官方CSV转换为可离线分发的每百克食物目录，不访问私人数据。"""
import argparse
import csv
import hashlib
import io
import json
import math
import urllib.request
import zipfile
from pathlib import Path

URL = 'https://fdc.nal.usda.gov/fdc-datasets/FoodData_Central_sr_legacy_food_csv_2018-04.zip'
SHA256 = 'b80817294b8850530aaedf2e515c02593b1824f763a0ff356e5c2081643e6fd0'
VERSION = 'usda-sr-legacy-2018-04-v1'
ROOT = Path(__file__).resolve().parents[1]
NUTRIENTS = {'1003': ('protein_per_100g', 'G'), '1005': ('carbs_per_100g', 'G'),
             '1004': ('fat_per_100g', 'G'), '1008': ('energy_kcal_per_100g', 'KCAL')}


def build(raw):
    """校验固定归档、单位和重复项；缺少营养值保留None，不按名称合并生熟条目。"""
    if hashlib.sha256(raw).hexdigest() != SHA256:
        raise ValueError('USDA归档哈希不同，请人工核实来源变更，不能静默更新旧版本')
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        prefix = 'FoodData_Central_sr_legacy_food_csv_2018-04/'

        def rows(name):
            """只读取固定CSV成员，不把外部压缩路径解包到文件系统。"""
            with archive.open(prefix+name) as stream:
                yield from csv.DictReader(io.TextIOWrapper(stream, encoding='utf-8-sig'))

        units = {row['id']: row['unit_name'].upper() for row in rows('nutrient.csv')}
        assert all(units[key] == unit for key, (_, unit) in NUTRIENTS.items()), '营养单位不匹配'
        legacy = {row['fdc_id']: row['NDB_number'] for row in rows('sr_legacy_food.csv')}
        foods = {}
        for row in rows('food.csv'):
            identity = row['fdc_id']
            assert identity not in foods and row['data_type'] == 'sr_legacy_food'
            foods[identity] = {'id': identity, 'description': row['description'], 'ndb_number': legacy[identity],
                'publication_date': row['publication_date'], **dict.fromkeys(value[0] for value in NUTRIENTS.values())}
        seen = set()
        for row in rows('food_nutrient.csv'):
            if row['nutrient_id'] not in NUTRIENTS:
                continue
            key = (row['fdc_id'], row['nutrient_id'])
            assert key not in seen, '同条目同营养素重复，不擅自选值'
            seen.add(key)
            if row['amount'] == '':
                continue
            value = float(row['amount'])
            name, unit = NUTRIENTS[row['nutrient_id']]
            assert math.isfinite(value) and 0 <= value <= (100 if unit == 'G' else 1000)
            foods[row['fdc_id']][name] = value
    assert len(foods) == 7793
    return {'version': VERSION, 'source': 'USDA FoodData Central / SR Legacy', 'release': '2018-04',
        'license': 'CC0-1.0', 'license_url': 'https://fdc.nal.usda.gov/api-guide/#licensing',
        'archive_url': URL, 'archive_sha256': SHA256, 'basis': 'per_100g',
        'notice': '固定历史库，非中国食品成分表；配方、品牌、含水量、生熟与实际食物可能不同，需本人核对。',
        'foods': sorted(foods.values(), key=lambda item: int(item['id']))}


def main():
    """默认只转换本地归档；--download明确下载约6MB官方公开数据，无密钥或新依赖。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, default=ROOT/'.cache/food-catalog-research/sr-legacy-2018-04.zip')
    parser.add_argument('--download', action='store_true')
    parser.add_argument('--output', type=Path, default=ROOT/'backend/fitness_agent/data/food-catalog-sr-legacy-v1.json')
    args = parser.parse_args()
    if args.download:
        with urllib.request.urlopen(URL, timeout=60) as response:
            raw = response.read(9_000_001)
        if len(raw) > 9_000_000 or hashlib.sha256(raw).hexdigest() != SHA256:
            raise ValueError('下载大小或哈希不符，原归档未覆盖')
        args.archive.parent.mkdir(parents=True, exist_ok=True)
        args.archive.write_bytes(raw)
    result = build(args.archive.read_bytes())
    content = json.dumps(result, ensure_ascii=False, separators=(',', ':'))+'\n'
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(content.encode('utf-8'))
    print(json.dumps({'path': str(args.output), 'foods': len(result['foods']), 'version': VERSION,
                      'sha256': hashlib.sha256(content.encode()).hexdigest()}, ensure_ascii=False))


if __name__ == '__main__':
    main()
