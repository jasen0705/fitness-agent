"""全片内容与训练执行的行为检查，避免只证明 JSON 能解析。"""
import json
from copy import deepcopy

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from fitness_agent.api import create_app
from fitness_agent.chat_provider import ChatProvider, OutputLimitError, validate_video_json
from fitness_agent.config import Settings
from fitness_agent.db import Database
from fitness_agent.domain import (
    exact_prescription,
    next_training_index,
    resolve_session_plan,
    validate_combinations,
)
from fitness_agent.models import Draft, WorkoutItem
from fitness_agent.pipeline import _prescription_supported, align_draft
from fitness_agent.providers import ProviderError
from fitness_agent.video_agents import VideoVerification, evidence_catalog, ground_draft


def claim(value, **changes):
    """构造有引用且明确用途的来源事实。"""
    return {"value": value, "kind": "explicit", "scope": "prescription", "origin": "speech",
            "basis": ["t0"], "quote": "总共3组", "start_seconds": 1, "end_seconds": 2,
            "needs_review": False, **changes}


def test_actual_first_set_never_becomes_total_and_scope_blocks_defaults():
    """第几组和已完成表现均不能成为模板总组数或默认次数。"""
    assert not _prescription_supported(1, "刚才是正式组第一组", "sets")
    assert not _prescription_supported(10, "刚才是第十组", "sets")
    assert _prescription_supported(3, "第一组结束了，总共3组", "sets")
    assert exact_prescription(claim(10, scope="creator_actual"), "reps") is None
    assert exact_prescription(claim(12, scope="example"), "reps") is None


def test_actual_parameters_move_to_source_notes_without_mutating_original():
    """博主当组表现保留出处，但不初始化为用户训练参数。"""
    catalog = {"t0": {"kind": "explicit", "quote": "完成10次", "start_seconds": 1, "end_seconds": 2}}
    original = Draft(title="教学", video_kind="tutorial", items=[WorkoutItem(name="侧平举",
        reps=claim(10, quote="完成10次", scope="creator_actual"))]).model_dump()
    before = deepcopy(original)
    result = ground_draft(original, catalog)
    assert original == before
    assert result["items"][0]["reps"] is None
    assert result["items"][0]["source_notes"][0]["quote"] == "完成10次"


@pytest.mark.parametrize("basis", [[], ["missing"]])
def test_unknown_citations_cannot_create_an_explicit_claim(basis):
    """不存在的引用必须失败，不能只靠模型声明 explicit。"""
    draft = {"title": "训练", "items": [{"name": "卧推", "sets": claim(3, basis=basis)}]}
    with pytest.raises(ProviderError, match="来源编号"):
        ground_draft(draft, {"t0": {"kind": "explicit", "quote": "总共3组"}})


def test_combination_and_many_clips_rebind_to_new_source():
    """组合轮数有独立字幕证据；同一动作的多个片段不增加动作数量。"""
    raw = {"title": "组合", "items": [{"id": "a", "name": "夹胸", "demonstrations": [
        {"start_seconds": 1, "end_seconds": 2}, {"start_seconds": 4, "end_seconds": 5}]},
        {"id": "b", "name": "俯卧撑"}], "combinations": [{"id": "g", "title": "热身", "kind": "superset",
        "item_ids": ["a", "b"], "sets": claim(3, quote="夹胸+俯卧撑(3组)", origin="subtitle", basis=["f0"]),
        "evidence": claim("超级组", quote="做一个超级组")}]}
    result, _ = align_draft(raw, "new-source", 10, [{"text": "做一个超级组", "start_seconds": 1, "end_seconds": 2}],
                            [{"timestamp": t} for t in (1, 2, 4, 5)])
    assert len(result["items"]) == 2 and len(result["items"][0]["demonstrations"]) == 2
    assert result["combinations"][0]["item_ids"] == [i["id"] for i in result["items"]]
    assert exact_prescription(result["combinations"][0]["sets"], "sets") == 3
    assert all(c["source_id"] == "new-source" for c in result["items"][0]["demonstrations"])


