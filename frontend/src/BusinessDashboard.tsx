import { useEffect, useState } from 'react';
import { ArrowRight, ChevronLeft, ChevronRight, RefreshCw } from 'lucide-react';
import { ReplyReview } from './ReplyReview';
import { api } from './api';
import { ErrorBox, Loading, Modal, SectionHead, useResource } from './ui';
import { businessIssues, businessLabels } from './reviewLabels';
import { TurnTrace } from './ObservabilityPage';
import './business-dashboard.css';

type Range = '7' | '30' | 'all';
type Overview = {
  total: number; graded: number; failed: number; outcomes: Record<string, number>;
  issues: { code: string; count: number }[]; interval: 'day' | 'week';
  trend: { date: string; graded: number; misunderstood: number; partial: number }[];
};
type ReviewCase = {
  turn_id: string; created_at: string; status: string; issues: string[];
  reason: string | null; model: string | null; version: string | null; trace_id: string | null;
};
type Detail = ReviewCase & { request: string; answer: string };
type Results = { items: ReviewCase[]; total: number; page_size: number };

const ranges: [Range, string][] = [['7', '近 7 天'], ['30', '近 30 天'], ['all', '全部']];
const formatDate = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
});
const resultFilters = ['fulfilled', 'misunderstood', 'partial', 'needs_clarification', 'blocked_by_tool',
  'insufficient_evidence', 'unavailable', 'budget_blocked', 'queued', 'running', 'ungraded'];
const label = (status: string) => businessLabels[status] || status;
const issueName = (issue: string) => businessIssues[issue] || issue;
const n = new Intl.NumberFormat('zh-CN');

function CaseDetail({ id, onClose }: { id: string; onClose: () => void }) {
  // 按轮次加载原始问题和答复，旧对话也可以独立核对。
  const resource = useResource<Detail>(() => api('/business-reviews/cases/' + encodeURIComponent(id)), id);
  const item = resource.data;
  return <Modal title="业务评审详情" onClose={onClose} wide>
    <ErrorBox error={resource.error}/>
    {!item && !resource.error && <Loading/>}
    {item && <div className="business-detail">
      <div className="business-row-meta">
        <span className={'business-status ' + item.status}>{label(item.status)}</span>
        <time dateTime={item.created_at}>{formatDate.format(new Date(item.created_at))}</time>
        {item.model && <small>{item.model} · {item.version}</small>}
      </div>
      <section><h3>评审理由</h3><p>{item.reason || '这轮暂无判定理由。'}</p>
        {!!item.issues.length && <div className="business-tags">{item.issues.map(code => <span key={code}>{issueName(code)}</span>)}</div>}
      </section>
      <section><h3>用户原话</h3><p className="business-verbatim">{item.request || '这轮没有保存文字输入。'}</p></section>
      <section><h3>Agent 最终回复</h3><p className="business-verbatim">{item.answer || '这轮没有保存文字回复。'}</p></section>
      <ReplyReview key={id} turnId={id} hideAutomatic/>
      {item.trace_id && <TurnTrace turnId={item.turn_id} status="completed"/>}
    </div>}
  </Modal>;
}

