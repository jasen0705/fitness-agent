"""回答核验运行时验收：只读复查、有限修订、失败处理、共享预算与公开输出。"""
import json
from copy import deepcopy

import httpx
import pytest
from test_agents import ScriptedProvider, call, run
from test_agents import app as conversation_app
from test_agents import client as conversation_client
from test_conversation import plan_and_sheet

from fitness_agent.agents import FitnessAgent
from fitness_agent.answer_quality import (
    evidence_identifiers,
    parse_review,
    review_cards,
    review_context_guidance,
    review_messages,
)
from fitness_agent.chat_provider import ChatProvider
from fitness_agent.config import Settings
from fitness_agent.conversation import Message
from fitness_agent.providers import ProviderError

app = conversation_app
client = conversation_client


def test_history_review_cards_are_bounded_without_mutating_visible_records():
    """复查入口同步压缩历史卡，保留原组值与遗漏计数，界面仍可展开完整原文。"""
    card = {'type': 'stat', 'text': '', 'performances': [{'name': '卧推', 'date': '2026-10-14',
        'sets': [{'id': f'set-{index}', 'weight': 0 if index == 0 else None, 'reps': 10,
                  'raw_text': '重复识别原文' * 1000, 'raw': {'observed_text': '原文' * 1000}}
                 for index in range(100)]}]}
    before = deepcopy(card)
    compact = review_cards([card])[0]
    assert len(json.dumps(compact, ensure_ascii=False).encode('utf-8')) <= 9000
    assert compact['performances'][0]['sets'][0]['weight'] == 0
    assert compact['performances'][0]['sets'][1]['weight'] is None
    assert compact['model_projection']['source_sets'] == 100
    assert card == before


def test_record_receipt_and_partial_history_definitions_do_not_invent_conflicts():
    """真实工具回执解释新增与已存，省略的组不能被复查误认成未训练。"""
    packet = {'evidence': [
        {'tool': 'record_training_attachment', 'result': {'record_ids': ['existing'], 'imported_sets': 0, 'skipped_sets': 4}},
        {'tool': 'get_history', 'result': {'model_projection': {'omitted_sets': 8}}},
    ]}
    before = deepcopy(packet)
    guidance = review_context_guidance(packet)
    assert '新增0且已保存不矛盾' in guidance and '不能把len(sets)当完整组数' in guidance
    assert packet == before
    assert review_context_guidance({'evidence': [{'tool': 'read_source', 'result': {'record_ids': ['fake'], 'model_projection': {}}}]}) == ''



@pytest.mark.parametrize('tool', ['get_training_summary', 'get_longitudinal_context'])
@pytest.mark.parametrize('slot', ['evidence', 'prior_evidence'])
def test_weight_basis_definitions_follow_only_actual_structured_statistics(tool, slot):
    """当前或先前真实统计附带相同口径定义，保留未知/零与原观测，不把定义当新事实。"""
    summary = {'by_weight_basis': {'added_load': {'volume_kg_reps': 0}}}
    packet = {slot: [{'tool': tool, 'result': {'summary': summary if tool == 'get_training_summary' else {'training': summary}}}]}
    before = deepcopy(packet)
    guidance = review_context_guidance(packet)
    assert 'by_weight_basis按已记口径分组' in guidance
    assert '明确0kg乘已知次数仍为0' in guidance and '不自动把单手/单侧翻倍' in guidance
    assert 'unknown即weight_basis缺字段、null或空的未填口径行' in guidance
    assert '参数缺失行仍计入recorded_sets但不补零参与小计' in guidance
    assert '若要求含未知组的完整总量、总阻力或相对强度，则不能用小计冒充' in guidance
    assert '字段缺失时不能补成已读分组' in guidance
    assert packet == before


@pytest.mark.parametrize('fact', [
    {'tool': 'get_training_summary', 'omitted': '过长'},
    {'tool': 'get_training_summary', 'result': {'error': '失败', 'summary': {'by_weight_basis': {}}}},
    {'tool': 'get_training_summary', 'result': {'summary': {'volume_kg_reps': 0}}},
    {'tool': 'read_source', 'result': {'summary': {'by_weight_basis': {}}}},
])
def test_unread_or_old_statistics_do_not_claim_partition_observation(fact):
    """失败、省略、旧字段或来源自由文本不能触发分口径解释。"""
    assert 'by_weight_basis按已记口径分组' not in review_context_guidance({'evidence': [fact]})


