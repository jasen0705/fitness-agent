import {useEffect,useState} from 'react';
import {api,post} from './api';
import {Modal,useAction} from './ui';
import {weightBasisLabels} from './NextTraining';

interface SuggestedExercise {name:string;variant:string;equipment:string;sets:number|null;reps:number|null;weight_kg:number|null;weight_basis:string|null;duration_seconds:number|null;rest_seconds:number|null;rationale:string}
export interface PersonalTrainingProposal {id:string;status:string;adoption_ready:boolean;plan?:{title:string;items:SuggestedExercise[]};source_quote?:string;reason?:string;fallback?:string;notice?:string;sheet_id?:string;plan_id?:string}
const states:Record<string,string>={pending:'待本人核对',confirmed:'已采用为个人草稿',superseded:'已被新候选替换',expired:'依据已变化',rejected:'已取消',unavailable:'来源不可用'};

export function PersonalTrainingCard({value,onChanged,onSheet,confirmation}:{value:PersonalTrainingProposal;onChanged:()=>void|Promise<void>;onSheet:(id:string)=>void;confirmation?:{busy:boolean;begin:()=>boolean;end:()=>void}}){
  // 对话只给候选；共用确认锁，服务端重验后才展示个人方案与草稿回执。
  const [current,setCurrent]=useState(value),[dialog,setDialog]=useState(''),[reviewed,setReviewed]=useState<PersonalTrainingProposal|null>(null),action=useAction();
  useEffect(()=>setCurrent(value),[value]);
  const locked=action.busy||!!confirmation?.busy;
  function close(){
    // 失败时留在确认窗口，成功或本人关闭才释放写操作锁。
    setDialog('');confirmation?.end();
  }
  async function save(){
    // 采用不提交修改参数、不就绪、不开始；只使用本人正在核对的候选编号。
    if(!reviewed)throw new Error('请先核对候选');
    setCurrent(await post<PersonalTrainingProposal>(`/personal-training/proposals/${encodeURIComponent(reviewed.id)}/${dialog}`));
    close();await onChanged();
  }
  return <section className="agent-card"><div className="inline-heading"><strong>{current.plan?.title||'个人训练建议'}</strong><span className="tag amber">{states[current.status]||current.status}</span></div>
    <p className="muted">{current.notice||'独立个人补充建议，不是博主原计划或实际完成记录。'}</p><p>{current.reason}</p>
    {current.plan?.items.map((item,index)=><article key={index}><strong>{index+1}. {item.name} {item.variant}</strong><p>{item.equipment||'器械待核对'} · {item.sets??'待填'}组 · {item.duration_seconds!=null?`${item.duration_seconds}秒`:item.reps!=null?`${item.reps}次`:'次数/时长待填'} · {item.weight_kg==null?'重量待填':`${item.weight_kg}kg（${weightBasisLabels[item.weight_basis||'']||'口径待核对'}）`} · 休息{item.rest_seconds==null?'待填':`${item.rest_seconds}秒`}</p>{item.rationale&&<p className="fine-print">建议理由：{item.rationale}</p>}</article>)}
    <p className="fine-print">停止/调整条件：{current.fallback||'待核对'}</p>{current.source_quote&&<details><summary>本轮需求原话</summary><blockquote>{current.source_quote}</blockquote></details>}
    {action.feedback}<div className="adjustment-actions">{current.status==='pending'&&current.adoption_ready&&<><button className="button primary" disabled={locked} onClick={()=>{if(!confirmation||confirmation.begin()){setReviewed(current);setDialog('adopt');}}}>核对并采用为个人草稿</button><button className="text-button" disabled={locked} onClick={()=>{if(!confirmation||confirmation.begin()){setReviewed(current);setDialog('reject');}}}>取消候选</button></>}
      {current.status==='confirmed'&&current.sheet_id&&<button className="button secondary" disabled={locked} onClick={()=>onSheet(current.sheet_id!)}>打开训练单补齐与核对</button>}
      <button className="text-button" disabled={locked} onClick={()=>void action.act(async()=>setCurrent(await api<PersonalTrainingProposal>(`/personal-training/proposals/${encodeURIComponent(current.id)}`)))}>刷新状态</button></div>
    {dialog&&<Modal title={dialog==='adopt'?'采用独立个人补充方案':'取消个人训练候选'} onClose={()=>{if(!action.busy)close();}}><strong>{reviewed?.plan?.title}</strong><p>{dialog==='adopt'?'采用会创建个人方案和可编辑训练单草稿，未知值保持空白。它不是原视频安排，不代表已就绪、开始或完成训练。':'取消只影响这张候选，保留现有方案和实际记录。'}</p>{action.feedback}<div className="modal-footer"><button className="button secondary" disabled={action.busy} onClick={close}>返回核对</button><button className="button primary" disabled={action.busy} onClick={()=>void action.act(save)}>{dialog==='adopt'?'确认采用，只创建草稿':'确认取消'}</button></div></Modal>}
  </section>;
}
