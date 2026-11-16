import {useEffect,useState} from 'react';
import {api,post} from './api';
import {Modal,useAction,useResource} from './ui';

type Mode='auto'|'repeat'|'lighter';
type ProgramDay={index:number;date:string|null;template_id:string|null;title:string;status:string;sheet_id?:string;progression_mode:Mode|null};
export interface TrainingProgramView {
  id:string;type?:'proposal'|'program';status:string;adoption_ready?:boolean;title?:string;revision?:number;context_version?:string;
  config?:{title:string;start_date:string;weeks:number;cycle:Array<string|null>;modes:Array<Mode|null>;replaces_program_id?:string|null};
  reason?:string;notice?:string;program?:TrainingProgramView;current?:ProgramDay|null;completed_training_days?:number;finished?:boolean;
  calendar?:ProgramDay[];forecast_end_date?:string|null;page?:{offset:number;limit:number;total:number;has_more:boolean};
  preview?:{templates:Array<{id:string;title:string;missing:string[];missing_count:number}>;calendar:Array<{index:number;date:string;template_id:string|null;mode:Mode|null}>;total_days:number;training_days:number;notice:string;missing_scope?:string};
}
const modes={auto:'届时按规则核对进阶',repeat:'维持后重核',lighter:'减轻后重核'};
const states:Record<string,string>={pending:'待本人核对',confirmed:'已采用的回执',active:'周期有效',paused:'已暂停',cancelled:'已取消',replaced:'已替换',superseded:'候选已替换',expired:'依据已变化',rejected:'候选已拒绝',unavailable:'来源不可用'};

export function TrainingProgramCard({value,onChanged,onSheet,confirmation}:{value:TrainingProgramView;onChanged:()=>void|Promise<void>;onSheet:(id:string)=>void;confirmation?:{busy:boolean;begin:()=>boolean;end:()=>void}}){
  // 复用候选确认锁；周期采用、暂停及实际完成对应均由本人点击，不由对话自动执行。
  const [current,setCurrent]=useState(value),[dialog,setDialog]=useState(''),action=useAction();
  useEffect(()=>setCurrent(value),[value]);
  const program=current.program||(current.type==='program'?current:undefined),preview=current.preview;
  const blocked=action.busy||!!confirmation?.busy;
  function open(name:string){
    // 同时只核对一张候选，避免在确认中切换到另一个写操作。
    if(!confirmation||confirmation.begin())setDialog(name);
  }
  function close(){
    // 请求成功或本人关闭后释放锁；失败留在弹窗，保留所见版本。
    setDialog('');confirmation?.end();
  }
  async function save(path:string,body:unknown={}){
    // 服务器重验原版本，前端不补填未来重量、实际组或就绪状态。
    setCurrent(await post<TrainingProgramView>(path,body));close();await onChanged();
  }
  const details=<><p>{current.config?.title} · 从 {current.config?.start_date} 起 {current.config?.weeks} 周</p>
    {current.config?.replaces_program_id&&<p>替换原周期并从新起始日重新开始，保留旧训练记录。</p>}
    {preview&&<><p>共 {preview.total_days} 个日序，其中 {preview.training_days} 次训练；下方仅前 {preview.calendar.length} 日预览。</p>
      <ol>{preview.calendar.map(day=><li key={day.index}>{day.date} · {day.template_id?preview.templates.find(t=>t.id===day.template_id)?.title||'训练': '休息'} {day.mode&&`· ${modes[day.mode]}`}</li>)}</ol>
      {preview.templates.filter(t=>t.missing_count>0).map(t=><details key={t.id}><summary>{t.title} · 仍缺 {t.missing_count} 项，不能直接开始</summary><ul>{t.missing.map((gap,i)=><li key={i}>{gap}</li>)}</ul></details>)}</>}
    <p>{current.reason}</p><p className="fine-print">{preview?.missing_scope}</p><p className="fine-print">{current.notice||preview?.notice}</p></>;
  return <section className="agent-card" aria-label="多周训练周期"><strong>{program?.title||current.config?.title||'训练周期'} · {states[program?.status||current.status]||current.status}</strong>
    {!program&&details}
    {current.status==='pending'&&<div className="adjustment-actions"><button className="button primary" disabled={blocked||!current.adoption_ready} onClick={()=>open('adopt')}>核对训练周期</button>
      <button className="text-button" disabled={blocked} onClick={()=>open('reject')}>拒绝周期候选</button></div>}
    {program&&<><p>有实际依据的完成次数：{program.completed_training_days}；{program.finished?'本周期已结束':`预计结束：${program.forecast_end_date||'暂停或关闭，暂不预测'}`}</p>
      <p className="fine-print">{program.notice}</p><ol>{program.calendar?.map(day=><li key={day.index}>{day.date||'日期待定'} · {day.title} · {day.status==='completed'?'有实际完成记录':day.status==='elapsed_rest'?'已过休息日':'预计安排'} {day.progression_mode&&`· ${modes[day.progression_mode]}`}</li>)}</ol>
      <button className="text-button" disabled={blocked} onClick={()=>void action.act(async()=>{setCurrent(await api<TrainingProgramView>(`/training-programs/${encodeURIComponent(program.id)}`));await onChanged();})}>刷新当前轮</button>
      {program.status==='active'&&<><button className="button" disabled={blocked||!program.current?.template_id} onClick={()=>void action.act(async()=>{const result=await post<{sheet:{id:string}}>(`/training-programs/${encodeURIComponent(program.id)}/prepare`,{});await onChanged();onSheet(result.sheet.id);})}>准备当前训练草稿</button>
        <button className="text-button" disabled={blocked||!program.current?.template_id} onClick={()=>open('completion')}>对应已导入的实际训练</button><button className="text-button" disabled={blocked} onClick={()=>open('pause')}>暂停周期</button></>}
      {program.status==='paused'&&<button className="button" disabled={blocked} onClick={()=>open('resume')}>恢复周期</button>}
      {['active','paused'].includes(program.status)&&<button className="text-button" disabled={blocked} onClick={()=>open('cancel')}>取消周期</button>}</>}
    {action.feedback}
    {dialog&&<Modal title="核对训练周期" onClose={()=>{if(!action.busy)close();}}>
      {dialog==='adopt'||dialog==='reject'?<>{details}<button className="button primary" disabled={action.busy} onClick={()=>void action.act(()=>save(`/training-program-proposals/${encodeURIComponent(current.id)}/${dialog==='adopt'?'confirm':'reject'}`))}>{dialog==='adopt'?'采用所示周期':'确认拒绝候选'}</button></>:
       program&&dialog==='completion'?<ProgramCompletion program={program} busy={action.busy} submit={body=>action.act(()=>save(`/training-programs/${encodeURIComponent(program.id)}/completion`,body))}/>:
       program&&<><p>{dialog==='pause'?'暂停期间不消耗练休轮次。':dialog==='resume'?'恢复后从当前轮继续，漏练日期顺延。':'取消后原训练和实际记录保留，旧草稿不能继续开始。'}</p><button className="button primary" disabled={action.busy} onClick={()=>void action.act(()=>save(`/training-programs/${encodeURIComponent(program.id)}/control`,{revision:program.revision,action:dialog}))}>确认{dialog==='pause'?'暂停':dialog==='resume'?'恢复':'取消'}</button></>}{action.feedback}
    </Modal>}
  </section>;
}