def test_longitudinal_review_glossary_requires_real_provided_statistics():
    """固定字段定义只随真实统计证据提供，引用自由文字不能冒充该工具。"""
    packet = {"evidence": [{"id": "actual", "tool": "get_longitudinal_context", "result": {"summary": {"nutrition": {"recorded_meals": 700}}}}]}
    guidance = review_context_guidance(packet)
    assert "recorded_meals" in guidance and "estimated_days" in guidance
    assert "仍可能含估计" in guidance and "数值必须与结构化字段一致" in guidance
    assert guidance in review_messages(packet)[0]["content"]
    assert review_context_guidance({"evidence": [{"tool": "get_retrieval_source", "result": {
        "quote": "get_longitudinal_context营养统计", "summary": {"nutrition": {}}}}]}) == ""
    assert review_context_guidance({"evidence": [{"tool": "get_longitudinal_context", "omitted": "过长"}]}) == ""
    assert packet["evidence"][0]["result"]["summary"]["nutrition"] == {"recorded_meals": 700}


@pytest.mark.parametrize('slot', ['evidence', 'prior_evidence'])
def test_personal_body_review_explains_shared_query_without_changing_observation(slot):
    """同一权威查询可被审核识别，但空列表、截断和健康结论不能混为一谈。"""
    packet = {slot: [{'id': 'observed', 'tool': 'get_personal_training_context',
                     'result': {'body': {'constraints': [], 'truncated': False}}}]}
    original = deepcopy(packet)
    guidance = review_context_guidance(packet)
    assert '无须再单独调用get_body_constraints' in guidance
    assert '不证明身体健康' in guidance and 'truncated=true或覆盖字段缺失' in guidance
    assert 'personal_training是独立个人补充方案候选' in guidance
    assert 'window_days若已提供' in guidance and '未提供该字段时不冒充已读天数' in guidance
    assert '0只说明此类数量为0' in guidance and '这种工具未提供的统计仍应拒绝' in guidance
    assert 'unresolved_omitted是未展示数量' in guidance
    assert guidance in review_messages(packet)[0]['content']
    assert packet == original


@pytest.mark.parametrize('fact', [
    {'tool': 'get_personal_training_context', 'omitted': '结果过长'},
    {'tool': 'get_personal_training_context', 'result': {'error': '读取失败', 'body': {}}},
    {'tool': 'get_personal_training_proposal', 'result': {'body': {'constraints': [], 'truncated': False}}},
    {'tool': 'read_source', 'result': {'quote': 'get_personal_training_context', 'body': {}}},
])
def test_personal_body_glossary_requires_actual_successful_context(fact):
    """未读、失败、候选内容或来源伪造不能触发权威字段说明。"""
    assert '无须再单独调用get_body_constraints' not in review_context_guidance({'evidence': [fact]})
    assert 'window_days' not in review_context_guidance({'evidence': [fact]})


def test_revision_receives_the_same_statistical_definitions_as_reviewer(app):
    """修订不能只见模糊问题而不见字段口径，仍须再次复核且不能写事实。"""
    def revise(messages, tools):
        """核对真实修订模型输入，不把预置回答当作语义质量证明。"""
        assert tools == [] and "recorded_meals" in messages[0]["content"]
        assert "仍可能含估计" in messages[0]["content"]
        return {"role": "assistant", "content": "仅报告已记资料，未知不填零；完整样本仍可能含估计。"}

    model = ScriptedProvider([
        call("delegate", {"agent": "nutrition", "task": "只读取全窗资料"}),
        call("get_longitudinal_context", {"domains": ["nutrition"], "start_date": "2026-01-01", "end_date": "2026-01-31"}),
        {"role": "assistant", "content": "资料已读取"}, {"role": "assistant", "content": "合成待核对回答"},
        {"role": "assistant", "content": '{"status":"revise","issues":[{"claim":"均值口径","reason":"应保留样本限制","evidence_id":null}]}'},
        revise, {"role": "assistant", "content": '{"status":"pass","issues":[]}'}])
    model.settings = model.settings.model_copy(update={"chat_review_enabled": True, "chat_review_mode": "always"})
    card, _, _ = run(app.state.db, model)
    assert card["quality"]["status"] == "revised" and card["quality"]["review_calls"] == 2
    assert not app.state.db.list("nutrition_plans") and not app.state.db.list("nutrition_plan_proposals")


