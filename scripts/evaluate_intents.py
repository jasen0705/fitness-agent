"""默认离线验机制；显式 --live 才以相同合成输入对照 JEV 与现有对话模型。"""
import argparse
import hashlib
import json
import math
import statistics
import tempfile
import time
from pathlib import Path

from evaluate_agent import LimitedBilling, protected_state, usage_summary
from fitness_agent.chat_provider import ChatProvider
from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.db import now
from fitness_agent.intent_evaluation import (
    DATASET_VERSION,
    METRICS_VERSION,
    cases,
    dataset_hash,
    llm_prediction,
    score_predictions,
)
from fitness_agent.jev_intents import (
    VERSION,
    IntentAnalyzer,
    JevIntentAnalyzer,
    intent_questions,
)


def save_report(path, report):
    """写完整临时文件再原子替换本次已独占创建的报告，中断不留下半个JSON。"""
    with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=path.parent,delete=False,suffix='.json.tmp') as handle:
        json.dump(report,handle,ensure_ascii=False,indent=2,allow_nan=False)
        temporary = Path(handle.name)
    temporary.replace(path)


def main(argv=None):
    """限制样本与总预算、保留原始分子分母；离线永不产生模型准确率。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--provider", choices=["jev", "laya", "llm", "both"], default="both")
    parser.add_argument("--split", choices=["development", "holdout", "all"], default="development")
    parser.add_argument("--limit", type=int, default=6)
    parser.add_argument("--max-cost-cny", type=float, default=.2)
    parser.add_argument("--threshold", type=float, default=.85)
    parser.add_argument("--output", type=Path, default=PROJECT_ROOT / ".cache/intent-evaluation.json")
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 24 or not math.isfinite(args.max_cost_cny) or not 0 < args.max_cost_cny <= 1:
        parser.error("样本上限为 1–24；本轮预算为大于零且不超过 1 元")
    if not math.isfinite(args.threshold) or not .5 < args.threshold < 1:
        parser.error("实验阈值必须大于 0.5 且小于 1")
    rows = (cases('development') + cases('holdout') if args.split == 'all' else cases(args.split))[:args.limit]
    report = {"at": now(), "dataset": DATASET_VERSION, "dataset_hash": dataset_hash(rows),
              "metrics_version": METRICS_VERSION, "status":"running", "cost_cny":0,
              "schema_version": VERSION, "split": args.split, "samples": len(rows), "threshold": args.threshold,
              "mode": "live" if args.live else "offline", "production_routing_changed": False,
              "label_provenance": "developer_authored_synthetic_not_independent_user_gold", "runs": {},
              "cases":rows,"case_splits":{row['id']:'holdout' if row['id'].startswith('test.') else 'development' for row in rows},
              "model_quality":"unverified", "inflight":None,
              "cache_note":"相同请求可命中缓存；延迟不保证为冷缓存，不作线上速度提升结论"}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    try:
        with args.output.open('x',encoding='utf-8') as handle:
            json.dump(report,handle,ensure_ascii=False,indent=2)
    except FileExistsError:
        parser.error('报告已存在，拒绝覆盖；请为新实验选择新路径')
    billing, before = None, None
    try:
        if not args.live:
            fixtures = [{"id": row["id"], "status": "classified", "labels": {
                key: "yes" if value else "no" for key, value in row["expected"].items()}} for row in rows]
            checked = score_predictions(rows, fixtures)
            assert checked["correct"] == checked["dimensions"]
            report.update(mechanism_status="passed", model_quality="unverified", cost_cny=0,
                          reason="固定标签仅验证计分；没有运行模型，不能报告模型准确率")
        else:
            settings = Settings()
            if args.provider == 'laya':
                # 本地组件实验不接触正式实体或费用表，每个报告使用自己的账本和缓存。
                settings = settings.model_copy(update={'data_dir': args.output.parent / (args.output.stem + '-billing')})
            billing = LimitedBilling(settings, args.max_cost_cny)
            before = protected_state(billing)
            report['configuration'] = {'llm_model':settings.chat_model or settings.vision_model,'jev_model':settings.jev_model,
                'llm_thinking':settings.chat_thinking,'llm_reasoning_effort':settings.chat_reasoning_effort,
                'llm_max_output_tokens':settings.chat_max_output_tokens,
                'llm_configured_input_rate':settings.chat_input_per_million,'llm_configured_output_rate':settings.chat_output_per_million,
                'jev_estimated_cost_per_call':settings.jev_cost_per_call,'jev_trial_until':str(settings.jev_trial_until),
                'llm_endpoint_sha256':hashlib.sha256((settings.chat_api_base_url or settings.api_base_url).encode()).hexdigest(),
                'jev_endpoint_sha256':hashlib.sha256(settings.jev_api_base_url.encode()).hexdigest(),
                'questions_sha256':hashlib.sha256(json.dumps(intent_questions(),sort_keys=True,ensure_ascii=False).encode()).hexdigest(),
                'decision_provider': args.provider, 'laya_model': settings.laya_model,
                'laya_endpoint_sha256': hashlib.sha256(settings.laya_api_base_url.encode()).hexdigest(),
                'source_sha256':{name:hashlib.sha256((PROJECT_ROOT/name).read_bytes()).hexdigest() for name in
                    ('scripts/evaluate_intents.py','backend/fitness_agent/intent_evaluation.py','backend/fitness_agent/jev_intents.py',
                     'backend/fitness_agent/jev_client.py','backend/fitness_agent/decision_client.py','backend/fitness_agent/chat_provider.py')}}
            providers = ["jev", "llm"] if args.provider == "both" else [args.provider]
            for name in providers:
                predictions, latencies = [], []
                run = report['runs'][name] = {'predictions':predictions,'metrics':None,'by_split':{},
                    'completed_samples':0,'target_samples':len(rows),'metrics_scope':'processed_prefix_only'}
                predictor = None
                try:
                    predictor = (IntentAnalyzer(settings, billing, provider='laya') if name == 'laya'
                                 else JevIntentAnalyzer(settings, billing) if name == "jev" else ChatProvider(settings, billing))
                    for row in rows:
                        report['inflight'] = {'provider':name,'case_id':row['id']}
                        report['cost_cny'] = round(billing.spent,8)
                        save_report(args.output,report)
                        started = time.perf_counter()
                        spent_before = billing.spent
                        try:
                            request_key = "intent-eval:" + hashlib.sha256(json.dumps(
                                [VERSION, DATASET_VERSION, row["input"], intent_questions()], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                            prediction = predictor.analyze(row["input"], args.threshold) if name in {'jev', 'laya'} else llm_prediction(
                                predictor, row["input"], request_key)
                        except Exception as error:  # noqa: BLE001 -- 评测边界仅保留类型，禁止暴露远程正文和密钥
                            prediction = {"status": "unavailable", "labels": {}, "probabilities": {},
                                          "error_type": type(error).__name__, "execution_authorized": False}
                        elapsed = round((time.perf_counter() - started) * 1000, 2)
                        predictions.append({"id": row["id"], **prediction, "latency_ms": elapsed,
                                            "recorded_cost_cny": round(billing.spent - spent_before, 8)})
                        latencies.append(elapsed)
                        run.update(completed_samples=len(predictions),metrics=None,by_split={},metrics_scope='pending_scoring',
                            latency_p50_ms=statistics.median(latencies))
                        report.update(inflight=None,cost_cny=round(billing.spent,8))
                        # 先保存已完成样本和费用，再计算指标；评分异常也不能丢掉原始结果。
                        save_report(args.output,report)
                        run['metrics'] = score_predictions(rows[:len(predictions)],predictions)
                        for split in ('development','holdout'):
                            selected = [value for value in rows[:len(predictions)] if report['case_splits'][value['id']]==split]
                            selected_ids = {value['id'] for value in selected}
                            if selected:
                                run['by_split'][split] = score_predictions(selected,[value for value in predictions if value['id'] in selected_ids])
                        run['metrics_scope'] = 'complete_selected_cases' if len(predictions)==len(rows) else 'processed_prefix_only'
                        save_report(args.output,report)
                        print(json.dumps({"provider": name, "case": row["id"], "status": prediction["status"]}), flush=True)
                finally:
                    if name == "llm" and predictor is not None:
                        predictor.close()
            report.update(cost_cny=billing.spent, model_quality="synthetic_pilot_only",
                          cache_note="相同请求可命中缓存；延迟不保证为冷缓存，不作线上速度提升结论")
        report['status'] = 'completed'
    except BaseException as error:
        report.update(status='interrupted',error_type=type(error).__name__)
        raise
    finally:
        if billing is not None:
            report.update(cost_cny=round(billing.spent,8),usage=usage_summary(billing),
                formal_business_integrity='unchanged' if protected_state(billing)==before else 'changed_unattributed')
        save_report(args.output,report)
    print(json.dumps({"report": str(args.output), "mode": report["mode"], "model_quality": report["model_quality"],
                      "cost_cny": report["cost_cny"], "metrics": {key: value["metrics"] for key, value in report["runs"].items()}},
                     ensure_ascii=False, indent=2))
    return 0 if not args.live or all(not run["metrics"]["failed_samples"] for run in report["runs"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
