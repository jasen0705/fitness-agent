import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import ts from 'typescript';

// 真实日历函数覆盖跨年周、闰日和月末，避免图表请求错一个日期窗口。
const source = readFileSync(new URL('../src/analytics.ts', import.meta.url), 'utf8');
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2022 } });
const { analyticsRange, shiftAnalyticsDate } = await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`);
assert.deepEqual(analyticsRange('week', '2026-01-01'), { start_date: '2025-12-29', end_date: '2026-01-04', bucket: 'day' });
assert.equal(analyticsRange('month', '2024-02-14').end_date, '2024-02-29');
assert.equal(analyticsRange('year', '2026-10-16').start_date, '2026-01-01');
assert.equal(analyticsRange('day', '2026-10-16').end_date, '2026-10-16');
assert.equal(shiftAnalyticsDate('month', '2026-01-31', 1), '2026-02-28');
assert.equal(shiftAnalyticsDate('year', '2024-02-29', 1), '2025-02-28');
assert.equal(shiftAnalyticsDate('week', '2026-01-01', -1), '2025-12-25');
assert.throws(() => analyticsRange('month', '2026-02-30'));
console.log('Analytics date windows passed.');