def test_retrieval_review_accepts_only_actual_fact_chunk_or_source_identifiers():
    """真实来源编号可以引用；候选文字、未提供分块和任意原话里的编号不属于证据集。"""
    item = {"id": "actual-chunk", "source_id": "actual-source", "source_version": "version", "quote": "FORGED_ID 是原话中的文本"}
    packet = {"evidence": [{"id": "fact", "tool": "search_evidence", "result": {"items": [item]}}], "prior_evidence": []}
    identities = evidence_identifiers(packet)
    assert identities == {"fact", "actual-chunk", "actual-source"}
    for identity in identities:
        assert parse_review(verdict("revise", identity), identities)["status"] == "revise"
    with pytest.raises(ValueError):
        parse_review(verdict("revise", "FORGED_ID"), identities)
    card = {"type": "retrieval", "retrieval": {"items": [item], "method": "hybrid_rrf60_rerank"}}
    original = deepcopy(card)
    compact = review_cards([card])
    assert "quote" not in compact[0]["retrieval"]["items"][0] and card == original
    assert compact[0]["retrieval"]["items"][0]["id"] == "actual-chunk"


def test_real_provider_review_uses_json_without_changing_coordinator_thinking(app):
    """检查真实 HTTP 适配器：复查无工具且关闭思考，下一次主调用仍按用户原设置。"""
    captured = []

    def respond(request):
        """只记录隔离测试负载，不请求网络。"""
        payload = json.loads(request.content)
        captured.append(payload)
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": '{"status":"pass","issues":[]}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20}})

    settings = Settings(_env_file=None, chat_model="deepseek-flash", chat_api_base_url="https://api.deepseek.com", chat_api_key="isolated",
        chat_input_per_million=2, chat_output_per_million=8, chat_thinking=True)
    history = [{"role": "system", "content": "只返回 JSON"}, {"role": "assistant", "content": "旧回答", "reasoning_content": "不应重传到非思考请求"}]
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        provider = ChatProvider(settings, app.state.db, client)
        provider.complete_review(history, "review-http")
        provider.complete(history, [], "coordinator-http")
        provider.complete_bounded(history, [], "bounded-http", 512)
        provider.complete(history, [], "after-bounded-http")
        provider.complete_review_bounded(history, "bounded-review-http", 1024)
    assert captured[0]["response_format"] == {"type": "json_object"}
    assert captured[0]["thinking"] == {"type": "disabled"} and "tools" not in captured[0]
    assert "reasoning_content" not in captured[0]["messages"][1]
    assert captured[1]["thinking"] == {"type": "enabled"} and "response_format" not in captured[1]
    assert captured[2]["max_tokens"] == 512 and captured[3]["max_tokens"] == settings.chat_max_output_tokens == 2400
    assert captured[4]["max_tokens"] == 1024 and captured[4]["thinking"] == {"type":"disabled"}
    assert captured[4]["response_format"] == {"type":"json_object"} and "tools" not in captured[4]
    assert history[1]["reasoning_content"] == "不应重传到非思考请求"


def reviewing(responses, max_calls=12):
    """沿用脚本模型并显式开启真实图中的复查节点，不请求付费模型。"""
    provider = ScriptedProvider(responses, max_calls=max_calls)
    provider.settings.chat_review_enabled = True
    provider.settings.chat_review_mode = "always"
    provider.settings.chat_optimistic_stream = False
    return provider


def answer(text="未核实的执行建议", reasoning=None):
    """构造模型正文与独立思考字段，便于跟踪候选是否泄露。"""
    message = {"role": "assistant", "content": text}
    if reasoning:
        message["reasoning_content"] = reasoning
    return message


