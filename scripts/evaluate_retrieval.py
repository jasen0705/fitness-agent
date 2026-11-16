"""离线中文检索基线对照：同语料/同过滤，报告来源 Recall@K，不调用模型。"""
import argparse
import json
import time
from datetime import date, timedelta
from pathlib import Path
from uuid import uuid4

from fitness_agent.config import PROJECT_ROOT
from fitness_agent.context_management import fingerprint
from fitness_agent.conversation import Message
from fitness_agent.db import Database, now
from fitness_agent.retrieval import (
    RETRIEVAL_VERSION,
    EvidenceQuery,
    evidence_scope,
    search_evidence,
)

DATASET_VERSION = "longitudinal-lexical-synthetic-v1"
QUERIES = [
    ("row-reason", "坐姿划船 器械排队", "坐姿划船换成哑铃版本。那天器械排队，所以更换，不是因为受伤。"),
    ("squat-deload", "深蹲 减量", "深蹲保留动作，今天时间不够选择减量，不改变其他项目。"),
    ("breakfast", "早餐 豆浆", "早餐吃了面包，饮品是豆浆，份量还没有称量。"),
    ("deadlift-grip", "硬拉 握把", "硬拉这次不加重量，先核对使用的握把口径。"),
    ("carb-cycle", "碳循环", "讨论碳循环是什么意思，先了解概念，不代表已经采用饮食计划。"),
    ("lateral-raise", "侧平举", "侧平举这次使用较轻的哑铃，实际次数尚未记录。"),
    ("hip-joint", "髋关节", "我想了解髋关节动作的基础知识，只询问一般概念。"),
    ("bike", "自行车", "昨天选择自行车作为通勤方式，不把它算成已确认力量训练。"),
]


def seed(db):
    """固定超过一年的用户原话，金标是来源编号，未使用模型自己打标签。"""
    rows = []
    for n, (identity, _, quote) in enumerate(QUERIES):
        rows.append({"id": identity, "text": quote, "created_at": (date(2025, 1, 1)+timedelta(days=n*11)).isoformat()+"T08:00:00Z"})
    for n in range(450):
        rows.append({"id": f"daily-{n:03}", "text": "今天保留一般生活笔记，尚未填写训练或饮食情况。",
                     "created_at": (date(2025, 1, 1)+timedelta(days=n)).isoformat()+"T12:00:00Z"})
    with db.transaction() as conn:
        for row in rows:
            db.write(conn, "chat_turns", row["id"], {**row, "thread_id": "retrieval-eval", "status": "completed",
                                                     "card": {"type": "answer", "text": "合成案例"}})
    return rows


def substring_baseline(db, body, args):
    """旧式字面子串匹配，复用同一分块语料和全部范围过滤，仅排序方法不同。"""
    where, params = evidence_scope(body, args)
    with db.connect() as conn:
        rows = conn.execute("SELECT d.payload FROM retrieval_documents d WHERE " + " AND ".join(where) +
                            " ORDER BY event_date DESC,id", params).fetchall()
    candidates = [json.loads(row["payload"]) for row in rows]
    return [item for item in candidates if args.query.casefold() in item["quote"].casefold()][:args.limit]


def main():
    """每次使用独立目录并保存版本/逐题证据，绝不把合成得分称为真实用户收益。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    options = parser.parse_args()
    root = PROJECT_ROOT / ".cache" / "retrieval-evaluation" / uuid4().hex[:10]
    db = Database(root / "app.sqlite3")
    rows = seed(db)
    body = Message(text="离线检索评测", request_id="retrieval-eval-query", thread_id="retrieval-eval")
    results = []
    for expected, query, _ in QUERIES:
        args = EvidenceQuery(query=query, collections=["dialogue"], start_date=date(2025, 1, 1),
                             end_date=date(2026, 10, 16), as_of="2026-10-16T15:59:59+00:00", limit=3)
        started = time.perf_counter()
        ranked = search_evidence(db, body, args)
        milliseconds = (time.perf_counter()-started)*1000
        baseline = substring_baseline(db, body, args)
        results.append({"query": query, "expected_source_ids": [expected],
            "baseline_source_ids": list(dict.fromkeys(item["source_id"] for item in baseline)),
            "fts_source_ids": list(dict.fromkeys(item["source_id"] for item in ranked["items"])),
            "fts_recall_at_3": float(any(item["source_id"] == expected for item in ranked["items"])),
            "baseline_recall_at_3": float(any(item["source_id"] == expected for item in baseline)),
            "fts_latency_ms": round(milliseconds, 3), "source_versions": [item["source_version"] for item in ranked["items"]]})
    baseline_score = sum(item["baseline_recall_at_3"] for item in results)/len(results)
    fts_score = sum(item["fts_recall_at_3"] for item in results)/len(results)
    report = {"at": now(), "dataset": DATASET_VERSION, "dataset_hash": fingerprint({"rows": rows, "queries": QUERIES}),
        "retriever": RETRIEVAL_VERSION, "mode": "offline_synthetic", "model_calls": 0, "cost_cny": 0,
        "corpus_sources": len(rows), "samples": len(results), "metric": "source_recall_at_3",
        "baseline": {"method": "literal_substring_same_scope_same_corpus", "score": baseline_score},
        "candidate": {"method": "chinese_fts5_bm25", "score": fts_score},
        "delta_percentage_points": round((fts_score-baseline_score)*100, 4),
        "limitations": ["开发者构造的八题小样本，不是独立真实用户测试集", "差异包含中文分词与排序，尚未分别消融",
                        "没有语义向量、重排或真实 Agent 任务完成率评测", "首次延迟包含索引构建，不能拿来宣传查询速度提升"],
        "runs": results}
    output = options.output or root / "report.json"
    if output.exists():
        raise SystemExit("报告已存在，请指定新文件，避免覆盖基线")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"report": str(output), "baseline": baseline_score, "candidate": fts_score,
                      "delta_percentage_points": report["delta_percentage_points"], "model_calls": 0}, ensure_ascii=False))


if __name__ == "__main__":
    main()
