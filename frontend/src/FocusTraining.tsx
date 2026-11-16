import { useEffect, useState } from 'react';
import { ArrowLeft, ArrowUpRight, Check, CheckCircle2, ChevronRight, MessageCircle, Minus, MoreHorizontal, Plus, RotateCcw, Trash2 } from 'lucide-react';
import { api, post } from './api';
import { Conversation } from './Conversation';
import { TrainingRecords } from './TrainingRecords';
import type { Proposal, SessionDetail, SheetRow, TrainingSet } from './types';
import type { TrainingPending } from './Training';
import { Back, EvidenceView, id, Modal, useAction, VideoModal } from './ui';
import type { Clip } from './ui';
import { targetLabel } from './setTargets';

function performance(row: Pick<TrainingSet, 'weight_kg' | 'reps' | 'duration_seconds'>): string {
  // 只显示实际存在的重量、次数或计时，不把缺失值补成训练表现。
  return [row.weight_kg != null ? `${row.weight_kg} kg` : '', row.reps != null ? `${row.reps} 次` : '', row.duration_seconds != null ? `${row.duration_seconds} 秒` : ''].filter(Boolean).join(' × ');
}

function TrainingStepper({ label, ariaLabel, value, step, min, max, disabled, onChange }: {
  label: string; ariaLabel: string; value: number | null; step: number; min: number; max: number; disabled: boolean;
  onChange: (value: number | null) => void;
}) {
  // 大号输入保留直接编辑，左右圆形按钮按明确步长调整，待确认与提交时锁定。
  return <div className="training-stepper">
    <label htmlFor={`focus-${ariaLabel}`}>{label}</label>
    <div className="training-stepper-control">
      <button type="button" aria-label={`${ariaLabel}减 ${step}`} disabled={disabled || value == null || value - step < min} onClick={() => onChange(Math.max(min, Math.round(((value ?? min) - step) * 1000) / 1000))}><Minus size={21}/></button>
      <input id={`focus-${ariaLabel}`} aria-label={ariaLabel} type="number" inputMode={step !== 1 ? 'decimal' : 'numeric'} min={min} max={max} step={step === 1 ? 1 : 0.25} disabled={disabled} value={value ?? ''} onChange={e => onChange(e.target.value === '' ? null : Number(e.target.value))}/>
      <button type="button" aria-label={`${ariaLabel}加 ${step}`} disabled={disabled || (value ?? 0) + step > max} onClick={() => onChange(Math.min(max, Math.round(((value ?? 0) + step) * 1000) / 1000))}><Plus size={21}/></button>
    </div>
  </div>;
}

