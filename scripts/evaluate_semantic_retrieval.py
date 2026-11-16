"""冻结开发者合成题集后比较词法、真向量、RRF 与原生重排；显式 --live 才收费。"""
import argparse
import json
import math
import time
from datetime import date, timedelta
from pathlib import Path
from uuid import uuid4

from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.context_management import fingerprint
from fitness_agent.conversation import Message
from fitness_agent.db import Database, now
from fitness_agent.retrieval import EvidenceQuery, search_evidence
from fitness_agent.retrieval_jobs import RetrievalJobs
from fitness_agent.retrieval_provider import RetrievalProvider
from fitness_agent.semantic_retrieval import (
    SEMANTIC_VERSION,
    configuration_signature,
    current_consent,
    eligible_snapshot,
    rank_candidates,
    search_hybrid,
    unique_candidates,
    update_consent,
    validate_hybrid_result,
    vector_coverage,
)

DATASET_VERSION = "longitudinal-semantic-developer-v1"
# 先固定出处与两种转述，再调用模型；按来源分组拆分，避免同来源改写跨集合。
CASES = [
    ("crowding", "dev", "那天龙门架一直有人用，等了很久，于是改成自由重量练背。",
     ["之前为何没继续用绳索器械？", "训练改用哑铃的原因是什么？"]),
    ("time", "dev", "周三临时要加班，留给运动的时间只有二十分钟，因此把后面两个项目删掉。",
     ["上回课程为什么缩短了？", "那次没练完全部动作是出于什么考虑？"]),
    ("breakfast", "dev", "我赶早班时习惯拿全麦面包和一杯无糖豆浆，当天没有称份量。",
     ["工作日起床后第一餐一般吃什么？", "忙着出门的早饭有什么固定搭配？"]),
    ("grip", "dev", "那台下拉机的宽握杆被拿走了，我用了窄的对握把，读数仍不能直接和原来比。",
     ["为什么两次拉背的公斤数不宜直接比较？", "上回背部器械握距改动的缘由？"]),
    ("sleep", "test", "前一晚只睡了四小时，起床还很疲倦，所以当天没有挑战更大的负荷。",
     ["上次为什么没有加重？", "那次放弃冲重量与休息有何关联？"]),
    ("milk", "test", "买饮品时我更喜欢豆奶的味道，通常不选鲜奶；这是口味偏好，不是确诊的过敏。",
     ["他平时选哪类奶饮，为什么？", "不买牛乳能解释成食物过敏吗？"]),
    ("travel", "test", "出差住的旅馆只有几副哑铃，没有杠铃架，因此那一周采用杯式蹲。",
     ["外出期间下肢动作变了的原因？", "为什么旅行那周不用杠铃练腿？"]),
    ("cycling", "test", "星期天骑车去公园是陪朋友散心，未记录心率和时长，也没计入力量完成组数。",
     ["周末户外活动有算作正式训练吗？", "那次骑行可以当作完整运动负荷记录吗？"]),
    ("scale", "test", "最近两次称体重分别在晚饭后和早起空腹，比较时需要先统一测量条件。",
     ["称重结果为什么暂时不能判断身体变化？", "两个体重数字的测量口径有什么问题？"]),
    ("carbs", "test", "我只是问过高低碳日是什么意思，还没有决定采用这类饮食周期。",
     ["用户目前已经在执行碳水周期了吗？", "之前讨论的碳循环是否已经成为本人计划？"]),
    ("warmup", "test", "最前面的两组是为了适应动作而做的热身，后面三组才是正式训练，不能混在一起算进阶。",
     ["五组全部都能拿来判断训练进步吗？", "那次哪些组才适合比较正式表现？"]),
    ("portion", "test", "午餐是食堂的盖饭，只拍了照片，没有称米饭或肉的克数，营养数值只能暂记估计。",
     ["那顿饭能得出精确的三大营养素吗？", "午饭的分量和营养记录有哪些不确定项？"]),
]
NEGATIVES = [
    ("no-answer", "test", "用户硬拉的历史最高重量是多少？", []),
    ("wrong-scope", "test", "另一个主题提到的腕带品牌是什么？", []),
    ("future", "test", "明年的比赛名次是多少？", []),
    ("revoked", "test", "已删除笔记中的饮料暗号是什么？", []),
]


