"""两张合成截图走正式接口；默认仅暂存，--live才发送配置的视觉服务。"""
import argparse
import hashlib
import json
import math
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from fitness_agent.api import create_app
from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.training_analytics import (
    TrainingWindow,
    facts_summary,
    window_records,
)


def main():
    """独立数据库和有限预算；识别、人工确认模拟与实际历史分开报告。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures-dir", type=Path, default=PROJECT_ROOT / ".cache/training-screenshot-fixtures")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--budget", type=float, default=.15)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not math.isfinite(args.budget) or not 0 < args.budget <= .5:
        parser.error("单轮预算须在0至0.5元之间")
    paths = [args.fixtures_dir / name for name in ("mixed.png", "planned.png")]
    if not all(path.is_file() for path in paths):
        parser.error("请先运行generate-training-screenshot-fixtures.ps1生成两张合成截图")
    if args.output.exists():
        parser.error("输出文件已存在，请使用新的报告文件名")
    settings = Settings() if args.live else Settings(_env_file=None)
    settings = settings.model_copy(update={"data_dir": PROJECT_ROOT / ".cache/training-screenshot-evaluations" / uuid4().hex,
        "access_token": "local-screenshot-evaluation", "monthly_budget": args.budget, "warning_budget": args.budget * .8})
    app = create_app(settings, run_workers=False)
    report = {"mode": "live" if args.live else "local_staging_only", "independent_test_set": False,
        "content_review": "unverified", "model": settings.vision_model if args.live else None,
        "business_database": "not_accessed", "cases": [], "limits": ["两张开发者合成图片", "没有真实训记截图", "不是独立读图准确率或强度建议验收"]}
    failed = False
    with TestClient(app) as client:
        client.headers["X-Access-Token"] = settings.access_token
        for path in paths:
            raw = path.read_bytes()
            result = client.post("/api/personal-intakes", data={"purpose": "training", "event_date": "2026-10-20",
                "request_id": uuid4().hex, "notes": "开发者合成验收，不是真实用户训练"}, files={"file": (path.name, raw)})
            case = {"id": path.stem, "sha256": hashlib.sha256(raw).hexdigest(), "upload_status": result.status_code}
            source = result.json()
            if result.status_code == 200 and args.live:
                result = client.post(f"/api/personal-intakes/{source['id']}/analyze")
                source = result.json()
                preview = source.get("preview")
                case["actual_sets_before_confirmation"] = len(app.state.db.list("external_sets"))
                rows = preview["rows"] if preview else []
                if path.stem == "mixed":
                    expected = [(20, 8), (20, 8), (None, 6)]
                    matched = len(rows) == 3 and all(row["exercise"] == "深蹲" and row["date"] == "2026-10-20"
                        and (row["weight"], row["reps"]) == target and not row["errors"] for row, target in zip(rows, expected))
                    case["fields_match"] = matched
                    if matched and case["actual_sets_before_confirmation"] == 0:
                        payload = {"preview_id": preview["preview_id"], "accepted_row_ids": [row["row_id"] for row in rows]}
                        confirmed = client.post("/api/external-records/confirm", json=payload)
                        replayed = client.post("/api/external-records/confirm", json=payload)
                        case["simulated_owner_confirmation"] = {"status": confirmed.status_code,
                            "imported": confirmed.json().get("imported_sets"), "replayed_imported": replayed.json().get("imported_sets")}
                        summary = facts_summary(window_records(app.state.db, TrainingWindow(start_date="2026-10-20", end_date="2026-10-20")))
                        case["actual_history_summary"] = summary
                        case["passed"] = (confirmed.status_code == 200 and confirmed.json()["imported_sets"] == 3
                            and replayed.json().get("imported_sets") == 0 and summary["recorded_sets"] == 3
                            and summary["volume_kg_reps"] == 320 and summary["missing_weight_sets"] == 1)
                    else:
                        case["passed"] = False
                else:
                    case["passed"] = source.get("status") == "no_match" and not rows and len(app.state.db.list("external_sets")) == case["actual_sets_before_confirmation"]
            case["result"] = source
            failed |= result.status_code != 200 or args.live and not case.get("passed", False)
            report["cases"].append(case)
        report["budget"] = app.state.db.budget_summary()
        report["data_dir"] = str(settings.data_dir.relative_to(PROJECT_ROOT))
        assert report["budget"]["spent"] + report["budget"]["reserved"] <= args.budget + 1e-9
    report["passed"] = not failed if args.live else None
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as handle:
        handle.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"report": str(args.output), "mode": report["mode"], "passed": report["passed"], "cost_cny": report["budget"]["spent"]}, ensure_ascii=False))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
