import copy
import json

import httpx
import pytest
from pydantic import ValidationError
from test_pipeline import graph_context, response_for  # noqa: F401 -- shared pytest fixture

from fitness_agent import pipeline, structure
from fitness_agent.chat_provider import ChatProvider
from fitness_agent.models import WorkoutItem
from fitness_agent.providers import BailianProvider, ProviderError
from fitness_agent.video_agents import organize_video


def ev(value="原话", **kwargs):
    """构造一条证据字典。"""
    return {"value": value, "kind": "explicit", "quote": "原话", "start_seconds": 1,
            "end_seconds": 2, **kwargs}


def item(identity, name="划船", **kwargs):
    """构造一个动作条目的字典。"""
    return WorkoutItem(id=identity, name=name, **kwargs).model_dump()


def decision(identity, role, target=None):
    """构造一条结构决策。"""
    return {"item_id": identity, "role": role, "target_id": target, "evidence": ev()}


def test_outline_relocates_related_title_without_changing_evidence_or_input():
    """验证错放字段能无损归位，缺失、空值和一致标题均兼容。"""
    for parent in ({}, {"related_title": None}, {"related_title": "俯身侧平举"}):
        raw = {"start_seconds": 1, "end_seconds": 2, "kind": "alternative", "title": "器械平替",
               "summary": "可选变式", "evidence": ev(related_title="俯身侧平举"), **parent}
        before = copy.deepcopy(raw)
        result = structure.OutlineSegment.model_validate(raw).model_dump()
        assert result["related_title"] == "俯身侧平举"
        assert result["evidence"] == structure.Evidence.model_validate(ev()).model_dump()
        assert raw == before


def test_outline_repair_does_not_hide_conflicts_invalid_types_or_unknown_fields():
    """验证局部归位仍保留信任边界的严格校验。"""
    raw = {"start_seconds": 1, "end_seconds": 2, "kind": "alternative", "title": "平替",
           "summary": "说明", "evidence": ev(related_title="划船")}
    invalid = [dict(raw, related_title="下拉"),
               dict(raw, evidence=ev(related_title={"name": "划船"})),
               dict(raw, evidence=ev(related_title="划船", unknown="不能忽略")),
               dict(raw, end_seconds=0)]
    for candidate in invalid:
        with pytest.raises(ValidationError):
            structure.OutlineSegment.model_validate(candidate)


def test_preview_alternative_and_continuation_preserve_source_separation():
    """验证预告、平替与延续保留来源分离。"""
    raw = {"title": "背部", "items": [item("preview"), item("main", cues=[ev("肩胛")]),
           item("alt", name="弹力带划船"), item("later", cues=[ev("躯干")])], "notes": []}
    before = copy.deepcopy(raw)
    result = structure.apply_reflection(raw, {"decisions": [decision("preview", "preview"), decision("main", "main"),
        decision("alt", "alternative", "main"), decision("later", "continuation", "main")]})
    assert raw == before
    assert [i["id"] for i in result["items"]] == ["main", "alt"]
    assert result["items"][1]["alternative_to"] == "main"
    assert result["items"][1]["relationship"]["quote"] == "原话"
    assert [cue["value"] for cue in result["items"][0]["cues"]] == ["肩胛", "躯干"]
    assert "内容预告" in result["overview"][0]["value"]


def test_continuation_keeps_conflicting_prescriptions_for_review():
    """验证延续动作保留冲突处方供复核。"""
    result = structure.apply_reflection({"items": [item("a", reps=ev(8)), item("b", reps=ev(12))]},
                                        {"decisions": [decision("a", "main"), decision("b", "continuation", "a")]})
    kept = result["items"][0]
    assert kept["reps"]["value"] == 8 and kept["reps"]["needs_review"]
    assert kept["cues"][0]["needs_review"] and "12" in kept["cues"][0]["value"]


@pytest.mark.parametrize("decisions", [[], [decision("missing", "main")], [decision("a", "main")] * 2,
    [decision("a", "alternative", "a")], [decision("a", "alternative", "missing")]])
def test_invalid_structure_never_silently_drops_or_duplicates_actions(decisions):
    """验证非法结构不会静默丢弃或重复动作。"""
    with pytest.raises(ProviderError):
        structure.apply_reflection({"items": [item("a")]}, {"decisions": decisions})


