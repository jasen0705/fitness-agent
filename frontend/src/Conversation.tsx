import Markdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import {ChatRecordReceipt} from './ChatRecordReceipt';
import {useEffect,useRef,useState} from 'react';
import type {ClipboardEvent} from 'react';
import {ArrowUp,ArrowUpRight,ChevronDown,PanelRight,Plus,X} from 'lucide-react';
import {api,draftKey,post,streamTurn} from './api';
import type {ChatCard,ChatTurn,Proposal,Replacement,Sheet} from './types';
import {date,ErrorBox,EvidenceView,id,Modal,useAction,useResource,VideoModal} from './ui';
import type {Clip} from './ui';
import {SheetPage} from './Sheets';
import {ReferenceDetailView,ReferenceModal} from './ReferenceLibrary';
import {MemoryCard} from './Memories';
import {PersonalRecordCard} from './PersonalRecords';
import {NutritionPlanCard} from './NutritionPlanner';
import {TrainingScheduleCard} from './TrainingScheduleCard';
import {TrainingProgramCard} from './TrainingProgram';
import {PersonalTrainingCard} from './PersonalTraining';
import {AdjustmentValue} from './AdjustmentValue';
import {LongitudinalCard} from './LongitudinalCard';
import {RetrievalEvidence} from './RetrievalEvidence';
import {NextTrainingSummary,weightBasisLabels} from './NextTraining';
import {HandoffText} from './XunjiBridge';
import RunInspector from './RunInspector';
import DemoTasks from './DemoTasks';
import {ChatAttachmentView,ChatUploadPreview,chatFileAccept,maxChatImages,validateChatFiles} from './ChatAttachments';
import type {AttachmentQuote,ChatAttachment} from './ChatAttachments';

type ConfirmationCallback = () => void | Promise<void>;
interface ConfirmationControl { busy: boolean; begin: () => boolean; end: () => void }

function ProcessSteps({steps}:{steps:ChatTurn['steps']}) {
  // 只展示服务端公开的查询、协作及阶段摘要，不展示模型内部推理。
  const names:Record<string,string>={coordinator:'主 Agent',knowledge:'资料子 Agent',history:'历史子 Agent',training:'训练子 Agent',nutrition:'饮食子 Agent',body:'身体状态子 Agent'};
  return <ol className="chat-process-steps">{steps.map((step,index)=><li key={index}><strong>{names[step.agent||'']||step.agent||'助手'}</strong><span>{step.text}</span></li>)}</ol>;
}

function ProcessPanel({turn}:{turn:ChatTurn}) {
  // 收起时保留三行真实过程并跟随最新步骤；向上阅读时保留用户位置，展开可查看完整记录。
  const [expanded,setExpanded]=useState(false),preview=useRef<HTMLDivElement>(null),follow=useRef(true);
  const latest=turn.steps.at(-1),revision=`${turn.steps.length}:${latest?.text||''}:${turn.status}`;
  useEffect(()=>{if(!expanded&&follow.current&&preview.current)preview.current.scrollTop=preview.current.scrollHeight;},[revision,expanded]);
  const status=turn.status==='running'?'正在处理':turn.status==='failed'?'处理中断':'已完成';
  return <section className={`chat-process ${expanded?'expanded':''}`} aria-label="处理过程"><header><span><i className={turn.status==='running'?'active':''}/><strong>处理过程</strong></span><small role="status">{status}{turn.steps.length>0&&` · ${turn.steps.length} 步`}</small></header>
    <div ref={preview} className="chat-process-preview" hidden={expanded} tabIndex={turn.steps.length?0:-1} aria-label="最近三行处理过程，可滚动查看" onScroll={e=>{const box=e.currentTarget;follow.current=box.scrollHeight-box.scrollTop-box.clientHeight<6;}}>{turn.steps.length?<ProcessSteps steps={turn.steps}/>:<p className="chat-process-empty">{turn.status==='running'?'已收到问题，等待处理…':'暂无过程记录'}</p>}</div>
    <details onToggle={e=>setExpanded(e.currentTarget.open)}><summary aria-expanded={expanded}><span>{expanded?'收起完整过程':'展开完整过程'}</span><ChevronDown size={14}/></summary>{turn.steps.length?<ProcessSteps steps={turn.steps}/>:<p className="chat-process-empty">暂无过程记录</p>}</details>
  </section>;
}

function AnswerText({text}:{text:string}) {
  // 流式正文与最终回答复用同一 Markdown 渲染规则，隐藏 HTML 和远程图片。
  return <div className="agent-answer"><Markdown remarkPlugins={[remarkGfm]} skipHtml components={{img:()=>null,table:({children})=><div className="chat-record-table" role="region" aria-label="回答表格，可横向滚动" tabIndex={0}><table>{children}</table></div>,a:({children,href})=><a href={href} target="_blank" rel="noopener noreferrer">{children}</a>}}>{text}</Markdown></div>;
}

function SftReplyPreview({turnId}:{turnId:string}) {
  // 按需显示微调版文字，正式答复和记录回执仍在原处。
  const action=useAction();
  const [answer,setAnswer]=useState('');
  if(answer)return <details className="chat-record-details" open>
    <summary>SFT 试用回复 · 表达对照</summary>
    <p className="muted">保存、修改和删除结果以上方正式回执为准。</p>
    <AnswerText text={answer}/>
  </details>;
  return <div aria-busy={action.busy}>
    <button className="text-button message-run" disabled={action.busy} onClick={()=>void action.act(async()=>{
      const result=await post<{text:string}>(`/chat/${encodeURIComponent(turnId)}/sft-preview`);
      setAnswer(result.text);
    })}>{action.busy?'正在生成试用回复…':'试用 SFT 回复'}</button>
    {action.feedback}
  </div>;
}

