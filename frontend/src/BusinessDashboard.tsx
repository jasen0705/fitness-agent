import { useState } from 'react';
import { ArrowRight, ChevronDown, ChevronLeft, ChevronRight } from 'lucide-react';
import { ReplyReview } from './ReplyReview';
import { api } from './api';
import { ErrorBox, Loading, Modal, useResource } from './ui';
import { businessIssues, businessLabels } from './reviewLabels';
import { TurnTrace } from './ObservabilityPage';
import { rate, taskMetrics, type BusinessOverview, type ReviewRange } from './evaluationMetrics';
import './business-dashboard.css';

type ReviewCase = {
  turn_id: string; created_at: string; status: string; issues: string[];
  reason: string | null; model: string | null; version: string | null; trace_id: string | null;
};
type Detail = ReviewCase & { request: string; answer: string };
type Results = { items: ReviewCase[]; total: number; page_size: number };

const ranges: [ReviewRange, string][] = [['7', '近 7 天'], ['30', '近 30 天'], ['all', '全部']];
const formatDate = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
});
const resultFilters = ['fulfilled', 'misunderstood', 'partial', 'needs_clarification', 'blocked_by_tool',
  'insufficient_evidence', 'unavailable', 'budget_blocked', 'queued', 'running', 'ungraded'];
const label = (status: string) => businessLabels[status] || status;
const issueName = (issue: string) => businessIssues[issue] || issue;
const n = new Intl.NumberFormat('zh-CN');

function CaseDetail({ id, onClose, onReview }: { id: string; onClose: () => void; onReview: () => void }) {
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
      <ReplyReview key={id} turnId={id} hideAutomatic onChange={onReview}/>
      {item.trace_id && <TurnTrace turnId={item.turn_id} status="completed"/>}
    </div>}
  </Modal>;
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

export function CaseBrowser({ range, data, issue, initialOutcome, onReview, onClearIssue, refreshId }: {
  range: ReviewRange; data: BusinessOverview; issue?: string; initialOutcome?: string; onReview: () => void;
  onClearIssue: (outcome: string) => void; refreshId: number;
}) {
  // 当前标签和结论共同约束列表，二者变化后从第一页开始。
  const [outcome, setOutcome] = useState(initialOutcome || 'failures');
  const [page, setPage] = useState(1);
  const [selection, setSelection] = useState('');
  const params = new URLSearchParams({ range, outcome, page: String(page) });
  if (issue) params.set('issue', issue);
  const query = params.toString();
  return <div className="business-cases">
    <div className="business-filters">
      {issue && <button type="button" className="ev-link" onClick={() => onClearIssue(outcome)}>{issueName(issue)} ×</button>}
      <select aria-label="按评审结果筛选" value={outcome} onChange={event => { setOutcome(event.target.value); setPage(1); }}>
        <option value="failures">自动标记</option>
        {!issue && <option value="all">全部结论</option>}
        {resultFilters.filter(code => !issue || ['misunderstood', 'partial'].includes(code)).map(code =>
          <option key={code} value={code}>{label(code)}{!issue && data.outcomes[code] ? ' · ' + data.outcomes[code] : ''}</option>)}
      </select>
    </div>
    <CaseList key={[query, data.graded, data.failed, refreshId].join(':')} query={query} page={page} onPage={setPage} onOpen={setSelection}/>
    {selection && <CaseDetail key={selection} id={selection} onClose={() => setSelection('')} onReview={onReview}/>}
  </div>;
}

type OpenCases = (outcome: string, issue?: string) => void;

export function PassDetails({ data, onCases }: { data: BusinessOverview; onCases: OpenCases }) {
  // 三类结果互斥，问题标签仅用于后续定位，不参与达成率计算。
  const { graded, total, failed, outcomes } = data;
  const { passed, clarification, blocked, excluded } = taskMetrics(data);
  const groups = [
    { name: '已达成', value: passed, code: 'fulfilled' },
    { name: '追问或受阻', value: clarification + blocked, code: 'pending' },
    { name: '自动标记', value: failed, code: 'failures' },
  ];
  return <>
    <p className="ev-summary">自动评审只看当轮结果，后续对话另计。</p>
    {graded > 0 && <div className="ev-mix" aria-hidden="true">{groups.filter(g=>g.value).map(g=>
      <i key={g.code} className={g.code} style={{ flex: g.value }}/>)}</div>}
    {groups.map(g => <div key={g.code}>
      <div className="ev-stat"><span><i className={'ev-dot '+g.code}/>{g.name}</span><b>{g.value} 轮 · {rate(g.value, graded)}</b></div>
      {g.code === 'pending' && <p className="ev-sub">合理追问 {clarification} 轮，工具受阻 {blocked} 轮</p>}
      {g.code === 'failures' && <p className="ev-sub">意图偏差 {outcomes.misunderstood || 0} 轮，部分完成 {outcomes.partial || 0} 轮</p>}
    </div>)}
    <div className="ev-note"><b>有效评审 {graded} / {total} 轮 · {rate(graded, total)}</b>
      {excluded > 0 && <>排除 {excluded} 轮，其中 {outcomes.insufficient_evidence || 0} 轮证据不足。</>}
      追问和工具受阻单独列出，均不计为已达成。</div>
    <div className="ev-actions">
      {failed > 0 && <button className="ev-link" onClick={()=>onCases('failures')}>查看 {failed} 轮标记<ChevronRight/></button>}
      <button className="ev-link" onClick={()=>onCases('all')}>全部对话<ChevronRight/></button>
    </div>
  </>;
}