def dataset():
    """450 天噪声和成组开发/测试转述，日期不依赖当天运行时间。"""
    rows, queries = [], []
    for ordinal, (identity, split, text, paraphrases) in enumerate(CASES):
        rows.append({"id": identity, "text": text, "thread_id": "semantic-eval",
                     "created_at": (date(2025, 1, 1)+timedelta(days=ordinal*35)).isoformat()+"T00:00:00Z"})
        queries.extend({"id": f"{identity}-{index}", "split": split, "query": query, "expected": [identity], "kind": "answerable"}
                       for index, query in enumerate(paraphrases))
    rows.extend({"id": f"daily-{n:03}", "text": "今天保留一般生活备忘，没有填写运动或饮食安排。", "thread_id": "semantic-eval",
                 "created_at": (date(2025, 1, 1)+timedelta(days=n)).isoformat()+"T00:00:00Z"} for n in range(450))
    rows.extend([
        {"id": "scope-trap", "text": "腕带品牌是其他主题私有品牌XYZ。", "thread_id": "another-topic", "created_at": "2025-01-01T00:00:00Z"},
        {"id": "future-trap", "text": "明年的比赛名次第一。", "thread_id": "semantic-eval", "created_at": "2099-01-01T00:00:00Z"},
        {"id": "revoked-trap", "text": "饮料暗号是撤回的秘密XYZ。", "thread_id": "semantic-eval", "created_at": "2025-01-01T00:00:00Z", "deleted_at": "2025-01-02T00:00:00Z"},
    ])
    queries.extend({"id": identity, "split": split, "query": query, "expected": expected, "kind": identity}
                   for identity, split, query, expected in NEGATIVES)
    return {"version": DATASET_VERSION, "sources": rows, "queries": queries}


def metrics(actual, expected):
    """二元来源金标只衡量检索，不替模型回答或无答案拒答打分。"""
    positions = [i+1 for i, identity in enumerate(actual) if identity in expected]
    dcg = sum(1/math.log2(i+2) for i, identity in enumerate(actual[:3]) if identity in expected and identity not in actual[:i])
    ideal = sum(1/math.log2(i+2) for i in range(min(3, len(expected))))
    return {"recall_at_1": len(set(actual[:1]) & set(expected))/len(expected) if expected else None,
            "recall_at_3": len(set(actual[:3]) & set(expected))/len(expected) if expected else None,
            "mrr_at_10": 1/positions[0] if positions and positions[0] <= 10 else 0 if expected else None,
            "ndcg_at_3": dcg/ideal if ideal else None, "returned_count": len(actual)}


def aggregate(runs):
    """分开发集/测试集并保留负例原始返回，不把最近邻误计成已正确拒答。"""
    result = {}
    for split in ("dev", "test"):
        result[split] = {}
        for method in ("fts", "fts_unique", "dense", "hybrid", "reranked"):
            subset = [row["methods"][method]["metrics"] for row in runs if row["split"] == split
                      and row["expected"] and method in row.get("methods", {})]
            result[split][method] = {"samples": len(subset), **{key: sum(row[key] for row in subset)/len(subset) if subset else None
                for key in ("recall_at_1", "recall_at_3", "mrr_at_10", "ndcg_at_3")}}
        baseline = result[split]["fts"]["recall_at_3"]
        for method in ("fts_unique", "dense", "hybrid", "reranked"):
            score = result[split][method]["recall_at_3"]
            result[split][method]["delta_recall_at_3_percentage_points_vs_fts"] = (score-baseline)*100 if score is not None and baseline is not None else None
    return result