function ReviewTrend({ data }: { data: Overview }) {
  // 用堆叠柱显示两类自动标记，空日期保留零点，时区按北京时间。
  const highest = Math.max(1, ...data.trend.map(row => row.misunderstood + row.partial));
  const stride = Math.max(1, Math.ceil(data.trend.length / 8));
  return <section className="business-panel">
    <header><div><h2>自动标记趋势</h2><p>北京时间 · {data.interval === 'week' ? '按周' : '按日'}</p></div>
      <div className="business-legend"><span>意图偏差</span><span>部分完成</span></div>
    </header>
    {!data.total ? <p className="business-empty">当前范围暂无已完成对话。</p> :
      <div className="business-chart-scroll"><div className="business-trend" role="list" aria-label="按时间统计自动标记">
        {data.trend.map((row, index) => {
          const tip = row.date + (data.interval === 'week' ? ' 起一周' : '') + '，有效评审 ' + row.graded
            + '，意图偏差 ' + row.misunderstood + '，部分完成 ' + row.partial;
          return <div className="business-day" role="listitem" key={row.date} title={tip} aria-label={tip}>
            <div className="business-stack" aria-hidden="true">
              <span style={{ height: (100 * row.partial / highest) + '%' }}/>
              <span style={{ height: (100 * row.misunderstood / highest) + '%' }}/>
              {!!(row.partial + row.misunderstood) && <b style={{ bottom: (100 * (row.partial + row.misunderstood) / highest) + '%' }}>{row.partial + row.misunderstood}</b>}
            </div>
            <small aria-hidden="true">{index % stride === 0 ? row.date.slice(5) : ' '}</small>
          </div>;
        })}
      </div></div>}
  </section>;
}

function CaseList({ query, page, onPage, onOpen }: {
  query: string; page: number; onPage: (page: number) => void; onOpen: (id: string) => void;
}) {
  // 翻页只拉取当前分类的样本，列表保留摘要，点击后再读全文。
  const resource = useResource<Results>(() => api('/business-reviews/cases?' + query), query);
  const result = resource.data;
  if (resource.error) return <><ErrorBox error={resource.error}/><button className="text-button" onClick={resource.reload}>重试</button></>;
  if (!result) return <Loading/>;
  const last = Math.max(1, Math.ceil(result.total / result.page_size));
  return <>
    <p className="business-case-count">{n.format(result.total)} 轮</p>
    {!result.items.length && <p className="business-empty">没有符合当前筛选的对话。</p>}
    <ul className="business-case-list">
      {result.items.map(item => <li key={item.turn_id}>
        <button type="button" className="business-case" onClick={() => onOpen(item.turn_id)}>
          <span className="business-row-meta">
            <span className={'business-status ' + item.status}>{label(item.status)}</span>
            <time dateTime={item.created_at}>{formatDate.format(new Date(item.created_at))}</time>
          </span>
          <span className="business-case-reason">{item.reason || '暂无判定理由'}</span>
          <span className="business-tags">{item.issues.map(code => <span key={code}>{issueName(code)}</span>)}</span>
          <ArrowRight className="business-case-arrow" size={16} aria-hidden="true"/>
        </button>
      </li>)}
    </ul>
    {last > 1 && <div className="business-pages">
      <button type="button" className="button secondary" disabled={page === 1} onClick={() => onPage(page - 1)} aria-label="上一页"><ChevronLeft size={16}/></button>
      <span>第 {page} / {last} 页</span>
      <button type="button" className="button secondary" disabled={page >= last} onClick={() => onPage(page + 1)} aria-label="下一页"><ChevronRight size={16}/></button>
    </div>}
  </>;
}

