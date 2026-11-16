import { useState } from 'react';
import { ArrowLeft, ArrowRight, CalendarDays, FileUp, MessageCircle, Pencil, RefreshCw } from 'lucide-react';
import { api } from './api';
import { analyticsRange, shiftAnalyticsDate } from './analytics';
import type { AnalyticsPeriod } from './analytics';
import { ErrorBox, Loading, Modal, SectionHead, useAction, useResource } from './ui';
import './analytics.css';

interface Facts { recorded_sets: number; training_days: number; record_groups: number; calculable_sets: number;
  missing_weight_sets: number; volume_kg_reps: number | null; local_sets: number; external_sets: number }
export interface RecordedSet { id: string; session_id: string; date: string; exercise_key: string; exercise: string;
  variant: string | null; equipment: string | null; origin: 'local' | 'external'; kind: string;
  weight_kg: number | null; reps: number | null; duration_seconds: number | null; source_name: string;
  source_row: number | null; revision: number; original_weight: number | null; original_unit: string | null }
interface DashboardData { range: { start_date: string; end_date: string; query: string }; summary: Facts;
  buckets: Array<Facts & { start_date: string; end_date: string }>;
  exercises: Array<Facts & { key: string; exercise: string; variant: string | null; equipment: string | null; origin: string }>;
  records: RecordedSet[]; records_total: number; records_truncated: boolean; notice: string }

const periods: Array<[AnalyticsPeriod, string]> = [['day', '日'], ['week', '周'], ['month', '月'], ['year', '年']];
const number = (value: number | null) => value == null ? '—' : new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 }).format(value);

export function CorrectRecord({ row, onClose, onSaved }: { row: RecordedSet; onClose: () => void; onSaved: () => void }) {
  // 更正原始单位下的实际值，服务端重新换算；旧文件和前后版本均可回查。
  const action = useAction();
  const [date, setDate] = useState(row.date), [exercise, setExercise] = useState(row.exercise);
  const [weight, setWeight] = useState(row.original_weight == null ? '' : String(row.original_weight));
  const [unit, setUnit] = useState(row.original_unit || ''), [reps, setReps] = useState(String(row.reps ?? ''));
  const [reason, setReason] = useState('');
  const revisions = useResource<{ revisions: Array<{ id: string; at: string; reason: string; before: { date: string; exercise: string; weight: number | null; unit: string; reps: number }; after: { date: string; exercise: string; weight: number | null; unit: string; reps: number } }> }>(
    () => api(`/external-records/${encodeURIComponent(row.id)}/revisions`), row.id);
  return <Modal title="更正实际记录" onClose={() => { if (!action.busy) onClose(); }}>
    <p className="muted">{row.source_name} · 来源第 {row.source_row ?? '—'} 行。原始文件保留，更正会重新计算统计。</p>
    <form onSubmit={event => { event.preventDefault(); void action.act(async () => {
      await api(`/external-records/${encodeURIComponent(row.id)}`, { method: 'PATCH', body: JSON.stringify({
        row_id: row.id, revision: row.revision, date, exercise, weight: weight === '' ? null : Number(weight),
        unit: unit || null, reps: Number(reps), reason,
      }) }); onSaved();
    }); }}>
      <fieldset disabled={action.busy} className="analytics-edit-fields"><label><span>真实训练日期</span><input type="date" value={date} required onInput={event => setDate(event.currentTarget.value)} onChange={event => setDate(event.target.value)}/></label>
        <label><span>动作原名</span><input value={exercise} maxLength={150} required onChange={event => setExercise(event.target.value)}/></label>
        <label><span>实际重量，可留空</span><input type="number" min="0" step="any" value={weight} onChange={event => setWeight(event.target.value)}/></label>
        <label><span>重量单位</span><select value={unit} required={weight !== ''} onChange={event => setUnit(event.target.value)}><option value="">未注明</option><option value="kg">kg</option><option value="lb">lb</option></select></label>
        <label><span>实际次数</span><input type="number" min="1" max="10000" step="1" value={reps} required onChange={event => setReps(event.target.value)}/></label>
        <label><span>更正原因，可选</span><input value={reason} maxLength={500} onChange={event => setReason(event.target.value)}/></label></fieldset>
      {action.feedback}<div className="modal-footer"><button type="button" className="button secondary" disabled={action.busy} onClick={onClose}>取消</button><button className="button primary" disabled={action.busy}>{action.busy ? '正在保存…' : '保存更正'}</button></div>
    </form>
    <details className="analytics-audit"><summary>查看更正历史 · {revisions.data?.revisions.length ?? '…'}</summary><ErrorBox error={revisions.error}/>{revisions.data?.revisions.map(event => <p key={event.id}>{event.before.date} {event.before.exercise} · {number(event.before.weight)} {event.before.unit} × {event.before.reps} → {event.after.date} {event.after.exercise} · {number(event.after.weight)} {event.after.unit} × {event.after.reps}{event.reason && ` · ${event.reason}`}</p>)}{revisions.data && !revisions.data.revisions.length && <p className="muted">尚无更正。</p>}</details>
  </Modal>;
}