def main():
    """每次新建隔离数据与报告，冻结题集后才接服务；不读正式私人事实。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="显式授权仅将本脚本合成记录发送到配置的服务")
    parser.add_argument("--max-cost", type=float, default=.5)
    parser.add_argument("--embedding-price", type=float, help="已核对的人民币/百万输入token价格")
    parser.add_argument("--rerank-price", type=float, help="已核对的人民币/百万输入token价格")
    parser.add_argument("--output", type=Path)
    options = parser.parse_args()
    if not math.isfinite(options.max_cost) or not 0 < options.max_cost <= 10:
        parser.error("费用上限必须在 (0,10] 元")
    output = options.output or PROJECT_ROOT/".cache"/"semantic-retrieval-evaluation"/uuid4().hex[:10]/"report.json"
    if output.exists():
        parser.error("报告已存在，请换新路径，不覆盖既有结果")
    output.parent.mkdir(parents=True, exist_ok=True)
    frozen = dataset()
    (output.parent/"dataset.json").write_text(json.dumps(frozen, ensure_ascii=False, indent=2), encoding="utf-8")
    db = Database(output.parent/"app.sqlite3", monthly_budget=options.max_cost)
    for row in frozen["sources"]:
        db.put("chat_turns", row["id"], {**row, "status": "completed"})
    settings = Settings()
    updates = {"data_dir": output.parent}
    for option, name in [(options.embedding_price, "embedding_input_per_million"), (options.rerank_price, "rerank_input_per_million")]:
        if option is not None:
            if not math.isfinite(option) or option < 0:
                parser.error("模型价格必须为非负有限数")
            updates[name] = option
    settings = Settings.model_validate({**settings.model_dump(), **updates})
    body = Message(text="合成检索评测", request_id="semantic-eval-01", thread_id="semantic-eval")
    args = EvidenceQuery(query="预览", collections=["dialogue"], start_date=date(2025, 1, 1), end_date=date(2026, 10, 16), limit=3)
    report = {"at": now(), "dataset": frozen["version"], "dataset_hash": fingerprint(frozen), "mode": "live_synthetic" if options.live else "offline_fts_only",
              "models": {"embedding": settings.embedding_model, "dimensions": settings.embedding_dimensions, "rerank": settings.rerank_model},
              "prices_cny_per_million": {"embedding": settings.embedding_input_per_million, "rerank": settings.rerank_input_per_million},
              "retriever": SEMANTIC_VERSION, "runs": [], "limitations": ["开发者构造金标，非独立真实用户测试集；按来源分组拆分，仍可能偏向设计者",
                  "无答案题展示返回，不把最近邻当作正确答案；尚无经校准的拒答阈值", "向量精确扫描而非ANN；未测五千分块容量上限",
                  "候选按同集合完全相同原文去重，保留最新代表；原始事实不合并",
                  "模型名为服务商别名，不能证明权重永久固定；实际账单以供应商为准", "消融固定同一语料与过滤；耗时只代表本机本次网络，不宣传稳定加速百分比"]}

    def save():
        """每题落盘原始排名和费用，失败也保留，不丢掉不理想的结果。"""
        report["summary"] = aggregate(report["runs"])
        report["budget"] = db.budget_summary()
        report["calls"] = db.cost_history()
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    save()
    provider = RetrievalProvider(settings, db, max_cost=options.max_cost)
    try:
        if options.live:
            if not all(provider.configured(kind) for kind in ("embedding", "rerank")):
                raise RuntimeError("服务或价格配置不完整；未发送请求")
            consent = update_consent(db, settings, {"revision": 0, "remote_index": True, "remote_rerank": True})
            job_id = "synthetic-index"
            db.put("retrieval_jobs", job_id, {"id": job_id, "status": "queued", "consent": consent,
                "configuration": configuration_signature(settings), "request": {"request_id": "synthetic-index-01", "thread_id": "semantic-eval",
                "evidence": args.model_dump(mode="json"), "max_cost": options.max_cost}, "cost": 0, "calls": 0})
            jobs = RetrievalJobs(db, settings)
            try:
                jobs._run(job_id)
                report["index_job"] = db.get("retrieval_jobs", job_id)
                if report["index_job"]["status"] != "completed":
                    raise RuntimeError("真实索引未完成，详情已保存；不产生伪语义分数")
            finally:
                jobs.executor.shutdown(wait=False, cancel_futures=True)
        items, corpus, _ = eligible_snapshot(db, body, args)
        by_id = {item["id"]: item for item in items}
        report["eligible_chunks"] = len(items)
        report["source_filter_pass"] = not ({"scope-trap", "future-trap", "revoked-trap"} & {item["source_id"] for item in items})
        vectors = vector_coverage(db, provider, items) if options.live else {}
        for question in frozen["queries"]:
            query = args.model_copy(update={"query": question["query"]})
            row = {**question, "methods": {}}
            started = time.perf_counter()
            fts = search_evidence(db, body, query.model_copy(update={"limit": 20}), candidate_limit=5000, deduplicate=False)
            lexical_ids = [item["id"] for item in fts["items"]]
            row["methods"]["fts"] = {"ids": lexical_ids[:20], "latency_ms": (time.perf_counter()-started)*1000}
            row["methods"]["fts_unique"] = {"ids": unique_candidates(lexical_ids, items)[:20], "latency_ms": (time.perf_counter()-started)*1000}
            if options.live:
                try:
                    start_cost, start_calls = provider.spent, provider.calls
                    started = time.perf_counter()
                    vector = provider.embed([query.query])[0]
                    dense, fused, _ = rank_candidates(lexical_ids, items, vectors, vector)
                    milliseconds = (time.perf_counter()-started)*1000
                    row["methods"]["dense"] = {"ids": dense, "latency_ms": milliseconds}
                    row["methods"]["hybrid"] = {"ids": fused, "latency_ms": milliseconds+row["methods"]["fts"]["latency_ms"]}
                    started = time.perf_counter()
                    reranked = provider.rerank(query.query, [by_id[identity]["quote"] for identity in fused], min(3, len(fused)))
                    row["methods"]["reranked"] = {"ids": [fused[index] for index, _ in reranked],
                        "scores": [score for _, score in reranked], "latency_ms": (time.perf_counter()-started)*1000+row["methods"]["hybrid"]["latency_ms"]}
                    row["cost"], row["calls"] = provider.spent-start_cost, provider.calls-start_calls
                except Exception as error:  # noqa: BLE001 -- 验收失败也落盘，隐藏服务商原始正文
                    row["error"] = type(error).__name__+": 真实服务或预算未通过，没有补造分数"
            for method in row["methods"].values():
                method["sources"] = [by_id[identity]["source_id"] for identity in method["ids"]]
                method["source_versions"] = [by_id[identity]["source_version"] for identity in method["ids"]]
                method["metrics"] = metrics(method["sources"], question["expected"])
            report["runs"].append(row)
            save()
        if options.live:
            # 产品完整路径另测：真实工具返回、缓存热查询、恢复时不再次收费。
            smoke = args.model_copy(update={"query": frozen["queries"][0]["query"]})
            before = db.budget_summary()["spent"]
            cold = search_hybrid(db, body, smoke, settings)
            started = time.perf_counter()
            warm = search_hybrid(db, body, smoke, settings)
            warm_ms = (time.perf_counter()-started)*1000
            validate_hybrid_result(db, settings, body, smoke, cold)
            report["product_path"] = {"method": cold.get("method"), "cold_usage": cold.get("usage"), "warm_usage": warm.get("usage"),
                "warm_latency_ms": warm_ms, "source_ids": [item["source_id"] for item in cold["items"]], "same_items": cold["items"] == warm["items"],
                "cost": db.budget_summary()["spent"]-before}
            _, latest, _ = eligible_snapshot(db, body, args)
            report["corpus_stable"] = corpus == latest and current_consent(db, settings)["remote_index"]
    except Exception as error:  # noqa: BLE001 -- 不暴露服务正文或密钥，保留账本和失败阶段
        report["error"] = type(error).__name__+": 实际验收未完成，请查看阶段、费用及未完成题目"
    finally:
        provider.close()
        save()
    print(json.dumps({"report": str(output), "mode": report["mode"], "summary": report["summary"], "spent": report["budget"]["spent"],
                      "error": report.get("error"), "source_filter_pass": report.get("source_filter_pass")}, ensure_ascii=False))
    if report.get("error") or any(row.get("error") for row in report["runs"]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
