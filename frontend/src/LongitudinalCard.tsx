import {useEffect,useState} from 'react';
import {RefreshCw} from 'lucide-react';
import {api} from './api';
import {ErrorBox} from './ui';
import './longitudinal.css';

type Domain='training'|'nutrition'|'measurements';
type Metric='weight_kg'|'height_cm'|'waist_cm'|'chest_cm'|'hip_cm'|'arm_cm'|'thigh_cm'|'body_fat_percent';
interface Query {domains:Domain[];start_date:string;end_date:string;exercise_query?:string;metric?:Metric|null}
export interface LongitudinalLocator {id:string;arguments:Query}
interface Training {recorded_sets:number;training_days:number;calculable_sets:number;missing_weight_sets:number;volume_kg_reps:number|null}
interface Macro {known_grams:number|null;complete_days:number;complete_day_mean_grams:number|null;target_comparable_days:number;mean_target_difference_grams:number|null}
interface Nutrition {recorded_meals:number;recorded_days:number;estimated_days:number;protein:Macro;carbs:Macro;fat:Macro}
interface Point {id:string;revision:number;event_date:string;value:number;method:string;estimated:boolean}
interface Measurement {records:number;first:Point;latest:Point;endpoint_difference:number|null;comparison:string}
interface Summary {training?:Training;nutrition?:Nutrition;measurements?:Partial<Record<Metric,Measurement>>}
interface Month {start_date:string;end_date:string;training?:Training;nutrition?:Nutrition;measurements?:Partial<Record<Metric,{records:number;latest:Point}>>}
export interface LongitudinalResult {context_version:string;effective_range:{start_date:string;end_date:string};summary:Summary;months:Month[];months_total:number;next_month_offset:number|null;notice:string;sources:Partial<Record<Domain,{records:number;examples:Array<{id:string;date:string;revision:number}>}>>}
const domains:Record<Domain,string>={training:'训练',nutrition:'饮食',measurements:'测量'};
const metrics:Record<Metric,{name:string;unit:string}>={weight_kg:{name:'体重',unit:'kg'},height_cm:{name:'身高',unit:'cm'},waist_cm:{name:'腰围',unit:'cm'},chest_cm:{name:'胸围',unit:'cm'},hip_cm:{name:'臀围',unit:'cm'},arm_cm:{name:'臂围',unit:'cm'},thigh_cm:{name:'腿围',unit:'cm'},body_fat_percent:{name:'体脂率',unit:'%'}};
const macros=[['protein','蛋白质'],['carbs','碳水'],['fat','脂肪']] as const;

function number(value:number|null|undefined) {
  // 已知零值保留零；未知不显示为零，也不参与前端重新计算。
  return value!=null&&Number.isFinite(value)?value.toLocaleString('zh-CN',{maximumFractionDigits:4}):'未知';
}

