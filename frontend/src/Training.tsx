import { useCallback, useEffect, useRef, useState } from 'react';
import { Activity, Check, CheckCircle2, ChevronDown, ChevronRight, Circle, Play, RotateCcw, Save, Trash2 } from 'lucide-react';
import { api, post, put } from './api';
import { targetLabel } from './setTargets';
import FocusTraining from './FocusTraining';
import { TrainingRecords } from './TrainingRecords';
import type { Item, Session, SessionDetail, SetupRow, TrainingSet } from './types';
import { Back, date, Empty, ErrorBox, EvidenceView, RepetitionEvidence, Loading, Modal, SectionHead, useAction, useResource, VideoModal } from './ui';
import type { Clip } from './ui';
import type { HistoryFilter } from './navigation';

export interface TrainingPending { dirty: boolean; busy: boolean }
type SetValue = 'weight_kg' | 'reps' | 'duration_seconds' | 'effort' | 'notes';
const setFields: SetValue[] = ['weight_kg', 'reps', 'duration_seconds', 'effort', 'notes'];

export function HistoryPage({ onSession, onPlans, filter = 'all', onFilterChange }: { onSession: (id: string) => void; onPlans: () => void; filter?: HistoryFilter; onFilterChange?: (filter: HistoryFilter) => void }) {
  // 删除和恢复与查看分开，回收区保留原状态，防止误点直接进入训练。
  const showingDeleted = filter === 'deleted';
  const { data, error, reload } = useResource<Session[]>(() => api(`/sessions${showingDeleted ? '?deleted=true' : ''}`), String(showingDeleted));
  const [deleting, setDeleting] = useState<Session | null>(null), action = useAction();
  const records = data?.filter(session => Boolean(session.deleted_at) === showingDeleted && (filter === 'all' || showingDeleted || session.status === filter));
  function remove() {
    // 用当前版本删除整次训练；重复提交由后端保持幂等。
    if (!deleting) return;
    void action.act(async () => { await api(`/sessions/${encodeURIComponent(deleting.id)}`, { method: 'DELETE', body: JSON.stringify({ revision: deleting.revision || 1 }) }); setDeleting(null); reload(); }, '训练记录已移入“已删除”，可随时恢复。');
  }
  return <><SectionHead eyebrow="THE WORK YOU ACTUALLY DID" title="训练记录" subtitle="计划是起点，完成的每一组才是你的积累。"/>
    {onFilterChange && <div className="section-toolbar record-filters"><div className="segmented">{([['all','全部记录'],['active','进行中'],['completed','已完成'],['deleted','已删除']] as const).map(([value,label]) => <button key={value} className={filter === value ? 'active' : ''} onClick={() => onFilterChange(value)}>{label}</button>)}</div><span className="muted">{records?.length || 0} 次训练</span></div>}
    {showingDeleted && <p className="muted">已删除的训练不参与历史统计和上次表现。恢复后保留原来的组记录和完成状态。</p>}
    <ErrorBox error={error}/>{!deleting && action.feedback}
    {!data && !error ? <Loading/> : records?.length ? <div className="session-list">{records.map(session => showingDeleted ?
      <article className="session-row deleted-session" key={session.id}><span className="session-date">{date(session.created_at)}</span><div><strong>{session.plan_title || session.title || '训练记录'}</strong><span>{session.deleted_status === 'active' ? '原为进行中的训练' : '原为已完成的训练'}</span></div><button className="button secondary small" disabled={action.busy} aria-label={`恢复训练：${session.plan_title || session.title || '训练记录'}`} onClick={() => void action.act(async () => { await post(`/sessions/${encodeURIComponent(session.id)}/restore`, { revision: session.revision || 1 }); reload(); }, '训练记录已恢复，可在“全部记录”中查看。')}><RotateCcw size={16}/>恢复</button></article> :
      <div className="session-entry" key={session.id}><button className="session-row" onClick={() => onSession(session.id)}><span className="session-date">{date(session.created_at)}</span><div><strong>{session.plan_title || session.title || '训练记录'}</strong><span>{session.feedback || (session.status === 'completed' ? '训练已完成' : '继续记录这次训练')}</span></div><span className={`tag ${session.status === 'completed' ? 'quiet' : 'lime'}`}>{session.status === 'completed' ? '已完成' : '进行中'}</span><ChevronRight size={17}/></button><button className="icon-button danger" disabled={action.busy} aria-label={`删除训练：${session.plan_title || session.title || '训练记录'}`} onClick={() => setDeleting(session)}><Trash2 size={18}/></button></div>
    )}</div> : <Empty icon={<Activity size={32}/>} title={showingDeleted ? '没有已删除的训练' : filter === 'active' ? '暂时没有进行中的训练' : filter === 'completed' ? '暂时没有已完成的训练' : '你的训练，从第一组开始'} text={showingDeleted ? '删除的训练会保留在这里，方便误删后恢复。' : '打开一份训练计划，点击“开始训练”，记录重量、次数和感受。'}>{!showingDeleted && <button className="button primary" onClick={onPlans}>选择训练计划</button>}</Empty>}
    {deleting && <Modal title="删除这次训练？" onClose={() => { if (!action.busy) setDeleting(null); }}><p className="delete-plan-title">{deleting.plan_title || deleting.title || '训练记录'} · {date(deleting.created_at)}</p><p>整次训练及其组记录将移入“已删除”，可随时恢复。{deleting.status === 'active' && '这次进行中的训练将停止，恢复后可以继续。'}</p>{action.feedback}<div className="modal-footer"><button className="button secondary" disabled={action.busy} onClick={() => setDeleting(null)}>取消</button><button className="button secondary danger" disabled={action.busy} onClick={remove}><Trash2 size={17}/>{action.busy ? '正在删除…' : '确认删除'}</button></div></Modal>}
  </>;
}

