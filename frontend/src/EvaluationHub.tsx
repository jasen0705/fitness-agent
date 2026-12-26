import { Fragment, useEffect, useRef, useState, type ReactNode } from 'react';
import { ArrowDownToLine, ArrowUpFromLine, ChevronDown, ChevronLeft, ChevronRight, CircleDollarSign, Clock3,
  FileStack, FlaskConical, Info, LayoutDashboard, Search, Timer, X } from 'lucide-react';
import { type Batch, bucket, dimensions, downloadRows, edges, grades, label, percentile, readBatch, sameAnswers, seconds,
  gapNames, readPaired, type Gap, type Grade, type Metric, type Row, type PairedBatch } from './benchmark';
import PairedReport from './PairedReport';
import { api } from './api';
import { Modal, useResource } from './ui';
import EvaluationOverview from './EvaluationOverview';
import { strictMetrics, type RecallSnapshot } from './evaluationMetrics';
import './benchmark.css';

const ranges = ['< 3', '3–6', '6–10', '10–15', '15–25', '≥ 25'];
const timings = { ttft: '首字', elapsed: '总耗时' };
type Selection = { title: string; matches: (row: Row) => boolean };
type ChartProps = { rows: Row[]; select: (value: Selection) => void; active?: string };

function Quality({ rows, select, active }: ChartProps) {
  // 一行只统计适用题目，整题保留全部未核验项。
  return <section className="bm-chart bm-quality">
    <header><h3>质量分解</h3><div className="bm-key">{grades.map(g => <span key={g}><i className={g}/>{label(g)}</span>)}</div></header>
    {dimensions.map(d => {
      const total = rows.filter(r => r[d] !== null).length;
      const counts = grades.map(g => rows.filter(r => r[d] === g).length);
      return <div className="bm-dim" key={d}>
        <span>{label(d)}</span>
        <div className="bm-track">{grades.map((g,i) => {
          const title = label(d) + ' · ' + label(g);
          return counts[i] > 0 && <button type="button" key={g} className={g} title={title + ' ' + counts[i] + ' 题'}
            aria-label={title + ' ' + counts[i] + ' 题'} aria-pressed={active === title} style={{ flex: counts[i] }}
            onClick={() => select({ title, matches: row => row[d] === g })}>{counts[i] / total >= .1 && counts[i]}</button>;
        })}</div>
        <strong title={counts[0]+' 题通过，共 '+total+' 题适用'}>{!total || (d === 'strict' && counts[2]) ? '—' : (counts[0]/total*100).toFixed(1)+'%'}</strong>
      </div>;
    })}
    <footer>右侧为已通过题数占适用题数的比例。整题仍有未核验项时，暂不计算通过率。</footer>
  </section>;
}

function Latency({ rows, select, active }: ChartProps) {
  // 用同一纵轴比较两个阶段，柱顶直接显示题数。
  const metrics = Object.keys(timings) as Metric[];
  const bins = edges.map((_,i) => metrics.map(m => rows.filter(r => bucket(r[m]) === i).length));
  const peak = Math.max(1,...bins.flat());
  return <section className="bm-chart bm-latency">
    <header><h3>响应时间分布</h3><div className="bm-key">{metrics.map(m =>
      <span key={m}><i className={m}/>{timings[m]} {rows.filter(r => r[m] !== null).length}</span>)}</div></header>
    <div className="bm-hist">{bins.map((bin,i) => <div className="bm-bin" key={i}>
      {metrics.map((m,j) => {
        const title = timings[m] + ' ' + ranges[i] + ' 秒';
        return <button key={m} type="button" title={title + ' · ' + bin[j] + ' 题'} disabled={!bin[j]}
          aria-pressed={active === title} aria-label={title + ' · ' + bin[j] + ' 题'}
          onClick={() => select({title, matches: row => bucket(row[m]) === i})}>
          <small>{bin[j]}</small><i className={m} style={{height: (bin[j]/peak*82)+'%'}}/></button>;
      })}<span>{ranges[i]}s</span></div>)}</div>
    <footer>柱高表示题数。计时含工具等待和复查，不含外部判卷、页面传输与渲染。</footer>
  </section>;
}

function Mark({ value }: {value: Grade | null}) {
  // 无相关约束时不显示通过标记。
  return value === null ? <span className="bm-muted">不适用</span> : <span className={'bm-mark '+value}>{label(value)}</span>;
}