function ProgramCompletion({program,busy,submit}:{program:TrainingProgramView;busy:boolean;submit:(body:unknown)=>unknown}){
  // 只读取导入分组摘要及其当前哈希，本人确认对应且完成后才提交，来源更正由服务端拦截。
  const sessions=useResource(()=>api<{sessions:Array<{id:string;date:string;title:string}>}>('/training-program-records'));
  const [selected,setSelected]=useState(''),[checked,setChecked]=useState(false);
  const record=useResource(()=>selected?api<{id:string;source_version:string;recorded_sets:number;date:string;title:string}>(`/training-program-records/${encodeURIComponent(selected)}`):Promise.resolve(null),selected);
  return <div><p>当前第 {(program.current?.index??0)+1} 轮：{program.current?.title}。仅存在若干导入组不能证明整次完成。</p>
    <label>最近二十次已导入训练<select value={selected} disabled={busy} onChange={event=>{setSelected(event.target.value);setChecked(false);}}><option value="">请选择并核对原始记录</option>{sessions.data?.sessions.map(row=><option value={row.id} key={row.id}>{row.date} · {row.title}</option>)}</select></label>
    {(sessions.error||record.error)&&<p role="alert">{sessions.error||record.error}</p>}
    {record.data?.id===selected&&<><p>{record.data.date} · {record.data.title} · 共 {record.data.recorded_sets} 个导入实际组</p><label><input type="checkbox" checked={checked} disabled={busy} onChange={event=>setChecked(event.target.checked)}/>我已核对这次实际训练对应当前轮，并声明本轮已完成</label></>}
    <button className="button primary" disabled={busy||!checked||!selected||record.data?.id!==selected||!!record.error} onClick={()=>{if(record.data?.id===selected&&checked)submit({revision:program.revision,index:program.current?.index,context_version:program.context_version,external_session_id:selected,source_version:record.data.source_version,complete:true});}}>确认完成对应</button>
  </div>;
}
