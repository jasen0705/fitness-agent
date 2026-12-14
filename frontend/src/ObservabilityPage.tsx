import { useEffect, useState } from 'react';
import { RefreshCw } from 'lucide-react';
import { api } from './api';
import { ErrorBox, Loading, SectionHead, useResource } from './ui';
import './observability.css';

type Timing = { first_ms: number | null; max_gap_ms: number | null; count?: number };
type Usage = { prompt_tokens: number | null; completion_tokens: number | null; cost: number | null };
type Summary = {
  status: string; errors: string[]; duration_ms: number; models: string[]; provider_calls: number;
  upstream_requests: number; cache_hits: number; settlements: number; cost_estimated: number;
  usage: Usage; upstream_max_gap_ms: number | null; truncated: boolean;
};
type BusinessReview = { status: string; reason?: string; issues?: string[]; model?: string; version?: string };
type RunSummary = {
  trace_id: string; turn_id: string; started_at: string; version: string; environment: string; mode: string;
  summary: Summary; sse: Timing; browser: Timing | null; business_review: BusinessReview | null;
};
type Span = {
  span_id: string; parent_span_id: string | null; name: string; kind: string; agent: string | null;
  start_ms: number; duration_ms: number; status: string; model?: string; http_status?: number;
  error_code?: string; operation?: string; text?: Timing;
};
type Trace = RunSummary & { spans: Span[] };
type Percentiles = { count: number; p50: number | null; p95: number | null };
type Filter = 'environment' | 'mode' | 'version' | 'model';
type Overview = {
  count: number; outcomes: Record<string, number>; errors: Record<string, number>;
  options: Record<Filter, string[]>; latency: Record<string, Percentiles>;
  totals: Usage & Pick<Summary, 'provider_calls' | 'upstream_requests' | 'cache_hits' | 'settlements' | 'cost_estimated'>;
  recent: RunSummary[]; attention: RunSummary[]; slow: RunSummary[]; business_failures: RunSummary[];
  business_quality: { outcomes: Record<string, number>; graded: number; failed: number };
};

const outcomes: Record<string, string> = {
  completed: '完成', degraded: '降级返回', failed: '失败', interrupted: '中断', ok: '完成', error: '失败',
};
export const businessLabels: Record<string, string> = {
  fulfilled: '已达成', needs_clarification: '合理追问', partial: '部分完成', misunderstood: '意图偏差',
  blocked_by_tool: '工具受阻已说明', insufficient_evidence: '证据不足', unavailable: '评审未完成', budget_blocked: '预算拦截',
  ungraded: '未评审', queued: '待评审', running: '评审中',
};
export const businessIssues: Record<string, string> = {
  off_topic: '答非所问', context_mismatch: '前文衔接错误', missing_intent: '遗漏意图',
  missing_write: '缺少写入回执', unsupported_claim: '结论缺少依据', numeric_mismatch: '数值不一致',
};
const labels: Record<string, string> = {
  agent_turn: '整轮执行', coordinator: '主 Agent', specialist: '专业子 Agent', generation: '生成',
  budget_final: '预算内收尾', review: '回答审核', revision: '修订', decision_route: '决策路由',
  attachment_recognition: '附件识别', decision_request: '决策模型请求', saved_record_fallback: '保留已保存回执', model_cache: '模型缓存',
  output_limit_cache: '命中截断结果缓存', chat_completion: '对话模型请求', vision_completion: '视觉模型请求',
  speech_recognition: '语音识别请求', local: '本机', cloud: '云端', real_execution: '日常运行',
  scripted_offline: '离线评测', test: '测试', write: '业务写入', read: '读取', prepare: '整理',
};
const errors: Record<string, string> = {
  timeout: '上游超时', network_error: '网络错误', http_429: '上游限流（429）', http_401: '认证失败（401）',
  configuration_error: '配置缺失', budget_blocked: '预算拦截', output_limit: '达到输出上限',
  invalid_parameters: '工具参数无效', storage_error: '存储错误', provider_error: '模型服务错误',
  tool_result_error: '工具返回失败', harness_blocked: '执行保护拦截', answer_unverified: '回答审核未完成',
  answer_blocked: '回答审核阻断', decision_unavailable: '决策服务不可用', delegate_incomplete: '子 Agent 未完成',
};
const latencyLabels: Record<string, string> = {
  total: '整轮执行', upstream_first: '上游流式首段正文', sse_first: '服务端首次推送正文', browser_first: '浏览器首次显示正文',
  upstream_gap: '上游最长分片间隔', sse_gap: '服务端最长推送间隔', browser_gap: '浏览器最长显示间隔',
};
const displayMs = (ms?: number | null) => ms == null ? '—' : ms >= 1000 ? `${(ms / 1000).toFixed(2)} s` : `${Math.round(ms)} ms`;
const displayCost = (cost?: number | null) => cost == null ? '—' : `¥${cost.toFixed(5)}`;
const displayError = (code: string) => errors[code] || (code.startsWith('http_') ? `HTTP ${code.slice(5)}` : code);

