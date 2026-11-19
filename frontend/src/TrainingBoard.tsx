import {useState} from 'react';
import {ArrowLeft,ArrowRight,ArrowUpRight,BarChart3,CalendarDays,Check,Dumbbell,Activity,MessageSquare,RefreshCw,Utensils} from 'lucide-react';
import {api} from './api';
import {analyticsRange,shiftAnalyticsDate} from './analytics';
import {boardDayKind,boardGroup,boardNumber,chartGeometry,movementLabel} from './training-board-data';
import type {BoardData} from './training-board-data';
import BoardNutrition,{BoardDietSchedule,dietDayLabel,targetEnergy} from './BoardNutrition';
import BoardMeals from './BoardMeals';
import NutritionPlanner from './NutritionPlanner';
import type {NutritionState} from './nutrition';
import {ErrorBox,Loading,Modal,useResource} from './ui';
import './training-board.css';

function BoardChart({values,labels,unit}:{values:Array<number|null>;labels:string[];unit:string}) {
  // 点选读数与折线直接使用后端完整窗口汇总，缺失周保留断点。
  const [selected,setSelected]=useState(values.length-1);
  const index=Math.min(selected,values.length-1),geometry=chartGeometry(values);
  return <div className="tb-chart">
    <div className="tb-readout"><span>{labels[index]}</span><strong>{boardNumber(values[index]??null)}{values[index]!=null&&<small>{unit}</small>}</strong></div>
    <svg viewBox="0 0 730 215" role="img" aria-label={`${unit}趋势：${values.map(value=>value===null?'未记录':value).join('、')}`}>
      {[0,1,2,3].map(i=><g key={i}><line x1="42" x2="700" y1={39+i*45} y2={39+i*45} stroke="var(--tb-line)" strokeDasharray="3 5"/><text x="33" y={43+i*45} textAnchor="end" fill="var(--tb-muted)" fontSize="10">{boardNumber(geometry.max*(1-i/3))}</text></g>)}
      <path d={geometry.path} fill="none" stroke="var(--tb-accent)" strokeWidth="3" strokeLinejoin="round"/>
      {geometry.points.map((point,i)=>point&&<circle key={i} cx={point.x} cy={point.y} r={index===i?6:3.5} fill={index===i?'var(--tb-accent)':'var(--tb-panel)'} stroke="var(--tb-accent)" strokeWidth="2"/>)}
    </svg>
    <div className="tb-chart-points" style={{gridTemplateColumns:`repeat(${Math.min(labels.length,6)},minmax(0,1fr))`}} aria-label="查看周数据">{labels.map((label,i)=><button key={label} aria-pressed={index===i} onClick={()=>setSelected(i)}>{label}</button>)}</div>
  </div>;
}

