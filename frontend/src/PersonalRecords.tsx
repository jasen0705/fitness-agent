import { useEffect, useState } from 'react';
import { ArrowLeft, ArrowRight, Plus } from 'lucide-react';
import { api, post, put } from './api';
import { analyticsRange, shiftAnalyticsDate } from './analytics';
import type { AnalyticsPeriod } from './analytics';
import { blankPersonalRecord, bodyLabels, emptyFood, macroLabels, mealLabels, measurementLabels, recordLabels, recordSummary } from './personalRecordData';
import type { FoodPortion, PersonalPayload, PersonalRecord, PersonalRecordData, PersonalRecordProposal, RecordKind } from './personalRecordData';
import { ErrorBox, id, Loading, Modal, SectionHead, useAction, useResource } from './ui';
import './personalRecords.css';
import NutritionPlanner from './NutritionPlanner';
import PersonalIntakes from './PersonalIntakes';
import FoodLookup, {detachFood} from './FoodLookup';

const today = () => new Intl.DateTimeFormat('en-CA', {timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date());
const amount = (value: number|null) => value == null ? '未知' : new Intl.NumberFormat('zh-CN', {maximumFractionDigits:1}).format(value);

function FoodFields({ item, onChange, onRemove, index }: {item:FoodPortion;onChange:(item:FoodPortion)=>void;onRemove?:()=>void;index:number}) {
  // 成分与份量分开填写，未知值留空；估计身份与来源始终可核对。
  if(item.library_ref){
    const ref=item.library_ref;
    return <fieldset className="personal-food"><legend>{item.name} · 饮食库</legend>
      <p>{item.nutrition_source} · {item.portion_description}</p>
      <label>吃了几份<input required type="number" min="0.001" max="10000" step="any" value={ref.servings||''}
        onChange={e=>onChange({...item,library_ref:{...ref,servings:Number(e.target.value)}})}/></label>
      {onRemove&&<button type="button" className="text-button danger" onClick={onRemove}>移除此食物</button>}</fieldset>;
  }
  return <fieldset className="personal-food"><legend>食物 {index + 1}</legend><FoodLookup item={item} onChange={onChange}/><div className="field-grid">
    <label><span>食物名称</span><input required maxLength={150} value={item.name} onChange={e=>onChange({...(item.food_ref?detachFood(item):item),name:e.target.value})}/></label>
    <label><span>食用克数，可留空</span><input type="number" min="0.01" max="100000" step="any" value={item.grams ?? ''} onChange={e=>onChange({...item,grams:e.target.value === '' ? null : Number(e.target.value)})}/></label>
    <label><span>份量描述</span><input maxLength={200} placeholder="例如：一碗，未称重" value={item.portion_description} onChange={e=>onChange({...item,portion_description:e.target.value})}/></label>
    <label><span>成分来源</span><input disabled={!!item.food_ref} maxLength={300} placeholder="包装标签 / 食物库 / 估计" value={item.nutrition_source} onChange={e=>onChange({...item,nutrition_source:e.target.value})}/></label>
    {Object.entries(macroLabels).map(([key,label])=><label key={key}><span>每百克{label} · g</span><input disabled={!!item.food_ref} type="number" min="0" max="100" step="any" value={item[`${key}_per_100g` as keyof FoodPortion] as number|null ?? ''} onChange={e=>onChange({...item,[`${key}_per_100g`]:e.target.value === '' ? null : Number(e.target.value)})}/></label>)}
    </div><label className="personal-check"><input disabled={!!item.food_ref} type="checkbox" checked={item.estimated} onChange={e=>onChange({...item,estimated:e.target.checked})}/><span>份量或成分包含估计</span></label>{onRemove&&<button type="button" className="text-button danger" onClick={onRemove}>移除此食物</button>}</fieldset>;
}

export function RecordForm({initial, proposal, kind, day, onSaved, onClose}: {initial?:PersonalRecord;proposal?:PersonalRecordProposal;kind:RecordKind;day:string;onSaved:(result?:PersonalRecordProposal)=>void|Promise<void>;onClose:()=>void}) {
  // 用户可在采用前修正模型候选；保存事实、修订和确认走各自真实接口。
  const [record,setRecord] = useState<PersonalPayload>(()=>structuredClone(initial?.record || proposal?.record || blankPersonalRecord(kind,day)));
  const [source,setSource] = useState(''), [reason,setReason] = useState(''), [requestId] = useState(id), action=useAction();
  return <Modal title={proposal?'核对并保存记录':initial?'更正个人记录':`新增${recordLabels[kind]}记录`} onClose={()=>{if(!action.busy)onClose();}}><form onSubmit={e=>{e.preventDefault();void action.act(async()=>{
    if(proposal){const result=await post<PersonalRecordProposal>(`/personal-record-proposals/${encodeURIComponent(proposal.id)}/confirm`,{record,use_for_planning:record.use_for_planning});await onSaved(result);}
    else if(initial){await put(`/personal-records/${initial.id}`,{revision:initial.revision,record,reason});await onSaved();}
    else{await post('/personal-records',{request_id:requestId,record,source_text:source});await onSaved();}
  });}}><fieldset disabled={action.busy} className="personal-form-fields">
    {proposal&&<blockquote className="personal-source">{proposal.source_kind==='image'||proposal.source_kind==='audio'?'识别来源（未经核对）：':'原话：'}{proposal.source_quote}</blockquote>}
    <label><span>记录日期</span><input type="date" required value={record.event_date} onInput={e=>setRecord({...record,event_date:e.currentTarget.value})} onChange={e=>setRecord({...record,event_date:e.target.value})}/></label>
    {record.kind==='meal'&&<><label><span>餐次</span><select value={record.meal} onChange={e=>setRecord({...record,meal:e.target.value as typeof record.meal})}>{Object.entries(mealLabels).map(([key,label])=><option key={key} value={key}>{label}</option>)}</select></label>
      {record.items.map((item,index)=><FoodFields key={index} item={item} index={index} onChange={next=>setRecord({...record,items:record.items.map((old,n)=>n===index?next:old)})} onRemove={record.items.length>1?()=>setRecord({...record,items:record.items.filter((_,n)=>n!==index)}):undefined}/>)}
      <button type="button" className="button secondary small" disabled={record.items.length>=40} onClick={()=>setRecord({...record,items:[...record.items,emptyFood()]})}><Plus size={15}/>添加食物</button>
      <label><span>饮食备注</span><textarea maxLength={1500} value={record.notes} onChange={e=>setRecord({...record,notes:e.target.value})}/></label><p className="fine-print">缺份量或成分时保留未知，不计为零。饮食库条目按保存的每份营养计算。</p></>}
    {record.kind==='measurement'&&<div className="field-grid"><label><span>测量项目</span><select value={record.metric} onChange={e=>setRecord({...record,metric:e.target.value as typeof record.metric})}>{Object.entries(measurementLabels).map(([key,label])=><option key={key} value={key}>{label}</option>)}</select></label>
      <label><span>测量数值</span><input type="number" required min="0.01" max={record.metric==='body_fat_percent'?100:record.metric==='height_cm'?300:1000} step="any" value={record.value||''} onChange={e=>setRecord({...record,value:Number(e.target.value)})}/></label>
      <label><span>测量方式</span><input maxLength={300} value={record.method} onChange={e=>setRecord({...record,method:e.target.value})} placeholder="例如：起床后空腹称量"/></label><label className="personal-check"><input type="checkbox" checked={record.estimated} onChange={e=>setRecord({...record,estimated:e.target.checked})}/><span>这是估计值</span></label></div>}
    {record.kind==='body_status'&&<><label><span>状况类型</span><select value={record.category} onChange={e=>setRecord({...record,category:e.target.value as typeof record.category})}>{Object.entries(bodyLabels).map(([key,label])=><option key={key} value={key}>{label}</option>)}</select></label>
      <label><span>本人描述或提供的记录</span><textarea required rows={3} maxLength={1500} value={record.content} onChange={e=>setRecord({...record,content:e.target.value})}/></label>
      <div className="field-grid"><label><span>适用至，可留空</span><input type="date" min={record.event_date} value={record.valid_until||''} onInput={e=>setRecord({...record,valid_until:e.currentTarget.value||null})} onChange={e=>setRecord({...record,valid_until:e.target.value||null})}/></label><label><span>资料来源</span><input maxLength={300} value={record.source_description} onChange={e=>setRecord({...record,source_description:e.target.value})}/></label></div>
      <label className="personal-check"><input type="checkbox" checked={record.resolved} onChange={e=>setRecord({...record,resolved:e.target.checked})}/><span>本人确认该状况已解除</span></label><p className="fine-print">保存的是你提供的描述，不代表系统已作专业核实。</p></>}
    <label className="personal-check personal-sharing"><input type="checkbox" checked={record.use_for_planning} onChange={e=>setRecord({...record,use_for_planning:e.target.checked})}/><span>允许 Agent 查询并用于后续建议</span></label>
    {initial?<label><span>更正原因，可选</span><input maxLength={500} value={reason} onChange={e=>setReason(e.target.value)}/></label>:!proposal&&<label><span>原始描述，可选</span><textarea maxLength={4000} value={source} onChange={e=>setSource(e.target.value)}/></label>}
    </fieldset>{action.feedback}<div className="modal-footer"><button type="button" className="button secondary" disabled={action.busy} onClick={onClose}>返回</button><button className="button primary" disabled={action.busy}>{action.busy?'保存中…':proposal?'确认保存':initial?'保存更正':'保存记录'}</button></div></form></Modal>;
}

export function PersonalRecordCard({proposal,onChanged,confirmation}:{proposal:PersonalRecordProposal;onChanged:()=>void|Promise<void>;confirmation?:{busy:boolean;begin:()=>boolean;end:()=>void}}) {
  // 对话卡展示真实候选状态，用户核对字段和授权后才写入事实。
  const [current,setCurrent]=useState(proposal), [review,setReview]=useState(false), action=useAction();
  useEffect(()=>setCurrent(proposal),[proposal]);
  function closeReview(){
    // 关闭核对弹窗时释放对话全局确认锁。
    setReview(false);confirmation?.end();
  }
  return <div className="agent-card personal-proposal"><div className="inline-heading"><strong>{recordLabels[current.record.kind]}记录候选</strong><span className="tag quiet">{current.status==='pending'?'待核对':current.status==='confirmed'?'已确认保存':'已取消'}</span></div><p>{current.record.event_date} · {recordSummary(current.record)}</p>
    <p className="fine-print">{current.status==='confirmed'?'后续更正、使用范围与删除请到“饮食与身体”管理。':'候选未入库，请核对日期、份量和估计值。'}</p>{action.feedback}
    {current.status==='pending'&&<div className="adjustment-actions"><button className="button primary" disabled={action.busy||confirmation?.busy} onClick={()=>{if(!confirmation||confirmation.begin())setReview(true);}}>核对并保存</button><button className="text-button" disabled={action.busy||confirmation?.busy} onClick={()=>void action.act(async()=>{if(confirmation&&!confirmation.begin())return;try{setCurrent(await post(`/personal-record-proposals/${encodeURIComponent(current.id)}/reject`));await onChanged();}finally{confirmation?.end();}})}>取消候选</button></div>}
    {review&&<RecordForm proposal={current} kind={current.record.kind} day={current.record.event_date} onClose={closeReview} onSaved={async result=>{if(result)setCurrent(result);closeReview();await onChanged();}}/>}</div>;
}

function RecordEntry({row,onChanged,onEdit}:{row:PersonalRecord;onChanged:()=>void;onEdit:()=>void}) {
  // 生命周期变更不物理删除，更正时可核对前后的份量、成分与来源快照。
  const action=useAction();
  const [showHistory,setShowHistory]=useState(false);
  const history=useResource<{revisions:Array<{revision:number;reason:string;at:string;before_payload:PersonalRecord;after_payload:PersonalRecord}>}|null>(()=>showHistory?api(`/personal-records/${row.id}/revisions`):Promise.resolve(null),`${row.id}:${row.revision}:${showHistory}`);
  return <article className={`personal-entry ${row.deleted_at?'personal-deleted':''}`}><div className="personal-entry-heading"><span className="personal-entry-date">{row.record.event_date}</span><span className="tag quiet">{recordLabels[row.record.kind]}</span><span className="fine-print">{row.deleted_at?'已删除 · 可恢复':row.record.use_for_planning?'可用于建议':'仅保存'}</span></div><h3>{recordSummary(row.record)}</h3>
    {row.totals&&<p className="personal-macros">{row.totals.known_energy_kcal!=null&&<span>已知热量 <strong>{amount(row.totals.known_energy_kcal)} kcal</strong></span>}{Object.entries(macroLabels).map(([key,label])=>{const total=row.totals![key as keyof typeof macroLabels];return <span key={key}>{label} <strong>{amount(total.known_grams)}{total.known_grams!=null?' g':''}</strong>{!total.complete&&' · 未完整'}</span>;})}</p>}
    {row.record.kind==='body_status'&&<p className="fine-print">{row.record.resolved?'已解除':row.record.valid_until?`适用至 ${row.record.valid_until}`:'未指定结束日期'} · {row.record.source_description||'本人自述'}</p>}
    <details><summary>来源与更正历史</summary><blockquote className="personal-source">{row.source_text||'本人手工录入'}{row.record.kind==='measurement'&&row.record.method&&` · ${row.record.method}`}</blockquote>{row.record.kind==='meal'&&row.record.items.map((item,index)=><p className="fine-print" key={index}>{item.name} · {item.nutrition_source||'成分来源未填'} · {item.estimated?'含估计':'本人填写为非估计'}{item.food_ref&&<> · {item.food_ref.version} · <a href={`https://fdc.nal.usda.gov/food-details/${encodeURIComponent(item.food_ref.id)}/nutrients`} target="_blank" rel="noreferrer">FDC {item.food_ref.id}</a></>}</p>)}
      <button className="text-button" onClick={()=>setShowHistory(!showHistory)}>{showHistory?'收起修订':'加载修订历史'}</button><ErrorBox error={history.error}/>{showHistory&&!history.data&&!history.error&&<Loading/>}{history.data?.revisions.map(event=><div className="personal-revision" key={event.revision}><strong>{event.reason==='delete'?'删除':event.reason==='restore'?'恢复':event.reason||'更正'}</strong><p>{event.before_payload.record.event_date} {recordSummary(event.before_payload.record)} → {event.after_payload.record.event_date} {recordSummary(event.after_payload.record)}</p><p className="fine-print">使用范围：{event.before_payload.record.use_for_planning?'可用于建议':'仅保存'} → {event.after_payload.record.use_for_planning?'可用于建议':'仅保存'}</p>
        {event.before_payload.record.kind==='meal'&&<details><summary>核对这次成分与来源</summary>{[{label:'更正前',payload:event.before_payload},{label:'更正后',payload:event.after_payload}].map(({label,payload})=>payload.record.kind==='meal'&&<div key={label}><strong>{label}</strong>{payload.record.items.map((item,index)=><div className="fine-print" key={index}><p>{item.name} · {item.grams==null?item.portion_description||'克数未知':`${item.grams}g`} · {item.estimated?'含估计':'本人填写为非估计'}</p><p>{item.library_ref?'每份':'每100克'}：{Object.entries(macroLabels).map(([key,name])=><span key={key}>{name} {(item.per_serving?item.per_serving[key as keyof typeof macroLabels]:item[`${key}_per_100g` as 'protein_per_100g'|'carbs_per_100g'|'fat_per_100g'])??'未知'}g </span>)}</p><p>{item.nutrition_source||'成分来源未填'}{item.food_ref&&` · ${item.food_ref.version} · FDC ${item.food_ref.id}`}</p></div>)}</div>)}</details>}
      </div>)}{history.data&&!history.data.revisions.length&&<p className="muted">尚无修订。</p>}</details>
    {action.feedback}<div className="adjustment-actions">{!row.deleted_at&&<button className="text-button" disabled={action.busy} onClick={onEdit}>更正记录</button>}<button className={`text-button ${row.deleted_at?'':'danger'}`} disabled={action.busy} onClick={()=>void action.act(async()=>{await post(`/personal-records/${row.id}/${row.deleted_at?'restore':'delete'}`,{revision:row.revision});onChanged();})}>{row.deleted_at?'恢复记录':'移至已删除'}</button></div></article>;
}

export default function PersonalRecordsPage({mealsOnly=false}:{mealsOnly?:boolean}={}) {
  // 饮食入口只查询餐食；综合记录保留身体分类。两处编辑同一条记录及其修订版本。
  const [selectedKind,setKind]=useState<RecordKind>('meal'), [period,setPeriod]=useState<AnalyticsPeriod>('month'), [anchor,setAnchor]=useState(today);
  const kind=mealsOnly?'meal':selectedKind;
  const [deleted,setDeleted]=useState(false), [editor,setEditor]=useState<{initial?:PersonalRecord;proposal?:PersonalRecordProposal}|null>(null);
  const [nutritionRefresh,setNutritionRefresh]=useState(0);
  const range=analyticsRange(period,anchor), params=new URLSearchParams({start_date:range.start_date,end_date:range.end_date,kind,include_deleted:String(deleted),limit:'200'}).toString();
  const resource=useResource<PersonalRecordData>(()=>api(`/personal-records?${params}`),params);
  const data=resource.data;
  function reload(){
    // 清空旧统计，刷新只展示服务端保存成功后的实际数据。
    resource.setData(null);resource.reload();
    setNutritionRefresh(previous=>previous+1);
  }
  function changeKind(next:RecordKind){
    // 切换类型时不短暂显示另一类敏感记录。
    if(next!==kind){resource.setData(null);setKind(next);}
  }
  function changeDay(next:string){
    // 月/年视图内点另一日仍是同一查询，不能清空后等一个不会重发的请求。
    const nextRange=analyticsRange(period,next);
    if(nextRange.start_date!==range.start_date||nextRange.end_date!==range.end_date)resource.setData(null);
    setAnchor(next);
  }
  return <div className="personal-records"><SectionHead eyebrow={mealsOnly?undefined:'YOUR DAILY RECORD'} title={mealsOnly?'饮食记录':'饮食与身体'} subtitle={mealsOnly?undefined:'把每天的变化留下来，让建议有据可依。'}><button className="button primary" onClick={()=>setEditor({})}><Plus size={16}/>{mealsOnly?'记一餐':'新增记录'}</button></SectionHead>
    <div className="personal-toolbar">{!mealsOnly&&<div className="segmented" role="group" aria-label="记录类型">{Object.entries(recordLabels).map(([key,label])=><button key={key} aria-pressed={kind===key} className={kind===key?'active':''} onClick={()=>changeKind(key as RecordKind)}>{label}</button>)}</div>}<label className="personal-check"><input type="checkbox" checked={deleted} onChange={e=>{resource.setData(null);setDeleted(e.target.checked);}}/><span>包含已删除</span></label></div>
    <div className="personal-period"><label><span>查看范围</span><select value={period} onChange={e=>{resource.setData(null);setPeriod(e.target.value as AnalyticsPeriod);}}><option value="day">日</option><option value="week">周</option><option value="month">月</option><option value="year">年</option></select></label><button className="icon-button" aria-label="上一时段" onClick={()=>changeDay(shiftAnalyticsDate(period,anchor,-1))}><ArrowLeft size={16}/></button><label><span>查看日期</span><input type="date" required value={anchor} onInput={e=>{if(e.currentTarget.value)changeDay(e.currentTarget.value);}} onChange={e=>{if(e.target.value)changeDay(e.target.value);}}/></label><button className="icon-button" aria-label="下一时段" onClick={()=>changeDay(shiftAnalyticsDate(period,anchor,1))}><ArrowRight size={16}/></button></div>
    <p className="muted">{range.start_date} 至 {range.end_date}{data&&` · ${data.total} 条记录`}</p>
    {kind==='body_status'&&<p className="personal-privacy">身体状况默认仅保存。勾选允许后，Agent 才能查询并用于建议；已解除、未来或过期的状况不会作为当前限制。</p>}
    {!mealsOnly&&kind==='meal'&&<NutritionPlanner day={anchor} refreshKey={nutritionRefresh} onSelectDay={changeDay}/>}
    {!mealsOnly&&kind==='meal'&&<PersonalIntakes day={anchor} refreshKey={nutritionRefresh} onProposal={proposal=>setEditor({proposal})}/>}
    <ErrorBox error={resource.error}/>{resource.error&&<button className="text-button" onClick={reload}>重新加载</button>}{!data&&!resource.error&&<Loading/>}
    {data&&kind==='meal'&&<div className="personal-nutrition-summary">{Object.entries(macroLabels).map(([key,label])=>{const total=data.nutrition[key as keyof typeof macroLabels];return <div key={key}><span>{label} · 已知摄入</span><strong>{amount(total.known_grams)}<small>{total.known_grams==null?'':' g'}</small></strong><span>{total.recorded_meals_complete?'已记餐成分完整':'记录或成分待补充'}</span></div>;})}<p>统计 {data.recorded_meals} 餐；缺餐和未知成分未按零计，不能据此认定全天摄入完整。</p></div>}
    {data?.records.map(row=><RecordEntry key={`${row.id}:${row.revision}`} row={row} onChanged={reload} onEdit={()=>setEditor({initial:row})}/>)}{data&&!data.total&&<div className="personal-empty"><p>这段时间还没有{recordLabels[kind]}记录。</p><button className="button secondary" onClick={()=>setEditor({})}>记下第一条</button></div>}
    {data?.truncated&&<p className="muted">已展示最近 200 条；统计覆盖完整窗口，请缩小日期范围查看其余明细。</p>}
    {editor&&<RecordForm initial={editor.initial} proposal={editor.proposal} kind={kind} day={anchor} onClose={()=>setEditor(null)} onSaved={()=>{setEditor(null);reload();}}/>}</div>;
}