export function TrainingHistoryTable({performances,onSession,inSession}:{performances:NonNullable<ChatCard['performances']>;onSession:(id:string)=>void;inSession:boolean}) {
  // 直接展示实际组及逐组重量口径；不以共同口径反填缺项，原始来源按需展开。
  return <section className="chat-training-records" aria-label="训练记录">
    <div className="chat-record-table" role="region" aria-label="训练记录表，可横向滚动" tabIndex={0}>
      <table><caption>训练记录</caption>
        <thead><tr><th scope="col">日期</th><th scope="col">动作</th><th scope="col">组次</th><th scope="col">重量</th><th scope="col">重量口径</th><th scope="col">次数 / 时长</th><th scope="col">组别</th></tr></thead>
        <tbody>{performances.flatMap((value,index)=>value.sets.map((row,rowIndex)=><tr key={`${index}:${row.id||rowIndex}`}>
          <td>{date(value.date)}</td>
          <th scope="row">{value.name}{value.variant&&` · ${value.variant}`}{value.equipment&&<small>{value.equipment}</small>}</th>
          <td>{row.set_index}</td><td>{row.weight_kg==null?'未记录':`${row.weight_kg} kg`}</td>
          <td>{row.weight_basis?weightBasisLabels[row.weight_basis]||'未记录':'未记录'}</td>
          <td>{row.reps!=null?`${row.reps} 次`:row.duration_seconds!=null?`${row.duration_seconds} 秒`:'未记录'}</td>
          <td>{row.kind==='warmup'?'热身':row.kind==='drop'?'递减':row.kind==='working'?'正式':'未注明'}</td>
        </tr>))}</tbody>
      </table>
    </div>
    <details className="chat-record-sources"><summary>查看记录来源</summary>{performances.map((value,index)=><div key={index}>
      <p>{date(value.date)} · {value.name}{value.origin==='external'?` · ${value.source_name||'导入记录'}`:' · 应用内记录'}</p>
      {value.origin==='external'&&value.sets.filter(row=>row.raw_text).map((row,rowIndex)=><details key={row.id||rowIndex}>
        <summary>原始记录 · 第 {row.source_row} 行</summary><pre>{row.raw_text}</pre>
      </details>)}
      {!inSession&&value.origin!=='external'&&<button className="text-button" onClick={()=>onSession(value.session_id)}>查看实际记录</button>}
    </div>)}</details>
  </section>;
}

export function ProposalCard({proposal,onConfirmed,confirmation,onSheet}:{proposal:Proposal;onConfirmed:ConfirmationCallback;confirmation?:ConfirmationControl;onSheet?:(id:string)=>void}) {
  // 确认与权威进度刷新共用对话级锁；实际保存成功后，刷新失败也保留已确认状态。
  const action=useAction(),[done,setDone]=useState(proposal.status==='confirmed'),[rejected,setRejected]=useState(proposal.status==='rejected');
  const isUpdate=proposal.kind==='training_update',payload=proposal.payload||{};
  const adopted=(done||proposal.status==='confirmed')&&proposal.status!=='removed',inactive=proposal.status!=='pending'||adopted||rejected;
  const statusText:Record<string,string>={confirmed:'已采用本次调整',expired:'已失效，请重新读取',superseded:'已被后续调整替代',rejected:'已取消调整',removed:'这条实际记录已删除'};
  const labels:Record<string,string>={record:'记录本组',weight:'调整下一组重量',reps:'调整下一组次数',next:'下一动作',skip:'跳过当前动作',replace:'换用已保存平替'};
  function confirm() {
    // 用同步锁阻止同一渲染周期内确认不同卡片，并等待上层刷新后再解除离开保护。
    void action.act(async()=>{
      if(confirmation&&!confirmation.begin())return;
      try{
        await post(`/proposals/${proposal.id}/confirm`,{revision:proposal.revision});
        setDone(true);
        try{await onConfirmed();}
        catch(error){throw new Error(`已确认，训练进度刷新失败，请重新读取进度。${error instanceof Error?error.message:''}`);}
      }finally{confirmation?.end();}
    });
  }
  function reject() {
    // 取消只是结束候选，确认锁阻止取消与应用或其他记组并发。
    void action.act(async()=>{
      if(confirmation&&!confirmation.begin())return;
      try{await post(`/proposals/${proposal.id}/reject`,{revision:proposal.revision});setRejected(true);await onConfirmed();}
      finally{confirmation?.end();}
    });
  }
  return <div className={`agent-card${isUpdate?' training-adjustment':''}`}><strong>{isUpdate?proposal.title:labels[proposal.kind]||'本次调整'}</strong>{isUpdate?<><p className="muted">{proposal.scope} · {proposal.target==='sheet'?'训练前候选':'只调整未完成部分'}</p><p>{proposal.reason}</p><p className="muted">原方案保留；下次默认重量仍参考实际记录。</p><div className="adjustment-diff">{proposal.diff?.map((change,index)=><div className="adjustment-row" key={index}><strong>{change.name} · {change.label}</strong><div className="adjustment-values"><div><small>{adopted?'采用前':'当前'}</small><AdjustmentValue value={change.before} field={change.field}/></div><span aria-hidden="true">→</span><div><small>{adopted?'采用后':'候选'}</small><AdjustmentValue value={change.after} field={change.field}/></div></div></div>)}</div>{proposal.fallback&&<p className="adjustment-fallback"><strong>退阶条件</strong>{proposal.fallback}</p>}{!!proposal.missing?.length&&<details className="adjustment-missing"><summary>采用后仍需补齐 {proposal.missing.length} 项</summary><ul>{proposal.missing.map((value,index)=><li key={index}>{value}</li>)}</ul></details>}</>:<p>{payload.replacement_name&&`${payload.replacement_name} · ${payload.sets} 组 · `}{payload.set_index?`第 ${payload.set_index} 组 · `:''}{payload.weight_kg!=null?`${payload.weight_kg} kg · `:''}{payload.reps!=null?`${payload.reps} 次`:''}</p>}{action.feedback}<div className="adjustment-actions"><button className="button primary" disabled={action.busy||confirmation?.busy||inactive} onClick={confirm}>{rejected?'已取消调整':done?(isUpdate?'已采用本次调整':'已确认'):statusText[proposal.status]|| (action.busy?'正在确认…':isUpdate?'采用本次调整':`确认${labels[proposal.kind]||'调整'}`)}</button>{isUpdate&&!inactive&&<button className="text-button" disabled={action.busy||confirmation?.busy} onClick={reject}>保留当前安排</button>}{isUpdate&&(done||proposal.status==='confirmed')&&proposal.target==='sheet'&&onSheet&&<button className="button secondary" onClick={()=>onSheet(proposal.target_id!)}>打开调整后的训练单</button>}</div></div>;
}