export default function TrainingBoard({onChat,onRecords,onImport,onNutrition}:{onChat:()=>void;onRecords:()=>void;onImport:()=>void;onNutrition:()=>void}) {
  // 正式采用清爽总览：训练与饮食双栏共用真实事实，编辑饮食复用现有保存流程。
  const today=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date());
  const [anchor,setAnchor]=useState(today),[day,setDay]=useState(today),[weeks,setWeeks]=useState(6);
  const [period,setPeriod]=useState<'week'|'month'>('week');
  const periodLabel=period==='week'?'本周':'本月';
  const range=analyticsRange(period,anchor);
  const [metric,setMetric]=useState<'recorded_sets'|'volume_kg_reps'>('volume_kg_reps'),[movement,setMovement]=useState('');
  const [editingDiet,setEditingDiet]=useState(false),[mealsRefresh,setMealsRefresh]=useState(0);
  const params=new URLSearchParams({anchor,period,weeks:String(weeks)}).toString();
  const resource=useResource<BoardData>(()=>api(`/training-board?${params}`),params);
  const response=resource.data;
  const data=response?.anchor===anchor&&response.start_date===range.start_date&&response.end_date===range.end_date?response:null;
  const trendsLoading=!!data&&data.weeks!==weeks;
  const selected=data?.days.find(item=>item.date===day)||data?.days[0];
  const dietParams=new URLSearchParams(range).toString();
  const nutrition=useResource<NutritionState>(()=>api(`/nutrition?${dietParams}`),dietParams);
  const diet=nutrition.data?.range.start_date===range.start_date&&nutrition.data.range.end_date===range.end_date?nutrition.data:null;
  const currentDiet=diet?.days.find(item=>item.date===(selected?.date||day));
  const sourcePlan=diet?.plans.find(item=>item.id===currentDiet?.calendar?.plan_id)?.plan;
  function reload() {
    // 训练与饮食独立刷新，单个接口异常不清掉另一类有效事实。
    resource.setData(null);resource.reload();nutrition.setData(null);nutrition.reload();setMealsRefresh(value=>value+1);
  }
  function showMeals() {
    // 饮食入口直接定位已保存明细，不再只跳转到目标设置。
    document.getElementById('training-board-meals')?.scrollIntoView({block:'start'});
  }
  function refreshNutrition() {
    // 饮食记录修改后重新读取服务端统计，不在浏览器推算新摄入。
    nutrition.setData(null);nutrition.reload();
  }
  function changeDate(next:string) {
    // 切换日期时同时切换当天详情，不展示上周残留的记录。
    setAnchor(next);setDay(next);
  }
  const active=data?.movements.find(item=>item.key===movement)||data?.movements[0];
  const labels=data?.buckets.map(item=>`${item.start_date.slice(5,7)}.${item.start_date.slice(8)}`)||[];
  const actionValues=active?.points.map(item=>item.weight_kg)||[];
  const recent=actionValues.at(-1)??null;
  return <div className="training-board">

    <header className="tb-heading"><div><p className="tb-eyebrow">{period==='week'?'YOUR WEEK, IN BALANCE':'YOUR MONTH, IN BALANCE'}</p><h1>训练看板<span>训练 × 饮食</span></h1><p>{period==='week'?'把训练、饮食和每一周的进步，放在一起。':'查看整月的训练与饮食记录。'}</p></div><div className="tb-actions"><button className="tb-primary" onClick={onChat}><MessageSquare size={15}/>记一次训练</button><button onClick={showMeals}><Utensils size={15}/>饮食记录</button><button onClick={()=>setEditingDiet(true)}>饮食设置</button><button className="tb-import" onClick={onImport}>导入记录<ArrowUpRight size={15}/></button></div></header>
    {data&&<section className="tb-stat-strip" aria-label={`${periodLabel}概况`}><div><span><Dumbbell size={14}/>{periodLabel}训练</span><strong>{data.summary.training_days}<small>天</small></strong><p>{data.summary.recorded_sets} 组实际记录</p></div><div><span><BarChart3 size={14}/>训练量</span><strong>{data.summary.volume_kg_reps===null?'—':boardNumber(data.summary.volume_kg_reps)}<small>kg·次</small></strong><p>已知重量 × 次数</p></div><div><span><Utensils size={14}/>饮食安排</span><strong>{diet?diet.summary.target_days:'—'}<small>天</small></strong><p>{periodLabel}已设定目标</p></div><div><span><Activity size={14}/>当天热量目标</span><strong>{targetEnergy(currentDiet)===null?'—':boardNumber(targetEnergy(currentDiet))}<small>kcal</small></strong><p>{currentDiet?.date.slice(5)||day.slice(5)} · {diet?dietDayLabel(currentDiet):'正在读取饮食'}</p></div></section>}
    <div className="tb-composition">
    <section className="tb-week"><header><div className="tb-week-title"><CalendarDays size={22}/><div><h2>{range.start_date} — {range.end_date}</h2><p>{periodLabel}训练与饮食安排</p></div>{day!==today&&<button className="tb-today-link" onClick={()=>changeDate(today)}>今天</button>}</div><div className="tb-date-controls"><button aria-label={period==='week'?'上一周':'上个月'} onClick={()=>changeDate(shiftAnalyticsDate(period,day,-1))}><ArrowLeft size={16}/></button><input aria-label="看板日期" type="date" value={day} onChange={event=>{if(event.target.value)changeDate(event.target.value);}}/><button aria-label={period==='week'?'下一周':'下个月'} onClick={()=>changeDate(shiftAnalyticsDate(period,day,1))}><ArrowRight size={16}/></button><div className="tb-view-switch" role="radiogroup" aria-label="日历视图">
        {(['week','month'] as const).map(value=><label key={value}><input type="radio" name="board-period" checked={period===value} onChange={()=>{setPeriod(value);setAnchor(day);}}/><span>{value==='week'?'本周':'本月'}</span></label>)}
      </div><button aria-label="刷新训练看板" onClick={reload}><RefreshCw size={15}/></button></div></header>
      <ErrorBox error={resource.error}/>{resource.error&&<button className="tb-link" onClick={resource.reload}>重新加载</button>}
      {!data&&!resource.error&&<Loading/>}
      {data&&<>{period==='month'?<div className="tb-month-calendar" aria-label="月历">
        <div className="tb-month-weekdays" aria-hidden="true">{Array.from('一二三四五六日',weekday=><span key={weekday}>周{weekday}</span>)}</div>
        <div className="tb-month-days">{data.days.map((item,index)=>{
          const kind=boardDayKind(item),label={training:'训练',rest:'休息',cardio:'有氧',unknown:''}[kind];
          return <button key={item.date} style={index===0?{gridColumnStart:(new Date(item.date+'T00:00:00Z').getUTCDay()+6)%7+1}:undefined}
            data-day-kind={kind} aria-pressed={day===item.date} aria-current={item.date===today?'date':undefined}
            aria-label={`${item.date}，${label||'无训练安排'}，${item.summary.recorded_sets} 组`} onClick={()=>setDay(item.date)}>
            <strong>{Number(item.date.slice(8))}</strong>{label&&<small>{label}</small>}
          </button>;
        })}</div>
      </div>:<div className="tb-week-days" aria-label="选择训练日期">{data.days.map((item,index)=><button key={item.date} data-day-kind={boardDayKind(item)} aria-pressed={selected?.date===item.date} aria-label={`${item.date}，${item.summary.recorded_sets} 组，${item.scheduled.length} 项安排，${diet?dietDayLabel(diet.days.find(value=>value.date===item.date)):'饮食读取中'}`} onClick={()=>setDay(item.date)}><span>周{'一二三四五六日'[index]}{item.date===data.today&&<i>今天</i>}</span><strong>{Number(item.date.slice(8))}</strong><span className="tb-day-kind">{{training:"训练日",rest:"休息日",cardio:"有氧日",unknown:"—"}[boardDayKind(item)]}</span><span className="tb-day-title">{item.exercises[0]?.exercise||item.scheduled[0]?.title||'暂无训练记录'}</span><small>{item.summary.recorded_sets?`${item.summary.recorded_sets} 组`:item.scheduled.length?'已安排':'暂无记录'}</small><span className="tb-day-state">{item.summary.recorded_sets?<><Check size={13}/>有记录</>:item.scheduled.length?`${item.scheduled.length} 项安排`:'—'}</span><span className="tb-diet-tag" data-kind={diet?.days.find(value=>value.date===item.date)?.calendar?.day_type||'none'}>{diet?dietDayLabel(diet.days.find(value=>value.date===item.date)):'读取中'}</span></button>)}</div>}<div className="tb-week-facts"><span>已记训练日 <b>{data.summary.training_days} 天</b></span><span>实际已记组 <b>{data.summary.recorded_sets} 组</b></span><span>公斤次数小计 <b>{boardNumber(data.summary.volume_kg_reps)}{data.summary.volume_kg_reps!==null&&' kg·次'}</b></span></div></>}
    </section>
    <BoardMeals key={selected?.date||day} day={selected?.date||day} refreshKey={mealsRefresh} onChanged={refreshNutrition} onAllRecords={onNutrition}/>
    {data&&selected&&<><div className="tb-day-grid"><section className="tb-day-detail"><header><div><p className="tb-eyebrow">{selected.date===data.today?'TODAY':'TRAINING JOURNAL'}</p><h2>{selected.date===data.today?'今天的训练':'当天训练'}<span>{selected.summary.recorded_sets?'有记录':'暂无记录'}</span></h2></div><time>{selected.date}</time></header>
      {!!selected.scheduled.length&&<div className="tb-scheduled"><h3>已安排的训练</h3>{selected.scheduled.map(item=><p key={item.id}><CalendarDays size={14}/>{item.title}</p>)}<small>安排与实际记录分别保留。</small></div>}
      {!!selected.exercises.length?<><div className="tb-day-summary"><Dumbbell size={15}/>{selected.exercises.length} 个动作 · {selected.summary.recorded_sets} 组</div><div className="tb-exercises">{selected.exercises.map((exercise,index)=><div key={exercise.key}><span>{String(index+1).padStart(2,'0')}</span><div><h3>{exercise.exercise}</h3><p>{exercise.groups.map(boardGroup).join('；')}</p></div><strong>{exercise.recorded_sets} 组</strong></div>)}</div></>:<div className="tb-empty"><Dumbbell size={30}/><h3>这天还没有训练记录</h3><p>{selected.scheduled.length?'完成后，把实际重量和次数记下来。':'可以上传训练截图，也可以先安排下一次训练。'}</p><button onClick={onChat}>和 Agent 记一次训练<ArrowRight size={15}/></button></div>}
      <footer><span><Check size={14}/>训练记录如实保留</span><button onClick={onRecords}>完整记录与更正<ArrowUpRight size={14}/></button></footer>
    </section><aside className="tb-aside"><ErrorBox error={nutrition.error}/>{nutrition.error&&<button className="tb-link" onClick={nutrition.reload}>重新加载饮食</button>}{!diet&&!nutrition.error?<div className="tb-panel"><Loading/></div>:diet&&<BoardNutrition day={currentDiet} plan={sourcePlan} onEdit={()=>setEditingDiet(true)} onRecords={showMeals}/>}</aside></div>
    {diet&&<BoardDietSchedule period={period} data={diet} day={selected.date} onSelect={setDay} onEdit={()=>setEditingDiet(true)}/>}
    <section className="tb-trends" id="training-board-trends" aria-busy={trendsLoading}><header className="tb-trends-heading"><div><p className="tb-eyebrow">YOUR TRAINING, OVER TIME</p><h2>长期训练趋势</h2><p>从真实记录看变化，空白周不补数据。</p></div><div className="tb-periods" role="group" aria-label="看板趋势周期">{[4,6,12].map(value=><button key={value} aria-pressed={weeks===value} onClick={()=>setWeeks(value)}>近 {value} 周</button>)}</div></header>
      {trendsLoading&&<p className="tb-trend-loading" role="status">正在更新趋势…</p>}<div className="tb-analysis-grid" aria-hidden={trendsLoading}><section className="tb-trend-card"><header><div><h3>训练负荷趋势</h3><p>{data.buckets[0]?.start_date} — {data.trend_end_date||data.end_date}</p></div><div className="tb-metrics"><button aria-pressed={metric==='volume_kg_reps'} onClick={()=>setMetric('volume_kg_reps')}>训练量</button><button aria-pressed={metric==='recorded_sets'} onClick={()=>setMetric('recorded_sets')}>完成组数</button></div></header><BoardChart key={`${weeks}:${metric}:${anchor}`} values={data.buckets.map(item=>item[metric])} labels={labels} unit={metric==='recorded_sets'?'组':'kg·次'}/><p className="tb-chart-note">{metric==='volume_kg_reps'?'已知重量 × 次数的小计；未记录重量不补零。':'仅统计实际已记录的组，不包含计划组。'}</p></section>
      <section className="tb-trend-card"><header><div><h3>动作表现追踪</h3><p>同一动作与重量口径</p></div><BarChart3 size={18}/></header>{active?<><select aria-label="看板追踪动作" value={active.key} onChange={event=>setMovement(event.target.value)}>{data.movements.map(item=><option value={item.key} key={item.key}>{movementLabel(item)}</option>)}</select><div className="tb-lift-value"><strong>{boardNumber(recent)}{recent!==null&&<small>kg</small>}</strong><span>当前周记录最高重量</span></div><div className="tb-lift-bars">{actionValues.map((value,index)=><div key={index}><span>{value===null?'—':boardNumber(value)}</span><i style={{height:value===null?'0px':`${Math.max(2,value/Math.max(1,...actionValues.filter((v):v is number=>v!==null))*100)}px`}}/><small>{labels[index]}</small></div>)}</div><p className="tb-chart-note">{active.weight_basis?movementLabel(active):'重量口径未注明，仅回看记录值。'} · 未注明组别时不认作正式组。</p></>:<div className="tb-empty"><p>这段时间暂无动作记录。</p></div>}</section></div>
      <p className="tb-footnote">公斤次数是记录值的算术小计，不代表总阻力或训练强度。空白日不等于休息日。{data.schedule_has_more&&'安排较多，请到对话中查看其余训练单。'}</p>
    </section></>}
    {!data&&<aside className="tb-aside"><ErrorBox error={nutrition.error}/>{diet&&<BoardNutrition day={currentDiet} plan={sourcePlan} onEdit={()=>setEditingDiet(true)} onRecords={showMeals}/>}</aside>}
    </div>
    {editingDiet&&<Modal title="饮食计划与碳循环" wide onClose={()=>{setEditingDiet(false);nutrition.setData(null);nutrition.reload();}}><NutritionPlanner day={selected?.date||day} refreshKey={0} onSelectDay={next=>{setDay(next);if(next<range.start_date||next>range.end_date)setAnchor(next);}}/></Modal>}
  </div>;
}
