// 真实案例、业务评审和运行详情共用同一套结论和现象名称。
export const outcomes: Record<string, string> = {
  fulfilled: '已达成', partial: '部分完成', misunderstood: '意图偏差',
  needs_clarification: '合理追问', blocked_by_tool: '工具受阻已说明', insufficient_evidence: '证据不足',
};
export const businessLabels: Record<string, string> = {
  ...outcomes, unavailable: '评审未完成', budget_blocked: '预算拦截', ungraded: '未评审', queued: '待评审', running: '评审中',
};
export const businessIssues: Record<string, string> = {
  off_topic: '答非所问', context_mismatch: '前文衔接错误', missing_intent: '遗漏意图',
  missing_write: '缺少写入回执', unsupported_claim: '结论缺少依据', numeric_mismatch: '数值不一致',
  wrong_write: '写入有误', duplicate_write: '重复写入', unnecessary_question: '不必要追问', slow: '响应慢', other: '其他',
};
export const causes: Record<string, string> = {
  intent: '意图理解', context: '上下文', planning: '规划与委派', tool_selection: '工具选择', arguments: '参数',
  tool_execution: '工具执行', business: '业务规则', generation: '回答生成', reviewer: '回答复查',
  fallback: '异常兜底', frontend: '界面展示', grader: '评测器',
};