def test_superset_alternates_rounds_and_preserves_attached_drop():
    """完成A1转B1、B1转A2，递减段先完成再换组件。"""
    plan = {"items": [{"id": "a"}, {"id": "b"}, {"id": "c"}], "combinations": [
        {"id": "g", "kind": "superset", "item_ids": ["a", "b"]}]}
    session = {"active_index": 0, "setup": [{"item_id": i, "sets": 2} for i in ("a", "b", "c")]}
    assert next_training_index(plan, session, {("a", 1)}) == 1
    session["active_index"] = 1
    assert next_training_index(plan, session, {("a", 1), ("b", 1)}) == 0
    done = {(i, n) for i in ("a", "b") for n in (1, 2)}
    assert next_training_index(plan, session, done) == 2
    session["active_index"] = 0
    session["setup"][0] = {"item_id": "a", "sets": 3,
        "set_targets": [{"kind": "working"}, {"kind": "drop", "drop_parent": 1}, {"kind": "working"}]}
    assert next_training_index(plan, session, {("a", 1)}) == 0
    assert next_training_index(plan, session, {("a", 1), ("a", 2)}) == 1


def test_reference_preparation_excluded_and_alternative_rebinds_combination():
    """参考准备不进入必做清单，采用平替仍保留组合槽位。"""
    plan = {"items": [{"id": "r", "role": "reference"}, {"id": "a", "role": "main"},
        {"id": "b", "role": "main"}, {"id": "alt", "role": "alternative", "alternative_to": "a"}],
        "combinations": [{"id": "g", "item_ids": ["a", "b"]}]}
    before = deepcopy(plan)
    result = resolve_session_plan(plan, {"a": "alt"})
    assert [i["id"] for i in result["items"]] == ["alt", "b"]
    assert result["combinations"][0]["item_ids"] == ["alt", "b"] and plan == before
    plan["combinations"][0]["item_ids"] = ["r", "a"]
    with pytest.raises(HTTPException):
        validate_combinations(plan)


def test_raw_facts_outside_action_fields_are_available_to_global_agents():
    """组合字幕即使未写入动作的sets字段，也必须进入全片证据目录。"""
    raw = [{"result": {"draft": {"items": []}, "facts": [claim("组合3组", origin="subtitle")]}}]
    catalog = evidence_catalog(raw, [], {})
    assert catalog["f0"]["value"] == "组合3组"


def test_citation_cannot_pin_a_quote_to_an_unrelated_time():
    """真实编号也不能为错误时间背书；真实来源仍保留并标记待核对。"""
    raw = {"title": "训练", "items": [{"name": "卧推", "sets": claim(3, start_seconds=50, end_seconds=51)}]}
    result = ground_draft(raw, {"t0": {"quote": "总共3组", "kind": "explicit", "origin": "speech",
                                      "start_seconds": 1, "end_seconds": 2}})
    assert result["items"][0]["sets"]["needs_review"]
    assert exact_prescription(result["items"][0]["sets"], "sets") is None


@pytest.mark.parametrize("gap,missing,expected", [(.1, False, False), (5, False, True), (.1, True, True)])
def test_contiguous_speech_quote_does_not_create_a_spurious_review(gap, missing, expected):
    """跨句完整引文可追溯；漏句或跨长间隔不能伪造连续原话。"""
    catalog = {'t0':{'quote':'先吸气。','kind':'explicit','origin':'speech','start_seconds':1,'end_seconds':2},
               ('t2' if missing else 't1'):{'quote':'再下放。','kind':'explicit','origin':'speech',
                                         'start_seconds':2+gap,'end_seconds':3+gap}}
    raw = {'title':'教学','items':[{'name':'侧平举','cues':[claim('吸气配合下放',quote='先吸气。再下放。',
           scope='teaching',basis=list(catalog),start_seconds=1,end_seconds=3+gap)]}]}
    e = ground_draft(raw,catalog)['items'][0]['cues'][0]
    assert e['needs_review'] is expected
    assert e['quote']=='先吸气。再下放。' and not e['reviewed']


def test_legacy_visual_fact_quote_can_be_bound_to_original_speech():
    """旧视觉事实缺少来源通道时，只有原始口播确实包含引文才能确定为语音。"""
    catalog = {'t0':{'quote':'每组3次。','kind':'explicit','origin':'speech','start_seconds':1,'end_seconds':2},
               'f0':{'quote':'每组3次。','kind':'explicit','start_seconds':1,'end_seconds':2}}
    raw = {'title':'训练','items':[{'name':'划船','reps':claim(3,quote='每组3次。',basis=['f0'],origin=None)}]}
    e = ground_draft(raw,catalog)['items'][0]['reps']
    assert e['origin']=='speech' and not e['needs_review'] and 't0' in e['basis']
    catalog['t0']['quote']='每组5次。'
    assert ground_draft(raw,catalog)['items'][0]['reps']['needs_review']