function SetForm({ initial, sessionId, onSaved, onPendingChange, readOnly }: {
// 单组训练记录的编辑表单
  initial: TrainingSet; sessionId: string; onSaved: (row: TrainingSet) => void;
  onPendingChange: (key: string, state: TrainingPending) => void; readOnly: boolean;
}) {
  const [form, setForm] = useState<TrainingSet>(initial), [savedForm, setSavedForm] = useState(initial);
  const action = useAction(), mounted = useRef(true);
  const key = `${initial.item_id}-${initial.set_index}`;
  const dirty = setFields.some(field => form[field] !== savedForm[field]);
  const recorded = Boolean(savedForm.id) && !dirty;
  const disabled = readOnly || action.busy;
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  useEffect(() => { onPendingChange(key, { dirty, busy: action.busy }); }, [key, dirty, action.busy, onPendingChange]);
  useEffect(() => () => onPendingChange(key, { dirty: false, busy: false }), [key, onPendingChange]);
  const change = (name: SetValue, value: string) => {
  // 更新本组表单字段
    if (disabled) return;
    setForm(prev => ({ ...prev, [name]: name === 'notes' ? value : value === '' ? null : Number(value) }));
  };
  const save = () => action.act(async () => {
  // 保存本组训练记录
    if (readOnly || recorded || (form.reps == null && form.duration_seconds == null)) return;
    const { item_id, set_index, weight_kg, reps, duration_seconds, effort, notes } = form;
    const row = await put<TrainingSet>(`/sessions/${sessionId}/sets/${encodeURIComponent(key)}`, { item_id, set_index, weight_kg, reps, duration_seconds, effort, notes });
    if (!mounted.current) return;
    setForm(row); setSavedForm(row); onSaved(row);
  });
  return <form className={`set-form ${recorded || readOnly ? 'is-saved' : ''}`} onSubmit={e => { e.preventDefault(); void save(); }}>
    <div className="set-form-head"><strong>第 {form.set_index} 组</strong>{recorded && <span className="saved-label"><Check size={13}/>已记录</span>}</div>
    <div className="set-fields">
      <label><span>重量 kg</span><input type="number" min="0" max="1000" step="0.25" inputMode="decimal" value={form.weight_kg ?? ''} placeholder="—" disabled={disabled} onChange={e => change('weight_kg', e.target.value)}/></label>
      <label><span>实际次数</span><input type="number" min="1" max="10000" inputMode="numeric" value={form.reps ?? ''} placeholder="—" disabled={disabled} onChange={e => change('reps', e.target.value)}/></label>
      <label><span>持续 秒</span><input type="number" min="1" max="86400" inputMode="numeric" value={form.duration_seconds ?? ''} placeholder="—" disabled={disabled} onChange={e => change('duration_seconds', e.target.value)}/></label>
      <label><span>费力程度 /10</span><input type="number" min="0" max="10" step="0.5" inputMode="decimal" value={form.effort ?? ''} placeholder="—" disabled={disabled} onChange={e => change('effort', e.target.value)}/></label>
    </div>
    <div className="set-note"><input aria-label={`第 ${form.set_index} 组备注`} value={form.notes} maxLength={2000} placeholder="备注：状态、动作感受…" disabled={disabled} onChange={e => change('notes', e.target.value)}/>{!readOnly && <button className={`button ${recorded ? 'secondary' : 'primary'}`} type="submit" disabled={action.busy || recorded || (form.reps == null && form.duration_seconds == null)}><Save size={16}/>{action.busy ? '保存中' : recorded ? '已保存' : '记这一组'}</button>}</div>
    {action.feedback}
  </form>;
}

