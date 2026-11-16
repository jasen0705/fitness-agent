export type AnalyticsPeriod = 'day' | 'week' | 'month' | 'year';

function iso(value: Date): string {
  // 日期计算始终使用 UTC 日历，避免浏览器时区和夏令时改变所选日期。
  return value.toISOString().slice(0, 10);
}

export function analyticsRange(period: AnalyticsPeriod, anchor: string) {
  // 日、周、月、年均使用自然日历；周从周一开始。
  const day = new Date(`${anchor}T00:00:00Z`);
  if (!Number.isFinite(day.getTime()) || iso(day) !== anchor) throw new Error('无效日期');
  let start = new Date(day), end = new Date(day);
  if (period === 'week') {
    start.setUTCDate(day.getUTCDate() - (day.getUTCDay() + 6) % 7);
    end = new Date(start); end.setUTCDate(start.getUTCDate() + 6);
  } else if (period === 'month') {
    start = new Date(Date.UTC(day.getUTCFullYear(), day.getUTCMonth(), 1));
    end = new Date(Date.UTC(day.getUTCFullYear(), day.getUTCMonth() + 1, 0));
  } else if (period === 'year') {
    start = new Date(Date.UTC(day.getUTCFullYear(), 0, 1));
    end = new Date(Date.UTC(day.getUTCFullYear(), 11, 31));
  }
  return { start_date: iso(start), end_date: iso(end), bucket: period === 'year' ? 'month' : 'day' };
}

export function shiftAnalyticsDate(period: AnalyticsPeriod, anchor: string, delta: number): string {
  // 月末与闰日切换时夹到目标月有效日期，不跳过短月份。
  const day = new Date(`${anchor}T00:00:00Z`);
  if (period === 'day' || period === 'week') { day.setUTCDate(day.getUTCDate() + delta * (period === 'week' ? 7 : 1)); return iso(day); }
  const target = new Date(Date.UTC(day.getUTCFullYear() + (period === 'year' ? delta : 0), day.getUTCMonth() + (period === 'month' ? delta : 0), 1));
  const last = new Date(Date.UTC(target.getUTCFullYear(), target.getUTCMonth() + 1, 0)).getUTCDate();
  target.setUTCDate(Math.min(day.getUTCDate(), last)); return iso(target);
}