def test_unmatched_quote_keeps_only_its_cited_context_and_never_a_default():
    """数字转写不一致的引用保留上下文回看，不能成为已验证原句或默认处方。"""
    raw = {'title':'教学','items':[{'name':'侧平举','source_notes':[claim('举例做5至6次',scope='example',
           quote='做5~6次',basis=['f0'],start_seconds=99,end_seconds=100)]}]}
    catalog = {'f0':{'kind':'explicit','quote':'做5~6次','start_seconds':10,'end_seconds':12}}
    result,_ = align_draft(raw,'source',100,[{'text':'做五六次','start_seconds':10,'end_seconds':12}],[],catalog=catalog)
    note = result['items'][0]['source_notes'][0]
    assert note['kind']=='inferred' and note['needs_review'] and not note['reviewed']
    assert note['quote']=='做5~6次' and note['start_seconds']==10 and note['end_seconds']==12
    assert result['items'][0]['reps'] is None


def test_unknown_purpose_stays_in_notes_and_real_variants_remain_separate():
    """用途不明的数字不变成处方；真实变式和平替关系不能因去重而消失。"""
    raw = {"title": "教学", "items": [{"id": "a", "name": "侧平举", "variant": "站姿",
           "reps": claim(10, scope="unknown")}, {"id": "b", "name": "侧平举", "variant": "俯身",
           "role": "alternative", "alternative_to": "a", "relationship": claim("可选俯身姿势", scope="teaching")}]}
    result = ground_draft(raw, {"t0": {"kind": "explicit", "quote": "总共3组", "origin": "speech"}})
    assert len(result["items"]) == 2 and result["items"][1]["alternative_to"] == "a"
    assert result["items"][0]["reps"] is None and result["items"][0]["source_notes"]


def test_singleton_evidence_wrapper_is_lossless_and_multiple_claims_still_fail():
    """兼容单对象外层包装，保留原引用；不能猜选多条理由或跳过严格字段校验。"""
    raw = {"title": "教学", "items": [{"name": "侧平举", "rationale": [claim("理由")]}]}
    result = validate_video_json(json.dumps(raw), Draft)
    assert result["items"][0]["rationale"]["quote"] == "总共3组"
    assert raw["items"][0]["rationale"] == [claim("理由")]
    for invalid in ([claim("一"), claim("二")], [claim("理由", unknown=True)], [{"value": []}]):
        raw["items"][0]["rationale"] = invalid
        with pytest.raises(ValidationError):
            validate_video_json(json.dumps(raw), Draft)


@pytest.mark.parametrize("quote", ["总共3组", "总共 3 组。", "总共３组。"])
def test_inferred_conflict_keeps_real_quote_clickable_but_not_a_default(quote):
    """矛盾的解释仍待确认，作为依据的原句能回看；纯推断没有伪造时间。"""
    raw = {"title": "呼吸教学", "issues": [claim("可能口误", kind="inferred", scope="teaching", quote=quote)], "items": []}
    catalog = {"t0": {"quote": quote, "kind": "explicit", "origin": "speech", "start_seconds": 1, "end_seconds": 2}}
    grounded = ground_draft(raw, catalog)
    result, _ = align_draft(grounded, "source", 10, [{"text": quote, "start_seconds": 1, "end_seconds": 2}], [])
    assert result["issues"][0]["kind"] == "inferred" and result["issues"][0]["needs_review"]
    assert result["issues"][0]["source_id"] == "source" and result["issues"][0]["start_seconds"] == 1
    assert result["issues"][0]["quote"] == quote
    raw["issues"][0]["basis"] = ["missing"]
    with pytest.raises(ProviderError, match="来源编号"):
        ground_draft(raw, catalog)


