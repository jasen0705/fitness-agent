import { useState } from 'react';
import { Check, ChevronRight, CircleCheck, Edit3, Play, Save, Trash2 } from 'lucide-react';
import type { Combination, Draft, Item } from './types';
import type { Clip } from './ui';
import { ErrorBox, EvidenceView, scopeText, time } from './ui';
import Editor, { EvidenceEdit } from './Editor';
import { token, apiUrl } from './api';
import { confirmReviewEvidence, invalidateChangedReviews, reviewEntries, updateReviewEvidence } from './review';
import type { ReviewEntry } from './review';

function ReviewCard({entry,source,busy,onConfirm,onRemove,onEdit}:{entry:ReviewEntry;source:string;busy:boolean;onConfirm:()=>void;onRemove:()=>void;onEdit:(value:ReviewEntry['evidence'])=>void}) {
  // 一次核对一条：结论、原句、局部视频和决定放在同一处。
  const [editing,setEditing]=useState(false),[playing,setPlaying]=useState(false),[mediaError,setMediaError]=useState(false);
  const [changed,setChanged]=useState(entry.evidence);
  const e=entry.evidence, sourceId=e.source_id||source;
  return <article className="review-card"><div className="review-card-eyebrow"><span>{entry.label}</span>{e.scope&&<span>{scopeText[e.scope]}</span>}</div><h3>{entry.title}</h3>
    {editing?<EvidenceEdit label="修改这条内容" value={changed} multiline onChange={value=>value&&setChanged(value)}/>:<p className="review-statement">{e.value}</p>}
    <div className="review-source"><div className="inline-heading"><h4>{e.kind==='inferred'?'待核对引用':'原文依据'}</h4>{e.start_seconds!=null&&<button type="button" className="time-link" onClick={()=>setPlaying(!playing)}><Play size={14}/>{time(e.start_seconds)} {playing?'收起视频':e.kind==='inferred'?'回看上下文':'回看片段'}</button>}</div>{e.quote?<blockquote>{e.quote}</blockquote>:<p className="muted">这条内容没有可直接引用的原句，需结合上下文判断。</p>}
      {playing&&e.start_seconds!=null&&<><video className="review-video" controls playsInline preload="metadata" src={apiUrl(`/media/${encodeURIComponent(sourceId)}?token=${encodeURIComponent(token())}`)} onLoadedMetadata={event=>{event.currentTarget.currentTime=e.start_seconds!;}} onError={()=>setMediaError(true)}/><span className="muted">从 {time(e.start_seconds)} 回看，可拖动查看前后文。</span><ErrorBox error={mediaError?'视频暂时无法播放，请确认服务及源文件。':''}/></>}
    </div><p className="muted">{e.semantic_review?.reason}{e.semantic_review?.risk!=null&&` · 非支持风险 ${(e.semantic_review.risk*100).toFixed(1)}% · 人工阈值 ${(e.semantic_review.threshold*100).toFixed(1)}%`}</p><div className="review-decisions">{editing?<><button type="button" className="button primary" disabled={busy} onClick={()=>{onEdit(changed);setEditing(false);}}><Check size={16}/>采用修改</button><button type="button" className="button secondary" disabled={busy} onClick={()=>setEditing(false)}>取消修改</button></>:<><button type="button" className="button primary" disabled={busy} onClick={onConfirm}><Check size={16}/>我已核对，保留此条</button><button type="button" className="button secondary" disabled={busy} onClick={()=>setEditing(true)}><Edit3 size={15}/>修改</button></>}<button type="button" className="text-button danger" disabled={busy} onClick={onRemove}><Trash2 size={15}/>{entry.removeLabel||'移除此条'}</button></div>
  </article>;
}