function QuickSet({ initial, sessionId, readOnly, onSaved, onPendingChange }: {
  initial: TrainingSet; sessionId: string; readOnly: boolean; onSaved: (row: TrainingSet) => void;
  onPendingChange: (key: string, pending: TrainingPending) => void;
}) {
  // 按热身、正式或递减段展示预设，勾选时只提交本组实际表现。
  const [form, setForm] = useState(initial), [savedForm, setSavedForm] = useState(initial);
  // RM 目标不代填实际次数；缺少数字时直接展开记录输入。
  const [expanded, setExpanded] = useState(initial.reps == null && initial.duration_seconds == null);
  const action = useAction(), mounted = useRef(true);
  const key = `${initial.item_id}-${initial.set_index}`;
  const dirty = setFields.some(field => form[field] !== savedForm[field]);
  const recorded = Boolean(savedForm.id), disabled = readOnly || action.busy;
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  useEffect(() => { onPendingChange(key, { dirty, busy: action.busy }); }, [key, dirty, action.busy, onPendingChange]);
  useEffect(() => () => onPendingChange(key, { dirty: false, busy: false }), [key, onPendingChange]);
  const change = (field: SetValue, value: string) => { if (!disabled) setForm(current => ({ ...current, [field]: field === 'notes' ? value : value === '' ? null : Number(value) })); };
  // 更新本组表单字段
  const save = () => action.act(async () => {
  // 保存本组训练记录
    if (readOnly || (recorded && !dirty) || (form.reps == null && form.duration_seconds == null)) return;
    const { item_id, set_index, weight_kg, reps, duration_seconds, effort, notes } = form;
    const row = await put<TrainingSet>(`/sessions/${sessionId}/sets/${encodeURIComponent(key)}`, { item_id, set_index, weight_kg, reps, duration_seconds, effort, notes });
    if (!mounted.current) return;
    setForm(row); setSavedForm(row); onSaved(row);
  });
  return <div className={`quick-set ${recorded ? 'is-checked' : ''}`}>
    <div className="quick-set-line"><span className="set-number">{targetLabel({ kind: initial.kind || 'working', drop_parent: initial.drop_parent }, form.set_index)}</span><span className="set-target">{form.weight_kg != null ? `${form.weight_kg} kg · ` : ''}{form.reps != null ? `${form.reps} 次` : form.duration_seconds != null ? `${form.duration_seconds} 秒` : '次数待填写'}</span><button type="button" className={`set-check ${recorded && !dirty ? 'checked' : ''}`} disabled={disabled || (recorded && !dirty) || (form.reps == null && form.duration_seconds == null)} aria-label={recorded && !dirty ? `第 ${form.set_index} 组已完成` : dirty && recorded ? `保存第 ${form.set_index} 组修改` : `完成第 ${form.set_index} 组`} onClick={() => void save()}>{recorded && !dirty ? <Check size={20}/> : <Circle size={20}/>}<span>{action.busy ? '保存中' : recorded && !dirty ? '已完成' : dirty && recorded ? '保存修改' : '完成'}</span></button></div>
    <details className="set-adjustments" open={expanded} onToggle={event => setExpanded(event.currentTarget.open)}><summary>{readOnly ? '查看实际记录' : '修改本组重量、次数与感受'}{dirty && <span className="tag amber">未保存</span>}<ChevronDown size={13}/></summary><div className="set-fields"><label><span>重量 kg</span><input type="number" min="0" max="1000" step="0.25" inputMode="decimal" disabled={disabled} value={form.weight_kg ?? ''} onChange={e => change('weight_kg', e.target.value)}/></label><label><span>实际次数</span><input type="number" min="1" max="10000" inputMode="numeric" disabled={disabled} value={form.reps ?? ''} onChange={e => change('reps', e.target.value)}/></label><label><span>费力程度 /10</span><input type="number" min="0" max="10" step="0.5" disabled={disabled} value={form.effort ?? ''} onChange={e => change('effort', e.target.value)}/></label>{form.duration_seconds != null && <label><span>计时 秒</span><input type="number" min="1" max="86400" disabled={disabled} value={form.duration_seconds ?? ''} onChange={e => change('duration_seconds', e.target.value)}/></label>}</div><label><span>本组感受（可选）</span><input maxLength={2000} value={form.notes} disabled={disabled} placeholder="状态、动作感受…" onChange={e => change('notes', e.target.value)}/></label>{dirty && <button type="button" className="button secondary small" disabled={disabled || (form.reps == null && form.duration_seconds == null)} onClick={() => void save()}><Save size={14}/>{recorded ? '保存本组修改' : '保存并完成本组'}</button>}</details>{action.feedback}
  </div>;
}

