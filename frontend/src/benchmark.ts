export const labels = {
  passed: '通过', failed: '失败', unverified: '未核验',
  local_runtime: '运行版', workspace: '开发版',
  tool: '工具约束', state: '状态检查', behavior: '目的达成', strict: '整题判定',
  unchanged: '保持不变', changed: '需要变更', observe_only: '仅观察',
  single: '一次交付', stream: '流式交付', unobserved: '首字缺测',
  knowledge: '知识检索', nutrition: '饮食营养', training_records: '训练记录', history_analysis: '历史分析',
  training_planning: '训练规划', multi_intent: '多意图', health_sync: '健康同步', body_status: '身体状态',
  memory_context: '上下文记忆', out_of_scope: '范围外请求', system_reliability: '系统可靠性',
  easy: '简单', medium: '中等', hard: '困难', forbidden: '禁止行为', criterion: '关键标准',
  execution: '执行', completed: '已完成', missing: '缺失', graded: '判卷有效', invalid: '判卷无效',
  budget: '预算中断', skipped: '已跳过', partial: '部分判卷', live: '真实模型', local_model: '本地模型', recorded: '录制回放',
};
export const dimensions = ['tool', 'state', 'behavior', 'strict'] as const;
export const grades = ['passed', 'failed', 'unverified'] as const;
export type Dimension = typeof dimensions[number];
export type Grade = typeof grades[number];
export type Metric = 'ttft' | 'elapsed';
export const gapNames = {quote:'引文未匹配',ungraded:'缺少裁判结论',human:'需要人审',rule:'程序缺证',abstained:'裁判暂无法判断',observation:'运行证据缺失'};
export type Gap = keyof typeof gapNames;
export type Row = {
  id:string; variant:string; category:string; difficulty:string; human:boolean; execution:string; mode:string;
  failures:string[]; pending:number; judge:string; delivery:string; ttft:number|null;
  gaps?: Gap[]; tool: Grade | null; state: Grade | null; behavior: Grade; strict: Grade;
  calls: number | null; ok: number | null; elapsed: number | null;
};
export type Batch = {
  schema:'lianji-dashboard-v1'; run?:string; day:string; model:string; judge:string; mode:string; dataset:string;
  rows: Row[]; upper: number | null; limit: number | null;
  rescore?: {parent: string; rules_sha256: string; criteria: Record<Grade | 'unbound', number>;
    changes: Record<string,{before: Grade; after: Grade}>};
};

export function label(value: string) {
  // 保留新类别的原始名称。
  return Object.hasOwn(labels, value) ? labels[value as keyof typeof labels] : value;
}

export function readBatch(value: Batch): Batch {
  // 文件只在当前浏览器内读取，拒绝原始报告、重复行和无法计算的值。
  const text = (s: unknown) => typeof s === 'string' && s.length > 0 && s.length <= 160;
  const valid = (n: number | null) => n === null || (Number.isFinite(n) && n >= 0);
  if ((value.run !== undefined && !/^[a-f0-9]{64}$/.test(value.run)) || value.schema !== 'lianji-dashboard-v1' || ![value.day, value.model, value.judge, value.dataset].every(text)
    || !['live','local_model','recorded'].includes(value.mode) || ![value.upper,value.limit].every(valid)
    || !Array.isArray(value.rows) || !value.rows.length || new Set(value.rows.map(r => r.id)).size !== value.rows.length
    || !value.rows.every(r => [r.id,r.category,r.difficulty,r.judge,r.execution].every(text)
      && ['workspace','local_runtime'].includes(r.variant) && ['changed','unchanged','observe_only'].includes(r.mode)
      && ['stream','single','unobserved'].includes(r.delivery) && (r.delivery === 'unobserved') === (r.ttft === null)
      && typeof r.human === 'boolean' && Array.isArray(r.failures) && r.failures.every(text)
      && (r.gaps === undefined || (Array.isArray(r.gaps) && r.gaps.every(g=>typeof g==='string' && Object.hasOwn(gapNames,g))))
      && dimensions.every(d => grades.includes(r[d]!) || ((d === 'tool' || d === 'state') && r[d] === null))
      && [r.elapsed,r.ttft,r.calls,r.ok,r.pending].every(valid) && Number.isInteger(r.pending)
      && (r.ttft === null || (r.elapsed !== null && r.ttft <= r.elapsed + 0.001))
      && (r.calls === null ? r.ok === null : r.ok !== null && r.ok <= r.calls))) throw Error('无效报告');
  const info = value.rescore;
  if (info !== undefined && (!info || !/^[a-f0-9]{64}$/.test(info.parent) || info.parent === value.run
    || !/^[a-f0-9]{64}$/.test(info.rules_sha256) || !info.criteria || !info.changes
    || ![...grades,'unbound' as const].every(k=>Number.isSafeInteger(info.criteria[k]) && info.criteria[k]>=0)
    || !Object.entries(info.changes).every(([id,v])=>grades.includes(v.before) && v.before!==v.after
      && value.rows.some(r=>r.id===id && r.strict===v.after)))) throw Error('复评记录无效');
  return value;
}

export function sameAnswers(parent: Batch, next: Batch) {
  // 只有原题、交卷、耗时和模型均相同的批次才能显示为同一份答卷的不同判法。
  const rows = new Map(parent.rows.map(r=>[r.id,r]));
  const info = next.rescore;
  return !!info && parent.run===info.parent && parent.dataset===next.dataset && parent.model===next.model
    && parent.judge===next.judge && parent.mode===next.mode && rows.size===next.rows.length
    && next.rows.every(r=>{
      const old=rows.get(r.id);
      return old && old.variant===r.variant && old.execution===r.execution && old.delivery===r.delivery
        && old.calls===r.calls && old.ok===r.ok && old.ttft===r.ttft && old.elapsed===r.elapsed
        && old.strict===(info.changes[r.id]?.before ?? r.strict);
    });
}