def verdict(status="pass", evidence_id=None):
    """构造完整复查结果，缺口与引用编号仍由真实解析器校验。"""
    issues = [] if status == "pass" else [{"claim": "执行建议", "reason": "缺少余力与重量口径", "evidence_id": evidence_id}]
    return answer(json.dumps({"status": status, "issues": issues}, ensure_ascii=False))


def fail_provider(messages, tools):
    """模拟已进入模型调用后的远程失败，不能默认为核验通过。"""
    raise ProviderError("测试核验服务不可用")


@pytest.mark.parametrize('review', [answer('{invalid'), verdict('block')], ids=['unavailable', 'blocked'])
def test_history_records_remain_visible_when_analysis_cannot_finish(app, review):
    """分析中断不质疑原记录，也不泄露未通过的建议；明细仍来自真实历史查询。"""
    from fitness_agent.external_records import (
        ExternalRecordsConfirm,
        ExternalRecordsPreview,
        confirm_external_records,
        preview_external_records,
    )
    db = app.state.db
    preview = preview_external_records(db, ExternalRecordsPreview(source_name='用户提供的历史.csv',
        content='日期,动作,重量,次数,单位\n2026-10-14,卧推,0,10,kg\n2026-10-14,划船,,8,kg', format='csv'))
    confirm_external_records(db, ExternalRecordsConfirm(preview_id=preview['preview_id'],
        accepted_row_ids=[row['row_id'] for row in preview['rows']]))
    before = deepcopy(db.list('external_sets'))
    provider = reviewing([call('get_history', {'show_records': True}), answer(), review])
    card, _, stored = run(db, provider, text='这是历史训练记录，整理成表格')
    assert card['quality']['status'] in {'blocked', 'unverified'}
    assert '这是历史训练记录，整理成表格' in card['text'] and '核验' not in card['text']
    assert card['response_incomplete'] is True
    assert '未核实的执行建议' not in card['text']
    performances = [p for child in card['cards'] for p in child.get('performances', [])]
    assert len(performances) == 2
    assert {p['sets'][0]['weight_kg'] for p in performances} == {0, None}
    assert db.list('external_sets') == before
    assert stored[-1][-1]['content'] == card['text']
    from fitness_agent.conversation import public_turn

    legacy = {'id': 'old-history-reply', 'card': {**card, 'text': '这次回答未完成证据核验。'}}
    original = deepcopy(legacy)
    assert '核验' not in public_turn(db, legacy)['card']['text']
    assert legacy == original


def test_review_pass_preserves_answer_and_shared_call_counts(app):
    """正常复查保留正文，核验调用与主 Agent 共用调用计数。"""
    provider = reviewing([answer("RM 是负荷表达，具体次数仍需明确。"), verdict()])
    card, steps, stored = run(app.state.db, provider)
    assert card["text"] == "RM 是负荷表达，具体次数仍需明确。"
    assert card["quality"] == {"status": "passed", "issues": [], "review_calls": 1, "revision_count": 0}
    assert card["agent_usage"]["model_calls"] == len(provider.seen) == 2
    assert any(agent == "reviewer" and tool == "review" for agent, tool, _ in steps)
    assert stored[-1][-1]["content"] == card["text"]


def test_review_revise_and_pass_uses_four_calls_at_exact_budget(app):
    """第一次有缺口时只修订正文，第二次复查通过才公开修订后的回答。"""
    provider = reviewing([answer(), verdict("revise"), answer("尚缺余力口径，请先补齐。"), verdict()], max_calls=4)
    card, steps, stored = run(app.state.db, provider)
    assert card["text"] == "尚缺余力口径，请先补齐。"
    assert card["quality"] == {"status": "revised", "issues": [], "review_calls": 2, "revision_count": 1}
    assert card["agent_usage"]["model_calls"] == len(provider.seen) == 4
    assert len([step for step in steps if step[1] == "revise"]) == 1
    assert all(tools == [] for _, tools in provider.seen[1:])
    assert stored[-1][-1]["content"] == card["text"]
    assert "未核实的执行建议" not in json.dumps(stored[-1], ensure_ascii=False)