function CaseLine({ row, open }: {row: Row; open: ()=>void}) {
  // 点击题号查看本次执行、各项判定与证据缺口。
  return <button className="bm-grid" type="button" aria-haspopup="dialog" onClick={open}>
    <b>{row.id}{row.human && <small className="bm-flag">需人审</small>}</b>
    <span>{label(row.category)}</span>
    {dimensions.map(d => <span key={d}><Mark value={row[d]}/></span>)}
    <span>{seconds(row.ttft)}</span><span>{seconds(row.elapsed)}</span><ChevronRight size={15}/>
  </button>;
}

function CaseSummary({row, close}: {row:Row; close:()=>void}) {
  // 仅展示指标和缺证原因，保留未知值，不把未观测到的耗时记作零。
  return <Modal title={row.id+' · '+label(row.category)} onClose={close}>
    <dl className="bm-case">
      <dt>执行环境</dt><dd>{label(row.variant)} · {label(row.delivery)}</dd>
      <dt>执行结果</dt><dd>{label(row.execution)}</dd>
      <dt>工具成功 / 调用</dt><dd>{row.calls===null?'未采集':(row.ok??'—')+' / '+row.calls}</dd>
      <dt>首字 / 总耗时</dt><dd>{seconds(row.ttft)} / {seconds(row.elapsed)}</dd>
      {dimensions.map(d=><Fragment key={d}><dt>{label(d)}</dt><dd><Mark value={row[d]}/></dd></Fragment>)}
      <dt>裁判状态</dt><dd>{label(row.judge)}</dd>
      {row.failures.length>0 && <><dt>未通过项</dt><dd>{row.failures.map(label).join('、')}</dd></>}
      {!!row.gaps?.length && <><dt>未核验原因</dt><dd>{row.gaps.map(g=>gapNames[g]).join('、')}</dd></>}
    </dl>
    <p className="bm-case-note">完整题面和答卷保留在本机评测中心。{row.human && '这道题需要在本机审核。'}</p>
  </Modal>;
}

type Snapshot = RecallSnapshot & {baseline?:Batch; rescore?:Batch; mismatch?:boolean};

async function loadSnapshot(): Promise<Snapshot> {
  // 经登录接口读取指标。错配的复评不影响原始成绩，也不会与原判叠加。
  const data = await api<Snapshot>('/evaluations/benchmark/summary');
  if (!data.baseline) return {};
  const baseline = readBatch(data.baseline);
  const recall = {retrieval:data.retrieval, intent:data.intent};
  if (!data.rescore) return {baseline,...recall};
  try {
    const rescore=readBatch(data.rescore);
    if (sameAnswers(baseline,rescore)) return {baseline,rescore,...recall};
  } catch { /* 格式错误与指纹不匹配显示相同提示。 */ }
  return {baseline,mismatch:true,...recall};
}

