import {useEffect,useState} from 'react';
import {api,post} from './api';
import {analyticsRange} from './analytics';
import CarbCyclingPlanner from './CarbCyclingPlanner';
import {dayLabels,nutrientLabels,planFromDraft,remainingLabel} from './nutrition';
import type {Macro,MacroDraft,NutritionDayType,NutritionPlan,NutritionProposal,NutritionState} from './nutrition';
import {ErrorBox,id,Loading,Modal,useAction,useResource} from './ui';
import './nutrition.css';

const grams=(value:number|null|undefined)=>value==null?'未知':`${value.toLocaleString('zh-CN',{maximumFractionDigits:1})} g`;
const blank=():MacroDraft=>({protein:'',carbs:'',fat:''});

function PlanEditor({day,initial,proposal,onClose,onSaved}:{day:string;initial?:NutritionPlan;proposal?:NutritionProposal;onClose:()=>void;onSaved:(result:NutritionProposal)=>void|Promise<void>}){
  // 手动计划先预览；已有 Agent 候选允许核对数值，日期范围锁定，采用仍经服务端重验。
  const [title,setTitle]=useState(initial?.title||'我的每日目标'),[start,setStart]=useState(initial?.start_date||day),[end,setEnd]=useState(initial?.end_date||day);
  const [cycle,setCycle]=useState<NutritionDayType[]>(initial?.cycle||['regular']),[notes,setNotes]=useState(initial?.training_notes||'');
  const [targets,setTargets]=useState<Partial<Record<NutritionDayType,MacroDraft>>>(()=>initial?Object.fromEntries(Object.entries(initial.targets).map(([key,value])=>[key,{protein:String(value!.protein),carbs:String(value!.carbs),fat:String(value!.fat)}])):{regular:blank()});
  const [pending,setPending]=useState<NutritionProposal|undefined>(proposal),[pendingKey,setPendingKey]=useState(''),action=useAction();
  const formKey=JSON.stringify([title,start,end,cycle,targets,notes]);
  const ready=proposal?pending:pendingKey===formKey?pending:undefined;
  function changed(){
    // 改表单后不能沿用手动旧预览；对话候选保留编号，确认内容由当前可见字段明确指定。
    if(!proposal)setPending(undefined);
  }
  function changeType(index:number,type:NutritionDayType){
    // 新日型保持未知克数，不替用户补一个看似精确的默认值。
    changed();setCycle(previous=>previous.map((item,n)=>n===index?type:item));setTargets(previous=>({...previous,[type]:previous[type]||blank()}));
  }
  const used=Array.from(new Set(cycle));
  const editableTypes=(Object.keys(dayLabels) as NutritionDayType[]).filter(type=>used.includes(type)||Object.values(targets[type]||{}).some(value=>value.trim()));
  return <Modal title={proposal?'核对饮食安排':'设置每日目标与周期'} wide onClose={onClose}><form className="nutrition-editor" onSubmit={event=>{event.preventDefault();void action.act(async()=>{
    const plan=planFromDraft(title,start,end,cycle,targets,notes);
    if(ready){await onSaved(await post<NutritionProposal>(`/nutrition/proposals/${encodeURIComponent(ready.id)}/confirm`,{plan}));}
    else {const result=await post<NutritionProposal>('/nutrition/proposals',{request_id:id(),plan,reason:'本人核对设置饮食目标'});setPending(result);setPendingKey(formKey);}
  });}}>
    <label><span>安排名称</span><input required maxLength={100} value={title} onChange={e=>{changed();setTitle(e.target.value);}}/></label>
    <div className="field-grid"><label><span>开始日期</span><input type="date" required disabled={!!proposal} value={start} onChange={e=>{changed();setStart(e.target.value);}}/></label><label><span>结束日期</span><input type="date" required min={start} disabled={!!proposal} value={end} onChange={e=>{changed();setEnd(e.target.value);}}/></label></div>
    <fieldset><legend>按起始日重复的周期</legend><div className="nutrition-cycle">{cycle.map((type,index)=><label key={index}><span>第 {index+1} 天</span><select value={type} onChange={e=>changeType(index,e.target.value as NutritionDayType)}>{Object.entries(dayLabels).map(([key,label])=><option key={key} value={key}>{label}</option>)}</select></label>)}</div>
      <div className="adjustment-actions"><button type="button" className="text-button" disabled={cycle.length>=28} onClick={()=>{changed();setCycle(previous=>[...previous,previous.at(-1)||'regular']);}}>增加一天</button><button type="button" className="text-button" disabled={cycle.length<=1} onClick={()=>{changed();setCycle(previous=>previous.slice(0,-1));}}>移除末天</button></div></fieldset>
    {editableTypes.map(type=><fieldset key={type}><legend>{dayLabels[type]} · {used.includes(type)?'周期使用':'保留备用'} · 每日目标克数</legend><div className="nutrition-target-inputs">{(Object.keys(nutrientLabels) as Macro[]).map(macro=><label key={macro}><span>{nutrientLabels[macro]}</span><input required={used.includes(type)} inputMode="decimal" type="number" min="0" max={macro==='carbs'?3000:1000} step="0.1" value={targets[type]?.[macro]??''} onChange={e=>{changed();setTargets(previous=>({...previous,[type]:{...(previous[type]||blank()),[macro]:e.target.value}}));}}/></label>)}</div></fieldset>)}
    <label><span>与训练日的对应及说明</span><textarea rows={2} maxLength={600} value={notes} onChange={e=>{changed();setNotes(e.target.value);}} placeholder="例如：本人选择高碳日对应练腿；训练变动后再核对。"/></label>
    {ready&&<div className="notice"><p>将按当前表单中的周期和克数安排 {ready.preview.total_days} 天，其中 {ready.preview.replaces_days} 天已有目标。采用会保存每一天的前后版本，实际餐记录不会改变。</p>{ready.adoption_ready===false&&<p>依据已变化，请重新查询和预览候选。</p>}</div>}
    <p className="fine-print">目标是待本人核对的安排，固定目标也可独立使用。高低碳不代表更有效；折算热量不等同食品标签总热量。模型候选尚未采用。</p>
    {action.feedback}<div className="adjustment-actions"><button className="button primary" type="submit" disabled={action.busy||ready?.adoption_ready===false}>{action.busy?'处理中…':ready?'采用核对后的目标':'预览安排'}</button><button type="button" className="button secondary" disabled={action.busy} onClick={onClose}>返回</button></div>
  </form></Modal>;
}