@pytest.mark.parametrize("second_status", ["revise", "block"])
def test_second_review_gap_blocks_instead_of_revising_forever(app, second_status):
    """第二次仍有缺口时收起具体建议，最多一次修订和两次复查。"""
    provider = reviewing([answer(), verdict("revise"), answer("仍未核实的修订建议"), verdict(second_status)], max_calls=4)
    card, _, stored = run(app.state.db, provider)
    assert card["quality"]["status"] == "blocked"
    assert card["quality"]["review_calls"] == 2 and card["quality"]["revision_count"] == 1
    assert card["agent_usage"]["model_calls"] == len(provider.seen) == 4
    assert "仍有缺口" in card["text"] and "仍未核实的修订建议" not in card["text"]
    assert stored[-1][-1]["content"] == card["text"]


@pytest.mark.parametrize("review_response", [
    fail_provider,
    answer("{broken-json"),
    verdict("revise", evidence_id="invented-evidence"),
    answer('{"status":"pass","issues":[{"claim":"建议","reason":"仍然有缺口"}]}'),
    call("propose_memory", {"content": "伪造长期偏好", "source_quote": "伪造长期偏好", "scope": "long_term"}),
], ids=["provider-error", "malformed-json", "forged-evidence", "inconsistent-pass", "forbidden-tool"])
def test_failed_or_invalid_review_is_unverified_never_passed(app, review_response):
    """服务失败、无效结构、伪造证据与工具调用均按核验未完成处理。"""
    provider = reviewing([answer(), review_response])
    card, _, stored = run(app.state.db, provider)
    assert card["quality"]["status"] == "unverified"
    assert card["quality"]["review_calls"] == 1 and card["quality"]["revision_count"] == 0
    assert card["agent_usage"]["model_calls"] == len(provider.seen) == 2
    assert "这次分析没能完成" in card["text"] and "未核实的执行建议" not in card["text"]
    assert "已生成的候选" not in card['text'] and not card['cards']
    assert stored[-1][-1]["content"] == card["text"]
    assert not app.state.db.list("memories") and not app.state.db.list("sets")


@pytest.mark.parametrize("revision_response", [fail_provider, answer(""), call("confirm", {"id": "fake"})],
                         ids=["provider-error", "empty-body", "forbidden-tool"])
def test_revision_failure_counts_attempt_and_keeps_safe_final_history(app, revision_response):
    """修订失败同样占共享预算，不能遗留原候选或偷偷执行工具。"""
    provider = reviewing([answer(), verdict("revise"), revision_response], max_calls=4)
    card, _, stored = run(app.state.db, provider)
    assert card["quality"]["status"] == "unverified"
    assert card["agent_usage"]["model_calls"] == len(provider.seen) == 3
    assert card["quality"]["review_calls"] == 1 and card["quality"]["revision_count"] == 0
    assert card["quality"]["issues"][0]["reason"] == "修订未完成"
    assert stored[-1][-1]["content"] == card["text"]
    assert "未核实的执行建议" not in json.dumps(stored[-1], ensure_ascii=False)
    assert all(tools == [] for _, tools in provider.seen[1:])
    assert not app.state.db.list("sets")


def test_three_call_budget_refuses_revision_without_overspending(app):
    """三次额度不能容纳修订及再次复查，明确阻断且不启动额外调用。"""
    provider = reviewing([answer(), verdict("revise"), fail_provider], max_calls=3)
    card, steps, _ = run(app.state.db, provider)
    assert card["quality"]["status"] == "blocked"
    assert card["quality"]["revision_count"] == 0
    assert card["agent_usage"]["model_calls"] == len(provider.seen) == 2
    assert not any(step[1] == "revise" for step in steps)