export function LongitudinalReport({result}:{result:LongitudinalResult}) {
  // 只展示服务端当前统计，不把公斤次数、宏量小计或测量端点解释成效果。
  const {summary}=result;
  return <div className="longitudinal-report">
    <p className="longitudinal-range">{result.effective_range.start_date} — {result.effective_range.end_date}<span>完整窗口 · 北京时间</span></p>
    {summary.training&&<section aria-label="训练统计"><h4>训练记录</h4><dl className="longitudinal-metrics"><div><dt>实际已记组</dt><dd>{number(summary.training.recorded_sets)}<small>组</small></dd></div><div><dt>有记录的日期</dt><dd>{number(summary.training.training_days)}<small>天</small></dd></div><div><dt>可计算公斤次数</dt><dd>{number(summary.training.volume_kg_reps)}</dd></div></dl><p className="fine-print">{number(summary.training.calculable_sets)} 组可计算，{number(summary.training.missing_weight_sets)} 组重量未知。空白日期不代表休息，公斤次数不代表强度或增肌。</p></section>}
    {summary.nutrition&&<section aria-label="饮食统计"><h4>饮食记录 <small>{number(summary.nutrition.recorded_meals)} 餐 · {number(summary.nutrition.recorded_days)} 个日期</small></h4><div className="longitudinal-scroll" role="region" aria-label="宏量统计，可横向滚动" tabIndex={0}><table><caption className="sr-only">已知摄入小计与完整全天样本分别统计</caption><thead><tr><th>营养素</th><th>已知小计</th><th>完整全天样本</th><th>样本日均</th></tr></thead><tbody>{macros.map(([key,label])=><tr key={key}><th scope="row">{label}</th><td>{number(summary.nutrition![key].known_grams)} g</td><td>{number(summary.nutrition![key].complete_days)} 天</td><td>{number(summary.nutrition![key].complete_day_mean_grams)} g</td></tr>)}</tbody></table></div><p className="fine-print">小计不是全天摄入。均值只描述本人当前声明记全、成分完整且全部餐授权的样本；含估计记录的日期共 {number(summary.nutrition.estimated_days)} 天。未记或未知不按零。</p><details><summary>完整样本与目标的比较</summary>{macros.map(([key,label])=><p key={key}>{label}：{number(summary.nutrition![key].target_comparable_days)} 个可比较日期，平均差（实际 − 目标）{number(summary.nutrition![key].mean_target_difference_grams)} g</p>)}<p className="fine-print">仅同日期完整样本，不代表整个窗口的缺口或超量。</p></details></section>}
    {summary.measurements&&<section aria-label="测量统计"><h4>身体测量</h4>{Object.keys(summary.measurements).length===0?<p className="fine-print">当前范围没有可用于建议的测量记录。</p>:(Object.entries(summary.measurements) as Array<[Metric,Measurement]>).map(([metric,value])=><div className="longitudinal-measurement" key={metric}><strong>{metrics[metric].name} <span>{number(value.latest.value)} {metrics[metric].unit}</span></strong><p className="fine-print">{value.latest.event_date} · {value.latest.estimated?'估计':'报告为实测'} · 共 {value.records} 条</p><details><summary>核对两端与测量方法</summary><p>首次：{value.first.event_date}，{number(value.first.value)} {metrics[metric].unit}；方法：{value.first.method||'未记录'}{value.first.estimated?'（估计）':''}</p><p>最近：{value.latest.event_date}，{number(value.latest.value)} {metrics[metric].unit}；方法：{value.latest.method||'未记录'}{value.latest.estimated?'（估计）':''}</p><p>报告值之差：{value.endpoint_difference==null?'暂不直接比较':`${number(value.endpoint_difference)} ${metrics[metric].unit}`}</p><p className="fine-print">{value.comparison}；不能据此证明增肌或作诊断。</p></details></div>)}</section>}
  </div>;
}

export function LongitudinalMonths({result}:{result:LongitudinalResult}) {
  // 各领域按当前页展示原统计，不拼接不同版本月份，不自行补算缺失值。
  return <div className="longitudinal-months">{result.summary.training&&<div className="longitudinal-scroll" role="region" aria-label="训练月趋势，可横向滚动" tabIndex={0}><table><caption>训练月趋势</caption><thead><tr><th>日期范围</th><th>已记组</th><th>有记录日期</th><th>公斤次数</th></tr></thead><tbody>{result.months.map(month=><tr key={month.start_date}><th scope="row">{month.start_date}<br/>{month.end_date}</th><td>{number(month.training?.recorded_sets)}</td><td>{number(month.training?.training_days)}</td><td>{number(month.training?.volume_kg_reps)}</td></tr>)}</tbody></table></div>}
    {result.summary.nutrition&&<div className="longitudinal-scroll" role="region" aria-label="饮食月趋势，可横向滚动" tabIndex={0}><table><caption>饮食月趋势 · 已知小计</caption><thead><tr><th>日期范围</th>{macros.map(([key,label])=><th key={key}>{label} g</th>)}</tr></thead><tbody>{result.months.map(month=><tr key={month.start_date}><th scope="row">{month.start_date}<br/>{month.end_date}</th>{macros.map(([key])=><td key={key}>{number(month.nutrition?.[key].known_grams)}<small>完整 {number(month.nutrition?.[key].complete_days)} 天<br/>样本日均 {number(month.nutrition?.[key].complete_day_mean_grams)} g</small></td>)}</tr>)}</tbody></table></div>}
    {result.summary.measurements&&<div className="longitudinal-scroll" role="region" aria-label="测量月趋势，可横向滚动" tabIndex={0}><table><caption>测量月趋势 · 每月最近报告值</caption><thead><tr><th>日期</th><th>指标</th><th>报告值</th><th>记录数</th></tr></thead><tbody>{result.months.flatMap(month=>(Object.entries(month.measurements||{}) as Array<[Metric,{records:number;latest:Point}]>).map(([metric,value])=><tr key={month.start_date+metric}><th scope="row">{value.latest.event_date}</th><td>{metrics[metric].name}</td><td>{number(value.latest.value)} {metrics[metric].unit}</td><td>{value.records}</td></tr>))}</tbody></table><p className="fine-print">只展示有记录的指标。月最新值未核对方法，不能直接解释为身体变化。</p></div>}</div>;
}

