import { ReplyReview } from './ReplyReview';
import { useEffect } from 'react';
import { api } from './api';
import { TurnTrace } from './ObservabilityPage';
import type { RunDetail, RunEvent } from './engineeringTypes';
import { ErrorBox, useResource } from './ui';

export const roleLabel: Record<string, string> = { coordinator: '主 Agent', knowledge: '资料', history: '历史', training: '训练', nutrition: '饮食', body: '身体状态', reviewer: '回答审核' };
export const statusLabel: Record<string, string> = { running: '运行中', completed: '执行完成', failed: '失败 / 中断', passed: '通过', revised: '修订后通过', blocked: '被阻断', unverified: '未验证', not_required: '无需应用审核', queued: '排队中' };

export function EventSequence({ events }: { events: RunEvent[] }) {
  // 事件按采集顺序排列，只有记录了工具耗时才显示耗时。
  return <ol className="event-sequence">{events.map(event => <li key={event.ordinal} className={event.success === false ? 'event-blocked' : ''}>
    <span className="event-index">{String(event.ordinal).padStart(2, '0')}</span><div><div className="event-heading"><strong>{roleLabel[event.agent] || event.agent}</strong><code>{event.tool}</code><span>{event.success === null ? '未采集结果' : event.success ? '完成' : '阻断 / 未完成'}</span></div>
      <p>{event.summary}</p>{event.route && <p>委派 → {roleLabel[event.route] || event.route}</p>}
      {(event.error || event.reason) && <p className="event-reason">{event.error || event.reason}</p>}
      {event.duration_ms != null && <small>工具方法 {event.duration_ms.toFixed(1)} ms</small>}
      {event.result ? <p>结果：{event.result.status || '已返回结构化结果'}{event.result.item_count != null && ` · ${event.result.item_count} 项`}{event.result.missing_count != null && ` · 缺失 ${event.result.missing_count} 项`}{event.result.object_id && ` · 对象 ${event.result.object_id}`}{event.result.error && ` · ${event.result.error}`}</p> : <p className="fine-print">结构化结果摘要：未采集；已保存的业务卡片在任务区查看。</p>}
      {!!Object.keys(event.arguments).length && <details><summary>公开参数</summary><dl className="parameter-list">{Object.entries(event.arguments).map(([key, value]) => <div key={key}><dt>{key}</dt><dd>{typeof value === 'string' ? value : JSON.stringify(value)}</dd></div>)}</dl></details>}
    </div></li>)}</ol>;
}

export default function RunInspector({ turnId, status, hideReview }: { turnId: string; status: string; hideReview?: boolean }) {
  // 父组件按请求编号重新挂载；切换历史时旧请求无法把数据写入新详情。
  const resource = useResource<RunDetail>(() => api(`/runs/${encodeURIComponent(turnId)}`), `${turnId}:${status}`);
  useEffect(() => {
    if (status !== 'running') return;
    const timer = setInterval(resource.reload, 1200);
    return () => clearInterval(timer);
  }, [turnId, status]);
  const data = resource.data;
  return <aside className="run-inspector" aria-label="本次运行详情"><header><span className="eyebrow">RUN INSPECTOR</span><h2>本次运行</h2><span className="tag quiet">查看已保存记录</span></header><ErrorBox error={resource.error}/>
    {!data ? <p className="muted">{resource.error ? '无法读取本次运行。' : '读取运行详情…'}</p> : <>
      {!hideReview && data.mode === 'real_execution' && data.status === 'completed' && <ReplyReview key={turnId} turnId={turnId}/>}
      <dl className="run-identity"><div><dt>请求</dt><dd>{data.id}</dd></div><div><dt>上下文</dt><dd>{data.session_id ? `训练 ${data.session_id}` : `对话 ${data.thread_id || 'legacy'}`}</dd></div><div><dt>状态</dt><dd>{statusLabel[data.status] || data.status}</dd></div><div><dt>执行模式</dt><dd>{data.mode === 'scripted_offline' ? '离线脚本 · 真实运行器' : data.mode === 'synthetic_saved' ? '合成保存记录' : data.mode === 'real_execution' ? '真实执行' : '未采集'}</dd></div><div><dt>运行时</dt><dd>{data.runtime_version || '未采集'}</dd></div></dl>
      <ErrorBox error={data.error}/><div className="run-counts">{Object.entries(data.usage).map(([key, value]) => <div key={key}><strong>{value ?? '—'}</strong><span>{{ model_calls: '对话模型方法调用', tool_calls: '工具调用', delegations: '委派' }[key]}</span></div>)}</div>
      <h3>执行事件 <small>{data.event_count == null ? '未采集' : `${data.event_count} 项`}</small></h3>
      {data.events === null ? <p className="muted">这条运行未采集详细轨迹；公开步骤仍可在任务区查看。</p> : data.events.length ? <EventSequence events={data.events}/> : <p className="muted">没有工具事件；简单问题可直接回答。</p>}
      {data.events_truncated && <p className="fine-print">展示前 60 项；事件已达到页面大小上限。</p>}
      <h3>来源与上下文</h3><p className="fine-print">记录的是当时的选择；来源当前状态须重新核对。</p>
      {data.context.selected === null ? <p className="muted">历史轮次选择：未采集</p> : <><p>选入 {data.context.selected.length} 个历史轮次{data.context.candidate_count !== undefined && data.context.candidate_count !== null ? ` / 候选 ${data.context.candidate_count} 轮（最多 ${data.context.candidate_limit} 轮）` : ''}</p>{data.context.selected.map(source => <details key={source.id}><summary>{source.id}</summary><p className="mono">版本 {source.source_version}</p><p>{source.private_projection ? '个人原文收起，仅保留定位' : '完整轮次投影'} · {source.reason}</p>{!!source.invalidated_tools?.length && <p>需重新查询：{source.invalidated_tools.join('、')}</p>}</details>)}</>}
      <p className="fine-print">因预算未选入：{data.context.omitted_turn_ids === null || data.context.omitted_turn_ids === undefined ? '未采集' : data.context.omitted_turn_ids.length ? data.context.omitted_turn_ids.join('、') : '无'}</p>
      {data.context.retrieval_sources?.map((source, index) => <details key={`${source.id}-${index}`}><summary>{source.collection} · {source.event_date}</summary><p className="mono">{source.source_id}<br/>版本 {source.source_version}</p><p>{source.reason}</p></details>)}
      {data.context.retrieval_sources == null && <p className="fine-print">检索来源清单：未采集</p>}
      <p>输入 Token 估算：{data.context.input_estimated_tokens ?? '未采集'}</p><p className="fine-print">{data.context.count_method || '估算方法未采集'}；供应商用量与实际计费未在此采集。</p>
      <h3>验证与人工操作</h3><p>应用内回答审核：{statusLabel[data.quality.status || ''] || '未采集'}</p><p className="fine-print">运行完成不等于内容正确。候选须在对话中由本人明确采用；浏览详情不会写入实际训练。</p>
      <details><summary>Provider 方法观测</summary>{data.model_attempts === null ? <p>未采集</p> : <><p>记录完整性：{data.model_attempts_complete == null ? '未采集' : data.model_attempts_complete ? '完整' : '不完整'}</p>{data.model_attempts.map(row => <p key={row.ordinal}>{row.ordinal} · {roleLabel[row.agent] || row.agent} / {row.stage} · {row.status} · {row.duration_ms.toFixed(1)} ms</p>)}</>}<p className="fine-print">{data.notice}</p></details>
      <TurnTrace turnId={turnId} status={status}/>
      <button className="text-button" onClick={resource.reload}>重新读取记录</button>
    </>}
  </aside>;
}
