import { useState } from 'react';
import { ArrowUpRight, BookOpen, ChevronRight, Copy, Dumbbell, Edit3, ListOrdered, Play, Plus, RotateCcw, Sparkles, Trash2 } from 'lucide-react';
import { api, post, put } from './api';
import Editor from './Editor';
import TrainingSetupModal from './TrainingSetup';
import { PlanHandoff } from './XunjiBridge';
import type { Draft, Item, Plan, Suggestion } from './types';
import { Back, date, Empty, ErrorBox, EvidenceView, RepetitionEvidence, Loading, Modal, SectionHead, time, useAction, useResource, VideoModal } from './ui';
import type { Clip } from './ui';
import type { PlanFilter } from './navigation';

export const mainItems = (items: Item[]) => items.filter(item => (item.role || 'main') === 'main');
// 筛选进入训练单的主动作，平替与参考资料另行展示。

export function ItemView({ item, index, source, onPlay }: { item: Item; index: number; source: string | null; onPlay: (clip: Clip) => void }) {
// 展示单个动作的组数、次数与要点证据
  source = item.source_id || source;
  const unresolved = [...item.cues, ...(item.source_notes || []), item.sets, item.reps, item.intensity, item.rationale, item.relationship].some(e => e?.needs_review || (e?.kind === 'inferred' && !e.reviewed));
  return <details className="movement" open={index === 0}>
    <summary><span className="index">{item.role === 'alternative' ? '↔' : String(index + 1).padStart(2, '0')}</span><span className="movement-heading"><strong>{item.name}{item.variant && <small> · {item.variant}</small>}</strong><span>{item.equipment || '无器械说明'}{item.group && ` · ${item.group}`}</span></span>{unresolved && <span className="tag amber">待确认</span>}<ChevronRight size={17} className="disclosure"/></summary>
    <div className="movement-content">
      <div className="prescription-grid compact"><div><span className="small-label">组数</span><EvidenceView evidence={item.sets} source={source} onPlay={onPlay}/></div><div><span className="small-label">每组次数 / RM</span><RepetitionEvidence reps={item.reps} intensity={item.intensity} source={source} onPlay={onPlay}/></div></div>
      {item.relationship && <div className="rationale"><span className="small-label">替换条件与依据</span><EvidenceView evidence={item.relationship} source={source} onPlay={onPlay}/></div>}
      {item.cues.length > 0 && <div className="movement-cues"><h4>动作要点</h4><ul>{item.cues.map((cue, i) => <li key={i}><EvidenceView evidence={cue} source={source} onPlay={onPlay}/>{cue.quote && <blockquote>{cue.quote}</blockquote>}</li>)}</ul></div>}
      {item.rationale && <div className="rationale"><span className="small-label">为什么这样安排</span><EvidenceView evidence={item.rationale} source={source} onPlay={onPlay}/></div>}
      {!!item.source_notes?.length && <details className="optional-prescription"><summary>博主实际表现、举例与个人说明（不作为默认处方）</summary>{item.source_notes.map((note, i) => <p key={i}><EvidenceView evidence={note} source={source} onPlay={onPlay}/></p>)}</details>}
      {!!item.demonstrations?.length && <details className="optional-prescription"><summary>查看其他讲解与示范片段（{item.demonstrations.length}）</summary>{item.demonstrations.map((clip, i) => <button className="time-link" type="button" key={i} onClick={() => onPlay({source:clip.source_id || source || '', at:clip.start_seconds, end:clip.end_seconds, title:item.name})}>{time(clip.start_seconds)}{clip.end_seconds != null && `–${time(clip.end_seconds)}`}</button>)}</details>}
      {(item.duration_seconds || item.rest_seconds) && <details className="optional-prescription"><summary>查看计时与休息说明</summary>{item.duration_seconds && <p>计时动作 <EvidenceView evidence={item.duration_seconds} suffix=" 秒" source={source} onPlay={onPlay}/></p>}{item.rest_seconds && <p>组间休息 <EvidenceView evidence={item.rest_seconds} suffix=" 秒" source={source} onPlay={onPlay}/></p>}</details>}
      {source && item.start_seconds != null && <button className="button clip-button" onClick={() => onPlay({ source, at: item.start_seconds!, end: item.end_seconds, title: item.name })}><Play size={16}/>回看示范<span className="mono">{time(item.start_seconds)}</span></button>}
    </div>
  </details>;
}