def test_different_variants_cannot_merge_even_when_model_says_continuation():
    """验证不同变式即使模型称为延续也不能合并。"""
    result = structure.apply_reflection({"items": [item("a", variant="宽握"), item("b", variant="窄握")]},
                                       {"decisions": [decision("a", "main"), decision("b", "continuation", "a")]})
    assert len(result["items"]) == 1
    assert result["overview"][0]["needs_review"]
    assert any("变式" in note for note in result["notes"])


def test_explanation_keeps_detailed_cues_and_breath_units_in_overview():
    """验证解释保留详细提示与呼吸单位到总览。"""
    result = structure.apply_reflection({"items": [item("a", cues=[ev("5个呼吸的对抗")])]},
                                       {"decisions": [decision("a", "explanation")]})
    assert not result["items"]
    assert "5个呼吸" in result["overview"][1]["value"]
    assert result["overview"][1]["quote"] == "原话"


def test_explicit_combination_counts_once_and_keeps_variant_cues():
    """验证显式组合只计一次并保留变式提示。"""
    quote = "内旋6次，外旋6次算一组，做5组"
    raw = {"items": [item("in", variant="内旋", cues=[ev("脚尖朝内")]),
                     item("out", variant="外旋", cues=[ev("脚尖朝外")]),
                     item("combo", name="腿弯举组合", reps=ev("内旋6次+外旋6次", quote=quote), sets=ev(5, quote=quote))]}
    a, b = decision("in", "component", "combo"), decision("out", "component", "combo")
    a["evidence"] = b["evidence"] = ev(quote, quote=quote)
    result = structure.apply_reflection(raw, {"decisions": [a, b, decision("combo", "main")]})
    assert len(result["items"]) == 1 and result["items"][0]["sets"]["value"] == 5
    assert [cue["value"] for cue in result["items"][0]["cues"]] == ["划船（内旋）：脚尖朝内", "划船（外旋）：脚尖朝外"]


def test_combination_without_explicit_whole_set_evidence_cannot_merge():
    """验证缺少显式整组证据的组合无法合并。"""
    with pytest.raises(ProviderError, match="组合"):
        structure.apply_reflection({"items": [item("a"), item("b")]},
                                  {"decisions": [decision("a", "main"), decision("b", "component", "a")]})


def test_overall_strategy_is_attributed_quote_not_invented_intensity_score():
    """验证总体策略是引用而非编造的强度分。"""
    raw = {"items": [], "intensity": []}
    speech = [{"text": "我会安排大重量深蹲，把机械张力补上。", "start_seconds": 17.76, "end_seconds": 23.8}]
    result = pipeline.retain_intensity_context(raw, speech, "s")
    assert result["intensity"][0]["quote"] == speech[0]["text"]
    assert result["intensity"][0]["value"].startswith("博主原话：")
    assert result["intensity"][0]["start_seconds"] == 17.76
    assert pipeline.retain_intensity_context(result, speech, "s") == result
    assert raw["intensity"] == []


def test_rm_is_intensity_not_sets_or_default_repetitions():
    """验证 RM 属于强度而非组数或默认次数。"""
    raw = {"title": "强度", "items": [item("a", sets=ev("5RM", quote="用5RM重量"))]}
    result, _ = pipeline.align_draft(raw, "s", 10, [{"text": "用5RM重量", "start_seconds": 1, "end_seconds": 2}], [])
    action = result["items"][0]
    assert action["sets"] is None and action["reps"] is None
    assert action["intensity"]["value"] == "5RM" and action["intensity"]["kind"] == "explicit"
    assert not pipeline._prescription_supported(5, "用5RM重量", "sets")
    assert not pipeline._prescription_supported(5, "用5RM重量", "reps")
    assert not pipeline._prescription_supported(5, "做5个呼吸", "duration_seconds")


def test_alignment_rebinds_alternative_targets_and_overview_to_new_source():
    """验证对齐重新绑定平替目标与总览到新来源。"""
    raw = {"title": "训练", "items": [item("a"), item("b", role="alternative", alternative_to="a", relationship=ev())],
           "overview": [ev("预告")], "intensity": [ev("重量说明")]}
    result, _ = pipeline.align_draft(raw, "source2", 10, [{"text": "原话", "start_seconds": 1, "end_seconds": 2}], [])
    assert result["items"][1]["alternative_to"] == result["items"][0]["id"]
    assert result["overview"][0]["source_id"] == "source2"
    assert result["intensity"][0]["source_id"] == "source2"