function MovementSummary({item,group,source,onPlay}:{item:Item;group?:Combination;source:string;onPlay:(clip:Clip)=>void}) {
  // 训练结构先呈现紧凑的一行，需要时才展开要点和来源补充。
  const role={main:'训练动作',alternative:'可选平替',reference:'参考准备'}[item.role||'main'];
  const sets=item.sets?`${item.sets.value}组`:group?.sets?`组合 ${group.sets.value} 轮`:'组数未说明';
  return <details className="review-movement"><summary><span><strong>{item.name}</strong>{item.variant&&<small>{item.variant}</small>}</span><span className="review-movement-stats">{role}{item.role!=='reference'&&` · ${sets} · ${item.reps?.value||item.intensity?.value||'次数未说明'}`}</span><ChevronRight size={16}/></summary><div className="review-movement-body">{item.cues.map((cue,i)=><p key={i}><EvidenceView evidence={cue} source={source} onPlay={onPlay}/></p>)}{item.rationale&&<p><EvidenceView evidence={item.rationale} source={source} onPlay={onPlay}/></p>}{!!item.source_notes?.length&&<details><summary>博主补充（{item.source_notes.length}）</summary>{item.source_notes.map((note,i)=><p key={i}><EvidenceView evidence={note} source={source} onPlay={onPlay}/></p>)}</details>}{item.start_seconds!=null&&<button type="button" className="time-link" onClick={()=>onPlay({source:item.source_id||source,at:item.start_seconds!,end:item.end_seconds,title:item.name})}><Play size={14}/>回看示范 {time(item.start_seconds)}</button>}</div></details>;
}