def test_reviewer_gets_independent_public_evidence_without_reasoning_or_tools(app):
    """复查员获得原始工具证据，不能继承 Agent 内部推理或写入权限。"""
    def inspect_review(messages, tools):
        """核对真实复查上下文只含规则和公开数据包，证据来自已调用工具。"""
        assert tools == [] and [message["role"] for message in messages] == ["system", "user"]
        packet = json.loads(messages[1]["content"])
        assert packet["answer"] == "个人档案仍有缺项。"
        assert packet["evidence"][0]["tool"] == "get_profile"
        assert "result" in packet["evidence"][0] and packet["evidence"][0]["id"]
        assert packet["execution_trace"][0]["tool"] == "get_profile"
        encoded = json.dumps(messages, ensure_ascii=False)
        assert "reasoning_content" not in encoded and "工具内部思考" not in encoded and "正文内部思考" not in encoded
        return verdict()

    provider = reviewing([call("get_profile", {"fields": ["experience", "goal"]}) | {"reasoning_content": "工具内部思考"},
                          answer("个人档案仍有缺项。", "正文内部思考"), inspect_review])
    card, _, _ = run(app.state.db, provider)
    assert card["quality"]["status"] == "passed" and card["agent_usage"]["model_calls"] == 3
    assert not app.state.db.list("sets")


@pytest.mark.parametrize("final_status", ["pass", "block"])
def test_review_buffers_candidate_and_revision_stream_until_safe_final(app, final_status):
    """启用核验后候选、修订草稿与内部思考均不流出，最后只公开核验结果。"""
    snapshots, stored, leaked = [], [], []
    provider = reviewing([])
    original_delta = lambda text: leaked.append(text)
    provider.on_text_delta = original_delta

    def draft(messages, tools):
        """主 Agent 生成候选时，真实运行时关闭公开增量回调。"""
        assert provider.on_text_delta is None
        return answer("CANDIDATE_MUST_NOT_BE_PUBLIC", "PRIVATE_MAIN_REASONING")

    def revise(messages, tools):
        """修订模型同样只有独立公开输入和空工具列表。"""
        assert provider.on_text_delta is None and tools == []
        assert [message["role"] for message in messages] == ["system", "user"]
        assert "reasoning_content" not in json.dumps(messages)
        return answer("SAFE_FINAL" if final_status == "pass" else "REVISION_MUST_NOT_BE_PUBLIC")

    def review(messages, tools):
        """复查 JSON 不用流式正文通道发送，不能泄露评分过程。"""
        assert provider.on_text_delta is None and tools == []
        return verdict("revise" if len(provider.seen) == 2 else final_status)

    provider.responses = iter([draft, review, revise, review])
    agent = FitnessAgent(provider, app.state.db, Message(text="请解释如何调整", request_id="quality-stream-safe"),
                         lambda *step: None, lambda messages: stored.append(deepcopy(messages)), snapshots.append)
    card = agent.run()
    assert not leaked and provider.on_text_delta is original_delta
    assert [text for text in snapshots if text] == [card["text"]]
    assert "CANDIDATE_MUST_NOT_BE_PUBLIC" not in json.dumps(snapshots)
    assert "REVISION_MUST_NOT_BE_PUBLIC" not in json.dumps(snapshots)
    assert stored[-1][-1]["content"] == card["text"]
    assert card["quality"]["status"] == ("revised" if final_status == "pass" else "blocked")


def test_api_history_retry_and_sse_publish_only_safe_final_text(client, app, monkeypatch):
    """真实鉴权历史、幂等发送及 SSE 接口均隐藏原候选与内部消息。"""
    provider = reviewing([answer("UNSAFE_CANDIDATE", "PRIVATE_REASONING"), verdict("block")])
    provider.close = lambda: None
    monkeypatch.setattr("fitness_agent.conversation.ChatProvider", lambda settings, db: provider)
    body = {"text": "帮我调整训练", "request_id": "quality-public-history"}
    assert client.post("/api/chat", json=body).status_code == 200
    stored = app.state.db.get("chat_turns", body["request_id"])
    assert stored["status"] == "completed" and stored["card"]["quality"]["status"] == "blocked"
    assert stored["model_messages"][-1]["content"] == stored["card"]["text"]
    for response in [client.get("/api/chat"), client.post("/api/chat", json=body),
                     client.get(f"/api/chat/{body['request_id']}/stream")]:
        assert response.status_code == 200
        assert "UNSAFE_CANDIDATE" not in response.text and "PRIVATE_REASONING" not in response.text
        assert "model_messages" not in response.text and "reasoning_content" not in response.text
        assert "证据" in response.text
    assert len(provider.seen) == 2