function Report({ batch, baseline, rescore, switchTo }: Snapshot & {batch: Batch; switchTo:(next: Batch)=>void}) {
  // 切换环境或交付方式时重算全部质量、时延分母，保留整批费用口径。
  const [variant, setVariant] = useState('all'), [delivery, setDelivery] = useState('all');
  const [search, setSearch] = useState(''), [category, setCategory] = useState('all');
  const [focus, setFocus] = useState<Selection>(), [page,setPage] = useState(0);
  const [gap,setGap]=useState<Gap>();
  const details = useRef<HTMLElement>(null);
  const [selected,setSelected] = useState<Row>();
  const linked = batch===baseline ? rescore : undefined;
  const rows = batch.rows.filter(r => (variant === 'all' || r.variant === variant) && (delivery === 'all' || r.delivery === delivery));
  const done = rows.filter(r => r.execution === 'completed').length;
  const pending = rows.reduce((sum,r) => sum+r.pending,0);
  const gaps = (Object.keys(gapNames) as Gap[]).map(g=>({key:g,n:rows.filter(r=>r.gaps?.includes(g)).length}));
  const visible = rows.filter(r => (!focus || focus.matches(r)) && (!gap || r.gaps?.includes(gap)) && (category === 'all' || category === r.category)
    && (r.id+' '+label(r.category)).toLowerCase().includes(search.trim().toLowerCase()));
  const pages = Math.max(1,Math.ceil(visible.length/10));
  const currentPage = Math.min(pages-1,page);
  function choose(value?: Selection) {
    // 图表和明细共用一个筛选条件，点击同一段可取消。
    setFocus(value?.title === focus?.title ? undefined : value); setGap(undefined); setPage(0); setSearch(''); setCategory('all');
    if (value) details.current?.scrollIntoView({block:'nearest'});
  }
  const chartProps = {rows, select: choose, active: focus?.title};
  const info = batch.rescore;
  const counts = info?.criteria;
  const quick = [
    ...grades.map(g => ({title:label('strict')+' · '+label(g), matches:(r:Row)=>r.strict===g})),
    ...(info ? [{title:'判定变化',matches:(r:Row)=>!!info.changes[r.id]}] : []),
    ...(pending ? [{title:'规则缺证',matches:(r:Row)=>r.pending>0}] : []),
    ...(rows.some(r=>r.judge==='partial') ? [{title:'部分判卷',matches:(r:Row)=>r.judge==='partial'}] : []),
    {title:'判卷无效',matches:(r:Row)=>r.judge==='invalid'},
    {title:'需人审',matches:(r:Row)=>r.human},
  ];
  return <>
    <div className="bm-controls">
      <div className="bm-model"><span>{label(batch.mode)}</span><b>{batch.model}</b><span>裁判　{batch.judge}</span></div>
      <div className="bm-scope">
        <select aria-label="评测环境" value={variant} onChange={e=>{setVariant(e.target.value);setDelivery('all');choose();}}>
          <option value="all">全部环境</option>{[...new Set(batch.rows.map(r=>r.variant))].map(v=><option key={v} value={v}>{label(v)}</option>)}</select>
        <select aria-label="交付方式" value={delivery} onChange={e=>{setDelivery(e.target.value);choose();}}>
          <option value="all">全部交付方式</option>{[...new Set(batch.rows.filter(r=>variant==='all'||r.variant===variant).map(r=>r.delivery))].map(v=><option key={v} value={v}>{label(v)}</option>)}</select>
      </div>
    </div>
    {(linked || info) && <aside className="bm-rescore">
      {linked && <button className="bm-action" onClick={()=>switchTo(linked)}>查看规则复评</button>}
      {info && baseline && sameAnswers(baseline,batch) && <button className="bm-action" onClick={()=>switchTo(baseline)}>返回原判</button>}
      <span>{counts && info ? <>整批程序检查通过 {counts.passed} 项，失败 {counts.failed} 项，缺证或未绑定 {counts.unverified+counts.unbound} 项。
        复评改变了 {Object.keys(info.changes).length} 题的机器判定。</> :
        <>可查看同一批答卷的程序复核结果。</>} 沿用原答卷、计时和费用，未重新调用模型。</span>
    </aside>}
    <div className="bm-kpis">
      <article><div><FileStack/>执行完成</div><strong>{done}<small>/ {rows.length} 题</small></strong>
        <p>整题　{rows.filter(r=>r.strict==='failed').length} 失败 · {rows.filter(r=>r.strict==='unverified').length} 未核验</p></article>
      {(['ttft','elapsed'] as Metric[]).map(m => <article key={m}><div>{m==='ttft'?<Timer/>:<Clock3/>}{m==='ttft'?'首字延迟':'总耗时'} P50</div>
        <strong>{seconds(percentile(rows,m,.5)).replace(' s','')}{rows.some(r=>r[m]!==null)&&<small>秒</small>}</strong>
        <p>P95　{seconds(percentile(rows,m,.95))}　·　{rows.filter(r=>r[m]!==null).length} 题</p></article>)}
      <article><div><CircleDollarSign/>整批费用上界</div><strong title={batch.upper?.toString()}>{batch.upper===null?'—':'¥'+(Math.ceil(batch.upper*100)/100).toFixed(2)}</strong>
        <p>{batch.limit ? '预算 ¥'+batch.limit+'　·　' : ''}含答题与判卷</p></article>
    </div>
    <div className="bm-charts"><Quality {...chartProps}/><Latency {...chartProps}/></div>
    <aside><Info size={15}/><span>完整返回判卷 {rows.filter(r=>r.judge==='graded').length} / {rows.length}。{pending>0 ? '还有 '+pending+' 项关键规则缺少程序核验。' : ''}点击图中色块可筛选题目。</span></aside>
    <section ref={details} className="bm-detail">
      <header><h3>逐题明细 <small aria-live="polite">{visible.length} / {rows.length}</small></h3>
        <div className="bm-filters">
          <label><Search size={15}/><input placeholder="搜索题号或类别" aria-label="搜索题号或类别" value={search} onChange={e=>{setSearch(e.target.value);setPage(0);}}/></label>
          <select aria-label="题目类别" value={category} onChange={e=>{setCategory(e.target.value);setPage(0);}}><option value="all">全部类别</option>
            {[...new Set(rows.map(r=>r.category))].map(c=><option key={c} value={c}>{label(c)}</option>)}</select>
          <button className="bm-action" disabled={!visible.length} onClick={()=>downloadRows(visible)}><ArrowDownToLine size={15}/>导出</button>
        </div>
      </header>
      <div className="bm-quick"><button aria-pressed={!focus} onClick={()=>choose()}>全部</button>
        {quick.filter(q=>rows.some(q.matches) || q.title===focus?.title).map(q=><button key={q.title}
          aria-pressed={focus?.title===q.title} onClick={()=>choose(q)}>{q.title.replace('整题判定 · ','')} {rows.filter(q.matches).length}</button>)}
        {focus && !quick.some(q=>q.title===focus.title) && <button aria-pressed="true" onClick={()=>choose()}>{focus.title}<X size={13}/></button>}
      </div>
      {focus?.title===label('strict')+' · '+label('unverified') && (gap || gaps.some(g=>g.n)) &&
        <div className="bm-quick" role="group" aria-label="按未核验原因筛选">
          <span className="bm-muted">原因可重叠</span>
          {gaps.filter(g=>g.n || g.key===gap).map(({key,n})=><button key={key} aria-pressed={gap===key}
            onClick={()=>{setGap(gap===key?undefined:key);setPage(0);}}>{gapNames[key]} {n}</button>)}
        </div>}
      <div className="bm-grid bm-head">{['题号','类别','工具约束','状态检查','目的达成','整题判定','首字','总耗时'].map(s=><span key={s}>{s}</span>)}</div>
      {visible.slice(currentPage*10,currentPage*10+10).map(row=><CaseLine key={row.id} row={row} open={()=>setSelected(row)}/>)}
      {!visible.length && <p className="bm-empty">没有匹配的题目。<button onClick={()=>choose()}>清空筛选</button></p>}
      <footer><span>第 {currentPage+1} / {pages} 页</span><button aria-label="上一页" disabled={!currentPage} onClick={()=>setPage(currentPage-1)}><ChevronLeft size={16}/></button>
        <button aria-label="下一页" disabled={currentPage+1>=pages} onClick={()=>setPage(currentPage+1)}><ChevronRight size={16}/></button></footer>
    </section>
    {selected && <CaseSummary row={selected} close={()=>setSelected(undefined)}/>}
  </>;
}