export function PlanContext({ draft, source, onPlay }: { draft: Draft; source: string | null; onPlay: (clip: Clip) => void }) {
  // 简短总览、组合及真实疑点分开呈现，原始章节保留在来源面板。
  const kinds = {workout:'训练安排',training_log:'博主训练日记',tutorial:'动作教学',mixed:'综合内容'};
  return <><section className="video-overview"><div className="inline-heading"><h3>视频总览</h3>{draft.video_kind && <span className="tag quiet">{kinds[draft.video_kind]}</span>}</div>{draft.summary && <p>{draft.summary}</p>}{draft.video_kind === 'tutorial' && <p className="muted">这份资料侧重动作教学。采用训练时，请自行确认组数、次数 / RM 和重量。</p>}<ul>{draft.overview?.slice(0,5).map((evidence, i) => <li key={i}><EvidenceView evidence={evidence} source={source} onPlay={onPlay}/></li>)}</ul>{(draft.overview?.length || 0)>5 && <details><summary>其余来源说明（{draft.overview!.length-5}）</summary><ul>{draft.overview!.slice(5).map((e,i)=><li key={i}><EvidenceView evidence={e} source={source} onPlay={onPlay}/></li>)}</ul></details>}
  {!!draft.combinations?.length && <div className="combination-list">{draft.combinations.map(group=><div className="notice neutral" key={group.id}><div><strong>{group.title}</strong><p>{group.item_ids.map(identity=>draft.items.find(item=>item.id===identity)?.name || '待关联动作').join(' → ')} · {group.kind==='sequence'?'依次完成':'按轮交替'}</p><span>组合整体组数：<EvidenceView evidence={group.sets} source={source} onPlay={onPlay}/></span></div></div>)}</div>}
  {!!draft.issues?.length && <details open className="source-evidence"><summary>需要核对的具体问题（{draft.issues.length}）</summary>{draft.issues.map((issue,i)=><p key={i}><EvidenceView evidence={issue} source={source} onPlay={onPlay}/>{issue.quote&&<small> 原句：{issue.quote}</small>}</p>)}</details>}</section></>;
}

export function PlanMovements({ items, source, onPlay, choices: selectedChoices, onChoicesChange }: { items: Item[]; source: string | null; onPlay: (clip: Clip) => void; choices?: Record<string, string>; onChoicesChange?: (choices: Record<string, string>) => void }) {
// 展示动作列表并支持平替动作选择
  const [localChoices, setLocalChoices] = useState<Record<string, string>>({});
  const choices = selectedChoices || localChoices;
  const choose = (mainId: string, itemId: string) => { const next = { ...choices, [mainId]: itemId }; if (onChoicesChange) onChoicesChange(next); else setLocalChoices(next); };
  // 记录某个环节选中的平替动作
  return <div className="movement-list">{mainItems(items).map((main, index) => {
    const alternatives = items.filter(item => item.role === 'alternative' && item.alternative_to === main.id);
    const selected = alternatives.find(item => item.id === choices[main.id]) || main;
    return <div className="movement-options" key={main.id}>{alternatives.length > 0 && <div className="alternative-picker"><span className="small-label">此环节选择一个动作</span><div className="choice-buttons">{[main, ...alternatives].map(item => <button key={item.id} aria-pressed={selected.id === item.id} className={selected.id === item.id ? 'selected' : ''} onClick={() => choose(main.id, item.id)}>{item.id === main.id ? '原动作' : '平替'} · {item.name}{item.variant && ` · ${item.variant}`}</button>)}</div></div>}<ItemView key={selected.id} item={selected} index={index} source={source} onPlay={onPlay}/></div>;
  })}{items.filter(item => item.role === 'reference').length>0 && <section><h3>个人准备与参考内容</h3><p className="muted">作为来源保留，不自动加入必做顺序。</p>{items.filter(item=>item.role==='reference').map((item,i)=><ItemView key={item.id} item={item} index={i+1} source={source} onPlay={onPlay}/>)}</section>}{items.filter(item => item.role === 'alternative' && !items.some(parent => (parent.role || 'main') === 'main' && parent.id === item.alternative_to)).map(item => <div className="notice neutral" key={item.id}>平替动作“{item.name}”尚未关联原动作，请在编辑中核对。</div>)}</div>;
}

