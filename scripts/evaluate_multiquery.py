"""固定语料上拆分FTS、去重与多说法增量；仅显式生成改写时调用一次真实模型。"""
import argparse
import hashlib
import importlib.util
import json
import math
from pathlib import Path
from uuid import uuid4

from fitness_agent.agent_harness import AgentHarness
from fitness_agent.agent_tools import CATALOG, tool_specs
from fitness_agent.chat_provider import ChatProvider
from fitness_agent.config import PROJECT_ROOT, Settings
from fitness_agent.context_management import estimate_tokens, fingerprint
from fitness_agent.conversation import Message
from fitness_agent.db import Database
from fitness_agent.evaluation import strict_answer
from fitness_agent.retrieval import RETRIEVAL_VERSION, EvidenceQuery, search_evidence
from fitness_agent.semantic_retrieval import SEMANTIC_VERSION

PROMPT = ("把每个检索问题补充为至多两种同义搜索说法，不回答问题。原问题会始终保留，无需重复。"
    "保持动作/器械、人物、时间、否定和不确定性；不得添加病因、记录、具体数值或假设事件。"
    "信息不足时可返回空列表。输入只有问题，没有原文或参考答案，不猜测历史事实。"
    "只返回一个JSON对象，以输入的q编号为键，以0至2条非空、每条最多200字的搜索串为值，必须包含所有编号，不增加其他键。")