export function PassTrend({data}: {data: BusinessOverview}) {
  // 完整时序保留无样本日期和各时段分母，短柱图只展示最近一段。
  return <>
    <table className="ev-table">
      <thead><tr><th>{data.interval === 'week' ? '起始日' : '日期'}</th><th>达成</th><th>有效</th><th>Pass</th><th>标记</th></tr></thead>
      <tbody>{data.trend.map(row=><tr key={row.date}>
        <th scope="row">{row.date}</th><td>{row.graded ? row.fulfilled ?? '—' : '—'}</td>
        <td>{row.graded}</td><td>{rate(row.fulfilled, row.graded)}</td><td>{row.graded ? row.misunderstood+row.partial : '—'}</td>
      </tr>)}</tbody>
    </table>
    <p className="ev-summary">按北京时间统计。没有有效评审的时段不计算达成率。</p>
  </>;
}

type QualityProps = {
  data?: BusinessOverview; range: ReviewRange; setRange: (range: ReviewRange)=>void;
  error: string; onPass: ()=>void; onTrend: ()=>void;
};

function shortDate(day: string) {
  // 日期由服务端按上海时区提供，浏览器不做二次时区转换。
  return day.slice(5).replace('-', '/');
}

export function QualityHero({ data, range, setRange, error, onPass, onTrend }: QualityProps) {
  // 通过数直接来自当轮判定；趋势中的空样本与零通过分别表示。
  const metrics = data && taskMetrics(data);
  const bars = data?.trend.slice(-12) ?? [];
  const unit = data?.interval === 'week' ? '周' : '日';
  const recent = bars.at(-1);
  return <section className="ev-hero">
    <div className="ev-heading">
      <h2>线上运行表现</h2>
      <div className="ev-switch" role="group" aria-label="业务评审范围">
        {ranges.map(([key,name])=><button type="button" key={key} aria-pressed={key===range} onClick={()=>setRange(key)}>{name}</button>)}
      </div>
    </div>
    <ErrorBox error={error}/>
    {!data && !error && <Loading/>}
    {data && metrics && <>
      <div className="ev-stats">
        <button className="ev-pass" onClick={onPass}>
          <span>Pass <span>单轮任务达成率</span><ChevronRight/></span>
          <strong aria-live="polite">{metrics.pass}</strong>
          <small>{data.graded ? metrics.passed+' / '+data.graded+' 轮 · 自动评审' : '暂无有效评审'}</small>
        </button>
        {recent && <button className="ev-chart" aria-label="查看达成率趋势和样本量" onClick={onTrend}>
          <span>每{unit}达成率<small>{data.interval === 'week' ? '本周 '+recent.graded+' 轮' : bars.filter(r=>r.graded).length+' 天有样本'}</small><ChevronRight/></span>
          <span className="ev-bars" aria-hidden="true">
            {bars.map(row=><i key={row.date} title={row.date+'　'+rate(row.fulfilled,row.graded)+'（'+row.graded+' 轮）'}>
              {row.graded > 0 && row.fulfilled != null && <span style={{height:100*row.fulfilled/row.graded+'%'}}/>}
            </i>)}
          </span>
          <span className="ev-axis"><span>{shortDate(bars[0].date)}</span><span>{shortDate(data.end_date || recent.date)}</span></span>
        </button>}
      </div>
      <div className="ev-strip">
        <span>合理追问 <b>{metrics.clarification}</b></span><span>工具受阻 <b>{metrics.blocked}</b></span><span>自动标记 <b>{data.failed}</b></span>
      </div>
    </>}
  </section>;
}

export function IssueRanks({data, activeIssue, onCases, expandRange}: {
  data: BusinessOverview; activeIssue?: string; onCases: OpenCases; expandRange?: ()=>void;
}) {
  // 排名条形表示发生在多少标记轮次中，标签之间允许重叠。
  const [more,setMore] = useState(false);
  return <section className="ev-issues">
    <div className="ev-heading">
      <div>
        <h2>问题分布 <small>{data.failed} 轮</small></h2>
        {data.issues.length > 0 && <small className="ev-mobile-only">同一轮可有多个标签</small>}
      </div>
      <button className="ev-link" onClick={()=>onCases(data.failed ? 'failures' : 'all')}>{data.failed ? '按结论查看' : '查看对话'}<ChevronRight/></button>
    </div>
    {data.issues.length ? <>
      <div className={'ev-ranks'+(more?' ev-all':'')}>{data.issues.map(({code,count})=>
        <button type="button" key={code} className="ev-rank" aria-pressed={activeIssue === code} onClick={()=>onCases('failures', code)}>
          <span>{issueName(code)}</span><span className="ev-track"><i style={{width: rate(count,data.failed)}}/></span>
          <b>{n.format(count)} 轮</b><ChevronRight/>
        </button>)}</div>
      <div className="ev-foot"><small>同一轮可以有多个标签</small>
        {data.issues.length > 3 && <button className={'ev-link'+(data.issues.length===4?' ev-mobile-only':'')} aria-expanded={more} onClick={()=>setMore(!more)}>
          {more?'收起':<><span className="ev-desktop">另 {data.issues.length-4} 类</span><span className="ev-mobile-only">另 {data.issues.length-3} 类</span></>}<ChevronDown/>
        </button>}
      </div>
    </> : <div className="ev-empty">
      <span>{data.graded ? (data.failed?'当前标记没有分类标签。':'共 '+data.graded+' 轮有效评审，暂无自动标记。'):'当前范围暂时没有有效评审。'}</span>
      {expandRange && <button className="ev-link" onClick={expandRange}>查看近 30 天<ChevronRight/></button>}
    </div>}
  </section>;
}