function PreparedAction({ item, index, setup, sets, previous, sessionId, source, open, completed, disabled, onOpen, onSaved, onPendingChange, onPlay }: {
  item: Item; index: number; setup: SetupRow; sets: TrainingSet[]; previous: TrainingSet[]; sessionId: string; source: string | null;
  open: boolean; completed: boolean; disabled: boolean; onOpen: () => void; onSaved: (row: TrainingSet) => void;
  onPendingChange: (key: string, pending: TrainingPending) => void; onPlay: (clip: Clip) => void;
}) {
  // 展示本次编辑后的次数 / RM 目标，并保留原视频证据和实际完成记录。
  const own = sets.filter(row => row.item_id === item.id).sort((a, b) => a.set_index - b.set_index);
  const target = setup.sets || 0, done = Array.from({ length: target }, (_, i) => own.some(row => row.set_index === i + 1)).filter(Boolean).length;
  const rows: TrainingSet[] = completed ? own : Array.from({ length: Math.max(target, ...own.map(row => row.set_index)) }, (_, i) => {
    // 每段重量取自己的预设；热身次数独立填写，不继承正式组次数。
    const preset = setup.set_targets?.[i];
    return own.find(row => row.set_index === i + 1) || { item_id: item.id, set_index: i + 1,
      kind: preset?.kind || 'working', drop_parent: preset?.drop_parent,
      weight_kg: preset ? preset.weight_kg : setup.weight_kg,
      reps: preset?.kind === 'warmup' ? preset.reps ?? null : preset?.reps ?? setup.reps,
      duration_seconds: setup.duration_seconds, effort: null, notes: '' };
  });
  const past = previous.filter(row => row.item_id === item.id);
  return <section className={`training-item prepared-action ${done >= target && target > 0 ? 'action-complete' : ''}`} id={`training-action-${item.id}`}>
    <button type="button" className="action-toggle" aria-expanded={open} onClick={onOpen}><span className="index">{done >= target && target > 0 ? <CheckCircle2 size={23}/> : String(index + 1).padStart(2, '0')}</span><span className="action-title"><strong>{item.name}{item.variant && <small> · {item.variant}</small>}</strong><span>{item.equipment || '徒手 / 未说明器械'}{item.role === 'alternative' ? ' · 本次选择平替' : ''}</span></span><span className="action-progress">{done}/{target} 组</span><ChevronDown size={17} className={open ? 'rotated' : ''}/></button>
    <div className="prepared-action-body" hidden={!open}>
      <div className="action-toolbar"><span>{setup.set_targets?.length ? '重量按组设置 · ' : setup.weight_kg != null ? `${setup.weight_kg} kg · ` : ''}{setup.prescription ? `每组 ${setup.prescription}` : setup.reps != null ? `每组 ${setup.reps} 次` : setup.duration_seconds != null ? `每组 ${setup.duration_seconds} 秒` : '次数待填写'}</span>{source && item.start_seconds != null && <button type="button" className="text-button" onClick={() => onPlay({ source, at: item.start_seconds!, end: item.end_seconds, title: item.name })}><Play size={14}/>看示范</button>}</div>
      {setup.cue_notes && <p className="personal-cue">{setup.cue_notes}</p>}
      {past.length > 0 && <p className="previous-performance">上次：{past.map(row => `${row.kind === 'warmup' ? '热身 ' : row.kind === 'drop' ? '递减 ' : '正式 '}${row.weight_kg != null ? `${row.weight_kg} kg × ` : ''}${row.reps != null ? `${row.reps} 次` : `${row.duration_seconds} 秒`}`).join(' · ')}</p>}
      {(item.cues.length > 0 || item.reps || item.intensity || item.rest_seconds) && <details className="training-cues"><summary>动作要点与训练参数</summary><ul>{item.cues.map((cue, i) => <li key={i}><EvidenceView evidence={cue} source={source} onPlay={onPlay}/></li>)}</ul>{(item.reps || item.intensity) && <p>原视频次数 / RM <RepetitionEvidence reps={item.reps} intensity={item.intensity} source={source} onPlay={onPlay}/></p>}{item.rest_seconds && <p>原视频休息说明 <EvidenceView evidence={item.rest_seconds} source={source} suffix=" 秒" onPlay={onPlay}/></p>}</details>}
      {rows.map(row => <QuickSet key={`${item.id}-${row.set_index}`} initial={row} sessionId={sessionId} readOnly={completed || disabled} onSaved={onSaved} onPendingChange={onPendingChange}/>)}
      {!completed && target > 0 && done >= target && <p className="action-done"><Check size={15}/>此动作已完成</p>}
    </div>
  </section>;
}