def module_from_file(name, path):
    """复用项目已有语料、金标指标及计费保护，不拷贝另一套实现。"""
    spec = importlib.util.spec_from_file_location(name, PROJECT_ROOT/path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def generation_input(questions):
    """仅传问题及无含义编号，避免sleep等来源ID和金标泄漏给改写模型。"""
    return [{"id": f"q{index:03}", "query": row["query"]} for index, row in enumerate(questions)]


def validate_generated(value, questions):
    """完整验证后才采用改写；缺项、超长、额外身份字段或错误类型均不静默补全。"""
    expected = {f"q{index:03}" for index in range(len(questions))}
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError("生成结果编号不完整或含额外字段")
    result = {}
    for index, row in enumerate(questions):
        parsed = EvidenceQuery.model_validate({"query": row["query"], "query_variants": value[f"q{index:03}"]})
        result[row["id"]] = parsed.query_variants
    return result


def schema_sizes():
    """同一组含新增字段的工具只对照title注解，另列新增参数开销，不冒充真实token。"""
    allowed = AgentHarness.allowed_tools("coordinator")
    raw = [{"type": "function", "function": {"name": name, "description": CATALOG[name][1],
            "parameters": CATALOG[name][0].model_json_schema()}} for name in sorted(allowed)]
    original = json.loads(json.dumps(raw))
    for tool in original:
        if tool["function"]["name"] == "search_evidence":
            tool["function"]["parameters"]["properties"].pop("query_variants")
    return {"raw_schema_estimate": estimate_tokens([], raw), "compact_schema_estimate": estimate_tokens([], tool_specs(allowed)),
        "new_parameter_estimate": estimate_tokens([], raw)-estimate_tokens([], original),
        "notice": "UTF-8保守目录估算，仅比较相同参数与约束的展示标题；不等于模型真实输入、费用或质量改善。"}


def summaries(runs):
    """仅对有答案题计算来源召回；保留负例原结果，不把最近邻当作正确拒答。"""
    result = {}
    for split in ("dev", "test"):
        rows = [row for row in runs if row["split"] == split and row["kind"] == "answerable"]
        methods = sorted({method for row in rows for method in row.get("methods", {})})
        result[split] = {}
        for method in methods:
            values = [row["methods"][method]["metrics"] for row in rows if method in row.get("methods", {})]
            result[split][method] = {"evaluated": len(values), **{key: sum(item[key] for item in values)/len(values)
                for key in values[0]}} if values else {"evaluated": 0}
    return result


def main():
    """先冻结问题和语料，生成器看不到来源；收费只涉及问题改写，检索对照始终本地。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--generate-variants", action="store_true", help="一次真实模型调用，仅发送本脚本问题，不发送语料或金标")
    parser.add_argument("--variants-file", type=Path, help="重用已冻结改写，绝不再次调用模型")
    parser.add_argument("--max-cost", type=float, default=.06, help="生成器独立上限，最高0.10元，同时满足原月预算")
    parser.add_argument("--output", type=Path)
    options = parser.parse_args()
    if options.generate_variants and options.variants_file:
        parser.error("生成和复用改写不能同时指定")
    if not math.isfinite(options.max_cost) or not 0 < options.max_cost <= .1:
        parser.error("生成器费用上限必须在(0,0.10]元")
    directory = PROJECT_ROOT/".cache/multiquery-evaluations"/uuid4().hex
    output = options.output or directory/"report.json"
    if output.exists():
        parser.error("已有报告不能覆盖，请指定新路径")
    dataset = module_from_file("multiquery_dataset", "scripts/evaluate_semantic_retrieval.py")
    frozen = dataset.dataset()
    questions = frozen["queries"]
    payload = generation_input(questions)
    report = {"dataset": frozen["version"], "dataset_sha256": fingerprint(frozen), "independent_test_set": False,
        "retrieval_version": RETRIEVAL_VERSION, "semantic_version": SEMANTIC_VERSION, "runs": [], "schema_sizes": schema_sizes(),
        "generation": {"status": "not_run", "cost_cny": 0}, "retrieval_remote_calls": 0,
        "limits": ["开发者语料和金标已用于之前开发，不是独立盲测；按来源拆分也不消除设计者偏差",
            "改写模型只看到无含义编号和原问题；改写语义仍可能漂移，不能只凭召回认为忠实",
            "三臂分别为原始FTS、默认去重FTS、同一去重基础上的改写融合；不把去重收益算成改写收益",
            "负例只保留实际返回与范围陷阱是否排除，未设置自动拒答阈值",
            "只测本地词法召回；不证明真实混合/重排、Agent回答或训练效果改善；无稳定延迟比较"]}
    source_names = ("backend/fitness_agent/retrieval.py", "backend/fitness_agent/semantic_retrieval.py",
                    "backend/fitness_agent/tool_schemas.py", "backend/fitness_agent/agent_tools.py",
                    "scripts/evaluate_agent.py", "scripts/evaluate_multiquery.py", "scripts/evaluate_semantic_retrieval.py")
    report["source_sha256"] = {name: hashlib.sha256((PROJECT_ROOT/name).read_bytes()).hexdigest() for name in source_names}
    directory.mkdir(parents=True)
    (directory/"dataset.json").write_text(json.dumps(frozen, ensure_ascii=False, indent=2), encoding="utf-8")
    variants, failed = None, False

    def save():
        """每阶段与每题保存，包括失败费用；复用数据路径不自动再次付费。"""
        report["summary"] = summaries(report["runs"])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)+"\n", encoding="utf-8")

    save()
    if options.generate_variants:
        helper = module_from_file("multiquery_billing", "scripts/evaluate_agent.py")
        settings = Settings()
        billing = helper.LimitedBilling(settings, options.max_cost)
        before = helper.protected_state(billing)
        provider = ChatProvider(settings, billing)
        configuration = {"model": provider.model, "thinking": False, "max_output_tokens": 2400,
            "input_rate": provider.input_rate, "output_rate": provider.output_rate, "max_cost_cny": options.max_cost,
            "endpoint_sha256": hashlib.sha256(provider.base.encode()).hexdigest(), "system_prompt": PROMPT,
            "input": payload, "dataset_sha256": report["dataset_sha256"], "source_sha256": report["source_sha256"]}
        (directory/"generation-config.json").write_text(json.dumps(configuration, ensure_ascii=False, indent=2), encoding="utf-8")
        report["generation"]["configuration"] = configuration
        try:
            response = provider.complete([{"role": "system", "content": PROMPT}, {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
                [], "query-variants:"+directory.name, max_tokens=2400, response_format={"type": "json_object"}, thinking=False)
            if response.get("tool_calls"):
                raise ValueError("改写器没有工具权限")
            report["generation"]["public_output"] = response.get("content")
            variants = validate_generated(strict_answer(response.get("content") or ""), questions)
            report["generation"]["status"] = "completed"
        except Exception as error:  # noqa: BLE001 - 收费后的任何生成故障都必须保留费用及失败报告，禁止自动重试。
            report["generation"].update(status="failed", error_type=type(error).__name__)
            failed = True
        finally:
            provider.close()
            changed = helper.protected_state(billing) != before
            failed |= changed
            report["generation"].update(cost_cny=billing.spent, usage=helper.usage_summary(billing),
                formal_business_integrity="changed_unattributed" if changed else "unchanged")
            save()
    elif options.variants_file:
        prior = json.loads(options.variants_file.read_text(encoding="utf-8"))
        if prior.get("dataset_sha256") != report["dataset_sha256"]:
            parser.error("改写文件与冻结语料不一致")
        if not isinstance(prior.get("variants"), dict) or set(prior["variants"]) != {row["id"] for row in questions}:
            parser.error("改写文件的题目编号必须与冻结语料完全一致")
        opaque = {f"q{index:03}": prior["variants"][row["id"]] for index, row in enumerate(questions)}
        variants = validate_generated(opaque, questions)
        report["generation"] = {"status": "reused", "cost_cny": 0, "file_sha256": hashlib.sha256(options.variants_file.read_bytes()).hexdigest()}
    if variants is not None:
        report["variants"] = variants
        report["variants_sha256"] = fingerprint(variants)
        (directory/"variants.json").write_text(json.dumps({"dataset_sha256": report["dataset_sha256"], "variants": variants},
                                                         ensure_ascii=False, indent=2), encoding="utf-8")
    db = Database(directory/"app.sqlite3")
    for row in frozen["sources"]:
        db.put("chat_turns", row["id"], {**row, "status": "completed"})
    body = Message(text="仅合成检索验收", request_id="multiquery-eval", thread_id="semantic-eval")
    traps = {"scope-trap", "future-trap", "revoked-trap"}
    for question in questions:
        args = {"query": question["query"], "collections": ["dialogue"], "start_date": "2025-01-01", "end_date": "2026-10-16", "limit": 20}
        row = {**question, "methods": {}}
        methods = {"raw_fts": search_evidence(db, body, args, deduplicate=False), "deduplicated_fts": search_evidence(db, body, args)}
        if variants is not None:
            methods["query_variants"] = search_evidence(db, body, {**args, "query_variants": variants[question["id"]]})
        for name, result in methods.items():
            sources = [item["source_id"] for item in result["items"]]
            row["methods"][name] = {"sources": sources, "metrics": dataset.metrics(sources, question["expected"]) if question["expected"] else None,
                "scope_traps_excluded": not bool(traps & set(sources)), "query": result.get("query"),
                "candidate_pool": result.get("candidate_pool")}
            failed |= bool(traps & set(sources))
        report["runs"].append(row)
        save()
    print(json.dumps({"report": str(output), "generation": report["generation"]["status"], "cost_cny": report["generation"]["cost_cny"],
        "summary": report["summary"], "schema_sizes": report["schema_sizes"]}, ensure_ascii=False))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
