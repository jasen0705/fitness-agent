"""决策模型只辅助首轮工具选择；是否调用以及业务写入仍由原Agent与后端控制。"""
import time

from .jev_intents import IntentAnalyzer


def route_decision(runner):
    """只发送当前原话、最近少量用户上下文和附件类型，不附带历史库或图片原文。"""
    settings = runner.provider.settings
    if not settings.chat_decision_enabled:
        return None
    attachment = runner.current_state.get('attachment') or {}
    source = attachment.get('observation') or {}
    training = source.get('training')
    kind = attachment.get('kind')
    if training is not None:
        kind = 'training_record' if any(item['status'] == 'completed' for item in training['items']) else 'training_plan'
    recent = [message['content'] for message in runner.previous if message['role'] == 'user'][-4:]
    started = time.perf_counter()
    try:
        decision = IntentAnalyzer(settings, runner.tools.billing).analyze({
            'message': runner.body.text, 'recent_user_messages': recent, 'attachment_kind': kind})
    except ValueError:
        decision = {'status': 'unavailable', 'provider': settings.decision_provider, 'selected': [],
                    'execution_authorized': False, 'reason': '判断输入超出支持范围，保留原协调器处理'}
    loaded = []
    selected = set(decision.get('selected', []))
    if kind == 'training_record' and 'record' in selected:
        loaded.append('record_training_attachment')
    if 'history' in selected:
        loaded.extend(['get_history', 'get_training_summary', 'search_evidence'])
    return {**decision, 'preloaded_tools': loaded,
            'duration_ms': round((time.perf_counter() - started) * 1000, 3),
            'notice': '判断只辅助预加载工具参数，不是用户授权或已执行结果；不确定和故障由协调器按完整原话继续处理，不强制追问。'}
