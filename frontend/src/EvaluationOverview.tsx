import { useEffect, useRef, useState } from 'react';
import { Activity, ArrowLeft, ArrowRight, ChevronRight, RefreshCw, UserRoundCheck } from 'lucide-react';
import { api } from './api';
import { ErrorBox, Loading, Modal, useResource } from './ui';
import { CaseBrowser, IssueRanks, PassDetails, PassTrend, QualityHero } from './BusinessDashboard';
import RealCases, { BlindReview, type CalibrationStats, type CaseFilter } from './RealCases';
import ObservabilityPage, { type RunOverview } from './ObservabilityPage';
import { intentMetrics, rate, taskMetrics, type BusinessOverview, type RecallSnapshot, type ReviewRange } from './evaluationMetrics';
import './evaluation-center.css';

const rangeNames = { '7':'近 7 天', '30':'近 30 天', all:'全部' };
type Panel = 'pass' | 'trend' | 'cases' | 'recall' | 'detection' | 'performance';
type Drill = { panel: Panel; parent?: 'pass' | 'recall'; issue?: string; outcome?: string };
type Hours = '24' | '168';

function RecallLine({snapshot, selected, open}: {snapshot?: RecallSnapshot; selected: boolean; open: ()=>void}) {
  // 实验日期不跟随上方业务窗口，缺测时保留入口和空值。
  const { retrieval, intent } = snapshot ?? {};
  const month = retrieval && intent && retrieval.day.slice(0,7) === intent.day.slice(0,7)
    ? Number(intent.day.slice(5,7))+' 月' : '历史';
  return <button type="button" className="ev-recall" onClick={open} aria-pressed={selected}>
    <span><b>Recall</b><small>{month}合成测试</small></span>
    <span><small>检索 @3</small><b>{retrieval ? rate(retrieval.at_3,1,2) : '—'}</b></span>
    <span><small>意图召回</small><b>{intent ? intentMetrics(intent).recall : '—'}</b></span>
    <ChevronRight/>
  </button>;
}

function RecallDetails({snapshot, detect}: {snapshot?: RecallSnapshot; detect: ()=>void}) {
  // 分开展示逐题检索召回、意图标签召回和生产盲审，避免跨样本混算。
  const { retrieval, intent } = snapshot ?? {};
  const scores = intent && intentMetrics(intent);
  return <>
    {retrieval ? <>
      <h3>资料检索 · {retrieval.day}</h3>
      <div className="ev-stat">Recall@1<b>{rate(retrieval.at_1,1,2)}</b></div>
      <div className="ev-stat">Recall@3<b>{rate(retrieval.at_3,1,2)}</b></div>
      <p>去重全文检索，{retrieval.samples} 道有答案的题。取前 1 条和前 3 条，按题平均计算找回的相关资料占比。</p>
    </> : <p>暂无检索召回测试数据。</p>}
    {intent && scores ? <>
      <h3>多标签意图 · {intent.day}</h3>
      <div className="ev-stat">意图召回<b>{scores.recall}</b></div>
      <div className="ev-stat">命中 / 应识别<b>{intent.tp} / {intent.tp+intent.fn} 个意图</b></div>
      <p>对话模型在 {intent.samples} 条合成输入中漏判 {intent.fn} 个意图，多判 {intent.fp} 个。合成测试独立于线上时间范围。</p>
      <details><summary>精确率与整句匹配</summary>
        <div className="ev-stat">意图精确率<b>{scores.precision}</b></div>
        <div className="ev-stat">意图 F1<b>{scores.f1}</b></div>
        <div className="ev-stat">整句意图完全匹配<b>{intent.exact} / {intent.samples} 条</b></div>
      </details>
    </> : <p>暂无意图召回测试数据。</p>}
    <button className="ev-link" onClick={detect}>线上评审能发现多少问题？<ChevronRight/></button>
  </>;
}

