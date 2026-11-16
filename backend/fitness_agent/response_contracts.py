"""只保留明确声明的公开标量字段形状，不携带历史值、自由文本或健康状况。"""
import json
import math
import re

from .models import SessionSetup

TRAINING_FIELDS = frozenset((SessionSetup.model_fields.keys() - {"item_id", "cue_notes", "prescription", "set_targets"}) | {"status"})
# 汇总字段及其公开简称同样需要跨轮沿用；仍不接受任意健康键名或保存模板值。
PUBLIC_FIELDS = TRAINING_FIELDS | {"recorded_sets","training_days","record_groups","calculable_sets","missing_weight_sets","volume_kg_reps",
    "local_sets","external_sets","days","volume","missing_weight","intensity","relative_intensity",
    "protein_known","fat_known","complete_days","sample_mean","records","latest_weight",
    "matches","needs_choice","adopted","total_days","completed_training_days",
    "window_days","comparable_days","target_grams","intake_grams","mean_difference_grams","ratio","unavailable_weight_kg"}
DECLARATION = re.compile(r'(?:^|[。！？;；])\s*(?:最终)?(?:只|仅)(?:返回|输出)\s*JSON\s*[:：]', re.IGNORECASE)
INHERIT = re.compile(r'(?:^|[。！？;；])\s*(?:仍|继续)?(?:只|仅)(?:返回|输出)(?:相同|同样)[^。！？;；\n]{0,20}JSON\s*[。.!！]?\s*$', re.IGNORECASE)


def declared_fields(text):
    """保守识别单行末尾的平面JSON模板；只取白名单键名，不保存模板值或解释文字。"""
    if '\n' in text or '\r' in text or '```' in text or text.lstrip().startswith('>'):
        return None
    matches = list(DECLARATION.finditer(text))
    if len(matches) != 1:
        return None
    template = re.fullmatch(r'\s*\{([^{}]+)\}\s*[。.!！]?\s*', text[matches[0].end():])
    if not template:
        return None
    fields = []
    for part in template[1].split(','):
        item = re.fullmatch(r'\s*"([a-z_]+)"\s*:\s*[^{}\[\]:,]+\s*', part)
        if not item or item[1] not in PUBLIC_FIELDS or item[1] in fields:
            return None
        fields.append(item[1])
    return fields or None


def response_contract(text, history, request_id):
    """仅本轮明确声明或明确要求沿用时提供形状；同主题合法历史以最近声明为准。"""
    fields = declared_fields(text)
    source = {"id": request_id, "version": None}
    if not fields:
        if DECLARATION.search(text) or not INHERIT.search(text):
            return None
        for group in reversed(history):
            # 后来的不支持声明也是边界，不能跨过去恢复更旧的格式。
            if group.get('has_response_declaration'):
                fields = group.get('response_fields')
                source = {"id": group['id'], "version": group['source_version']}
                break
    return {"format": "flat_json_object", "fields": fields, "source": source} if fields else None


def contract_issue(answer, contract):
    """确定性检查JSON形状；不从协议推断状态/数值正确，也不让模型复查覆盖失败。"""
    if not contract:
        return None
    try:
        pairs = json.loads(answer, object_pairs_hook=tuple)
        valid = (isinstance(pairs, tuple) and len(pairs) == len(contract['fields'])
            and {key for key, _ in pairs} == set(contract['fields'])
            and all(isinstance(value, (str, int, float, bool, type(None)))
                and (not isinstance(value, float) or math.isfinite(value)) for _, value in pairs))
    except (ValueError, TypeError, RecursionError):
        valid = False
    return None if valid else {"claim": "回答输出格式", "reason": "仅返回JSON对象且只能包含约定字段："
        + ', '.join(contract['fields']) + "；不添加其他字段、说明、代码围栏、重复键或非有限数。字段值仍须依据当前事实，未知不能补造。", "evidence_id": None}