function ReportStrip({ batch, paired, offline, expanded, toggle }: {
  batch?: Batch; paired?: PairedBatch; offline: boolean; expanded: boolean; toggle: ()=>void;
}) {
  // 只汇总单一报告，导入对比或进入离线验证时不显示其他批次的数字。
  const selected = !paired && !offline ? batch : undefined;
  const counts = selected && strictMetrics(selected.rows);
  return <button className="ev-ribbon" aria-expanded={expanded} aria-controls="ev-report-detail" type="button" onClick={toggle}>
    <span className="ev-ribbon-title"><i><FlaskConical/></i><span><b>题库评测</b>
      <small>{offline ? '离线验证' : paired ? '版本对比' : batch ? batch.day+' · '+(batch.rescore?'复评':'原判') : '报告与验证'}</small>
    </span></span>
    {selected && counts ? <>
      <span className="ev-strict"><b>严格 Pass {counts.pass} · {counts.unknown ? counts.unknown+' 题未核验' : counts.passed+' / '+selected.rows.length+' 题'}</b>
        <span className="ev-grade-strip" aria-hidden="true">
          <i style={{flex:counts.passed}}/><i style={{flex:counts.failed}}/><i style={{flex:counts.unknown}}/>
        </span>
      </span>
      {(['ttft','elapsed'] as Metric[]).map(key=><span className="ev-timing" key={key}><small>{key==='ttft'?'首字':'整轮'} P50</small>
        <b>{seconds(percentile(selected.rows,key,.5)).replace(' s',' 秒')}</b></span>)}
    </> : <span className="ev-ribbon-hint">{offline?'验证套件与执行历史':paired?'配对运行与稳定性':'查看基线、导入报告或离线验证'}</span>}
    <span className="ev-toggle">{expanded?'收起报告':'展开报告'}<ChevronDown/></span>
  </button>;
}