function Detection({stats, refresh}: {stats: CalibrationStats; refresh: ()=>void}) {
  // 仅以首次盲审判为问题且有正式自动结论的回复作为分母。
  return <>
    <div className="ev-stat">首次盲审可比<b>{stats.blind_paired} 轮</b></div>
    <div className="ev-stat">盲审判为问题<b>{stats.blind_problems} 轮</b></div>
    <div className="ev-stat">自动检出<b>{stats.blind_detected} 轮</b></div>
    <div className="ev-stat">问题召回率<b>{rate(stats.blind_detected,stats.blind_problems)}</b></div>
    <div className="ev-note"><b>{stats.blind_problems ? '统计口径' : '暂无可比的问题标注'}</b>
      首次盲审判为意图偏差或部分完成的回复中，自动评审也标记为问题的比例。双方需有明确结论，仅评好坏不计入。</div>
    <p>按盲审样本统计。事后改判不覆盖首次选择。</p>
    <div className="ev-actions"><BlindReview onChange={refresh}/></div>
  </>;
}

function HumanReview({stats, library, refresh, detect}: {
  stats: CalibrationStats; library: (filter: CaseFilter)=>void; refresh: ()=>void; detect: ()=>void;
}) {
  // 好坏与任务判定属于两个维度。先核对评分信号，再查看人机结论分歧。
  const count = stats.signals + stats.disagree;
  return <section className="ev-review">
    <div className="ev-heading">
      <h2><UserRoundCheck/>人工复核</h2>
      <button className="ev-link" onClick={()=>library('all')}>已收录 {stats.total} 条<ChevronRight/></button>
    </div>
    <div className={'ev-priority'+(count?' has-review':'')}>{count ? count+' 条评价待核对' : '暂无待核对评价'}</div>
    <p>{count ? [
      stats.signals ? stats.signals+' 条用户评价与自动判定相反' : '',
      stats.disagree ? stats.disagree+' 条任务判定有分歧' : '',
    ].filter(Boolean).join('，')+'。' : stats.paired ? '人机一致率 '+rate(stats.agree,stats.paired)+'，共 '+stats.paired+' 条可比。' : '从真实回复中抽取一条，先评后看系统结论。'}</p>
    <div className="ev-actions">
      <button className="ev-primary" onClick={()=>library(count ? 'attention' : 'all')}>
        <span className="ev-desktop">{count?'核对评价':'查看案例'}</span>
        <span className="ev-mobile-only">{count?count+' 条待核对':'案例库'}</span><ArrowRight/>
      </button>
      <BlindReview onChange={refresh}/>
    </div>
    <button className="ev-detection" onClick={detect}>评审问题召回率
      <span>{stats.blind_problems ? rate(stats.blind_detected,stats.blind_problems) : '暂无可比标注'}<ChevronRight/></span>
    </button>
  </section>;
}

function duration(ms: number | null) {
  // 保留真实零值，未采到的首字用横线表示。
  return ms == null ? '—' : ms > 0 && ms < 1000 ? Math.round(ms)+' ms' : (ms/1000).toFixed(2)+' 秒';
}

function averageCost(data: RunOverview) {
  // 费用缺失的运行不按零元算入平均。
  const {cost, cost_samples} = data.totals;
  return cost != null && cost_samples ? '¥'+(cost/cost_samples).toFixed(3) : '—';
}

function Speed({data, hours, setHours, open, error}: {
  data?: RunOverview; hours: Hours; setHours: (value: Hours)=>void; open: ()=>void; error: string;
}) {
  // 日常时延使用独立滚动窗口，不能沿用全部历史的评审分母。
  const latency = data?.latency;
  return <section className="ev-speed">
    <div className="ev-heading">
      <h2><Activity/><span className="ev-desktop">速度与成本</span><span className="ev-mobile-only">整轮耗时</span></h2>
      <select aria-label="日常运行统计范围" value={hours} onChange={e=>setHours(e.target.value as Hours)}>
        <option value="168">过去 7 天</option><option value="24">过去 24 小时</option>
      </select>
    </div>
    <ErrorBox error={error}/>
    {!data && !error && <Loading/>}
    {data && latency && <div className="ev-speed-body">
      {data.count ? <>
        <div className="ev-durations">{(['p50','p95'] as const).map(k=><div key={k}>
          <small><span className="ev-desktop">整轮耗时 </span>{k.toUpperCase()}</small>
          <strong>{duration(latency.total[k])}</strong>
        </div>)}</div>
        <p>{data.count} 次运行 · {(data.outcomes.failed||0)+(data.outcomes.interrupted||0)} 次失败或中断 · 费用 {data.totals.cost==null?'—':'¥'+data.totals.cost.toFixed(2)}</p>
        <div className="ev-stat ev-first"><span>浏览器首字 <small>{latency.browser_first.count} 次采样</small></span><b>{duration(latency.browser_first.p50)}</b></div>
        <div className="ev-stat">平均每轮费用<b>{averageCost(data)}</b></div>
      </> : <p className="ev-no-data">当前时段暂无运行记录。</p>}
      <button className="ev-link" onClick={open}><span className="ev-desktop">查看分段耗时与费用</span><span className="ev-mobile-only">详情</span><ArrowRight/></button>
    </div>}
  </section>;
}

