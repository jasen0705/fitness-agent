import { useState } from 'react';
import { ArrowDown, ArrowUp, Check, Play, Save } from 'lucide-react';
import { api, post, put } from './api';
import type { Plan, Session, Sheet, SheetRow } from './types';
import { ErrorBox, Loading, id, useAction, useResource } from './ui';
import SetTargetsEditor from './SetTargetsEditor';
import {NextTrainingPanel} from './NextTraining';

const origins: Record<string,string> = { planned: '原计划', last_actual: '上次实际', user: '本人填写', suggested:'建议已采用', missing: '待填写' };
export function SheetPage({ sheetId, onSession }: {sheetId:string;onSession:(id:string)=>void}) {
  // 加载持久化训练单，可离开页面后继续准备。
  const resource = useResource<Sheet>(() => api(`/sheets/${sheetId}`),sheetId);
  return <><ErrorBox error={resource.error}/>{resource.data ? <SheetEditor key={`${resource.data.id}-${resource.data.revision}`} initial={resource.data} onSession={onSession}/> : <Loading/>}</>;
}

export function PreparePlan({plan,onSession,initialChoices={}}:{plan:Plan;onSession:(id:string)=>void;initialChoices?:Record<string,string>}) {
  // 进入准备入口只创建草稿；确认就绪和开始是两个独立按钮。
  const [key] = useState(id);
  const resource = useResource<Sheet>(async() => {
    // 方案页已选的平替带入草稿，不在打开页面时开始训练。
    const sheet=await post<Sheet>('/sheets',{plan_id:plan.id,request_id:key});
    if(!Object.keys(initialChoices).length||sheet.revision!==1)return sheet;
    return put<Sheet>(`/sheets/${sheet.id}`,{revision:sheet.revision,order:sheet.order,choices:{...sheet.choices,...initialChoices},setup:sheet.setup.map(({sources:_sources,...row})=>({...row,set_targets:row.set_targets?.map(({sources:_targetSources,...target})=>target)||[]}))});
  },plan.id);
  return <><ErrorBox error={resource.error}/>{resource.data ? <SheetEditor initial={resource.data} onSession={onSession}/> : !resource.error && <Loading/>}</>;
}