export default function ReviewWorkspace({initial,source,busy,jevAvailable,jevMessage,jevMaxCost,onSave,onPersist,onSemanticReview,onPlay}:{initial:Draft;source:string;busy:boolean;jevAvailable:boolean;jevMessage:string;jevMaxCost:number;onSave:(draft:Draft)=>Promise<void>;onPersist:(draft:Draft)=>Promise<boolean>;onSemanticReview:(draft:Draft)=>Promise<Draft|null>;onPlay:(clip:Clip)=>void}) {
  // 导入审核工作台：疑点队列、训练结构及完整编辑分开，允许保存未完成的审核进度。
  const [draft,setDraft]=useState(()=>structuredClone(initial));
  const [view,setView]=useState<'review'|'structure'|'edit'>(()=>reviewEntries(initial).length?'review':'structure');
  const [selected,setSelected]=useState(0),[status,setStatus]=useState('');
  const pending=reviewEntries(draft),index=Math.min(selected,Math.max(0,pending.length-1)),entry=pending[index];
  const machinePassed=reviewEntries(draft,false).filter(row=>row.evidence.semantic_review?.status==='passed'&&!row.evidence.reviewed&&!row.evidence.needs_review).length;
  const main=draft.items.filter(i=>(i.role||'main')==='main'),alternatives=draft.items.filter(i=>i.role==='alternative');
  function decide(next:Draft) {
    // 当前条目完成后展示队列中的下一条，操作尚未保存时明确提示。
    setDraft(invalidateChangedReviews(draft,next));setStatus('审核结果尚未保存');
  }
  async function persist() {
    // 只保存草稿，不创建训练计划，不要求把缺口假装成已确认。
    const saved=await onPersist(draft);setStatus(saved?'审核进度已保存，可以稍后继续':'审核进度未保存，请查看错误并重试');
  }
  return <section className="review-workspace"><header className="review-heading"><h3>{draft.video_kind==='tutorial'?'动作教学资料':'训练结构与要点'}</h3><span className={`tag ${pending.length?'amber':'quiet'}`}>{pending.length?`${pending.length} 条待核对`:'暂无待处理疑点'}</span></header>{draft.summary&&<details className="review-intro"><summary>视频梗概 · {draft.title}</summary><p>{draft.summary}</p></details>}
    <p className="muted">JEV 已通过 {machinePassed} 条，仍有 {pending.length} 条需人工核对。机器通过不代表本人已确认。</p><button type="button" className="button secondary" disabled={busy||view==='edit'||!jevAvailable} onClick={()=>void (async()=>{const next=await onSemanticReview(draft);if(next){setDraft(next);setStatus('核对结果已保存，请查看通过条目和未完成原因');setSelected(0);}})()}>用 JEV 核对当前草稿</button><p className="muted">{jevAvailable?`本次最多记入预算 ${jevMaxCost.toFixed(2)} 元，缓存重放不重复收费。${jevMessage}`:jevMessage}</p>
    <div className="review-tabs" role="group" aria-label="审核视图"><button type="button" aria-pressed={view==='review'} disabled={busy||view==='edit'} onClick={()=>setView('review')}>待核对 <span>{pending.length}</span></button><button type="button" aria-pressed={view==='structure'} disabled={busy||view==='edit'} onClick={()=>setView('structure')}>训练结构 <span>{main.length}</span></button><button type="button" aria-pressed={view==='edit'} disabled={busy} onClick={()=>setView('edit')}><Edit3 size={14}/>完整编辑</button></div>
    {view==='review'&&(entry?<div className="review-layout"><nav className="review-queue" aria-label="待核对内容">{pending.map((row,i)=><button type="button" key={row.key} aria-current={i===index?'step':undefined} onClick={()=>setSelected(i)}><span className="review-queue-number">{i+1}</span><span><strong>{row.label} · {row.title}</strong><small>{String(row.evidence.value)}</small></span></button>)}</nav><ReviewCard key={entry.key} entry={entry} source={source} busy={busy} onConfirm={()=>decide(confirmReviewEvidence(draft,entry))} onRemove={()=>decide(updateReviewEvidence(draft,entry,null))} onEdit={value=>decide(updateReviewEvidence(draft,entry,{...value,kind:'user',reviewed:false,needs_review:false,semantic_review:null}))}/></div>:<div className="review-clear"><CircleCheck size={32}/><h3>待核对内容已处理</h3><p>可以检查训练顺序，再保存资料。</p><button type="button" className="button secondary" onClick={()=>setView('structure')}>查看训练结构</button></div>)}
    {view==='structure'&&<div className="review-structure"><label><span>资料名称</span><input disabled={busy} value={draft.title} maxLength={200} onChange={e=>decide({...draft,title:e.target.value})}/></label><div className="review-structure-count">{main.length} 个主动作 · {alternatives.length} 个可选平替</div>{(draft.combinations||[]).map(group=><div className="review-combination" key={group.id}><strong>{group.title}</strong><span>{group.item_ids.map(key=>draft.items.find(i=>i.id===key)?.name).join(' → ')}{group.sets&&` · ${group.sets.value} 轮`}</span></div>)}{draft.items.map(item=><MovementSummary key={item.id} item={item} group={draft.combinations?.find(g=>g.item_ids.includes(item.id))} source={source} onPlay={onPlay}/>)}<details className="review-extra"><summary>总览与备注</summary>{draft.overview?.map((e,i)=><p key={i}><EvidenceView evidence={e} source={source} onPlay={onPlay}/></p>)}{draft.notes.map((note,i)=><p className="muted" key={i}>{note}</p>)}</details></div>}
    {view==='edit'&&<><p className="muted">完整编辑的改动需要先应用，再保存审核进度。</p><Editor initial={draft} busy={busy} allowPending label="应用编辑，返回核对" onSave={async value=>{decide(value);setView('review');}}/><button type="button" className="text-button" disabled={busy} onClick={()=>setView('review')}>放弃本次编辑，返回核对</button></>}
    <footer className="review-footer"><span aria-live="polite">{status||'未说明的训练参数可在训练准备时填写。'}</span><div><button type="button" className="button secondary" disabled={busy||view==='edit'} onClick={()=>void persist()}><Save size={15}/>保存审核进度</button><button type="button" className="button primary" disabled={busy||pending.length>0||view==='edit'} onClick={()=>void onSave(draft)}><Check size={16}/>{busy?'保存中…':'保存为训练资料'}</button></div></footer>
  </section>;
}