export function LongitudinalCard({locator}:{locator:LongitudinalLocator}) {
  // 历史仅存定位；打开、刷新或返回窗口重新读授权数据，取消旧请求且不回显过期内容。
  const [active,setActive]=useState(true),[revision,setRevision]=useState(0),[months,setMonths]=useState(false),[offsets,setOffsets]=useState<number[]>([0]);
  const offset=offsets.at(-1)||0,query={...locator.arguments,month_offset:months?offset:0,month_limit:months?12:0};
  const body=JSON.stringify(query),key=JSON.stringify([body,revision]);
  const [read,setRead]=useState<{owner:LongitudinalLocator;key:string;result?:LongitudinalResult;error?:string;time?:string}|null>(null);
  useEffect(()=>{
    if(!active)return;
    const controller=new AbortController();setRead(null);
    api<LongitudinalResult>('/longitudinal-context',{method:'POST',body,signal:controller.signal})
      .then(result=>{if(!controller.signal.aborted)setRead({owner:locator,key,result,time:new Date().toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit',second:'2-digit'})});})
      .catch(error=>{if(!controller.signal.aborted)setRead({owner:locator,key,error:error instanceof Error?error.message:'读取记录失败，请重试。'});});
    return()=>controller.abort();
  },[locator,key,body,active]);
  useEffect(()=>{
    function hide() {
      // 离开窗口立即收起已读取的个人数值，回来后必须重新读取。
      setActive(false);setRead(null);
    }
    function show() {
      // 更新请求代次，防止聚焦的一帧重用离开前的数值。
      setRevision(value=>value+1);setActive(true);
    }
    function visibility() {
      // 浏览器标签切换也遵循相同的授权重查规则。
      if(document.visibilityState==='hidden')hide();else show();
    }
    window.addEventListener('blur',hide);window.addEventListener('focus',show);document.addEventListener('visibilitychange',visibility);
    return()=>{window.removeEventListener('blur',hide);window.removeEventListener('focus',show);document.removeEventListener('visibilitychange',visibility);};
  },[]);
  const current=active&&read?.owner===locator&&read.key===key?read:null,result=current?.result;
  return <article className="agent-card longitudinal-card" aria-label="当前记录汇总"><header><div><span className="eyebrow">记录汇总</span><h3>先看已经记下的数据</h3></div><button type="button" className="text-button" disabled={!active} onClick={()=>setRevision(value=>value+1)}><RefreshCw size={14} aria-hidden="true"/>重新读取</button></header>
    <p className="fine-print">只读统计，不是训练或饮食安排；文字回答核验与这里的记录汇总分别显示。</p>
    {!active?<p role="status">返回此窗口后重新核对当前记录。</p>:current?.error?<ErrorBox error={current.error}/>:!result?<p className="longitudinal-loading" role="status">正在读取当前授权记录…</p>:<>
      <p className="longitudinal-read-time">读取于 {current.time}{result.context_version!==locator.id&&<strong>记录已变化，以下为当前可用数据</strong>}</p>
      <LongitudinalReport result={result}/>
      <div className="longitudinal-month-controls"><button type="button" className="button secondary" onClick={()=>{setMonths(!months);setOffsets([0]);}}>{months?'收起月趋势':'查看月趋势'}</button>{months&&<><button type="button" className="text-button" disabled={offsets.length<2} onClick={()=>setOffsets(value=>value.slice(0,-1))}>上一页月份</button><button type="button" className="text-button" disabled={result.next_month_offset==null} onClick={()=>setOffsets(value=>[...value,result.next_month_offset!])}>下一页月份</button></>}</div>
      {months&&<><p className="fine-print">当前第 {offset+1}–{offset+result.months.length} 个月，共 {result.months_total} 个月；上方统计覆盖完整窗口。</p><LongitudinalMonths result={result}/></>}
      <details className="longitudinal-sources"><summary>来源与统计口径</summary><p>{result.notice}</p>{(Object.entries(result.sources) as Array<[Domain,NonNullable<LongitudinalResult['sources'][Domain]>]>).map(([domain,source])=><div key={domain}><strong>{domains[domain]}：{source.records} 条当前可用记录</strong><p className="fine-print">下列仅为编号示例，需核对全部记录时请按日期到记录页面查看。</p>{source.examples.map(row=><p className="longitudinal-source" key={row.id}>{row.date} · 第 {row.revision} 版<code>{row.id}</code></p>)}</div>)}</details>
    </>}
  </article>;
}