export function SheetEditor({initial,onSession}:{initial:Sheet;onSession:(id:string)=>void}) {
  // 本次动作、平替及逐组参数都在训练前编辑，任何更改需重新确认就绪。
  const [sheet,setSheet] = useState(initial), [dirty,setDirty] = useState(false), [issues,setIssues] = useState(initial.missing);
  const action = useAction();
  const locked = sheet.status === 'active' || sheet.status === 'completed';
  const change = (patch:Partial<Sheet>) => {
    // 只变更本地草稿，保存后由服务端判断来源与校验版本。
    setSheet(current=>({...current,...patch,status:'draft'})); setDirty(true);
  };
  const update = (itemId:string,patch:Partial<SheetRow>) => {
    // 将编辑字段即时标为本人填写，服务端保存时重新计算可信来源。
    change({setup:sheet.setup.map(row=>row.item_id===itemId?{...row,...patch,sources:{...row.sources,...Object.fromEntries(Object.keys(patch).map(key=>[key,'user']))}}:row)});
  };
  const persist = async () => {
    // 保存时去掉来源显示字段，防止客户端标记冒充原视频依据。
    const setup = sheet.setup.map(({sources: _sources,...row})=>({...row,set_targets:row.set_targets?.map(target=>({kind:target.kind,weight_kg:target.weight_kg,reps:target.reps??null,drop_parent:target.drop_parent??null}))||[]}));
    const saved = await put<Sheet>(`/sheets/${sheet.id}`,{revision:sheet.revision,choices:sheet.choices,order:sheet.order,excluded:sheet.excluded||[],dissolved_group_ids:sheet.dissolved_group_ids||[],setup});
    setSheet(saved);setDirty(false);setIssues(saved.missing);return saved;
  };
  const move = (index:number,offset:number) => {
    // 调整的是训练单中的环节顺序，不回写方案。
    const order=[...sheet.order];[order[index],order[index+offset]]=[order[index+offset],order[index]];change({order});
  };
  return <section className="sheet-editor"><div className="inline-heading"><h2>{sheet.title}</h2><span className="tag lime">{{draft:'草稿',ready:'就绪',active:'进行中',completed:'已完成'}[sheet.status]}{dirty?' · 未保存':''}</span></div>
    <p className="muted">先把这次训练准备好。徒手重量填 0；次数 / RM 目标保留原文，逐组勾选还需填写数字次数。</p>
    {!locked&&<NextTrainingPanel sheetId={sheet.id} disabled={dirty||action.busy} onApplied={saved=>{setSheet(saved);setDirty(false);setIssues(saved.missing);}}/>}
    <fieldset disabled={locked||action.busy}>{!!sheet.plan.combinations?.length&&<details className="training-cues"><summary>本次组合安排</summary><p className="muted">只略过组合中的部分动作时，需明确解除组合。</p>{sheet.plan.combinations.map(group=><label className="sheet-skip" key={group.id}><input type="checkbox" checked={sheet.dissolved_group_ids?.includes(group.id)||false} onChange={e=>change({dissolved_group_ids:e.target.checked?[...(sheet.dissolved_group_ids||[]),group.id]:(sheet.dissolved_group_ids||[]).filter(value=>value!==group.id)})}/>解除 {group.title}</label>)}</details>}{sheet.order.map((slot,index)=>{
      const options=sheet.plan.items.filter(i=>i.id===slot||i.alternative_to===slot), item=options.find(i=>i.id===sheet.choices[slot])||options[0];
      const row=sheet.setup.find(r=>r.item_id===item.id)!;
      const omitted=sheet.excluded?.includes(slot)||false;
      return <section className="setup-item" key={slot}><div className="setup-heading"><span className="index">{index+1}</span><h3>{item.name} {item.variant}</h3><button type="button" className="icon-button" aria-label={`上移${item.name}`} disabled={index===0} onClick={()=>move(index,-1)}><ArrowUp size={16}/></button><button type="button" className="icon-button" aria-label={`下移${item.name}`} disabled={index===sheet.order.length-1} onClick={()=>move(index,1)}><ArrowDown size={16}/></button></div>
      <label className="sheet-skip"><input type="checkbox" aria-label={`${item.name}本次略过`} checked={omitted} onChange={e=>change({excluded:e.target.checked?[...(sheet.excluded||[]),slot]:(sheet.excluded||[]).filter(value=>value!==slot)})}/>本次略过{omitted?' · 参数保留，开始时不执行':''}</label>
      {!omitted&&<>{options.length>1&&<label><span>本次动作 / 平替</span><select aria-label={`${item.name}选择平替`} value={item.id} onChange={e=>change({choices:{...sheet.choices,[slot]:e.target.value}})}>{options.map(option=><option key={option.id} value={option.id}>{option.name} {option.variant}</option>)}</select></label>}
      <div className="field-grid setup-fields">{([['weight_kg','正式重量 kg',0,1000],['sets','正式组数',1,100],['reps','默认完成次数',1,10000],['rest_seconds','组间休息 秒（可选）',0,3600]] as const).map(([field,label,min,max])=><label key={field}><span>{field==='sets'&&row.set_targets?.length?'本次总组数':label} · {origins[row.sources?.[field]||'missing']}</span><input aria-label={`${item.name}${label}`} type="number" min={min} max={max} step={field==='weight_kg'?0.25:1} disabled={!!row.set_targets?.length&&(field==='weight_kg'||field==='sets')} value={row[field]??''} placeholder="待填写" onChange={e=>update(item.id,{[field]:e.target.value===''?null:Number(e.target.value)})}/></label>)}
      <label><span>每组次数 / RM · {origins[row.sources?.prescription||'missing']}</span><input aria-label={`${item.name}每组次数 / RM`} value={row.prescription||''} maxLength={200} onChange={e=>update(item.id,{prescription:e.target.value})}/></label></div>
      <SetTargetsEditor key={item.id} row={row} name={item.name} disabled={locked||action.busy} onChange={patch=>update(item.id,patch)}/>
      <details className="training-cues"><summary>训练要点与计时动作</summary><label><span>提醒自己的要点</span><input value={row.cue_notes} maxLength={2000} onChange={e=>update(item.id,{cue_notes:e.target.value})}/></label><label><span>计时动作每组秒数</span><input type="number" min="1" max="86400" value={row.duration_seconds??''} onChange={e=>update(item.id,{duration_seconds:e.target.value?Number(e.target.value):null})}/></label>{item.cues.map((cue,i)=><p key={i}>{cue.value}</p>)}</details></>}</section>;
    })}</fieldset>
    <p className="estimate">预估约 {Math.ceil(sheet.estimated_seconds/60)} 分钟{dirty?'（保存后更新）':''}<small>{sheet.estimate_note}</small></p>
    {!!issues.length&&<div className="notice neutral"><div><strong>就绪前需要补齐</strong><ul>{issues.map((issue,i)=><li key={i}>{issue}</li>)}</ul></div></div>}{action.feedback}
    <div className="sheet-buttons">{!locked&&<><button className="button secondary" disabled={action.busy||!dirty} onClick={()=>void action.act(async()=>{await persist();})}><Save size={16}/>保存草稿</button><button className="button secondary" disabled={action.busy||sheet.status==='ready'} onClick={()=>void action.act(async()=>{const current=dirty?await persist():sheet;if(current.missing.length){setIssues(current.missing);return;}const ready=await post<Sheet>(`/sheets/${sheet.id}/ready`,{revision:current.revision});setSheet(ready);setIssues([]);})}><Check size={16}/>确认就绪</button><button className="button primary" disabled={action.busy||dirty||sheet.status!=='ready'} onClick={()=>void action.act(async()=>{const session=await post<Session>(`/sheets/${sheet.id}/start`,{revision:sheet.revision});onSession(session.id);})}><Play size={16}/>确认开始</button></>}{locked&&sheet.session_id&&<button className="button primary" onClick={()=>onSession(sheet.session_id!)}>打开训练记录</button>}</div>
  </section>;
}