function ReplacementCard({value,onConfirmed,confirmation}:{value:Replacement;onConfirmed:ConfirmationCallback;confirmation?:ConfirmationControl}) {
  // 平替参数与确认卡继承对话级操作锁，确认后只改变本次训练并保留原动作记录。
  const [weight,setWeight]=useState(value.weight_kg),[reps,setReps]=useState(value.reps),[sets,setSets]=useState(value.sets),[proposal,setProposal]=useState<Proposal|null>(null);
  const action=useAction(),locked=action.busy||!!confirmation?.busy;
  function prepareReplacement() {
    // 生成建议期间也锁住同一对话内的其他确认，建议本身仍不写入实际训练表现。
    void action.act(async()=>{
      if(confirmation&&!confirmation.begin())return;
      try{setProposal(await post<Proposal>(`/sessions/${value.session_id}/replacement`,{revision:value.revision,request_id:id(),replacement_id:value.replacement_id,weight_kg:weight,reps,sets}));}
      finally{confirmation?.end();}
    });
  }
  return <div className="agent-card"><strong>{value.replacement_name}</strong>{!proposal?<><p className="muted">本次正式组；热身和递减安排请留到训练前配置。</p><div className="field-grid"><label><span>重量 kg（徒手填 0）</span><input aria-label="平替重量" type="number" min="0" max="1000" step="0.25" disabled={locked} value={weight??''} onChange={e=>setWeight(e.target.value?Number(e.target.value):null)}/></label><label><span>每组次数</span><input aria-label="平替次数" type="number" min="1" max="10000" disabled={locked} value={reps??''} onChange={e=>setReps(e.target.value?Number(e.target.value):null)}/></label><label><span>本次组数</span><input aria-label="平替组数" type="number" min="1" max="100" disabled={locked} value={sets} onChange={e=>setSets(Number(e.target.value))}/></label></div><button className="button secondary" disabled={locked||weight==null||!reps||!sets} onClick={prepareReplacement}>生成换用建议</button></>:<ProposalCard proposal={proposal} onConfirmed={onConfirmed} confirmation={confirmation}/>} {action.feedback}</div>;
}