def test_tool_call_candidate_does_not_leak_through_progress_or_stream(app):
    """含工具调用的临时正文也需缓冲，不能从公开步骤绕过核验。"""
    snapshots, steps = [], []
    provider = reviewing([call("get_jobs") | {"content": "TOOL_CALL_UNSAFE_DRAFT", "reasoning_content": "PRIVATE_TOOL_REASONING"},
                          answer("FINAL_UNSAFE_DRAFT"), verdict("block")])
    agent = FitnessAgent(provider, app.state.db, Message(text="查看视频状态", request_id="quality-tool-stream-safe"),
                         lambda *step: steps.append(step), stream=snapshots.append)
    card = agent.run()
    visible = json.dumps({"stream": snapshots, "steps": steps, "card": card})
    assert "TOOL_CALL_UNSAFE_DRAFT" not in visible and "FINAL_UNSAFE_DRAFT" not in visible
    assert "PRIVATE_TOOL_REASONING" not in visible
    assert [text for text in snapshots if text] == [card["text"]]
    assert card["quality"]["status"] == "blocked" and card["agent_usage"]["tool_calls"] == 1


@pytest.mark.parametrize("previous_tool", ["get_plan", "read_source"])
def test_followup_review_and_revision_reuse_prior_raw_evidence_and_known_context(client, app, previous_tool):
    """同主题追问不必重复查询，复查与修订共用原始历史证据和已知动作上下文。"""
    if previous_tool == "get_plan":
        plan, _ = plan_and_sheet(client)
        args, exercise = {"id": plan["id"]}, "杠铃深蹲"
    else:
        app.state.db.put("sources", "prior-video", {"id": "prior-video", "title": "面拉讲解", "url": "https://example.com/source",
                         "transcript": [{"text": "绳索面拉保持稳定，不要借力。", "start_seconds": 12, "end_seconds": 18}]})
        args, exercise = {"id": "prior-video", "start_seconds": 10, "end_seconds": 20}, "绳索面拉"
    first_question = f"请讲解{exercise}，动作和变式已经提供。"
    old_claim = "OLD_ASSISTANT_INTERPRETATION_IS_NOT_RAW_EVIDENCE"
    first = reviewing([call(previous_tool, args) | {"reasoning_content": "PRIVATE_PRIOR_TOOL_REASONING"},
                       answer(old_claim, "PRIVATE_PRIOR_FINAL_REASONING"), verdict()])
    prior_card, _, prior_messages = run(app.state.db, first, first_question, request_id="quality-prior-observation")
    app.state.db.put("chat_turns", "quality-prior-observation", {
        "id": "quality-prior-observation", "text": first_question, "status": "completed", "session_id": None,
        "thread_id": None, "created_at": "2026-01-01", "card": prior_card, "model_messages": prior_messages[-1]})
    packets = []

    def inspect_review(messages, tools):
        """历史只读结果可作为真实证据引用，助手旧结论仅放在公开对话中。"""
        packet = json.loads(messages[1]["content"])
        packets.append(packet)
        assert tools == [] and packet["evidence"] == []
        assert len(packet["prior_evidence"]) == 1
        prior = packet["prior_evidence"][0]
        assert prior["tool"] == previous_tool and prior["arguments"] == args and prior["id"].startswith("prior-")
        assert exercise in json.dumps(prior["result"], ensure_ascii=False)
        assert old_claim not in json.dumps(packet["prior_evidence"])
        assert packet["conversation"] == [{"role": "user", "content": first_question}, {"role": "assistant", "content": old_claim}]
        assert all(set(message) == {"role", "content"} for message in packet["conversation"])
        assert packet["current_state"]["memories"] == []
        encoded = json.dumps(messages)
        assert "reasoning_content" not in encoded and "PRIVATE_PRIOR" not in encoded
        if len(packets) == 1:
            return verdict("revise", evidence_id=prior["id"])
        assert prior["id"] == packets[0]["prior_evidence"][0]["id"]
        return verdict()

    def inspect_revision(messages, tools):
        """修订获得同一上下文和稳定证据，不能再误称用户没有提供动作。"""
        packet = json.loads(messages[1]["content"])
        assert tools == [] and [message["role"] for message in messages] == ["system", "user"]
        assert packet["conversation"] == packets[0]["conversation"]
        assert packet["prior_evidence"] == packets[0]["prior_evidence"]
        assert packet["issues"][0]["evidence_id"] == packet["prior_evidence"][0]["id"]
        assert packet["current_state"]["memories"] == []
        assert exercise in json.dumps(packet, ensure_ascii=False) and "reasoning_content" not in json.dumps(packet)
        return answer(f"已知动作是{exercise}，加重判断仍需当前余力与重量口径。")

    followup = reviewing([answer("动作尚未提供"), inspect_review, inspect_revision, inspect_review])
    card, _, _ = run(app.state.db, followup, "刚才那个动作怎么加重？", request_id="quality-prior-followup")
    assert card["quality"]["status"] == "revised" and exercise in card["text"]
    assert card["agent_usage"] == {"model_calls": 4, "tool_calls": 0, "delegations": 0}


