import type { Batch } from './benchmark';

export type ReviewRange = '7' | '30' | 'all';
export type BusinessOverview = {
  total: number; graded: number; failed: number; outcomes: Record<string, number>;
  issues: { code: string; count: number }[]; interval: 'day' | 'week'; end_date: string;
  trend: { date: string; graded: number; fulfilled: number; misunderstood: number; partial: number }[];
};
export type RecallSnapshot = {
  retrieval?: { day: string; samples: number; at_1: number; at_3: number };
  intent?: { day: string; samples: number; tp: number; fp: number; fn: number; exact: number };
};

export function rate(count: number, total: number, digits = 1) {
  // 无有效样本时不把缺失的比例当作零分。
  return total > 0 && Number.isFinite(count) ? (100 * count / total).toFixed(digits) + '%' : '—';
}

export function taskMetrics(data: BusinessOverview) {
  // 当轮达成只认 fulfilled。追问和工具受阻纳入分母，未评审与证据不足单列。
  const { outcomes, graded } = data;
  const passed = outcomes.fulfilled ?? 0;
  const clarification = outcomes.needs_clarification ?? 0;
  const blocked = outcomes.blocked_by_tool ?? 0;
  return { passed, clarification, blocked, pass: rate(passed, graded), excluded: data.total - graded };
}

export function intentMetrics(data: NonNullable<RecallSnapshot['intent']>) {
  // 多标签按正标签累计，不能用整句数量作为意图召回分母。
  const { tp, fp, fn } = data;
  return {
    recall: rate(tp, tp + fn, 2), precision: rate(tp, tp + fp, 2),
    f1: rate(2 * tp, 2 * tp + fp + fn, 2),
  };
}

export function strictMetrics(rows: Batch['rows']) {
  // 复评和原判始终只取选中的一版；任一题未核验时不发布严格通过率。
  const passed = rows.filter(r => r.strict === 'passed').length;
  const failed = rows.filter(r => r.strict === 'failed').length;
  const unknown = rows.length - passed - failed;
  return { passed, failed, unknown, pass: unknown ? '待定' : rate(passed, rows.length) };
}