@pytest.mark.parametrize("retry_truncated", [False, True])
def test_json_length_retry_is_bounded_and_durable(tmp_path, retry_truncated):
    """只有截断才扩容一次；重放复用完整结果或截断标记，不重复收费。"""
    settings = Settings(_env_file=None, data_dir=tmp_path, api_key="test",
                        vision_input_per_million=1, vision_output_per_million=1)
    db, calls = Database(settings.db_path), []

    def handle(request):
        """小额度截断，大额度按测试返回完整 JSON 或再次截断。"""
        payload = json.loads(request.content)
        calls.append(payload["max_tokens"])
        truncated = payload["max_tokens"] == 16384 or retry_truncated
        return httpx.Response(200, json={"choices": [{"finish_reason": "length" if truncated else "stop",
            "message": {"content": '{"title":"完整教学","items":[]}'}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 100}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        provider = ChatProvider(settings, db, client)
        for _ in range(2):
            if retry_truncated:
                with pytest.raises(OutputLimitError):
                    provider.json_completion("教学资料", Draft, "bounded-video")
            else:
                assert provider.json_completion("教学资料", Draft, "bounded-video")["title"] == "完整教学"
    assert calls == [16384, 32768] and len(db.cost_history()) == 2


@pytest.mark.parametrize("raw", [
    '{"draft":{"title":"教学","items":[]},"questions":[],"findings":["没有处方"}',
    '{"draft":{"title":"教学","items":[]},"questions":[]},"findings":["没有处方"]}',
])
def test_json_punctuation_repair_keeps_all_values_and_validates_schema(raw):
    """补结构标点不改任何文字或数值，完成结果仍需通过业务模式校验。"""
    result = validate_video_json(raw, VideoVerification)
    assert result["draft"]["title"] == "教学" and result["findings"] == ["没有处方"]


@pytest.mark.parametrize("raw", [
    '{"title":"教学","items":[],"summary":"内容被截',
    '{"title":"教学","items":[],"unknown":true}',
    '{"title":"教学","items":[{"name":"卧推","sets":{"value":,"kind":"explicit"}}]}',
])
def test_json_repair_never_completes_values_or_discards_unknown_fields(raw):
    """不能因语法修复补造文本、参数或忽略多余字段。"""
    with pytest.raises(ValidationError):
        validate_video_json(raw, Draft)


def test_user_review_preserves_original_quote_and_type(tmp_path):
    """单条人工确认可保存进度，保持 AI 推断归属；改写才标本人填写。"""
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, access_token="review-test"), run_workers=False)
    source = {"id": "source", "kind": "upload", "duration_seconds": 10}
    original = Draft(title="教学", items=[WorkoutItem(id="a", name="侧平举", cues=[
        claim("这段可能口误", kind="inferred", quote="原句", source_id="source")])]).model_dump()
    db = app.state.db
    db.put("sources", "source", source)
    db.put("jobs", "job", {"id": "job", "source_id": "source", "status": "review", "draft": original})
    with TestClient(app, headers={"X-Access-Token": "review-test"}) as client:
        assert client.post("/api/jobs/job/save").status_code == 422
        candidate = deepcopy(original)
        candidate["items"][0]["cues"][0].update(reviewed=True, needs_review=False)
        result = client.put("/api/jobs/job/draft", json=candidate)
        assert result.status_code == 200, result.text
        cue = result.json()["draft"]["items"][0]["cues"][0]
        assert cue["quote"] == "原句" and cue["kind"] == "inferred" and cue["reviewed"]
        assert not cue["needs_review"] and not db.list("plans")
        candidate = result.json()["draft"]
        candidate["items"][0]["cues"][0]["value"] = "我自己的提醒"
        result = client.put("/api/jobs/job/draft", json=candidate)
        changed = result.json()["draft"]["items"][0]["cues"][0]
        assert changed["kind"] == "user" and changed["quote"] is None


def test_model_cannot_fake_the_users_review():
    """模型生成的人工确认字段不能通过视频资料信任边界。"""
    with pytest.raises(ProviderError, match="代替本人确认"):
        ground_draft({"title": "教学", "items": [], "overview": [claim("已确认", reviewed=True)]}, {})


def test_removed_reorganization_preserves_saved_job(tmp_path):
    """重整入口下线，重复请求也不改变原草稿或创建候选。"""
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, access_token="audit-test"), run_workers=False)
    db = app.state.db
    old = {"id": "old", "source_id": "source", "status": "review", "draft": {"title": "原草稿", "items": []}}
    db.put("sources", "source", {"id": "source", "kind": "upload", "title": "教学", "transcript": []})
    db.put("jobs", "old", deepcopy(old))
    with TestClient(app, headers={"X-Access-Token": "audit-test"}) as client:
        first = client.post("/api/jobs/old/reorganize")
        assert first.status_code == 410
        assert client.post("/api/jobs/old/reorganize").status_code == 410
    assert db.get("jobs", "old") == old
    assert len(db.list("jobs")) == 1 and not db.list("plans") and not db.list("sets")