export default function EvaluationHub({children}: {children: ReactNode}) {
  // 离线任务沿用现有入口，浏览或导入快照不会提交评测请求。
  const snapshot = useResource(loadSnapshot);
  const baseline = snapshot.data?.baseline;
  const [offline,setOffline] = useState(false), [override,setBatch] = useState<Batch>(), [error,setError] = useState('');
  const batch = override ?? snapshot.data?.rescore ?? baseline;
  const [expanded,setExpanded] = useState(false);
  const reports = useRef<HTMLElement>(null);
  useEffect(()=>{
    // 从首屏底部展开时直接露出报告内容，收起时由外层滚动区自然恢复。
    if (expanded) reports.current?.scrollIntoView({block:'start'});
  },[expanded]);
  const [paired,setPaired] = useState<PairedBatch>();
  const input = useRef<HTMLInputElement>(null);
  const [revision, setRevision] = useState(0);
  async function load(file?: File) {
    // 读取失败时保留当前报告。
    if (!file) return;
    try {
      if (file.size > 10_000_000) throw Error();
      const value=JSON.parse(await file.text());
      if (value.schema==='lianji-paired-eval-v1') setPaired(readPaired(value));
      else {setBatch(readBatch(value)); setPaired(undefined);}
      setRevision(v=>v+1); setError('');
    } catch {setError('无法读取，请选择单批判卷的 dashboard.json 或版本对比报告（不超过 10 MB）。');}
  }
  return <div className="ev-center">
    <EvaluationOverview snapshot={snapshot.data ?? undefined} refreshSnapshot={snapshot.reload}/>
    <section ref={reports} className="ev-reports" aria-label="独立题库报告">
      <ReportStrip batch={batch} paired={paired} offline={offline} expanded={expanded} toggle={()=>setExpanded(!expanded)}/>
      <div id="ev-report-detail" hidden={!expanded}>
      <div className="bm-hub">
      <div className="bm-top"><div><h2>{offline?'离线验证':'题库报告'}</h2>{!offline&&(paired ? <span>版本对比</span> : batch &&
      <span title={batch.dataset}>{batch.day}　{batch.rescore?'规则复评':batch===baseline?'基线快照':'本次导入'}</span>)}</div>
      <div><div className="bm-switch">{[false,true].map(mode=><button key={String(mode)} aria-pressed={offline===mode} onClick={()=>setOffline(mode)}>
        {mode?<FlaskConical size={15}/>:<LayoutDashboard size={15}/>}{mode?'离线验证':'模型基线'}</button>)}</div>
        {!offline && <><input type="file" ref={input} hidden accept=".json" onChange={e=>{void load(e.target.files?.[0]);e.target.value='';}}/>
          <button className="bm-action" onClick={()=>input.current?.click()}><ArrowUpFromLine size={15}/>导入报告</button>
          {paired ? <button className="bm-action" onClick={()=>{setPaired(undefined);setError('');}}>返回单批</button>
            : baseline && batch && batch!==baseline && !sameAnswers(baseline,batch) && <button className="bm-action" onClick={()=>{setBatch(baseline);setError('');}}>恢复基线</button>}</>}
      </div>
    </div>
    {!offline && <>
      {error && <p role="alert">{error}</p>}
      {paired ? <PairedReport key={revision} report={paired}/> : batch ? <>
        {snapshot.data?.mismatch && batch===baseline && <p role="status">复评数据与原判不符，已保留原判。</p>}
        <Report key={revision} batch={batch} baseline={baseline} rescore={snapshot.data?.rescore}
          switchTo={next=>{setBatch(next); setRevision(v=>v+1); setError('');}}/>
      </> : snapshot.error ? <p className="bm-empty" role="alert">读取快照失败。<button onClick={snapshot.reload}>重新读取</button></p>
        : <p className="bm-empty" role="status">{snapshot.data?'尚未发布模型基线，可导入报告或切换到离线验证。':'正在读取报告…'}</p>}
      {batch && !paired && <p className="bm-case-note">每题单次作答。重复通过率需在版本对比中使用同题独立多次作答的结果，同卷复评不增加作答次数。</p>}
    </>}
    </div>{offline && children}
    </div>
    </section>
  </div>;
}