function RunDetails({data, open}: {data: RunOverview; open: ()=>void}) {
  // 分阶段展示独立样本量；详细观测保留版本、模型筛选与调用链。
  const stages = [['upstream_first','上游首段'], ['sse_first','服务端首发'], ['browser_first','浏览器首字'], ['total','整轮耗时']];
  const {totals} = data;
  return <>
    <table className="ev-table">
      <thead><tr><th>阶段</th><th>P50</th><th>P95</th><th>样本</th></tr></thead>
      <tbody>{stages.map(([key,title])=>{
        const timing = data.latency[key];
        return <tr key={key}><th scope="row">{title}</th><td>{duration(timing.p50)}</td><td>{duration(timing.p95)}</td><td>{timing.count}</td></tr>;
      })}</tbody>
    </table>
    <p>各阶段采样范围可能不同，不能相减计算等待时间。</p>
    <div className="ev-stat">上游请求<b>{totals.upstream_requests} 次</b></div>
    <div className="ev-stat">输入 / 输出 Token<b>{totals.prompt_tokens ?? '—'} / {totals.completion_tokens ?? '—'}</b></div>
    <div className="ev-stat">账本结算<b>{totals.cost==null?'—':'¥'+totals.cost.toFixed(5)}</b></div>
    <div className="ev-stat">平均每轮费用<b>{averageCost(data)}</b></div>
    <p>{totals.cost_samples ?? '—'} 次运行有费用数据，{totals.cost_estimated} 笔按预估结算。</p>
    <button className="ev-link" onClick={open}>运行明细与调用链<ArrowRight/></button>
  </>;
}