export function percentile(rows: Row[], field: Metric, p: number) {
  // 与后端一致使用最近秩，未观察到的正文不参与计算。
  const times = rows.map(r => r[field]).filter(n => n !== null).sort((a,b) => a-b);
  return times[Math.ceil(times.length * p) - 1] ?? null;
}

export function seconds(ms: number | null) {
  // 计时源为毫秒，报告统一以秒展示。
  return ms === null ? '—' : (ms / 1000).toFixed(2) + ' s';
}

export const edges = [0, 3000, 6000, 10000, 15000, 25000];
export function bucket(ms: number | null) {
  // 下界包含、上界不包含，缺测永远不落入最快区间。
  return ms === null ? -1 : edges.filter(edge => ms >= edge).length - 1;
}

export function downloadRows(rows: Row[]) {
  // 仅导出当前筛选的指标，避免导入文件触发表格公式。
  const fields = ['id','variant','category','difficulty','execution','tool','state','behavior','strict','pending','judge','delivery','ttft','elapsed','gaps'] as const;
  const csv = ['题号,环境,类别,难度,执行,工具约束,状态检查,目的达成,整题判定,待检查项,裁判状态,交付,首字毫秒,总耗时毫秒,未核验原因',
    ...rows.map(row => fields.map(key => {
      const raw = key==='gaps' ? (row.gaps ?? []).map(g=>gapNames[g]).join('、') : String(row[key] ?? '');
      return '"' + (/^[\s=+@-]/.test(raw) ? "'" : '') + raw.replaceAll('"','""') + '"';
    }).join(','))];
  const url = URL.createObjectURL(new Blob(['\uFEFF' + csv.join('\r\n')], {type: 'text/csv;charset=utf-8'}));
  const a = document.createElement('a');
  a.href = url; a.download = '练记评测明细.csv'; a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

type Stability = {rounds: Grade[]; pass_at_k: Grade; pass_all_k: Grade};
type Cohort = {k:number; cases:Record<string,Stability>; violations:string[]};
type Timing = {p95:number|null; p50:number|null};
type PairedTime = {baseline:Timing; candidate:Timing; pairs:number; missing:number; p95_ratio:number|null};
type Run = {report:string; source:Record<string,string>; human_revisions:Record<string,number>};
export type PairedBatch = {
  schema:'lianji-paired-eval-v1'; model:string; judge:string; quality_gate:Grade; quality_gaps:string[];
  speed_gate:Grade|'not_set'; max_p95_ratio:number|null; cache_condition:'cold'|'warm'|'unknown'|'mixed';
  baseline:Cohort; candidate:Cohort; runs:Record<'baseline'|'candidate',Run[]>;
  speed:Record<string,{ttft_ms:PairedTime;elapsed_ms:PairedTime}>;
};

export function readPaired(value: PairedBatch) {
  // 导入只用于查看。检查批次格式及两组是否逐题、逐轮对齐。
  const ids = Object.keys(value.baseline.cases), k = value.baseline.k, variants = Object.keys(value.speed);
  const text = (s:unknown) => typeof s === 'string' && s.length > 0 && s.length <= 160;
  const hash = (s:string) => typeof s === 'string' && /^[a-f0-9]{64}$/.test(s);
  const valid = (n:number|null) => n === null || (Number.isFinite(n) && n >= 0);
  const count = (n:number) => Number.isSafeInteger(n) && n >= 0;
  if (value.schema!=='lianji-paired-eval-v1' || !ids.length || !variants.length || !count(k) || !k
    || !grades.includes(value.quality_gate) || ![...grades,'not_set'].includes(value.speed_gate)
    || !Array.isArray(value.quality_gaps) || !value.quality_gaps.every(text) || ![value.model,value.judge].every(text)
    || !['cold','warm','unknown','mixed'].includes(value.cache_condition) || !valid(value.max_p95_ratio)
    || !ids.every(id=>/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(id))) throw Error('对比信息不完整');
  for (const key of ['baseline','candidate'] as const) {
    const group=value[key], runs=value.runs[key];
    if (group.k!==k || Object.keys(group.cases).length!==ids.length || !Array.isArray(runs) || runs.length!==k
      || !Array.isArray(group.violations) || !group.violations.every(id=>Object.hasOwn(group.cases,id))
      || !runs.every(r=>hash(r.report) && variants.every(v=>hash(r.source[v]))
        && Object.entries(r.human_revisions).every(([id,n])=>Object.hasOwn(group.cases,id) && count(n) && n>0))
      || !ids.every(id=>{
        const item = group.cases[id];
        return item && Array.isArray(item.rounds) && item.rounds.length===k && item.rounds.every(g=>grades.includes(g))
          && grades.includes(item.pass_all_k) && grades.includes(item.pass_at_k);
      })) throw Error('轮次或题号不符');
  }
  if (new Set([...value.runs.baseline,...value.runs.candidate].map(r=>r.report)).size !== 2*k
    || !variants.every(v=>['workspace','local_runtime'].includes(v)
      && [value.speed[v].ttft_ms,value.speed[v].elapsed_ms].every(m=>count(m.pairs) && count(m.missing)
        && [m.baseline.p50,m.baseline.p95,m.candidate.p50,m.candidate.p95,m.p95_ratio].every(valid)
        && (m.p95_ratio === null || (!m.missing && ['cold','warm'].includes(value.cache_condition)))))) {
    throw Error('不支持的批次或时间口径');
  }
  return value;
}
