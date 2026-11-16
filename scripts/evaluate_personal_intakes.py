"""默认仅本地暂存两份合成资料；--live才调用模型，报告不冒充独立准确率。"""
import argparse
import hashlib
import json
import math
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from fitness_agent.api import create_app
from fitness_agent.config import PROJECT_ROOT, Settings


def main():
    """固定输入和检查点，独立数据库与严格费用上限，原始失败也进入报告。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fixtures-dir', type=Path, default=PROJECT_ROOT/'.cache/personal-intake-fixtures')
    parser.add_argument('--live', action='store_true', help='明确将两份合成来源发送给现有模型服务')
    parser.add_argument('--budget', type=float, default=.08, help='本次隔离库总预算，元，默认0.08，最大0.5')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if not math.isfinite(args.budget) or not 0 < args.budget <= .5:
        parser.error('预算须是0至0.5元之间的有限正数')
    files = [args.fixtures_dir/'synthetic-label.png', args.fixtures_dir/'synthetic-voice.wav']
    if not all(path.is_file() for path in files):
        parser.error('缺少合成文件，请先运行scripts/generate-personal-intake-fixtures.ps1')
    run_id = uuid4().hex
    directory = PROJECT_ROOT/'.cache/personal-intake-evaluations'/run_id
    settings = Settings(_env_file=None) if not args.live else Settings()
    settings = settings.model_copy(update={'data_dir': directory, 'access_token': 'local-intake-evaluation',
                                           'monthly_budget': args.budget, 'warning_budget': args.budget*.8})
    app = create_app(settings, run_workers=False)
    report = {'run_id': run_id, 'mode': 'live' if args.live else 'local_staging_only', 'budget_cny': args.budget,
              'independent_test_set': False, 'content_review': 'unverified', 'cases': [],
              'limits': ['只有两个开发者合成样例', '数值匹配不等于真实食物/份量准确率', '未验证物理麦克风'],
              'models': {'vision': settings.vision_model, 'asr': settings.asr_model} if args.live else {}}
    with TestClient(app) as client:
        client.headers['X-Access-Token'] = settings.access_token
        for index, path in enumerate(files):
            raw = path.read_bytes()
            case = {'id': 'synthetic-label' if index == 0 else 'synthetic-voice', 'sha256': hashlib.sha256(raw).hexdigest(),
                    'field_matches': None, 'expected': {'grams': 200, 'protein_per_100g': 3, 'carbs_per_100g': 5, 'fat_per_100g': 2}}
            response = client.post('/api/personal-intakes', data={'request_id': f'{run_id}-{index}', 'event_date': '2026-10-17',
                'meal': 'breakfast', 'notes': '合成软件验收，不是真实饮食。'}, files={'file': (path.name, raw)})
            case['upload_status'] = response.status_code
            if response.status_code == 200:
                result = response.json()
                if args.live:
                    response = client.post('/api/personal-intakes/'+result['id']+'/analyze')
                    case['analysis_status'] = response.status_code
                    result = response.json()
                    candidate = result.get('proposal') or {}
                    items = candidate.get('record', {}).get('items', [])
                    case['field_matches'] = bool(len(items) == 1 and '牛奶' in items[0]['name'] and all(
                        items[0].get(key) is not None and math.isclose(items[0][key], expected, abs_tol=1e-6)
                        for key, expected in case['expected'].items()))
                case['result'] = result
            else:
                case['error'] = response.json()
            report['cases'].append(case)
        with app.state.db.connect() as conn:
            report['actual_records_written'] = conn.execute('SELECT count(*) FROM personal_records').fetchone()[0]
        assert report['actual_records_written'] == 0, '识别不能写实际记录'
        report['budget'] = app.state.db.budget_summary()
        assert report['budget']['spent'] + report['budget']['reserved'] <= args.budget + 1e-9
    output = args.output or directory/'report.json'
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    print(json.dumps({'report': str(output), 'mode': report['mode'], 'cost_cny': report['budget']['spent'],
                      'field_matches': [case['field_matches'] for case in report['cases']], 'content_review': 'unverified'}, ensure_ascii=False))
    return int(any(case['upload_status'] != 200 or args.live and not case['field_matches'] for case in report['cases']))


if __name__ == '__main__':
    raise SystemExit(main())