function DashboardContent({ range, revision }: { range: Range; revision: number }) {
  // 业务结果和故障标签共用窗口，选择分类时清掉上一分类的分页状态。
  const [outcome, setOutcome] = useState('failures');
  const [issue, setIssue] = useState('');
  const [page, setPage] = useState(1);
  const [selection, setSelection] = useState('');
  const params = new URLSearchParams({ range, outcome, page: String(page) });
  if (issue) params.set('issue', issue);
  const query = params.toString();
  const resource = useResource<Overview>(() => api('/business-reviews/summary?range=' + range), range + ':' + revision);
  const overview = resource.data;
  const pendingCount = (overview?.outcomes.running || 0) + (overview?.outcomes.queued || 0);
  useEffect(() => {
    // 评审进行中才自动更新摘要，后台没有待处理任务时停止轮询。
    if (!pendingCount) return;
    const id = window.setInterval(resource.reload, 5000);
    return () => window.clearInterval(id);
  }, [pendingCount, range]);

  function chooseIssue(code: string) {
    // 分类榜与故障列表联动。
    setIssue(code === issue ? '' : code); setOutcome('failures'); setPage(1);
    document.getElementById('business-cases')?.scrollIntoView({ block: 'nearest' });
  }

  if (!overview) return resource.error ? <ErrorBox error={resource.error}/> : <Loading/>;
  const { graded, total, failed, outcomes, issues } = overview;
  const pct = graded ? (100 * failed / graded).toFixed(1) + '%' : '—';
  return <>
    <ErrorBox error={resource.error}/>
    <dl className="business-kpis">
      <div><dt>有效评审</dt><dd>{n.format(graded)}</dd><small>共 {n.format(total)} 轮已完成对话</small></div>
      <div className="business-kpi-warn"><dt>自动标记</dt><dd>{n.format(failed)}</dd><small>意图偏差 {outcomes.misunderstood || 0} · 部分完成 {outcomes.partial || 0}</small></div>
      <div><dt>自动标记占比</dt><dd>{pct}</dd><small>意图偏差与部分完成 ÷ 有效评审</small></div>
      <div><dt>合理追问 / 工具受阻</dt><dd>{n.format(outcomes.needs_clarification || 0)} / {n.format(outcomes.blocked_by_tool || 0)}</dd><small>证据不足 {outcomes.insufficient_evidence || 0} · 待评审 {pendingCount + (outcomes.ungraded || 0)}</small></div>
    </dl>
    <div className="business-charts">
      <section className="business-panel">
        <header><div><h2>问题分类</h2><p>同一轮可命中多个标签</p></div></header>
        {!issues.length ? <p className="business-empty">当前范围暂无故障标签。</p> :
          <ul className="business-rank">{issues.map(entry => <li key={entry.code}>
            <button type="button" aria-pressed={issue === entry.code} onClick={() => chooseIssue(entry.code)}>
              <span>{issueName(entry.code)}</span><strong>{entry.count}</strong>
              <span className="business-meter" aria-hidden="true"><span style={{ width: (100 * entry.count / issues[0].count) + '%' }}/></span>
            </button>
          </li>)}</ul>}
      </section>
      <ReviewTrend data={overview}/>
    </div>
    <section className="business-panel business-cases" id="business-cases">
      <header><div><h2>对话样本</h2><p>可对照用户原话、最终回复和评审理由</p></div>
        <div className="business-filters">
          {issue && <button type="button" className="button secondary" onClick={() => { setIssue(''); setPage(1); }}>{issueName(issue)} ×</button>}
          <select aria-label="按评审结果筛选" value={outcome} onChange={event => { setOutcome(event.target.value); setIssue(''); setPage(1); }}>
            <option value="failures">自动标记</option><option value="all">全部结论</option>
            {resultFilters.map(value => <option key={value} value={value}>{label(value)}{outcomes[value] ? ' · ' + outcomes[value] : ''}</option>)}
          </select>
        </div>
      </header>
      <CaseList key={[query, revision, graded, failed, pendingCount].join(':')} query={query} page={page} onPage={setPage} onOpen={setSelection}/>
    </section>
    {selection && <CaseDetail key={selection} id={selection} onClose={() => setSelection('')}/>}
  </>;
}

export default function BusinessDashboard() {
  // 独立于技术观测，通过同一评测导航访问。
  const [range, setRange] = useState<Range>('all');
  const [revision, refresh] = useState(0);
  return <div className="evaluation-page business-dashboard">
    <SectionHead title="业务评审看板" subtitle="按回复统计自动评审结果。合理追问和工具受阻单独列出。">
      <div className="business-range" role="group" aria-label="统计范围">
        {ranges.map(([value, text]) => <button type="button" key={value} aria-pressed={range === value} onClick={() => setRange(value)}>{text}</button>)}
      </div>
      <button type="button" className="button secondary" aria-label="刷新业务评审" onClick={() => refresh(value => value + 1)}><RefreshCw size={16}/></button>
    </SectionHead>
    <DashboardContent key={range} range={range} revision={revision}/>
  </div>;
}