export function PlansPage({ onOpen, filter: selectedFilter, onFilterChange }: { onOpen: (id: string) => void; filter?: PlanFilter; onFilterChange?: (filter: PlanFilter) => void }) {
// 训练计划列表页，侧栏与页内筛选同步，保留恢复与手动编排。
  const { data, error, reload } = useResource<Plan[]>(() => api('/plans'));
  const [localFilter, setLocalFilter] = useState<PlanFilter>('all'), [creating, setCreating] = useState(false);
  const filter = selectedFilter ?? localFilter;
  function setFilter(value: PlanFilter) {
    // 页内分段切换同步导航高亮，独立使用时仍维护本地状态。
    setLocalFilter(value); onFilterChange?.(value);
  }
  const deleted = useResource<Plan[]>(() => filter === 'deleted' ? api('/plans?deleted=true') : Promise.resolve([]), filter === 'deleted' ? 'deleted' : 'active');
  const action = useAction();
  const showingDeleted = filter === 'deleted';
  const list = showingDeleted ? deleted.data : data;
  const listError = showingDeleted ? deleted.error : error;
  const plans = showingDeleted ? list : list?.filter(p => filter === 'all' || p.kind === filter);
  return <>
    <SectionHead eyebrow="YOUR TRAINING, WITH CONTEXT" title="训练计划" subtitle="每一个动作，都有迹可循。">
      <button className="button secondary" onClick={() => setCreating(true)}><Plus size={17}/>手动编排</button>
    </SectionHead>
    <div className="overview-strip"><div><span className="overview-number">{data?.length ?? '—'}</span><span>份训练计划</span></div><div><span className="overview-number">{data?.filter(p => p.kind === 'personal').length ?? '—'}</span><span>份个人方案</span></div><p>博主原计划、你的调整、实际完成<br/>各自保留，持续积累。</p></div>
    <div className="section-toolbar plan-filters"><div className="segmented">{([['all', '全部'], ['original', '博主原计划'], ['personal', '个人方案'], ['deleted', '已删除']] as const).map(([key, label]) => <button key={key} className={filter === key ? 'active' : ''} onClick={() => setFilter(key)}>{label}</button>)}</div><span className="muted">{plans?.length || 0} 份计划</span></div>
    {showingDeleted && <p className="muted deleted-help">已删除的计划可以恢复。训练记录、动作 Wiki 和来源视频仍保留。</p>}
    <ErrorBox error={listError}/>{!creating && action.feedback}
    {!list && !listError ? <Loading/> : plans?.length ? <div className="plan-grid">{plans.map((p, index) => showingDeleted ?
      <article className="plan-card deleted-plan" key={p.id}>
        <div className="plan-card-top"><span className="tag quiet">已删除 · {p.kind === 'personal' ? '个人方案' : '博主原计划'}</span><Trash2 size={16}/></div>
        <h2>{p.title}</h2><p>{mainItems(p.items).map(i => i.name).slice(0, 3).join(' / ')}</p>
        <div className="plan-card-foot"><span>{date(p.deleted_at)} 删除</span><button type="button" className="button secondary small" disabled={action.busy} aria-label={`恢复计划：${p.title}`} onClick={() => void action.act(async () => { await post(`/plans/${p.id}/restore`); reload(); deleted.reload(); }, '计划已恢复，可在“全部”中查看。')}><RotateCcw size={15}/>恢复计划</button></div>
      </article> :
      <button className="plan-card" key={p.id} onClick={() => onOpen(p.id)}>
        <div className="plan-card-top"><span className={`tag ${p.kind === 'personal' ? 'lime' : 'quiet'}`}>{p.kind === 'personal' ? '个人方案' : '博主原计划'}</span><span className="plan-number">{String(index + 1).padStart(2, '0')}</span></div>
        <h2>{p.title}</h2><p>{mainItems(p.items).map(i => i.name).slice(0, 3).join(' / ')}{mainItems(p.items).length > 3 && ' …'}</p>
        <div className="plan-card-foot"><span><ListOrdered size={16}/>{mainItems(p.items).length} 个训练环节<span className="dot">·</span>{date(p.created_at)}</span><span className="round-arrow"><ArrowUpRight size={18}/></span></div>
      </button>)}</div> :
      <Empty icon={showingDeleted ? <Trash2 size={32}/> : <Dumbbell size={34}/>} title={showingDeleted ? '没有已删除的计划' : data?.length ? '这里还没有计划' : '准备你的第一份训练方案'} text={showingDeleted ? '在计划详情中删除后，可在这里恢复。' : '让 Agent 帮你准备训练候选，或手动编排个人方案。'}>
        {!showingDeleted && <button className="button primary" onClick={() => setCreating(true)}><Plus size={17}/>手动编排个人方案</button>}
      </Empty>}
    {creating && <Modal title="手动编排个人方案" onClose={() => setCreating(false)} wide>{action.feedback}<Editor initial={{ title: '', items: [], notes: [] }} busy={action.busy} allowLibrary onSave={draft => action.act(async () => { const plan = await post<Plan>('/plans', draft); setCreating(false); reload(); onOpen(plan.id); })}/></Modal>}
  </>;
}