export default function FocusTraining({ data, onChange, onBack, onPendingChange }: {
  data: SessionDetail; onChange: (data: SessionDetail) => void; onBack: () => void; onPendingChange: (pending: TrainingPending) => void;
}) {
  // 手机只突出当前动作与本组确认；实际写入、撤销和动作推进继续使用权威会话接口。
  const { session, plan, sets, previous_sets } = data;
  const index = Math.min(session.active_index || 0, plan.items.length - 1), item = plan.items[index];
  const setup = session.setup!.find(row => row.item_id === item.id)! as SheetRow;
  const next = Array.from({ length: setup.sets || 0 }, (_, i) => i + 1).find(i => !sets.some(row => row.item_id === item.id && row.set_index === i));
  const target = next ? setup.set_targets![next - 1] : null;
  const baseWeight = target?.weight_kg ?? null, baseReps = target?.reps ?? setup.reps, baseDuration = setup.duration_seconds;
  const [wake, setWake] = useState(false), [menu, setMenu] = useState(false), [cues, setCues] = useState(false), [finishing, setFinishing] = useState(false);
  const [proposal, setProposal] = useState<Proposal | null>(null), [weight, setWeight] = useState<number | null>(baseWeight), [reps, setReps] = useState<number | null>(baseReps), [duration, setDuration] = useState<number | null>(baseDuration);
  const [end, setEnd] = useState<number | null>(null), [remaining, setRemaining] = useState(0), [feedback, setFeedback] = useState(''), [clip, setClip] = useState<Clip | null>(null);
  const [syncRequired, setSyncRequired] = useState(false), [assistantBusy, setAssistantBusy] = useState(false);
  const [recordsOpen, setRecordsOpen] = useState(false), [recordsBusy, setRecordsBusy] = useState(false);
  const action = useAction(), busy = action.busy || assistantBusy || recordsBusy, locked = busy || !!proposal || syncRequired;
  const dirty = weight !== baseWeight || reps !== baseReps || duration !== baseDuration || !!proposal || feedback !== '' || syncRequired;
  const source = item.source_id || plan.source_id;
  const combination = plan.combinations?.find(group=>group.item_ids.includes(item.id));
  const own = sets.filter(row => row.item_id === item.id).sort((a, b) => b.set_index - a.set_index);
  const previous = previous_sets.filter(row => row.item_id === item.id).sort((a, b) => b.set_index - a.set_index)[0];
  const last = own[0] || previous;
  const completedItems = plan.items.filter(movement => Array.from({ length: session.setup?.find(row => row.item_id === movement.id)?.sets || 0 }, (_, i) => i + 1).every(n => sets.some(row => row.item_id === movement.id && row.set_index === n)));
  const allDone = plan.items.every(movement => session.skipped?.includes(movement.id) || completedItems.some(done => done.id === movement.id));
  const skippedCount = plan.items.filter(movement => session.skipped?.includes(movement.id) && !completedItems.some(done => done.id === movement.id)).length;
  const nextMovement = plan.items[(index + 1) % plan.items.length];
  const validWeight = weight != null && Number.isFinite(weight) && weight >= 0 && weight <= 1000;
  const validReps = reps != null && Number.isInteger(reps) && reps >= 1 && reps <= 10000;
  const validDuration = duration != null && Number.isInteger(duration) && duration >= 1 && duration <= 86400;
  const timed = baseDuration != null;
  const canRecord = validWeight && (timed ? validDuration && (reps == null || validReps) : validReps);
  const groupName = target?.kind === 'warmup' ? '热身组' : target?.kind === 'drop' ? '递减组' : '正式组';

  useEffect(() => {
    setWeight(baseWeight); setReps(baseReps); setDuration(baseDuration); setProposal(null);
  }, [item.id, next, session.revision]);
  useEffect(() => {
    if (end == null) return;
    const tick = () => setRemaining(Math.max(0, Math.ceil((end - Date.now()) / 1000)));
    tick(); const timer = setInterval(tick, 500); return () => clearInterval(timer);
  }, [end]);
  useEffect(() => { onPendingChange({ dirty, busy }); }, [dirty, busy, onPendingChange]);
  useEffect(() => () => onPendingChange({ dirty: false, busy: false }), [onPendingChange]);
  useEffect(() => {
    if (!dirty && !busy) return;
    const protect = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = ''; };
    window.addEventListener('beforeunload', protect); return () => window.removeEventListener('beforeunload', protect);
  }, [dirty, busy]);

  async function refresh() {
    // 确认后刷新权威进度；请求失败保留确认卡供幂等重试，不提前跳到下一组。
    onChange(await api<SessionDetail>(`/sessions/${session.id}`)); setProposal(null); setSyncRequired(false);
  }
  function prepareRecord() {
    // 首次点击只生成待确认记录，尚未写入实际组数。
    if (!next || !canRecord) return;
    void action.act(async () => setProposal(await post<Proposal>(`/sessions/${session.id}/proposals`, {
      revision: session.revision, request_id: id(), set: { item_id: item.id, set_index: next, weight_kg: weight, reps, duration_seconds: duration, effort: null, notes: '' },
    })));
  }
  function confirmProposal() {
    // 同一操作锁覆盖确认和刷新，避免保存中离开以及快速点击重复记组。
    if (!proposal) return;
    void action.act(async () => { await post(`/proposals/${proposal.id}/confirm`, { revision: proposal.revision }); setSyncRequired(true); await refresh(); });
  }
  function move(kind: 'next' | 'skip') {
    // 动作切换仍先显示确认摘要，跳过不伪造实际完成记录。
    setMenu(false);
    void action.act(async () => setProposal(await post<Proposal>(`/sessions/${session.id}/navigation`, { revision: session.revision, request_id: id(), adjustment: kind })));
  }
  const confirmationNames: Record<string, string> = { record: '本组待确认', next: '切换动作待确认', skip: '跳过动作待确认' };

  return <><div className="focus-desktop-back"><Back onClick={onBack}>训练记录</Back></div>
    <section className="focus-training">
      <header className="focus-mobile-header"><button type="button" className="focus-icon" aria-label="返回训练记录" disabled={busy} onClick={onBack}><ArrowLeft size={23}/></button><strong>训练中</strong><button type="button" className="focus-icon" aria-label="更多训练操作" aria-haspopup="dialog" disabled={busy} onClick={() => setMenu(true)}><MoreHorizontal size={25}/></button></header>
      <div className="focus-session-progress"><div><span title={plan.title}>{plan.title}</span><span>动作 {index + 1} / {plan.items.length}</span></div>
        <div className="focus-progress-track" role="progressbar" aria-label="动作进度" aria-valuemin={0} aria-valuemax={plan.items.length} aria-valuenow={completedItems.length}>
          {plan.items.map((movement, position) => <span key={movement.id} aria-hidden="true" className={`${position === index ? 'current' : ''} ${session.skipped?.includes(movement.id) ? 'skipped' : ''} ${completedItems.some(done => done.id === movement.id) ? 'done' : ''}`}/>)}
        </div>
      </div>
      <div className="focus-movement"><h1>{item.name}</h1>{next && target ? <p className="focus-set">{groupName} · 第 {next} / {setup.sets} 组{target.kind === 'drop' && <small>接第 {target.drop_parent} 组</small>}</p> : <p className="focus-set">此动作已完成</p>}
        {combination && <p className="focus-prescription">{combination.title} · {combination.kind==='sequence'?'依次完成':'按轮交替'}<br/>{combination.item_ids.map(identity=>plan.items.find(movement=>movement.id===identity)?.name).filter(Boolean).join(' → ')}</p>}
        {setup.prescription && <p className="focus-prescription">目标 {setup.prescription}</p>}
        <button type="button" className="focus-demo" disabled={!source} onClick={() => source && setClip({ source, at: item.start_seconds ?? 0, end: item.end_seconds, title: item.name })}>{source ? '查看动作示范' : '暂无视频示范'}<ArrowUpRight size={16}/></button>
      </div>
      {next && target ? <div className="focus-input-area">
        <TrainingStepper label="重量 kg" ariaLabel="本组重量 kg" value={weight} step={2.5} min={0} max={1000} disabled={locked} onChange={setWeight}/>
        {(!timed || baseReps != null) && <TrainingStepper label="次数" ariaLabel="本组实际次数" value={reps} step={1} min={1} max={10000} disabled={locked} onChange={setReps}/>}
        {timed && <TrainingStepper label="时长 秒" ariaLabel="本组实际秒数" value={duration} step={1} min={1} max={86400} disabled={locked} onChange={setDuration}/>}
      </div> : <div className="focus-action-complete"><CheckCircle2 size={30}/><p>{allDone ? skippedCount ? '本次动作已处理' : '今天安排的动作已完成' : '这个动作已完成'}</p><span>已记录 {sets.length} 组{skippedCount > 0 && ` · 已跳过 ${skippedCount} 个动作`}</span>{!allDone && <button className="button secondary" disabled={locked} onClick={() => move('next')}>进入下一动作<ChevronRight size={16}/></button>}</div>}
      <div className="focus-last-set">{last ? `${own.length ? '上一组' : '上次'} ${performance(last)}` : '本动作尚无历史记录'}</div>
      <div className="focus-submit-area" aria-live="polite">
        {proposal ? <div className="focus-confirmation"><strong>{confirmationNames[proposal.kind] || '本次调整待确认'}</strong><p>{proposal.kind === 'record' ? `第 ${proposal.payload.set_index} 组 · ${performance(proposal.payload as unknown as TrainingSet)}` : proposal.kind === 'skip' ? `跳过 ${item.name}，转到 ${nextMovement.name}` : `转到 ${nextMovement.name}`}</p>
          <button type="button" className="button primary" disabled={busy || syncRequired || proposal.status === 'expired'} onClick={confirmProposal}>{action.busy ? '正在保存…' : proposal.kind === 'record' ? '确认记录' : '确认切换'}</button>
          <button type="button" className="focus-return" disabled={busy || syncRequired} onClick={() => setProposal(null)}>{proposal.kind === 'record' ? '返回修改' : '取消切换'}</button>
        </div> : next && target ? <button type="button" className="button primary focus-primary" disabled={locked || !canRecord} onClick={prepareRecord}><Check size={20}/>{action.busy ? '正在准备…' : '完成这一组'}</button> : <button type="button" className="button primary focus-primary" disabled={locked || !sets.length} onClick={() => setFinishing(true)}>完成本次训练</button>}
        {action.feedback}
        {(action.error || syncRequired) && <div className="focus-recovery">{syncRequired && <p>请刷新训练进度后继续。</p>}<button type="button" className="text-button" disabled={busy} onClick={() => void action.act(refresh)}>刷新训练进度</button></div>}
      </div>
      {end != null && <div className="focus-rest" role="timer">{remaining > 0 ? `休息 ${remaining} 秒` : '休息结束'}<button type="button" className="text-button" onClick={() => setEnd(null)}>结束休息</button></div>}
      <footer className="focus-assistant"><button type="button" disabled={busy || syncRequired} onClick={() => setWake(true)}><MessageCircle size={19}/>唤醒助手</button></footer>
      <div className="focus-desktop-tools"><button className="button secondary" disabled={action.busy} onClick={() => setMenu(true)}>更多训练操作</button></div>
    </section>
    {menu && <Modal title="训练操作" onClose={() => setMenu(false)}><div className="training-options">
      <button disabled={locked} onClick={() => { setMenu(false); setRecordsOpen(true); }}><Trash2 size={18}/>管理组记录</button>
      <button disabled={locked || !session.undo_stack?.length} onClick={() => { setMenu(false); void action.act(async () => { setSyncRequired(true); await post(`/sessions/${session.id}/undo`, { revision: session.revision }); await refresh(); }); }}><RotateCcw size={18}/>撤销上一组</button>
      <button onClick={() => { setMenu(false); setCues(true); }}><CheckCircle2 size={18}/>动作要点与目标</button>
      <button disabled={locked || allDone} onClick={() => move('next')}><ChevronRight size={18}/>下一动作</button>
      <button disabled={locked || allDone} onClick={() => move('skip')}><ArrowUpRight size={18}/>跳过当前动作</button>
      <button disabled={locked || !sets.length} onClick={() => { setMenu(false); setFinishing(true); }}><Check size={18}/>结束本次训练</button>
    </div></Modal>}
    {cues && <Modal title="动作要点与目标" onClose={() => setCues(false)}><div className="focus-cues"><h3>{item.name}{item.variant && ` · ${item.variant}`}</h3><p className="muted">{item.equipment || '徒手 / 未说明器械'}</p>{setup.prescription && <p>每组次数 / RM：{setup.prescription}</p>}{setup.cue_notes && <p className="personal-cue">{setup.cue_notes}</p>}{target && <p>{targetLabel(target, next!)}</p>}{item.cues.map((cue, i) => <p key={i}><EvidenceView evidence={cue} source={source} onPlay={setClip}/></p>)}{!item.cues.length && !setup.cue_notes && <p className="muted">暂未保存动作要点。</p>}</div></Modal>}
    {recordsOpen && <Modal title="管理组记录" onClose={() => { if (!recordsBusy) setRecordsOpen(false); }}><TrainingRecords data={data} onChange={onChange} onBusyChange={setRecordsBusy}/></Modal>}
    {finishing && <Modal title="结束本次训练" onClose={() => { if (!busy) setFinishing(false); }}><div className="focus-finish"><p>已记录 {sets.length} 组{!allDone && '，还有未完成的动作'}{skippedCount > 0 && `，已跳过 ${skippedCount} 个动作`}。</p><label><span>本次感受（可选）</span><textarea value={feedback} disabled={locked} onChange={e => setFeedback(e.target.value)} maxLength={5000} rows={3}/></label>{action.feedback}{syncRequired && <button className="text-button" disabled={busy} onClick={() => void action.act(refresh)}>刷新训练进度</button>}<button className="button primary" disabled={locked || !sets.length} onClick={() => void action.act(async () => { setSyncRequired(true); await post(`/sessions/${session.id}/complete`, { feedback }); await refresh(); })}>{action.busy ? '正在保存…' : '确认完成训练'}</button></div></Modal>}
    {clip && <VideoModal clip={clip} onClose={() => setClip(null)}/>}
    {wake && <Modal title="训练助手" onClose={() => { if (!assistantBusy) setWake(false); }}><Conversation sessionId={session.id} onSheet={() => {}} onSession={() => {}} onBusyChange={setAssistantBusy} onConfirmed={async () => { setSyncRequired(true); await refresh(); }} onRest={seconds => { setEnd(Date.now() + seconds * 1000); setWake(false); }}/></Modal>}
  </>;
}