function ReplyCard({card,onSheet,onSession,onConfirmed,onRest,onSay,inSession,confirmation,supportingRecords=false}:{card:ChatCard;onSheet:(id:string)=>void;onSession:(id:string)=>void;onConfirmed:ConfirmationCallback;onRest?:(seconds:number)=>void;onSay:(text:string)=>void;inSession:boolean;confirmation?:ConfirmationControl;supportingRecords?:boolean}) {
  // 递归回答与平替卡共享确认锁；外部记录只读核对，训记交付稿可直接复制和下载。
  const referenceOnly=supportingRecords||!!card.response_incomplete;
  const records=!!card.performances?.length&&<TrainingHistoryTable performances={card.performances} onSession={onSession} inSession={inSession}/>;
  const action=useAction(),[clip,setClip]=useState<Clip|null>(null),[referenceId,setReferenceId]=useState<string|null>(null);
  return <div className="agent-reply">{card.type==='record_receipt'&&card.record_receipt?<ChatRecordReceipt value={card.record_receipt} onChanged={onConfirmed}><AnswerText text={card.record_receipt.text}/></ChatRecordReceipt>:card.type==='record_feedback'?<details className="chat-record-details"><summary>查看训练反馈</summary><AnswerText text={card.text}/></details>:card.text&&<AnswerText text={card.text}/>} {card.cards?.filter(child=>child.type!=='evidence').map((child,index)=><ReplyCard key={index} card={child} onSheet={onSheet} onSession={onSession} onConfirmed={onConfirmed} onRest={onRest} onSay={onSay} inSession={inSession} supportingRecords={referenceOnly} confirmation={confirmation}/>)}{card.cards?.some(child=>child.type==='evidence')&&<details className="agent-source-list"><summary>回看已检索依据（{card.cards.filter(child=>child.type==='evidence').length}）</summary>{card.cards.filter(child=>child.type==='evidence').map((child,index)=><div className="agent-evidence" key={index}><EvidenceView evidence={child.evidence} onPlay={setClip}/></div>)}</details>}{card.references&&card.references.length>0&&<details className="agent-reference-list"><summary>查看检索到的参考候选（{card.references.length}）</summary>{card.references.map(item=><button className="agent-card candidate" key={item.id} onClick={()=>setReferenceId(item.id)}><strong>{item.name}</strong><small>{item.equipment_label} · {item.body_part_label} · {item.target_label} · 外部参考</small></button>)}</details>}{card.reference&&<details className="agent-card"><summary>原始动作资料 · {card.reference.name}</summary><ReferenceDetailView item={card.reference}/></details>}{referenceId&&<ReferenceModal id={referenceId} onClose={()=>setReferenceId(null)}/>}{card.evidence&&<div className="agent-evidence"><EvidenceView evidence={card.evidence} onPlay={setClip}/></div>}{clip&&<VideoModal clip={clip} onClose={()=>setClip(null)}/>}{card.type==='plan_confirm'&&<div className="agent-card"><h3>{card.sheet?.title}</h3>{card.sheet?.plan.items.filter(i=>i.role!=='alternative').map(item=>{const row=card.sheet?.setup.find(r=>r.item_id===item.id);return <p key={item.id}>{item.name} · {row?.sets??'待填'} 组 × {row?.reps??row?.prescription??'待填'} · {row?.weight_kg==null?'重量待填写':`${row.weight_kg} kg`}</p>;})}<button className="button primary" onClick={()=>onSheet(card.sheet_id!)}>打开训练单 · 核对并就绪</button><button className="text-button" onClick={()=>void action.act(async()=>{const plan=await post<{id:string}>(`/plans/${card.sheet!.plan_id}/clone`,{});const sheet=await post<Sheet>('/sheets',{plan_id:plan.id,request_id:id()});onSheet(sheet.id);})}>改用我的版本</button></div>}
    {card.plans?.map(plan=><button className="agent-card candidate" key={plan.id} disabled={action.busy} onClick={()=>void action.act(async()=>{const sheet=await post<Sheet>('/sheets',{plan_id:plan.id,request_id:id()});onSheet(sheet.id);})}><strong>{plan.title}</strong><small>{plan.reason}</small></button>)}
    {records&&(referenceOnly?<details className="chat-record-details"><summary>查看已读取的参考记录</summary>{records}</details>:records)}
    {card.proposal&&<ProposalCard proposal={card.proposal} onConfirmed={onConfirmed} confirmation={confirmation} onSheet={onSheet}/>}
    {card.handoff&&<div className="agent-card"><strong>{card.handoff.title}</strong><p className="muted">{card.handoff.native_import_verified?'训记模板格式已核实':'手动录入稿 · 训记原生导入格式尚未核实'}</p>{!!card.handoff.warnings.length&&<ul className="bridge-warnings">{card.handoff.warnings.map((warning,index)=><li key={index}>{warning}</li>)}</ul>}<HandoffText value={card.handoff}/></div>}
    {card.type==='memory'&&card.memory&&<MemoryCard memory={card.memory} onChanged={onConfirmed} confirmation={confirmation}/>}
    {card.type==='personal_record'&&card.personal_record&&<PersonalRecordCard proposal={card.personal_record} onChanged={onConfirmed} confirmation={confirmation}/>}
    {card.type==='nutrition_plan'&&card.nutrition_plan&&<NutritionPlanCard proposal={card.nutrition_plan} onChanged={onConfirmed} confirmation={confirmation}/>}
    {card.type==='training_schedule'&&card.training_schedule&&<TrainingScheduleCard proposal={card.training_schedule} onChanged={onConfirmed} onSheet={onSheet} confirmation={confirmation}/>}
    {card.type==='training_program'&&card.training_program&&<TrainingProgramCard value={card.training_program} onChanged={onConfirmed} onSheet={onSheet} confirmation={confirmation}/>}
    {card.type==='personal_training'&&card.personal_training&&<PersonalTrainingCard value={card.personal_training} onChanged={onConfirmed} onSheet={onSheet} confirmation={confirmation}/>}
    {card.type==='longitudinal_context'&&card.longitudinal_context&&<LongitudinalCard locator={card.longitudinal_context}/>}
    {card.retrieval&&<RetrievalEvidence result={card.retrieval} onRead={onSay}/>}
    {card.next_training&&<NextTrainingSummary report={card.next_training} onOpen={()=>onSheet(card.next_training!.sheet_id)}/>}
    {card.replacement&&<ReplacementCard value={card.replacement} onConfirmed={onConfirmed} confirmation={confirmation}/>}
    {card.sheets?.map(sheet=><button key={sheet.id} className="resume-sheet" onClick={()=>sheet.session_id?onSession(sheet.session_id):onSheet(sheet.id)}>{sheet.title} · {{draft:'草稿',ready:'就绪',active:'进行中',completed:'已完成'}[sheet.status]||sheet.status}</button>)}
    {card.options?.map(option=><button className="button secondary small" key={option.id} onClick={()=>onSay(`这个动作换成${option.name} ${option.variant}`)}>{option.name} {option.variant}</button>)}
    {card.jobs?.map(job=><p key={job.id}>{job.title||'视频分析'} · {job.status} {job.error}</p>)}
    {card.type==='rest'&&card.seconds!=null&&<button className="button secondary" onClick={()=>onRest?.(card.seconds!)}>开始 {card.seconds} 秒休息</button>}
    {card.type==='import'&&<p className="muted">视频分析已移除，请直接描述你的训练问题。</p>}{action.feedback}
  </div>;
}