export default function TrainingDashboard({ onImport, onChat, onSession }: { onImport: () => void; onChat: () => void; onSession: (id: string) => void }) {
  // 训练趋势来自与 Agent 相同的统计接口，记录更正后重新读取权威结果。
  const [period, setPeriod] = useState<AnalyticsPeriod>('month');
  const [anchor, setAnchor] = useState(() => new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date()));
  const [draftQuery, setDraftQuery] = useState(''), [query, setQuery] = useState('');
  const [metric, setMetric] = useState<'recorded_sets' | 'volume_kg_reps'>('recorded_sets');
  const [selected, setSelected] = useState<{ start_date: string; end_date: string } | null>(null);
  const [editing, setEditing] = useState<RecordedSet | null>(null);
  const range = analyticsRange(period, anchor), params = new URLSearchParams({ ...range, query, limit: '100' }).toString();
  const resource = useResource<DashboardData>(() => api(`/training-analytics?${params}`), params);
  const detailsKey = selected ? new URLSearchParams({ ...selected, query, bucket: 'day', limit: '200' }).toString() : '';
  const details = useResource<DashboardData | null>(() => detailsKey ? api(`/training-analytics?${detailsKey}`) : Promise.resolve(null), detailsKey);
  const data = resource.data?.range.start_date === range.start_date && resource.data.range.end_date === range.end_date && resource.data.range.query === query ? resource.data : null;
  const rows = selected ? details.data?.range.start_date === selected.start_date && details.data.range.end_date === selected.end_date && details.data.range.query === query ? details.data : null : data;
  function changeView(nextPeriod: AnalyticsPeriod, nextAnchor = anchor) {
    // 日期或视图变化时清除旧柱选择，避免展示上一个窗口的明细。
    setPeriod(nextPeriod); setAnchor(nextAnchor); setSelected(null);
  }
  function reload() {
    // 刷新时清除旧值，统计和更正后的明细不混用。
    resource.setData(null); details.setData(null); resource.reload(); details.reload();
  }
  const max = Math.max(1, ...(data?.buckets.map(row => row[metric] ?? 0) || []));
  return <div className="training-dashboard">
    <SectionHead eyebrow="YOUR TRAINING, OVER TIME" title="训练面板" subtitle="回看真实完成，了解自己的节奏。"><button className="button secondary" onClick={onChat}><MessageCircle size={16}/>向 Agent 提问</button><button className="button primary" onClick={onImport}><FileUp size={16}/>导入训练记录</button></SectionHead>
    <div className="analytics-toolbar"><div className="analytics-periods" role="group" aria-label="统计视图">{periods.map(([value, label]) => <button key={value} aria-pressed={period === value} onClick={() => changeView(value)}>{label}</button>)}</div>
      <div className="analytics-date"><button className="icon-button" aria-label="上一时间段" onClick={() => changeView(period, shiftAnalyticsDate(period, anchor, -1))}><ArrowLeft size={16}/></button><label><CalendarDays size={16}/><input type="date" aria-label="查看日期" value={anchor} onInput={event => { if (event.currentTarget.value) changeView(period, event.currentTarget.value); }} onChange={event => { if (event.target.value) changeView(period, event.target.value); }}/></label><button className="icon-button" aria-label="下一时间段" onClick={() => changeView(period, shiftAnalyticsDate(period, anchor, 1))}><ArrowRight size={16}/></button></div>
      <form onSubmit={event => { event.preventDefault(); setQuery(draftQuery.trim()); setSelected(null); }}><input aria-label="筛选动作或器械" placeholder="动作 / 器械" value={draftQuery} maxLength={150} onChange={event => setDraftQuery(event.target.value)}/><button className="button secondary small">筛选</button></form><button className="icon-button" aria-label="刷新统计" onClick={reload}><RefreshCw size={17}/></button></div>
    <ErrorBox error={resource.error}/>{resource.error && <button className="button secondary" onClick={reload}>重新加载</button>}
    {!data && !resource.error ? <Loading/> : data && <>
      <div className="analytics-range-label">{range.start_date} — {range.end_date} · 北京时间{query && ` · “${query}”`}</div>
      <div className="analytics-stats"><div><span>有记录的训练日</span><strong>{data.summary.training_days}<small>天</small></strong></div><div><span>实际已记组</span><strong>{data.summary.recorded_sets}<small>组</small></strong></div><div><span>已记录公斤次数</span><strong>{number(data.summary.volume_kg_reps)}<small>kg·次</small></strong><p>{data.summary.calculable_sets} / {data.summary.recorded_sets} 组可计算</p></div><div><span>记录来源</span><strong>{data.summary.local_sets}<small>本地</small> / {data.summary.external_sets}<small>导入</small></strong></div></div>
      <section className="analytics-chart-section"><header><div><h2>训练节奏</h2><p>点击柱形查看该时段；空白表示没有已记组。</p></div><select aria-label="趋势指标" value={metric} onChange={event => setMetric(event.target.value as typeof metric)}><option value="recorded_sets">实际已记组</option><option value="volume_kg_reps">已记录公斤次数</option></select></header>
        <div className="analytics-chart" style={{ gridTemplateColumns: `repeat(${data.buckets.length}, minmax(15px, 1fr))` }}>{data.buckets.map(bucket => <button key={bucket.start_date} className={`analytics-bar ${selected?.start_date === bucket.start_date ? 'selected' : ''}`} aria-pressed={selected?.start_date === bucket.start_date} aria-label={`${bucket.start_date} 至 ${bucket.end_date}，${metric === 'recorded_sets' ? `${bucket.recorded_sets} 已记组` : `${number(bucket.volume_kg_reps)} 公斤次数`}`} title={`${bucket.start_date} · ${number(bucket[metric])}`} onClick={() => setSelected(selected?.start_date === bucket.start_date ? null : { start_date: bucket.start_date, end_date: bucket.end_date })}><span className="analytics-bar-track"><i style={{ height: `${Math.max(2, (bucket[metric] ?? 0) / max * 100)}%` }} data-empty={bucket[metric] == null || bucket.recorded_sets === 0}/></span><small>{period === 'year' ? Number(bucket.start_date.slice(5, 7)) : Number(bucket.start_date.slice(8))}</small></button>)}</div>
      </section>
      {!data.summary.recorded_sets && <div className="analytics-empty"><h2>这段时间还没有训练记录</h2><p>导入已有记录，或切换日期查看过去的训练。</p><button className="button secondary" onClick={onImport}>导入已有记录</button></div>}
      {!!data.exercises.length && <section className="analytics-movements"><h2>本期动作</h2><div>{data.exercises.map(row => <button key={row.key} onClick={() => { setDraftQuery(row.exercise); setQuery(row.exercise); setSelected(null); }}><span><strong>{row.exercise}</strong><small>{[row.variant, row.equipment].filter(Boolean).join(' · ') || '变式 / 器械未注明'} · {row.origin === 'external' ? '导入' : '本地'}</small></span><b>{row.recorded_sets}<small>组</small></b></button>)}</div></section>}
      <section className="analytics-record-section"><header><h2>{selected ? `${selected.start_date} 的记录` : '实际记录'}</h2>{selected && <button className="text-button" onClick={() => setSelected(null)}>查看本期全部</button>}</header><ErrorBox error={details.error}/>{!rows ? <Loading/> : <><p className="muted">共 {rows.records_total} 组{rows.records_truncated && ` · 当前显示最近 ${rows.records.length} 组，可缩小时间范围`}</p><div className="analytics-table-wrap"><table><thead><tr><th>日期 / 动作</th><th>实际表现</th><th>来源</th><th>查看 / 更正</th></tr></thead><tbody>{rows.records.map(row => <tr key={`${row.origin}:${row.id}`}><td><small>{row.date}</small><strong>{row.exercise}</strong><small>{[row.variant, row.equipment].filter(Boolean).join(' · ')}</small></td><td>{number(row.weight_kg)} kg × {number(row.reps)} 次{row.duration_seconds != null && <small>{row.duration_seconds} 秒</small>}</td><td>{row.source_name || '本地训练'}{row.source_row != null && <small>第 {row.source_row} 行 · 版本 {row.revision}</small>}</td><td>{row.origin === 'external' ? <button className="button secondary small" onClick={() => setEditing(row)}><Pencil size={13}/>更正</button> : <button className="button secondary small" onClick={() => onSession(row.session_id)}>查看训练</button>}</td></tr>)}</tbody></table></div>{!rows.records.length && <p className="muted">所选时段暂无已记组。</p>}</>}</section>
      <p className="analytics-footnote">{data.notice}</p>
    </>}
    {editing && <CorrectRecord row={editing} onClose={() => setEditing(null)} onSaved={() => { setEditing(null); reload(); }}/ >}
  </div>;
}