def test_previous_assistant_claim_alone_never_becomes_original_evidence(app):
    """没有原始工具观测的旧回答只能提供对话背景，不能冒充已核实证据。"""
    old_claim = "以前助手说可以直接加重十公斤"
    app.state.db.put("chat_turns", "quality-prior-claim", {
        "id": "quality-prior-claim", "text": "上次该怎么加重？", "status": "completed", "session_id": None,
        "thread_id": None, "created_at": "2026-01-01", "card": {"type": "answer", "text": old_claim},
        "model_messages": [{"role": "user", "content": "上次该怎么加重？"}, answer(old_claim, "PRIVATE_OLD_CLAIM_REASONING")]})

    def inspect_review(messages, tools):
        """旧自然语言结论没有证据编号，也不补造成当前事实。"""
        packet = json.loads(messages[1]["content"])
        assert tools == [] and packet["prior_evidence"] == [] and packet["evidence"] == []
        assert any(message["content"] == old_claim for message in packet["conversation"])
        assert "PRIVATE_OLD_CLAIM_REASONING" not in json.dumps(packet)
        return verdict("block")

    provider = reviewing([answer("沿用旧结论直接加重十公斤"), inspect_review])
    card, _, _ = run(app.state.db, provider, "那就照刚才说的练？", request_id="quality-claim-followup")
    assert card["quality"]["status"] == "blocked" and card["agent_usage"]["tool_calls"] == 0


@pytest.mark.parametrize("result", ["revised", "blocked", "unverified"])
def test_changed_final_answer_discards_old_reasoning_but_preserves_tool_reasoning(app, result):
    """修订或收起正文后删除旧正文推理，原生工具调用续接所需推理仍保留。"""
    responses = [call("get_jobs") | {"reasoning_content": "NATIVE_TOOL_REASONING"},
                 answer("OLD_UNSAFE_FINAL_TEXT", "OLD_FINAL_REASONING")]
    if result == "revised":
        responses += [verdict("revise"), answer("已修订，仍需核对实际条件。", "REVISION_PRIVATE_REASONING"), verdict()]
    elif result == "blocked":
        responses += [verdict("block")]
    else:
        responses += [fail_provider]
    provider = reviewing(responses)
    card, _, stored = run(app.state.db, provider, request_id="quality-reasoning-replacement")
    messages = stored[-1]
    finals = [message for message in messages if message["role"] == "assistant" and not message.get("tool_calls")]
    tool_requests = [message for message in messages if message.get("tool_calls")]
    assert card["quality"]["status"] == result and finals[-1]["content"] == card["text"]
    assert "reasoning_content" not in finals[-1]
    assert tool_requests[0]["reasoning_content"] == "NATIVE_TOOL_REASONING"
    assert "OLD_FINAL_REASONING" not in json.dumps(messages) and "REVISION_PRIVATE_REASONING" not in json.dumps(messages)
    ChatProvider.validate_tool_history(messages)