export function Conversation({sessionId,threadId,onHistoryChange,onSheet,onSession,onConfirmed,onRest,onBusyChange}:{sessionId?:string;threadId?:string;onHistoryChange?:()=>void;onSheet:(id:string)=>void;onSession:(id:string)=>void;onConfirmed:ConfirmationCallback;onRest?:(seconds:number)=>void;onBusyChange?:(busy:boolean)=>void}) {
  // 当前主题订阅服务端真实输出并以历史轮询兜底；确认与异步刷新仍共享原有训练锁。
  const context=sessionId?`session:${sessionId}`:`thread:${threadId||'legacy'}`;
  const history=useResource<ChatTurn[]>(()=>api(`/chat?${sessionId?`session_id=${encodeURIComponent(sessionId)}`:`thread_id=${encodeURIComponent(threadId||'legacy')}`}`),context);
  const [selectedRun,setSelectedRun]=useState<string|null>(null);
  const [attachments,setAttachments]=useState<ChatAttachment[]>([]),[attachmentQuote,setAttachmentQuote]=useState<AttachmentQuote|null>(null);
  const [uploadingFile,setUploadingFile]=useState<File|null>(null);
  const fileInput=useRef<HTMLInputElement>(null),attachmentRequest=useRef('');
  const [updates,setUpdates]=useState<Record<string,ChatTurn>>({}),[connections,setConnections]=useState<Record<string,string>>({});
  const [text,setText]=useState(()=>sessionStorage.getItem(draftKey(context))||''),[showOlder,setShowOlder]=useState(false),[confirmationBusy,setConfirmationBusy]=useState(false);const action=useAction();
  const confirmationLock=useRef(false),mounted=useRef(true),busyCallback=useRef(onBusyChange),sentTurn=useRef<string|null>(null);busyCallback.current=onBusyChange;
  const currentContext=useRef(context),reload=useRef(history.reload),historyChanged=useRef(onHistoryChange);currentContext.current=context;reload.current=history.reload;historyChanged.current=onHistoryChange;
  const turns=(history.data||[]).filter(turn=>sessionId?turn.session_id===sessionId:!turn.session_id&&(turn.thread_id||'legacy')===(threadId||'legacy')).map(turn=>turn.status!=='running'||connections[turn.id]?turn:updates[turn.id]||turn);
  const runningIds=turns.filter(turn=>turn.status==='running').map(turn=>turn.id),runningKey=runningIds.join(','),running=runningIds.length>0;
  const [inspectorVisible,setInspectorVisible]=useState(false);
  useEffect(()=>{setUpdates({});setConnections({});sentTurn.current=null;setAttachments([]);setAttachmentQuote(null);setUploadingFile(null);attachmentRequest.current='';},[context]);
  useEffect(()=>{
    if(!runningKey)return;
    const controller=new AbortController(),{signal}=controller;
    async function subscribe(turnId:string) {
      // 断线仅重连读取当前任务，绝不重发问题；达到上限后保留定时刷新。
      for(let attempt=0;attempt<4&&!signal.aborted;attempt++){
        let finished=false;
        try{
          await streamTurn(turnId,turn=>{
            if(signal.aborted||currentContext.current!==context)return;
            setUpdates(value=>({...value,[turn.id]:turn}));setConnections(value=>({...value,[turn.id]:''}));
            if(turn.status!=='running'){finished=true;reload.current();historyChanged.current?.();}
          },signal);
          if(finished||signal.aborted)return;
        }catch{if(signal.aborted||finished)return;}
        if(currentContext.current!==context)return;
        setConnections(value=>({...value,[turnId]:attempt===3?'连接暂不可用，正在定时同步':'连接恢复中，正在同步…'}));
        if(attempt<3)await new Promise<void>(resolve=>{const timer=setTimeout(resolve,1000*2**attempt);signal.addEventListener('abort',()=>{clearTimeout(timer);resolve();},{once:true});});
      }
    }
    runningKey.split(',').forEach(turnId=>void subscribe(turnId));
    const timer=setInterval(()=>reload.current(),5000);
    return()=>{controller.abort();clearInterval(timer);};
  },[context,runningKey]);
  useEffect(()=>{mounted.current=true;return()=>{mounted.current=false;confirmationLock.current=false;busyCallback.current?.(false);};},[]);
  useEffect(()=>{busyCallback.current?.(action.busy||confirmationBusy);},[action.busy,confirmationBusy]);
  function beginConfirmation():boolean {
    // 同步占用当前对话的确认锁，避免多张卡在 React 状态更新前同时提交。
    if(!mounted.current||confirmationLock.current||action.busy)return false;
    confirmationLock.current=true;setConfirmationBusy(true);busyCallback.current?.(true);return true;
  }
  function endConfirmation() {
    // 确认与刷新结束后释放锁，卸载后的旧请求不能覆盖新页面的忙碌状态。
    confirmationLock.current=false;
    if(mounted.current){setConfirmationBusy(false);busyCallback.current?.(action.busy);}
  }
  async function afterConfirmation() {
    // 更新对话卡状态，并等待训练页读取权威进度；失败交由确认卡呈现。
    history.reload();await onConfirmed();
  }
  const confirmation:ConfirmationControl={busy:action.busy||confirmationBusy,begin:beginConfirmation,end:endConfirmation};
  useEffect(()=>{if(text)sessionStorage.setItem(draftKey(context),text);else sessionStorage.removeItem(draftKey(context));},[text,context]);
  function uploadAttachments(files:File[]):Promise<void> {
    // 上传只锁定附件与发送，文字可继续编辑；保留成功图片，旧主题的迟到响应不回填。
    if(confirmationLock.current||running||attachmentQuote)return Promise.resolve();
    return action.act(async()=>{
      validateChatFiles(files,attachments);
      try{
        for(const file of files){
          if(!mounted.current||currentContext.current!==context)return;
          const data=new FormData();data.append('file',file,file.name);data.set('request_id',id());
          data.set(sessionId?'session_id':'thread_id',sessionId||threadId||'legacy');setUploadingFile(file);
          const source=await api<ChatAttachment>('/chat/attachments',{method:'POST',body:data});
          if(mounted.current&&currentContext.current===context){setAttachments(previous=>[...previous,source]);attachmentRequest.current='';}
        }
      }finally{if(mounted.current&&currentContext.current===context)setUploadingFile(null);}
    });
  }
  function pasteAttachment(event:ClipboardEvent<HTMLTextAreaElement>) {
    // 只截获含文件的粘贴，普通文字交给输入框；附件仍经原上传与费用确认流程。
    const files=Array.from(event.clipboardData.items).filter(item=>item.kind==='file').map(item=>item.getAsFile()).filter((file):file is File=>file!==null);
    if(!files.length)return;
    event.preventDefault();
    if(action.busy||confirmationBusy||running||attachmentQuote)return;
    void uploadAttachments(files);
  }
  function send(value:string,approved?:AttachmentQuote):Promise<void> {
    // 请求保存后立即呈现任务并订阅真实增量；旧主题请求不能清空新主题草稿或污染当前历史。
    if(confirmationLock.current||uploadingFile||running||(attachmentQuote&&!approved))return Promise.resolve();
    return action.act(async()=>{
      const scope={session_id:sessionId||null,thread_id:sessionId?null:threadId||'legacy'};
      if(attachments.length&&!approved){
        const quotes=await Promise.all(attachments.map(source=>post<AttachmentQuote>(`/chat/attachments/${encodeURIComponent(source.id)}/quote`,{text:value,...scope})));
        const quote=quotes.length===1?quotes[0]:{...quotes[0],attachments:quotes,allowed:quotes.every(value=>value.allowed),configured:quotes.every(value=>value.configured),
          upper_estimate_cny:quotes.every(value=>value.upper_estimate_cny!=null)?quotes.reduce((sum,value)=>sum+value.upper_estimate_cny!,0):null,
          message:quotes.find(value=>!value.allowed)?.message||`本轮共 ${quotes.length} 张图片，以下为全部图片的识别费用上限。`};
        if(mounted.current&&currentContext.current===context){setAttachmentQuote(quote);attachmentRequest.current=id();}return;
      }
      const quotes=approved?.attachments||(approved?[approved]:[]);
      if(approved&&(!approved.allowed||quotes.length!==attachments.length||quotes.some((quote,index)=>!quote.quote_id||quote.attachment_id!==attachments[index].id)))return;
      const turn=await post<ChatTurn>('/chat',{text:value,request_id:approved?attachmentRequest.current:id(),...scope,
        ...(quotes.length>1?{attachments:quotes.map(quote=>({attachment_id:quote.attachment_id,attachment_quote_id:quote.quote_id}))}:approved?{attachment_id:approved.attachment_id,attachment_quote_id:approved.quote_id}:{})});
      if(!mounted.current||currentContext.current!==context)return;setSelectedRun(turn.id);sentTurn.current=turn.id;history.setData(previous=>[...(previous||[]).filter(item=>item.id!==turn.id),turn]);setText('');setAttachments([]);setAttachmentQuote(null);attachmentRequest.current='';history.reload();onHistoryChange?.();
    });
  }
  function resume(turnId:string):Promise<void> {
    // 显式继续失败节点，不重发问题；恢复后的快照重新订阅，旧主题响应不写入新主题。
    if(confirmationLock.current||running)return Promise.resolve();
    return action.act(async()=>{const turn=await post<ChatTurn>(`/chat/${encodeURIComponent(turnId)}/retry`);if(!mounted.current||currentContext.current!==context)return;setUpdates(previous=>({...previous,[turn.id]:turn}));setConnections(previous=>{const next={...previous};delete next[turn.id];return next;});history.setData(previous=>(previous||[]).map(item=>item.id===turn.id?turn:item));history.reload();});
  }
  const inspected=turns.find(turn=>turn.id===selectedRun)||turns.at(-1);
  return <div className={`conversation ${sessionId?'in-session':`conversation-workbench ${turns.length?'has-conversation':'is-empty'} ${inspected&&inspectorVisible?'has-inspector':''}`}`}>
    {!sessionId&&<div className="conversation-toolbar"><span>{turns.length?'当前对话':'新对话'}{turns.length>0&&<small>{turns.length} 条消息</small>}</span><button className="text-button trace-toggle" disabled={!inspected} aria-expanded={!!inspected&&inspectorVisible} onClick={()=>setInspectorVisible(!inspectorVisible)}><PanelRight size={15}/>运行详情</button></div>}
    <div className="conversation-main"><ErrorBox error={history.error}/><div className="chat-messages" role="region" aria-label="对话消息" tabIndex={0}>
      {!sessionId&&!turns.length&&<div className="chat-welcome"><span className="welcome-mark" aria-hidden="true">练</span><h2>今天，想怎样训练？</h2><p>从你的问题开始，让每次训练都有据可依。</p></div>}
      {sessionId&&turns.length>1&&<button className="text-button" onClick={()=>setShowOlder(!showOlder)}>{showOlder?"收起此前对话":"查看此前对话"}</button>}
      {turns.filter((_,index)=>!sessionId||showOlder||index===turns.length-1).map(turn=><article className="chat-turn" key={turn.id} ref={node=>{
        // 只在本人发送后定位新消息，流式刷新和历史读取不会抢走滚动位置。
        if(!node||sentTurn.current!==turn.id)return;sentTurn.current=null;if(!sessionId)node.scrollIntoView({block:'start',behavior:'auto'});
      }}><div className="user-message">
        {!!(turn.attachments?.length||turn.attachment)&&<div className="sent-attachments">{(turn.attachments||[turn.attachment!]).map(source=><ChatAttachmentView key={source.id} source={source} disabled={action.busy||confirmationBusy||running||!!attachmentQuote} onReuse={()=>void action.act(async()=>{
          // 复用也遵守数量与语音边界，不能挤掉已经选好的图片。
          if(attachments.length>=maxChatImages)throw new Error('每条消息最多上传10张图片');
          if(attachments.length&&(source.kind!=='image'||attachments.some(value=>value.kind!=='image')))throw new Error('语音请单独发送');
          if(!attachments.some(value=>value.id===source.id))setAttachments(previous=>[...previous,source]);attachmentRequest.current='';
        })}/>)}</div>}
        <p className="user-bubble">{turn.text}</p></div>
        {sessionId?<ProcessPanel turn={turn}/>:<details className="message-process"><summary>{turn.status==='running'?'正在处理…':turn.status==='failed'?'处理已中断':'查看处理过程'}{turn.steps.length>0&&` · ${turn.steps.length} 步`}</summary><ProcessPanel turn={turn}/></details>}
        {turn.status==='running'&&connections[turn.id]&&<p className="chat-stream-connection" role="status">{connections[turn.id]}</p>}<ErrorBox error={turn.error}/>
        {turn.status==='failed'&&turn.retryable&&<button className="button secondary" disabled={action.busy||confirmationBusy||running} onClick={()=>void resume(turn.id)}>继续处理</button>}
        {turn.status!=='completed'&&turn.stream_text&&<div className="agent-reply chat-stream-answer" aria-busy={turn.status==='running'}><AnswerText text={turn.stream_text}/><span className="chat-stream-state" role="status">{turn.status==='running'?'正在回答…':'以上为中断前已生成内容'}</span></div>}
        {turn.status!=='running'&&turn.card&&<ReplyCard card={turn.card} onSheet={onSheet} onSession={onSession} onConfirmed={afterConfirmation} onRest={onRest} inSession={!!sessionId} confirmation={confirmation} onSay={value=>void send(value)}/>}
        {turn.sft_preview&&<SftReplyPreview turnId={turn.id}/>}
        {!sessionId&&<button className="text-button message-run" aria-pressed={inspected?.id===turn.id&&inspectorVisible} onClick={()=>{setSelectedRun(turn.id);setInspectorVisible(true);}}>查看本次运行</button>}
      </article>)}
    </div>
    {sessionId&&<div className="quick-phrases">{['上次这个动作多少','下一组加 2.5 公斤','下一个动作','跳过这个动作','这个动作换平替','开始休息'].map(phrase=><button className="button secondary small" disabled={action.busy||confirmationBusy||running} key={phrase} onClick={()=>void send(phrase)}>{phrase}</button>)}</div>}
    <form className="chat-compose" onSubmit={e=>{e.preventDefault();if(text.trim()||attachments.length)void send(text.trim()||'请解读本次附件，说明能确定的内容和仍需核对的地方。');}}>
      {(uploadingFile||attachments.length>0)&&<div className="compose-attachments">{attachments.map(source=><ChatAttachmentView key={source.id} source={source} disabled={action.busy||confirmationBusy||running||!!attachmentQuote} onRemove={()=>{setAttachments(previous=>previous.filter(value=>value.id!==source.id));attachmentRequest.current='';}}/>)}{uploadingFile&&<ChatUploadPreview file={uploadingFile}/>}</div>}
      <input hidden type="file" multiple ref={fileInput} accept={chatFileAccept} aria-label="选择图片或语音文件" onChange={async e=>{
        // 显式携带文件名上传，并在上传结束后清空选择，避免手机浏览器提前释放文件。
        const input=e.currentTarget,files=Array.from(input.files||[]);
        try{if(files.length)await uploadAttachments(files);}finally{input.value='';}
      }}/>
      <label className="compose-input"><span className="sr-only">对训练助手说</span><textarea aria-label="对训练助手说" rows={2} maxLength={2000} value={text} onChange={e=>setText(e.target.value)} onPaste={pasteAttachment} onKeyDown={e=>{
        // Enter发送，Shift+Enter换行；输入法组合键仍由浏览器处理。
        if(e.key==='Enter'&&!e.shiftKey&&!e.nativeEvent.isComposing&&e.nativeEvent.keyCode!==229){e.preventDefault();e.currentTarget.form?.requestSubmit();}
      }} placeholder={sessionId?'这组 82.5 做了 6 个':'询问练记'} disabled={(action.busy&&!uploadingFile)||confirmationBusy||running||!!attachmentQuote}/></label>
      <div className="compose-toolbar"><button className="compose-add" type="button" aria-label="添加图片或语音" title="上传附件，也可直接粘贴图片" disabled={action.busy||confirmationBusy||running||!!attachmentQuote} onClick={()=>fileInput.current?.click()}><Plus size={25} strokeWidth={1.6}/></button>
      {!sessionId&&<span className="compose-hint">{attachments[0]?.kind==='audio'?'语音附件':attachments.length?`${attachments.length} / ${maxChatImages} 张图片`:'最多 10 张图片 / 语音'} · Enter 发送</span>}
      <button className="compose-send" aria-label="发送" title="发送 · Enter" disabled={action.busy||confirmationBusy||running||!!attachmentQuote||(!text.trim()&&!attachments.length)} type="submit"><ArrowUp size={24} strokeWidth={1.8}/></button></div></form>{action.feedback}
    {!sessionId&&!turns.length&&<div className="prompt-grid">{[
      ['沿用上次','按我上次的训练记录整理这次安排','沿用训记记录中的动作和组次'],
      ['训练分析','结合最近训练记录，分析我的训练表现','看变化，找下一步重点'],
      ['记录核对','我会贴一张训练截图，请逐组整理已完成记录，未知项留空。','从图片回查每组实际完成'],
    ].map(([label,prompt,description])=><button type="button" key={label} onClick={()=>setText(prompt)}><span><strong>{label}</strong><small>{description}</small></span><ArrowUpRight size={13}/></button>)}</div>}
    {!sessionId&&<p className="composer-note">训记执行训练，练记整理与分析记录。</p>}
    </div>
    {attachmentQuote&&<Modal title="发送附件" onClose={()=>{if(!action.busy)setAttachmentQuote(null);}}><p>{attachmentQuote.message}</p>
      {attachmentQuote.configured&&<><p>识别模型：{attachmentQuote.model}<br/>附件发送至：{attachmentQuote.destination}<br/>识别后的文字交给：{attachmentQuote.chat_model} · {attachmentQuote.chat_destination}<br/>本次附件识别上限：¥{attachmentQuote.upper_estimate_cny?.toFixed(4)}，Agent 对话另计。</p><p>明确发送“记录一下”时，直接保存图片中能确定的已完成训练组；缺失字段保留为空。</p></>}
      {action.feedback}<div className="button-row"><button className="button secondary" disabled={action.busy} onClick={()=>setAttachmentQuote(null)}>返回编辑</button>{attachmentQuote.allowed&&<button className="button primary" disabled={action.busy} onClick={()=>void send(attachmentQuote.text,attachmentQuote)}>确认识别并发送</button>}</div>
    </Modal>}
    {!sessionId&&inspected&&inspectorVisible&&<section className="workbench-detail" aria-label="运行详情"><header className="inspector-heading"><span><PanelRight size={15}/>运行详情</span><button type="button" className="icon-button" aria-label="关闭运行详情" onClick={()=>setInspectorVisible(false)}><X size={15}/></button></header><div className="run-detail-picker"><label>选择请求记录<select aria-label="选择请求记录" value={inspected.id} onChange={e=>setSelectedRun(e.target.value)}>{turns.map((turn,index)=><option key={turn.id} value={turn.id}>{index+1}. {turn.text.slice(0,36)} · {turn.status==='running'?'运行中':turn.status==='failed'?'失败':'已保存'}</option>)}</select></label></div><RunInspector key={inspected.id} turnId={inspected.id} status={inspected.status}/></section>}
  </div>;

}

export default function ChatHome({threadId,onHistoryChange,onSession,onThread,demoTasks}:{onThread:(id:string)=>void;demoTasks?:Array<{id:string;title:string}>;threadId:string;onHistoryChange:()=>void;onSession:(id:string)=>void}) {
  // 空对话聚焦输入，有消息时呈现请求详情；演示入口仅在隔离实例出现。
  const [sheetId,setSheetId]=useState<string|null>(null),[demoRevision,setDemoRevision]=useState(0);
  if(sheetId)return <><button className="back" onClick={()=>setSheetId(null)}>返回对话</button><SheetPage sheetId={sheetId} onSession={onSession}/></>;
  return <section className="chat-home">{!!demoTasks?.length&&<div className="chat-demo-actions"><DemoTasks tasks={demoTasks} threadId={threadId} onThread={onThread} onExecuted={()=>{setDemoRevision(value=>value+1);onHistoryChange();}}/></div>}
    <Conversation key={`${threadId}:${demoRevision}`} threadId={threadId} onHistoryChange={onHistoryChange} onSheet={setSheetId} onSession={onSession} onConfirmed={onHistoryChange}/></section>;
}
