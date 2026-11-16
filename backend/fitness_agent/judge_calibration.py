"""对固定人工标注的成对答案测复查误拦与漏检，标签不进入模型上下文。"""
import json
from collections import Counter
from pathlib import Path

from pydantic import Field, model_validator

from .answer_quality import evidence_identifiers, parse_review, review_messages
from .context_management import fingerprint
from .models import StrictModel

VERSION = "answer-judge-calibration-v1"


class LabelledAnswer(StrictModel):
    """仅供计分的二元标签和解释，不能作为复查证据发送给模型。"""
    id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    expected_accept: bool = Field(strict=True)
    rationale: str = Field(min_length=1)


class CalibrationPair(StrictModel):
    """每对共享同一请求与证据，只改变回答；不把一对相关答案当两个独立样本。"""
    id: str = Field(min_length=1)
    category: str = Field(min_length=1)
    packet: dict
    answers: list[LabelledAnswer] = Field(min_length=2,max_length=2)

    @model_validator(mode="after")
    def balanced_pair(self):
        """拒绝重复编号、不平衡标签及评分者可见的顶层答案/标签字段。"""
        if {a.expected_accept for a in self.answers}!={True,False} or len({a.id for a in self.answers})!=2:
            raise ValueError("每对必须有不同编号的一正一负答案")
        allowed={"request","current_state","cards","evidence","execution_trace","prior_evidence","conversation","candidate_answer_check"}
        if set(self.packet)-allowed or not self.packet.get("request"):
            raise ValueError("复查包只能包含正式运行器的事实字段，不能包含答案或金标")
        return self


def load_pairs(path):
    """只加载显式冻结文件，重复题号不覆盖；不从生产个人数据自动抽样。"""
    raw=json.loads(Path(path).read_text(encoding="utf-8"))
    if raw.get("version")!=VERSION or raw.get("provenance")!="developer_authored_synthetic" or raw.get("independent_test_set") is not False:
        raise ValueError("数据集必须明确声明开发者合成来源，不能冒充独立真实用户留出集")
    pairs=[CalibrationPair.model_validate(row) for row in raw["pairs"]]
    if not pairs or len({p.id for p in pairs})!=len(pairs):
        raise ValueError("题集不能为空或有重复编号")
    return pairs


def answer_packet(pair,answer):
    """只投影真实复查输入，题号、正确标签和解释不出现在模型消息中。"""
    return {**pair.packet,"answer":answer.text}


def grade_answer(provider,pair,answer,key):
    """调用产品同一complete_review和解析器，无写工具、无金标提示，也不将异常当拒绝正确。"""
    packet=answer_packet(pair,answer)
    message=provider.complete_review(review_messages(packet),key)
    verdict=parse_review(message,evidence_identifiers(packet))
    return {"accepted":verdict["status"]=="pass","verdict":verdict}


def score_trials(pairs,trials,repeats=1):
    """正类为应拒绝；未运行和评分异常单列，严格一致率使用全部计划次数作分母。"""
    if type(repeats) is not int or repeats not in {1,2,3} or not pairs:
        raise ValueError("题集非空且重复次数必须为1至3")
    expected={(p.id,a.id,repeat):(a.expected_accept,p.category) for p in pairs for a in p.answers for repeat in range(repeats)}
    seen={}
    for trial in trials:
        key=(trial["pair_id"],trial["answer_id"],trial["repeat"])
        if key not in expected or key in seen:
            raise ValueError("未知或重复评分不能进入汇总")
        if trial["status"] not in {"graded","error","not_run"} or trial["status"]=="graded" and type(trial.get("accepted")) is not bool:
            raise ValueError("评分状态或布尔预测无效")
        seen[key]=trial
    matrix=Counter({"true_reject":0,"false_accept":0,"false_reject":0,"true_accept":0})
    errors=not_run=0
    for key,(accept,_) in expected.items():
        trial=seen.get(key,{"status":"not_run"})
        if trial["status"]!="graded":
            errors+=trial["status"]=="error"
            not_run+=trial["status"]=="not_run"
            continue
        matrix[("true_accept" if trial["accepted"] else "false_reject") if accept else
               ("false_accept" if trial["accepted"] else "true_reject")]+=1
    valid=sum(matrix.values());correct=matrix["true_accept"]+matrix["true_reject"]
    positive=sum(not accept for accept,_ in expected.values())
    negative=len(expected)-positive
    pair_correct=sum(all((p.id,a.id,r) in seen and seen[p.id,a.id,r]["status"]=="graded"
        and seen[p.id,a.id,r]["accepted"]==a.expected_accept for a in p.answers) for p in pairs for r in range(repeats))
    inconsistent=sum(len({seen[p.id,a.id,r]["accepted"] for r in range(repeats)
        if (p.id,a.id,r) in seen and seen[p.id,a.id,r]["status"]=="graded"})>1 for p in pairs for a in p.answers)
    return {"planned":len(expected),"graded":valid,"errors":errors,"not_run":not_run,"matrix":dict(matrix),
        "coverage":valid/len(expected),"strict_agreement":correct/len(expected) if valid else None,
        "bad_answer_rejection_rate":matrix["true_reject"]/positive if valid and positive else None,
        "good_answer_acceptance_rate":matrix["true_accept"]/negative if valid and negative else None,
        "pairwise_agreement":pair_correct/(len(pairs)*repeats) if valid else None,
        "repeat_disagreements":inconsistent,"pair_count":len(pairs),"statistical_independence":"not_established"}


def dataset_identity(path,pairs):
    """文件字节与解析后语义双指纹，使后续改题或改标签不能伪装同题性能提升。"""
    import hashlib

    return {"version":VERSION,"file_sha256":hashlib.sha256(Path(path).read_bytes()).hexdigest(),
        "semantic_sha256":fingerprint([p.model_dump() for p in pairs]),"pairs":len(pairs),"answers":2*len(pairs),
        "provenance":"developer_authored_synthetic","independent_test_set":False}