export function RunTrace({ trace }: { trace: Trace }) {
  // 按父跨度分组，并以整轮相对时间绘制进度条，保留原始标识用于排查。
  const summary = trace.summary;
  const children = new Map<string | null, Span[]>();
  for (const item of trace.spans) children.set(item.parent_span_id, [...(children.get(item.parent_span_id) || []), item]);
  function branch(parent: string | null) {
    // 子跨度结束先后与列表顺序可以不同，统一按开始顺序显示。
    const nodes = children.get(parent);
    return nodes && <ol className="observation-span-list">{nodes.map(item => <li key={item.span_id}>
      <div className="observation-span-heading"><strong>{labels[item.name] || item.name}</strong>
        <small>{item.agent && item.agent !== item.name ? `${labels[item.agent] || item.agent} · ` : ''}{outcomes[item.status] || item.status} · {displayMs(item.duration_ms)}</small></div>
      {(item.error_code || item.model || item.operation) && <small className="observation-span-meta">{[
        item.model, item.operation && (labels[item.operation] || item.operation), item.error_code && displayError(item.error_code),
      ].filter(Boolean).join(' · ')}</small>}
      <div className={`observation-waterfall ${item.error_code ? 'has-error' : ''}`} aria-hidden="true"><span
        style={{ left: `${100 * item.start_ms / Math.max(summary.duration_ms, 1)}%`, width: `${100 * item.duration_ms / Math.max(summary.duration_ms, 1)}%` }}/></div>
      {branch(item.span_id)}
    </li>)}</ol>;
  }
  return <div className="observation-trace">
    <dl className="observation-trace-meta">
      <div><dt>链路编号</dt><dd><code>{trace.trace_id}</code></dd></div>
      <div><dt>请求编号</dt><dd><code>{trace.turn_id}</code></dd></div>
      <div><dt>代码版本</dt><dd><code>{trace.version}</code></dd></div>
      <div><dt>上游请求</dt><dd>{summary.upstream_requests} 次 · 缓存 {summary.cache_hits} 次</dd></div>
      <div><dt>服务端首字</dt><dd>{displayMs(trace.sse.first_ms)}</dd></div>
      <div><dt>浏览器首字</dt><dd>{displayMs(trace.browser?.first_ms)}</dd></div>
    </dl>
    <div className="observation-business-detail">
      <strong>业务评审 · {businessLabels[trace.business_review?.status || 'ungraded']}</strong>
      {trace.business_review?.reason && <p>{trace.business_review.reason}</p>}
      {!!trace.business_review?.issues?.length && <small>{trace.business_review.issues.map(issue => businessIssues[issue] || issue).join(' · ')}</small>}
      {trace.business_review?.model && <p className="fine-print">{trace.business_review.model} · {trace.business_review.version}</p>}
    </div>
    {branch(null)}
    {summary.truncated && <p className="fine-print">详细跨度已截取，完整事件可按链路编号查日志。</p>}
  </div>;
}