def test_conflicting_rm_in_reps_is_kept_with_its_original_evidence():
    """验证次数中冲突的 RM 保留其原始证据。"""
    raw = {"title": "强度冲突", "items": [item("a", intensity=ev("5RM", quote="使用5RM重量"),
        reps=ev("8~12RM", quote="也可以使用8~12RM重量", start_seconds=4, end_seconds=5))]}
    speech = [{"text": "使用5RM重量", "start_seconds": 1, "end_seconds": 2},
              {"text": "也可以使用8~12RM重量", "start_seconds": 4, "end_seconds": 5}]
    result, _ = pipeline.align_draft(raw, "s", 10, speech, [])
    action = result["items"][0]
    assert action["reps"] is None and action["intensity"]["value"] == "5RM"
    assert action["intensity"]["needs_review"]
    assert action["cues"][0]["value"] == "8~12RM"
    assert action["cues"][0]["quote"] == speech[1]["text"]
    assert action["cues"][0]["source_id"] == "s"
    assert action["cues"][0]["start_seconds"] == 4
    assert action["cues"][0]["needs_review"]


def test_global_evidence_precedes_local_analysis_and_reflection_replays_without_charge(graph_context, monkeypatch):  # noqa: F811
    """验证来源先于全片整理、独立核验，完成缓存重放不重复收费。"""
    settings, db, _ = graph_context
    monkeypatch.setattr(pipeline, "build_outline", structure.build_outline)
    monkeypatch.setattr(pipeline, "organize_video", organize_video)
    stages, candidates = [], []

    def handle(request):
        """分别模拟语音、视觉取证与两个独立职责的文本调用。"""
        if "/chat/completions" not in str(request.url):
            stages.append("asr")
            return response_for(request)
        content = json.loads(request.content)["messages"][1]["content"]
        prompt = content if isinstance(content, str) else content[0]["text"]
        if prompt.startswith("全片结构初读"):
            stages.append("outline")
            assert db.get("sources", "source")["transcript"]
            assert db.get("sources", "source")["frames"]
            output = {"segments": [], "intensity": [], "notes": []}
        elif prompt.startswith("职责：全片内容整理"):
            stages.append("organize")
            data = json.loads(prompt.split("\n来源数据：", 1)[1])
            assert any(row["value"] == "局部画面负荷说明" for row in data["catalog"].values())
            source = {"kind": "explicit", "scope": "prescription", "origin": "speech", "basis": ["t0"],
                      "start_seconds": 1, "end_seconds": 4, "needs_review": False}
            output = {"title": "全片训练", "summary": "有明确组数和次数的深蹲训练。", "items": [item("a", "深蹲",
                      sets={**source, "value": 3, "quote": "做3组"},
                      reps={**source, "value": 10, "quote": "每组10次"}, start_seconds=1, end_seconds=4)]}
            candidates.append(output)
        elif prompt.startswith("职责：独立内容核验"):
            stages.append("verify")
            data = json.loads(prompt.split("\n来源与候选：", 1)[1])
            assert data["candidate"]["summary"] == candidates[0]["summary"]
            output = {"draft": data["candidate"], "questions": [], "findings": ["来源支持三组，每组十次。"]}
        else:
            stages.append("local")
            assert "全片结构初读" in prompt and "RM" in prompt
            body = response_for(request).json()
            output = json.loads(body["choices"][0]["message"]["content"])
            output["draft"]["intensity"] = [ev("局部画面负荷说明", kind="observed", start_seconds=0, end_seconds=0)]
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(output)}}],
                                        "usage": {"prompt_tokens": 100, "completion_tokens": 100}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(pipeline, "BailianProvider", lambda config, database: BailianProvider(config, database, client))
        monkeypatch.setattr(pipeline, "ChatProvider", lambda config, database: ChatProvider(config, database, client))
        pipeline.run_job("job", db, settings)
        assert db.get("jobs", "job")["status"] == "review", db.get("jobs", "job").get("error")
        assert stages == ["asr", "outline", "local", "organize", "verify"]
        assert db.get("jobs", "job")["draft"]["items"][0]["sets"]["value"] == 3
        cost = db.budget_summary()["spent"]
        db.put("sources", "copy", {**db.get("sources", "source"), "id": "copy"})
        db.put("jobs", "copyjob", {"id": "copyjob", "source_id": "copy", "status": "queued"})
        pipeline.run_job("copyjob", db, settings)
        assert db.get("jobs", "copyjob")["status"] == "review"
        assert db.get("jobs", "copyjob")["draft"]["items"][0]["source_id"] == "copy"
        assert len(stages) == 5 and db.budget_summary()["spent"] == cost