function DeletePlanModal({ plan, onClose, onDeleted }: { plan: Plan; onClose: () => void; onDeleted: () => void }) {
// 删除训练计划的确认弹窗
  const action = useAction();
  return <Modal title="删除这份训练计划？" onClose={() => { if (!action.busy) onClose(); }}>
    <p className="delete-plan-title">{plan.title}</p>
    <p className="muted">计划将移入“已删除”，你可以随时恢复。已有训练记录、动作 Wiki 和来源视频会保留。</p>
    {action.feedback}
    <div className="modal-footer"><button type="button" className="button secondary" disabled={action.busy} onClick={onClose}>取消</button><button type="button" className="button secondary danger" disabled={action.busy} onClick={() => void action.act(async () => { await api(`/plans/${plan.id}`, { method: 'DELETE' }); onDeleted(); })}><Trash2 size={16}/>{action.busy ? '正在删除…' : '确认删除'}</button></div>
  </Modal>;
}

export function PlanPage({ planId, onBack, onOpen, onSession }: { planId: string; onBack: () => void; onOpen: (id: string) => void; onSession: (id: string) => void }) {
// 单个训练计划详情页
  const { data: plan, error, reload } = useResource<Plan>(() => api(`/plans/${planId}`), planId);
  const [editing, setEditing] = useState(false), [suggesting, setSuggesting] = useState(false), [request, setRequest] = useState(''), [suggestion, setSuggestion] = useState<Suggestion | null>(null), [clip, setClip] = useState<Clip | null>(null);
  const [deleting, setDeleting] = useState(false), [handoff, setHandoff] = useState(false);
  const action = useAction(); const [starting, setStarting] = useState(false), [choices, setChoices] = useState<Record<string, string>>({});
  if (!plan) return <><Back onClick={onBack}>训练计划</Back><ErrorBox error={error}/>{!error && <Loading/>}</>;
  return <><Back onClick={onBack}>训练计划</Back><SectionHead eyebrow={plan.kind === 'personal' ? 'PERSONAL PLAN' : 'CREATOR ORIGINAL'} title={plan.title} subtitle={`${mainItems(plan.items).length} 个训练环节 · ${date(plan.created_at)}${plan.parent_plan_id ? ' · 基于已有计划调整' : ''}`}><button className="button primary" disabled={action.busy || !mainItems(plan.items).length} onClick={() => setHandoff(true)}><ArrowUpRight size={17}/>交付到训记</button></SectionHead>{action.feedback}<div className="plan-actions"><button className="button secondary" disabled={action.busy || !mainItems(plan.items).length} onClick={() => setStarting(true)}><Play size={16}/>本地训练</button>{plan.kind === 'personal' && <button className="button secondary" onClick={() => setEditing(true)}><Edit3 size={16}/>编辑方案</button>}<button className="button secondary" disabled={action.busy} onClick={() => action.act(async () => { const cloned = await post<Plan>(`/plans/${plan.id}/clone`); onOpen(cloned.id); })}><Copy size={16}/>复制为个人方案</button><button className="button secondary" onClick={() => { setSuggesting(true); setSuggestion(null); }}><Sparkles size={16}/>申请 AI 调整</button><button type="button" className="button secondary danger" disabled={action.busy} onClick={() => setDeleting(true)}><Trash2 size={16}/>删除计划</button></div>{plan.kind === 'original' && <div className="source-banner"><BookOpen size={18}/><span>博主原计划 · 保留原始编排与证据。需要修改时，可复制为自己的方案。</span></div>}<PlanContext draft={plan} source={plan.source_id} onPlay={setClip}/><PlanMovements items={plan.items} source={plan.source_id} onPlay={setClip} choices={choices} onChoicesChange={setChoices}/>{plan.notes.filter(Boolean).length > 0 && <aside className="plan-notes"><h3>计划备注</h3>{plan.notes.filter(Boolean).map((note, i) => <p key={i}>{note}</p>)}</aside>}{editing && <Modal title="编辑个人方案" wide onClose={() => setEditing(false)}>{action.feedback}<Editor initial={plan} busy={action.busy} allowLibrary onSave={draft => action.act(async () => { await put(`/plans/${plan.id}`, { title: draft.title, items: draft.items, notes: draft.notes, overview: draft.overview || [], intensity: draft.intensity || [] }); setEditing(false); reload(); }, '个人方案已保存。')}/></Modal>}{suggesting && <Modal title="根据今天的情况调整" wide onClose={() => setSuggesting(false)}><p className="muted">建议会单独保存。确认采用后生成个人方案，原计划继续保留。</p>{action.feedback}{!suggestion ? <><label><span>今天想怎么练？</span><textarea rows={4} value={request} onChange={e => setRequest(e.target.value)} placeholder="例如：今天只有 40 分钟，高位下拉器械被占用，想用已保存的动作替换。" maxLength={2000}/></label><button className="button primary" disabled={action.busy || !request.trim()} onClick={() => action.act(async () => { setSuggestion(await post<Suggestion>(`/plans/${plan.id}/suggestions`, { request })); })}><Sparkles size={16}/>{action.busy ? '结合资料与动作库分析中…' : '生成调整建议'}</button></> : <div className="suggestion"><span className="tag amber">AI 建议 · 等待你确认</span><h3>{suggestion.title || '调整建议'}</h3>{suggestion.changes?.map((change, i) => <div className="suggestion-change" key={i}>{typeof change === 'string' ? <p>{change}</p> : <><strong>{change.description}</strong><p>{change.reason}</p>{change.source_ids?.length ? <span className="small-label">依据：{change.source_ids.join('、')}</span> : null}</>}</div>)}{suggestion.missing_information?.length ? <div className="notice neutral"><span>尚缺信息：{suggestion.missing_information.join('；')}</span></div> : null}{suggestion.notes?.map((note, i) => <p key={i}>{note}</p>)}{suggestion.items && <PlanMovements items={suggestion.items} source={plan.source_id} onPlay={setClip}/>}<div className="modal-footer"><button className="button secondary" disabled={action.busy} onClick={() => setSuggestion(null)}>重新描述需求</button><button className="button primary" disabled={action.busy || !!suggestion.missing_information?.length} onClick={() => action.act(async () => { const adopted = await post<Plan>(`/suggestions/${suggestion.id}/adopt`); setSuggesting(false); onOpen(adopted.id); })}>{action.busy ? '生成中…' : '确认采用，生成个人方案'}</button></div></div>}</Modal>}{deleting && <DeletePlanModal plan={plan} onClose={() => setDeleting(false)} onDeleted={onBack}/>} {handoff && <PlanHandoff plan={plan} choices={choices} onClose={() => setHandoff(false)} onPlay={setClip}/>} {starting && <TrainingSetupModal plan={plan} initialChoices={choices} onClose={() => setStarting(false)} onSession={onSession} onPlay={setClip}/>} {clip && <VideoModal clip={clip} onClose={() => setClip(null)}/>}</>;
}