export function TrainingPage({ sessionId, onBack, onPendingChange }: {
// 单次训练记录页面，管理各组表现与完成状态
  sessionId: string; onBack: () => void; onPendingChange: (pending: TrainingPending) => void;
}) {
  const { data, error, setData } = useResource<SessionDetail>(() => api(`/sessions/${sessionId}`), sessionId);
  const [clip, setClip] = useState<Clip | null>(null), [feedback, setFeedback] = useState('');
  const [activeItem, setActiveItem] = useState<string | null>(null), initialized = useRef('');
  const latestData = useRef(data), latestActive = useRef(activeItem);
  latestData.current = data; latestActive.current = activeItem;
  const [pendingSets, setPendingSets] = useState<Record<string, TrainingPending>>({});
  const [recordsOpen, setRecordsOpen] = useState(false), [recordsBusy, setRecordsBusy] = useState(false);
  const action = useAction();
  const completed = data?.session.status === 'completed';
  const dirtyCount = Object.values(pendingSets).filter(state => state.dirty).length;
  const savingSets = Object.values(pendingSets).some(state => state.busy);
  const dirty = !completed && (dirtyCount > 0 || feedback !== '');
  const busy = savingSets || action.busy || recordsBusy;
  const updatePending = useCallback((key: string, state: TrainingPending) => {
  // 更新各组未保存/保存中的状态
    setPendingSets(current => {
      if (!state.dirty && !state.busy) {
        if (!(key in current)) return current;
        const next = { ...current }; delete next[key]; return next;
      }
      if (current[key]?.dirty === state.dirty && current[key]?.busy === state.busy) return current;
      return { ...current, [key]: state };
    });
  }, []);
  const saveSet = useCallback((row: TrainingSet) => {
  // 保存一组训练记录并自动推进到下一动作
    const currentData = latestData.current;
    if (!currentData) return;
    const saved = [...currentData.sets.filter(set => set.item_id !== row.item_id || set.set_index !== row.set_index), row];
    latestData.current = { ...currentData, sets: saved };
    setData(latestData.current);
    const preset = currentData.session.setup?.find(entry => entry.item_id === row.item_id);
    const complete = preset?.sets && Array.from({ length: preset.sets }, (_, i) => saved.some(set => set.item_id === row.item_id && set.set_index === i + 1)).every(Boolean);
    if (complete && latestActive.current === row.item_id) {
      const currentIndex = currentData.plan.items.findIndex(item => item.id === row.item_id);
      const remaining = [...currentData.plan.items.slice(currentIndex + 1), ...currentData.plan.items.slice(0, currentIndex)].find(item => {
        const target = currentData.session.setup?.find(entry => entry.item_id === item.id)?.sets;
        return target && Array.from({ length: target }, (_, i) => saved.some(set => set.item_id === item.id && set.set_index === i + 1)).some(value => !value);
      });
      if (remaining) setActiveItem(remaining.id);
    }
  }, [setData]);
  useEffect(() => {
    if (!data || initialized.current === sessionId) return;
    initialized.current = sessionId;
    const next = data.plan.items.find(item => {
      const target = data.session.setup?.find(row => row.item_id === item.id)?.sets;
      return target && data.sets.filter(row => row.item_id === item.id && row.set_index <= target).length < target;
    });
    setActiveItem(next?.id || data.plan.items[0]?.id || null);
  }, [data, sessionId]);
  useEffect(() => { if (activeItem) document.getElementById(`training-action-${activeItem}`)?.scrollIntoView({ behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth', block: 'nearest' }); }, [activeItem]);
  useEffect(() => { onPendingChange({ dirty, busy }); }, [dirty, busy, onPendingChange]);
  useEffect(() => () => onPendingChange({ dirty: false, busy: false }), [onPendingChange]);
  useEffect(() => {
    if (!dirty && !busy) return;
    const beforeUnload = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = ''; };
    window.addEventListener('beforeunload', beforeUnload);
    return () => window.removeEventListener('beforeunload', beforeUnload);
  }, [dirty, busy]);
  if (!data) return <><Back onClick={onBack}>训练记录</Back><ErrorBox error={error}/>{!error && <Loading/>}</>;
  const { session, plan, sets, previous_sets } = data;
  if (session.sheet_id && !completed) return <FocusTraining data={data} onChange={setData} onBack={onBack} onPendingChange={onPendingChange}/>;
  return <><Back onClick={onBack}>训练记录</Back><SectionHead eyebrow={completed ? 'SESSION COMPLETED' : 'IN YOUR OWN PACE'} title={plan.title} subtitle={`${date(session.created_at)} · ${sets.length} 组已记录`}>{completed && <span className="complete-label"><CheckCircle2 size={18}/>训练已完成</span>}<button className="button secondary" disabled={busy || dirtyCount > 0} onClick={() => setRecordsOpen(true)}><Trash2 size={17}/>管理组记录</button></SectionHead>
    <div className="training-tip">{completed ? '以下是这次实际完成的训练。' : session.setup?.length ? '每完成一组点一下勾，动作完成后自动切换下一项。重量或次数有变化时，展开修改本组。' : '这是一份较早的训练记录。填写实际表现后，单独保存每组。'}</div>
    {dirtyCount > 0 && <div className="notice neutral" role="status">还有 {dirtyCount} 组修改未保存，请先点击相应组的保存按钮，再完成训练。</div>}
    <div className="training-items">{plan.items.map((item, index) => {
      const sourceId = item.source_id || plan.source_id;
      const setup = session.setup?.find(row => row.item_id === item.id);
      if (setup) return <PreparedAction key={item.id} item={item} index={index} setup={setup} sets={sets} previous={previous_sets} sessionId={sessionId} source={sourceId} open={activeItem === item.id} completed={Boolean(completed)} disabled={action.busy} onOpen={() => setActiveItem(activeItem === item.id ? null : item.id)} onSaved={saveSet} onPendingChange={updatePending} onPlay={setClip}/>;
      const ownSets = sets.filter(set => set.item_id === item.id).sort((a, b) => a.set_index - b.set_index);
      const previous = previous_sets.filter(set => set.item_id === item.id);
      const nextIndex = ownSets.length ? Math.max(...ownSets.map(set => set.set_index)) + 1 : 1;
      const displayedSets = completed || nextIndex > 100 ? ownSets : [...ownSets, { item_id: item.id, set_index: nextIndex, weight_kg: null, reps: null, duration_seconds: null, effort: null, notes: '' }];
      return <section className="training-item" key={item.id}>
        <div className="training-item-head"><span className="index">{String(index + 1).padStart(2, '0')}</span><div><h2>{item.name}{item.variant && <small> · {item.variant}</small>}</h2><span className="muted">{item.equipment || '无器械说明'}{item.group && ` · ${item.group}`}</span></div>{sourceId && item.start_seconds != null && <button type="button" className="button secondary small" onClick={() => setClip({ source: sourceId, at: item.start_seconds!, end: item.end_seconds, title: item.name })}><Play size={15}/>示范</button>}</div>
        <div className="training-prescription"><span>计划</span><span>组数 <EvidenceView evidence={item.sets} source={sourceId} onPlay={setClip}/></span><span>次数 <EvidenceView evidence={item.reps} source={sourceId} onPlay={setClip}/></span>{item.rest_seconds && <span>休息 <EvidenceView evidence={item.rest_seconds} suffix=" 秒" source={sourceId} onPlay={setClip}/></span>}</div>
        {previous.length > 0 && <p className="previous-performance">上次记录：{previous.map(set => `${set.weight_kg != null ? `${set.weight_kg} kg × ` : ''}${set.reps != null ? `${set.reps} 次` : `${set.duration_seconds} 秒`}`).join(' · ')}</p>}
        {item.cues.length > 0 && <details className="training-cues"><summary>查看 {item.cues.length} 条动作要点</summary><ul>{item.cues.map((cue, i) => <li key={i}><EvidenceView evidence={cue} source={sourceId} onPlay={setClip}/></li>)}</ul></details>}
        {displayedSets.map(set => <SetForm key={`${item.id}-${set.set_index}`} initial={set} sessionId={sessionId} onSaved={saveSet} onPendingChange={updatePending} readOnly={Boolean(completed) || action.busy}/>)}
      </section>;
    })}</div>
    {completed ? session.feedback && <aside className="plan-notes"><h3>本次感受</h3><p>{session.feedback}</p></aside> : <section className="finish-session"><label><span>这次练得怎么样？</span><textarea value={feedback} onChange={e => setFeedback(e.target.value)} disabled={action.busy} maxLength={5000} placeholder="今天的状态、想调整的地方，下次回来看看。" rows={3}/></label>{action.feedback}<button className="button primary" disabled={busy || sets.length === 0 || dirtyCount > 0} onClick={() => action.act(async () => {
      if (dirtyCount > 0 || savingSets) return;
      const updated = await post<Session>(`/sessions/${sessionId}/complete`, { feedback });
      setData(current => current ? { ...current, session: updated } : current);
    }, '本次训练已保存。')}><CheckCircle2 size={18}/>{action.busy ? '正在保存…' : `完成训练 · ${sets.length} 组`}</button></section>}
    {recordsOpen && <Modal title="管理组记录" onClose={() => { if (!recordsBusy) setRecordsOpen(false); }}><TrainingRecords data={data} onChange={setData} onBusyChange={setRecordsBusy}/></Modal>}
    {clip && <VideoModal clip={clip} onClose={() => setClip(null)}/>}</>;
}