export function NutritionPlanCard({proposal,onChanged,confirmation}:{proposal:NutritionProposal;onChanged:()=>void|Promise<void>;confirmation?:{busy:boolean;begin:()=>boolean;end:()=>void}}){
  // 对话候选和当前日历分开展示；被替代的旧候选关闭采用入口，采用后仍须重查日历。
  const [current,setCurrent]=useState(proposal),[open,setOpen]=useState(false),action=useAction();
  useEffect(()=>setCurrent(proposal),[proposal]);
  function close(){
    // 核对结束只释放自己取得的对话确认锁。
    setOpen(false);confirmation?.end();
  }
  const visible=current.adopted_plan||current.plan;
  return <div className="agent-card nutrition-proposal"><div className="inline-heading"><strong>饮食安排候选 · {visible.title}</strong><span className="tag quiet">{current.status==='confirmed'?'已采用':current.status==='superseded'?'已被新候选替代':current.status==='rejected'?'已取消':'待核对'}</span></div><p>{visible.start_date} 至 {visible.end_date} · {visible.cycle.map(type=>dayLabels[type]).join(' → ')}</p><p>{current.reason}</p>
    <p className="fine-print">{current.status==='confirmed'?'这是历史采用状态；单日目标可能已另行调整，请在“饮食与身体”查看当前日历。':current.origin==='adopted_targets_day_change'?'沿用已采用日型的克数，仅调整指定日期。':'数值是待核对目标，尚未改变实际餐或当前日历。'}</p>
    {current.status==='pending'&&<><div className="adjustment-actions"><button className="button primary" disabled={action.busy||confirmation?.busy||current.adoption_ready===false} onClick={()=>{if(!confirmation||confirmation.begin())setOpen(true);}}>核对饮食安排</button><button className="text-button" disabled={action.busy||confirmation?.busy} onClick={()=>void action.act(async()=>{if(confirmation&&!confirmation.begin())return;try{setCurrent(await post(`/nutrition/proposals/${encodeURIComponent(current.id)}/reject`));await onChanged();}finally{confirmation?.end();}})}>取消候选</button></div>{current.adoption_ready===false&&<p className="fine-print">资料或目标已变化，请让助手重新读取日期范围后准备。</p>}</>}
    {action.feedback}{open&&<PlanEditor day={visible.start_date} initial={visible} proposal={current} onClose={close} onSaved={async result=>{setCurrent(result);close();await onChanged();}}/>}</div>;
}

