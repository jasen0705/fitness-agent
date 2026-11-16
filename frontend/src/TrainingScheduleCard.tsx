import {useEffect,useState} from 'react';
import {post} from './api';
import {dayLabels} from './nutrition';
import type {NutritionDayType} from './nutrition';
import {Modal,useAction} from './ui';
import {AdjustmentValue} from './AdjustmentValue';
import type {TrainingDiff} from './types';

type DayTarget={day_type:NutritionDayType;target:{protein:number;carbs:number;fat:number;macro_energy_kcal:number}};
export interface ScheduleProposal {
  id:string;sheet_id:string;status:'pending'|'confirmed'|'rejected'|'superseded'|'expired';adoption_ready:boolean;
  from_date:string|null;target_date:string;swap_nutrition:boolean;source_quote:string;reason:string;
  preview:{title:string;notice:string;nutrition_changes:Array<{date:string;before:DayTarget;after:DayTarget}>;
    training_update?:{id:string;diff:TrainingDiff[];reason:string;fallback:string;missing:string[]}};
}

export function TrainingScheduleCard({proposal,onChanged,onSheet,confirmation}:{proposal:ScheduleProposal;onChanged:()=>void|Promise<void>;onSheet:(id:string)=>void;confirmation?:{busy:boolean;begin:()=>boolean;end:()=>void}}){
  // 展示服务端的参数、日期及饮食完整预览，一次采用；弹窗不额外提交参数。
  const [current,setCurrent]=useState(proposal),[open,setOpen]=useState(false),action=useAction();
  useEffect(()=>setCurrent(proposal),[proposal]);
  const labels={pending:'待核对',confirmed:'已采用的历史变更',rejected:'已取消',superseded:'已被新候选替代',expired:'依据已变化'};
  function close(){
    // 采用或关闭后释放共享确认锁，避免与其他候选核对窗口冲突。
    setOpen(false);confirmation?.end();
  }
  const preview=<><p>{current.from_date||'尚未排期'} → {current.target_date}</p>
    {current.preview.training_update&&<section aria-label="一起采用的训练参数"><strong>训练参数调整</strong><p>{current.preview.training_update.reason}</p>
      <div className="adjustment-diff">{current.preview.training_update.diff.map((change,index)=><div className="adjustment-row" key={index}><strong>{change.name} · {change.label}</strong>
        <div className="adjustment-values"><div><small>采用前</small><AdjustmentValue value={change.before} field={change.field}/></div><span aria-hidden="true">→</span><div><small>采用后</small><AdjustmentValue value={change.after} field={change.field}/></div></div></div>)}</div>
      {current.preview.training_update.fallback&&<p className="adjustment-fallback"><strong>退阶条件</strong>{current.preview.training_update.fallback}</p>}
      {!!current.preview.training_update.missing.length&&<details><summary>采用后仍需补齐 {current.preview.training_update.missing.length} 项</summary><ul>{current.preview.training_update.missing.map((value,index)=><li key={index}>{value}</li>)}</ul></details>}
    </section>}
    {current.preview.nutrition_changes.map(change=><div key={change.date}><strong>{change.date} · {dayLabels[change.before.day_type]} → {dayLabels[change.after.day_type]}</strong>
      <p>蛋白质 {change.before.target.protein} → {change.after.target.protein} g；碳水 {change.before.target.carbs} → {change.after.target.carbs} g；脂肪 {change.before.target.fat} → {change.after.target.fat} g</p></div>)}
    <p>{current.reason}</p><p className="fine-print">{current.preview.notice} {current.swap_nutrition?'两天饮食目标与训练日期一起采用；不改变吃过的餐。':'饮食目标不会改变。'}</p></>;
  return <div className="agent-card"><strong>{current.preview.title} · {labels[current.status]}</strong>{preview}
    {current.status==='pending'&&<div className="adjustment-actions"><button className="button primary" disabled={action.busy||confirmation?.busy||!current.adoption_ready} onClick={()=>{if(!confirmation||confirmation.begin())setOpen(true);}}>核对排期变更</button>
      <button className="text-button" disabled={action.busy||confirmation?.busy} onClick={()=>void action.act(async()=>{if(confirmation&&!confirmation.begin())return;try{setCurrent(await post<ScheduleProposal>(`/training-schedule-proposals/${encodeURIComponent(current.id)}/reject`,{}));await onChanged();}finally{confirmation?.end();}})}>取消候选</button></div>}
    <button className="text-button" onClick={()=>onSheet(current.sheet_id)}>查看训练单</button>{action.feedback}
    {open&&<Modal title="核对训练排期" onClose={()=>{if(!action.busy)close();}}>{preview}<p>原话：{current.source_quote}</p>{action.feedback}
      <button className="button primary" disabled={action.busy||!current.adoption_ready} onClick={()=>void action.act(async()=>{setCurrent(await post<ScheduleProposal>(`/training-schedule-proposals/${encodeURIComponent(current.id)}/confirm`,{}));close();await onChanged();})}>{current.swap_nutrition?'一起采用训练与饮食变更':current.preview.training_update?'一起采用参数与日期':'采用训练日期'}</button></Modal>}
  </div>;
}