export default function EvaluationOverview({snapshot, refreshSnapshot}: {
  snapshot?: RecallSnapshot; refreshSnapshot: ()=>void;
}) {
  // 桌面侧栏就地切换详情，手机原位替换；质量、人工与观测各自保持统计范围。
  const [range,setRange] = useState<ReviewRange>('all');
  const [hours,setHours] = useState<Hours>('168');
  const [drill,setDrill] = useState<Drill>();
  const [library,openLibrary] = useState<CaseFilter>();
  const [traces,openTraces] = useState(false);
  const [refreshId,setRefreshId] = useState(0);
  const back = useRef<HTMLButtonElement>(null);
  const origin = useRef<HTMLElement | null>(null);
  const panel = drill?.panel;
  const quality = useResource(async()=>({range, value: await api<BusinessOverview>('/business-reviews/summary?range='+range)}),range);
  const reviews = useResource<CalibrationStats>(()=>api('/evaluations/real-cases?stats_only=true'));
  const activity = useResource(async()=>({hours, value: await api<RunOverview>('/observability/summary?hours='+hours)}),hours);
  const data = quality.data?.range === range ? quality.data.value : undefined;
  const speed = activity.data?.hours === hours ? activity.data.value : undefined;
  const pending = (data?.outcomes.running || 0) + (data?.outcomes.queued || 0);
  useEffect(()=>{
    // 仅在当前窗口仍有在途评审时轮询。
    if (!pending) return;
    const timer = window.setInterval(()=>{ quality.reload(); reviews.reload(); },5000);
    return ()=>window.clearInterval(timer);
  },[pending,range]);
  useEffect(()=>{
    // 支持触屏、键盘返回和多层弹窗；详情切换不丢失外层筛选。
    if (panel) {
      back.current?.focus({preventScroll:true});
      back.current?.scrollIntoView({block:'nearest'});
    } else if (origin.current) {
      origin.current.focus();
      origin.current = null;
    }
  },[panel]);
  function show(next: Drill) {
    // 从统计口径进入二级列表时记住父面板。
    if (!next.parent) origin.current = document.activeElement as HTMLElement;
    setDrill(next);
  }
  function close() {
    // 返回上一层，关闭后保留日期和展开的标签。
    setDrill(drill?.parent ? {panel:drill.parent} : undefined);
  }
  function refresh() {
    // 只重读汇总与选中列表，不启动新评测。
    quality.reload(); reviews.reload(); activity.reload(); refreshSnapshot();
    setRefreshId(value=>value+1);
  }
  function selectRange(next: ReviewRange) {
    // 换时段时清除先前的问题筛选；保留达成率或趋势面板。
    if (next === range) return;
    setRange(next);
    if (panel === 'cases') setDrill(undefined);
  }
  const titles = {
    pass:'单轮 Pass · '+(data ? taskMetrics(data).pass : '—'),
    trend: data?.interval==='week' ? '每周单轮 Pass' : '每日单轮 Pass',
    cases:'对话样本', recall:'Recall · 召回率', detection:'评审问题召回率', performance:'运行耗时与费用',
  };
  const scope = panel==='performance' ? (hours==='168'?'过去 7 天':'过去 24 小时') :
    panel==='recall' ? '历史 · 合成测试' : panel==='detection' ? '全部 · 首次盲审' : rangeNames[range]+' · 真实对话';
  return <>
    <div className="ev-title"><h1>评测中心</h1>
      <button className="ev-link" type="button" onClick={refresh}>
        {data?.end_date && <time dateTime={data.end_date}>截至 {data.end_date.slice(5).replace('-', '/')}</time>}<RefreshCw/>刷新
      </button>
    </div>
    <div className={'ev-layout'+(panel?' ev-open':'')} onKeyDown={e=>{
      if (panel && e.key==='Escape' && !(e.target as HTMLElement).closest('select,[role=dialog]')) close();
    }}>
      <section className="ev-main" aria-label="线上运行表现与历史召回评测">
        <QualityHero range={range} error={quality.error} data={data}
          setRange={selectRange}
          onPass={()=>show({panel:'pass'})} onTrend={()=>show({panel:'trend'})}/>
        <RecallLine selected={panel==='recall'} snapshot={snapshot} open={()=>show({panel:'recall'})}/>
        {data && <IssueRanks key={range} data={data} activeIssue={drill?.issue}
          expandRange={range==='7' ? ()=>selectRange('30') : undefined}
          onCases={(outcome,issue)=>show({panel:'cases',outcome,issue})}/>}
      </section>
      <aside className="ev-rail" aria-label="诊断与人工复核">
        {!panel ? <>
          <ErrorBox error={reviews.error}/>
          {reviews.data ? <HumanReview stats={reviews.data} library={openLibrary} refresh={reviews.reload}
            detect={()=>show({panel:'detection'})}/> : !reviews.error && <Loading/>}
          <Speed data={speed} hours={hours} setHours={setHours} error={activity.error} open={()=>show({panel:'performance'})}/>
        </> : <section className="ev-inspector" aria-label={titles[panel]}>
          <div className="ev-heading">
            <button type="button" ref={back} className="ev-link" onClick={close}><ArrowLeft/>{drill.parent?'返回上一级':'返回概览'}</button>
            <small>{scope}</small>
          </div>
          <h2>{titles[panel]}</h2>
          {panel==='pass' && data && <PassDetails data={data} onCases={outcome=>show({panel:'cases',outcome,parent:'pass'})}/>}
          {panel==='trend' && data && <PassTrend data={data}/>}
          {panel==='cases' && data && <CaseBrowser key={[range,drill.issue,drill.outcome].join(':')} data={data} range={range}
            issue={drill.issue} initialOutcome={drill.outcome} onReview={reviews.reload} refreshId={refreshId}
            onClearIssue={outcome=>setDrill({...drill, issue:undefined, outcome})}/>}
          {panel==='recall' && <RecallDetails snapshot={snapshot} detect={()=>show({panel:'detection',parent:'recall'})}/>}
          {panel==='detection' && <><ErrorBox error={reviews.error}/>{reviews.data && <Detection stats={reviews.data} refresh={reviews.reload}/>}</>}
          {panel==='performance' && speed && <RunDetails data={speed} open={()=>openTraces(true)}/>}
        </section>}
      </aside>
    </div>
    {library && <Modal title="真实案例" onClose={()=>openLibrary(undefined)} wide>
      <RealCases initialFilter={library} onChange={reviews.reload}/>
    </Modal>}
    {traces && <Modal title="运行明细" onClose={()=>openTraces(false)} wide>
      <div className="evaluation-page"><ObservabilityPage initialHours={hours}/></div>
    </Modal>}
  </>;
}