export function TurnTrace({ turnId, status }: { turnId: string; status: string }) {
  // 当前轮完成后自动读取链路，旧记录与重试中的快照保留原有运行详情。
  const trace = useResource<Trace | null>(() => api(`/observability/turns/${encodeURIComponent(turnId)}`), `${turnId}:${status}`);
  return <details className="observation-inspector"><summary>查看调用链</summary>
    <ErrorBox error={trace.error}/>
    {trace.data ? <RunTrace trace={trace.data}/> : !trace.error && <p className="fine-print">{status === 'running' ? '运行完成后可查看完整链路。' : '当前没有链路数据。'}</p>}
    <button type="button" className="text-button" onClick={trace.reload}>刷新调用链</button>
  </details>;
}

function TraceSelection({ traceId }: { traceId: string }) {
  // 从异常列表打开精确执行，重试不会跳成同一会话的另一次运行。
  const resource = useResource<Trace>(() => api(`/observability/traces/${traceId}`), traceId);
  return <section className="observation-panel" aria-label="调用链详情"><h3>调用链详情</h3>
    <ErrorBox error={resource.error}/>{resource.data ? <RunTrace trace={resource.data}/> : !resource.error && <Loading/>}
  </section>;
}

export default function ObservabilityPage() {
  // 时间窗和筛选只读取观测库，不读取聊天正文或触发离线评测。
  const [hours, setHours] = useState('24');
  const [filters, setFilters] = useState<Record<Filter, string>>({ environment: '', mode: 'real_execution', version: '', model: '' });
  const [selection, setSelection] = useState('');
  const [list, setList] = useState<'recent' | 'attention' | 'slow' | 'business_failures'>('recent');
  const query = new URLSearchParams({ hours, ...filters }).toString();
  const resource = useResource<Overview>(() => api(`/observability/summary?${query}`), query);
  const data = resource.data;
  const business = data?.business_quality;
  const pending = (business?.outcomes.queued || 0) + (business?.outcomes.running || 0);
  useEffect(() => {
    // 等待当前窗口的评审结果，空闲时停止刷新。
    if (!pending) return;
    const timer = setInterval(resource.reload, 4000);
    return () => clearInterval(timer);
  }, [pending, query]);
  const options: Array<[Filter, string]> = [['environment', '环境'], ['mode', '流量'], ['version', '版本'], ['model', '涉及模型']];
  const failed = (data?.outcomes.failed || 0) + (data?.outcomes.interrupted || 0);
  const source = data?.[list];
  return <div className="observation-page">
    <SectionHead title="运行观测" subtitle="查看模型耗时、运行结果和账本用量。"><button type="button" className="button secondary" onClick={resource.reload}><RefreshCw size={15}/>刷新</button></SectionHead>
    <div className="observation-filters">
      <label><span>时间范围</span><select value={hours} onChange={event => setHours(event.target.value)}><option value="24">过去 24 小时</option><option value="168">过去 7 天</option></select></label>
      {options.map(([key, label]) => <label key={key}><span>{label}</span>
        <select value={filters[key]} onChange={event => setFilters(current => ({ ...current, [key]: event.target.value }))}>
          <option value="">全部</option>
          {[...new Set([...(data?.options[key] || []), ...(filters[key] ? [filters[key]] : [])])].map(value => <option key={value} value={value}>{labels[value] || value}</option>)}
        </select></label>)}
    </div>
    <ErrorBox error={resource.error}/>
    {!data && !resource.error && <Loading/>}
    {data && <>
      <div className="observation-score">
        <div><span>已采集运行</span><strong>{data.count}</strong><small>{Object.entries(data.outcomes).map(([code, count]) => `${outcomes[code] || code} ${count}`).join(' · ') || '暂无采样'}</small></div>
        <div><span>执行失败率</span><strong>{data.count ? `${(100 * failed / data.count).toFixed(1)}%` : '—'}</strong><small>失败 {failed} / {data.count} 轮</small></div>
        <div><span>上游模型请求</span><strong>{data.totals.upstream_requests}</strong><small>Provider {data.totals.provider_calls} 次 · 缓存 {data.totals.cache_hits} 次</small></div>
        <div><span>账本费用</span><strong>{displayCost(data.totals.cost)}</strong><small>{data.totals.settlements} 笔结算 · {data.totals.cost_estimated} 笔按预估</small></div>
      </div>
      {business && <section className="observation-panel observation-business-detail">
        <h3>业务评审</h3>
        <p><strong>{business.failed} 轮业务未完全达成</strong> / {business.graded} 轮有效评审</p>
        <p className="fine-print">{Object.entries(business.outcomes).map(([status,count]) => `${businessLabels[status] || status} ${count}`).join(' · ') || '暂无评审样本'}</p>
      </section>}
      <section className="observation-panel"><h3>耗时分位数</h3>
        <div className="observation-table-wrap"><table><thead><tr><th scope="col">阶段</th><th scope="col">P50</th><th scope="col">P95</th><th scope="col">样本</th></tr></thead>
          <tbody>{Object.entries(data.latency).map(([key, value]) => <tr key={key}><th scope="row">{latencyLabels[key]}</th>
            <td>{displayMs(value.p50)}</td><td>{displayMs(value.p95)}</td><td>{value.count}</td></tr>)}</tbody></table></div>
        <p className="fine-print">Token 已采集值 · 输入 {data.totals.prompt_tokens ?? '—'} · 输出 {data.totals.completion_tokens ?? '—'}。</p>
        {filters.model && <p className="fine-print">模型筛选按涉及该模型的整轮统计，包含同轮其他模型的请求与费用。</p>}
      </section>
      <section className="observation-panel">
        <div className="observation-list-heading"><h3>请求列表</h3>
          <select aria-label="请求列表筛选" value={list} onChange={event => setList(event.target.value as typeof list)}>
            <option value="recent">最近运行</option><option value="attention">执行异常</option><option value="business_failures">业务失败或部分完成</option><option value="slow">耗时最长</option>
          </select></div>
        {!!Object.keys(data.errors).length && <p className="fine-print">异常按受影响轮次计数，同轮可有多种原因。{Object.entries(data.errors).map(([code, count]) => ` ${displayError(code)} ${count} 轮`).join(' · ')}</p>}
        {!source?.length ? <p className="muted">当前范围没有观测记录。</p> : <div className="observation-table-wrap"><table>
          <thead><tr><th scope="col">时间</th><th scope="col">执行结果</th><th scope="col">业务评审</th><th scope="col">耗时</th><th scope="col">上游请求</th><th scope="col">诊断</th></tr></thead>
          <tbody>{source.map(row => <tr key={row.trace_id}><td>{new Date(row.started_at).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false })}</td>
            <td>{outcomes[row.summary.status] || row.summary.status}{row.summary.errors.length > 0 && <small>{row.summary.errors.map(displayError).join(' · ')}</small>}</td>
            <td>{businessLabels[row.business_review?.status || 'ungraded']}</td>
            <td>{displayMs(row.summary.duration_ms)}</td><td>{row.summary.upstream_requests}</td>
            <td><button type="button" className="text-button" aria-pressed={selection === row.trace_id} onClick={() => setSelection(row.trace_id)}>查看调用链</button></td></tr>)}</tbody>
        </table></div>}
      </section>
      {selection && source?.some(row => row.trace_id === selection) && <TraceSelection key={selection} traceId={selection}/>}
    </>}
  </div>;
}