export default function NutritionPlanner({day,refreshKey,onSelectDay}:{day:string;refreshKey:number;onSelectDay:(day:string)=>void}){
  // 周历与当前日差额共用服务端事实，父页面更正餐记录后立即清除旧观测再刷新。
  const week=analyticsRange('week',day),params=`start_date=${week.start_date}&end_date=${week.end_date}`;
  const resource=useResource<NutritionState>(()=>api(`/nutrition?${params}`),`${params}:${refreshKey}`),action=useAction();
  const [editor,setEditor]=useState<{initial?:NutritionPlan}|null>(null),[historyOpen,setHistoryOpen]=useState(false);
  const [cyclingOpen,setCyclingOpen]=useState(false);
  useEffect(()=>resource.setData(null),[params,refreshKey]);
  const data=resource.data?.range.start_date===week.start_date&&resource.data?.range.end_date===week.end_date?resource.data:null;
  const current=data?.days.find(item=>item.date===day),sourcePlan=data?.plans.find(item=>item.id===current?.calendar?.plan_id)?.plan;
  const history=useResource<{revision:number;reason:string;before:{day_type?:NutritionDayType;status?:string}|null;after:{day_type?:NutritionDayType;status?:string}}[]>(()=>historyOpen?api(`/nutrition/days/${day}/revisions`):Promise.resolve([]),`${day}:${historyOpen}:${current?.calendar?.revision}`);
  function reload(){
    // 日历或完整性改变后不继续展示旧的剩余量。
    resource.setData(null);resource.reload();
  }
  const today=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date());
  return <section className="nutrition-planner"><div className="inline-heading"><div><h2>每日饮食安排</h2><p className="muted">{day} · 目标与实际分开核对</p></div><div className="adjustment-actions"><button className="button primary" onClick={()=>setCyclingOpen(true)}>碳循环</button><button className="button secondary" onClick={()=>setEditor({})}>设置目标 / 周期</button></div></div>
    <ErrorBox error={resource.error}/>{!data&&!resource.error&&<Loading/>}
    {data&&<><div className="nutrition-week" aria-label="本周饮食日历">{data.days.map(item=><button key={item.date} className={item.date===day?'active':''} aria-pressed={item.date===day} onClick={()=>onSelectDay(item.date)}><span>{item.date.slice(5)}</span><strong>{item.calendar?.status==='active'?dayLabels[item.calendar.day_type]:'未设目标'}</strong></button>)}</div>
      {current&&<><div className="nutrition-daily-macros">{(Object.keys(nutrientLabels) as Macro[]).map(macro=><article key={macro}><span>{nutrientLabels[macro]}</span><strong>{current.target?grams(current.target[macro]):'未设目标'}</strong><p>已知摄入 {grams(current.actual[macro].known_grams)}</p><p className="fine-print">{remainingLabel(current.actual[macro].remaining_grams)}</p></article>)}</div>
        <p className="fine-print">已记录 {current.recorded_meals} 餐{current.contains_estimates?' · 含估计':''}。{current.review_stale?'餐记录已变化，请重新核对全天完整性。':current.all_intake_recorded?'本人已声明当天记全；成分缺失仍保留未知。':'缺餐或成分未知时不计算精确全天剩余量。'}{current.target?.macro_energy_kcal!=null&&` 目标三大营养素折算 ${current.target.macro_energy_kcal} kcal。`}</p>
        <label className="nutrition-complete"><input type="checkbox" checked={current.all_intake_recorded} disabled={action.busy||!current.recorded_meals||day>today} onChange={e=>void action.act(async()=>{await post(`/nutrition/days/${day}/intake-review`,{complete:e.target.checked,meals_version:current.meals_version,revision:current.review_revision});reload();})}/><span>我已记全当天摄入</span></label>
        {sourcePlan&&<div className="adjustment-actions"><button className="text-button" onClick={()=>setEditor({initial:{...sourcePlan,start_date:day,end_date:day,cycle:[current.calendar!.day_type]}})}>调整当天日型或目标</button>{current.target&&<button className="text-button danger" disabled={action.busy} onClick={()=>void action.act(async()=>{await post(`/nutrition/days/${day}/clear`,{revision:current.calendar!.revision,reason:'本人取消当天饮食目标'});reload();})}>取消当天目标</button>}</div>}
        <button className="text-button" onClick={()=>setHistoryOpen(previous=>!previous)}>{historyOpen?'收起目标历史':'查看目标历史'}</button>{historyOpen&&<><ErrorBox error={history.error}/>{history.data?.map(row=><p className="fine-print" key={row.revision}>版本 {row.revision} · {row.reason} · {row.before?.status==='active'&&row.before.day_type?dayLabels[row.before.day_type]:'未设'} → {row.after.status==='active'&&row.after.day_type?dayLabels[row.after.day_type]:'未设'}</p>)}{history.data?.length===0&&<p className="fine-print">当天尚无目标变更。</p>}</>}
      </>}
    </>}{action.feedback}{editor&&<PlanEditor day={day} initial={editor.initial} onClose={()=>setEditor(null)} onSaved={()=>{setEditor(null);reload();}}/>}
    {cyclingOpen&&<CarbCyclingPlanner day={day} currentTarget={current?.target} onClose={()=>setCyclingOpen(false)} onSaved={()=>{setCyclingOpen(false);reload();}}/>}
    <p className="fine-print">也可在对话中请饮食 Agent 准备候选。训练变动后可调整对应日期，采用前不会自动改日历。</p>
  </section>;
}
