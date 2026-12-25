import { useDeferredValue, useState } from 'react';
import { BookOpen, Check, Download, Play, Search, Save } from 'lucide-react';
import { api, downloadWiki, put } from './api';
import type { Exercise } from './types';
import { Empty, ErrorBox, EvidenceView, Loading, Modal, SectionHead, time, useAction, useResource, VideoModal } from './ui';
import type { Clip } from './ui';
import type { LibraryMode } from './navigation';

import ReferenceLibrary from './ReferenceLibrary';

export default function LibraryPage({mode: selectedMode,onModeChange}:{mode?:LibraryMode;onModeChange?:(mode:LibraryMode)=>void}) {
  // Wiki 与参考库来源独立，侧栏快捷入口和页内切换保持同步。
  const [localMode,setLocalMode]=useState<LibraryMode>('saved');
  const mode=selectedMode??localMode;
  function setMode(value:LibraryMode) {
    // 更新当前模式；页面由导航控制时同时通知父组件。
    setLocalMode(value);onModeChange?.(value);
  }
  return <><div className="library-modes"><button className={`button ${mode==='saved'?'primary':'secondary'}`} onClick={()=>setMode('saved')}>我的视频动作</button><button className={`button ${mode==='reference'?'primary':'secondary'}`} onClick={()=>setMode('reference')}>动作参考库</button></div>{mode==='saved'?<SavedWiki/>:<ReferenceLibrary/>}</>;
}

function SavedWiki() {
// 动作资料库页面，支持搜索与导出
  const [query, setQuery] = useState(''), [selected, setSelected] = useState<Exercise | null>(null), [clip, setClip] = useState<Clip | null>(null);
  const search = useDeferredValue(query); const library = useResource<Exercise[]>(() => api(`/exercises?q=${encodeURIComponent(search)}`), search); const action = useAction();
  return <><SectionHead eyebrow="A LIBRARY THAT REMEMBERS WHY" title="动作 Wiki" subtitle="动作、变式与各自的讲解，一起保存。"><button className="button secondary" disabled={action.busy || !library.data?.length} onClick={() => action.act(downloadWiki, '已生成 Markdown 动作资料，可解压导入 Obsidian。')}><Download size={17}/>导出到 Obsidian</button></SectionHead><div className="search-field"><Search size={19}/><input aria-label="搜索动作" value={query} onChange={e => setQuery(e.target.value)} placeholder="搜索动作、别名或器械…"/></div>{action.feedback}<ErrorBox error={library.error}/>{!library.data && !library.error ? <Loading/> : library.data?.length ? <div className="library-list">{library.data.map(ex => <button className="exercise-row" key={ex.id} onClick={() => setSelected(ex)}><div className="exercise-icon"><BookOpen size={20}/></div><div><h3>{ex.name}{ex.variant && <small> · {ex.variant}</small>}</h3><p>{ex.equipment || '无器械说明'}{ex.aliases.length > 0 && ` · ${ex.aliases.join(' / ')}`}</p></div><span className={`tag ${ex.verified ? 'lime' : 'quiet'}`}>{ex.verified ? <><Check size={12}/>已核对</> : '未核对'}</span></button>)}</div> : <Empty icon={<BookOpen size={32}/>} title={query ? '还没有匹配的动作' : '你的动作库，随训练积累'} text={query ? '试试动作的别名，或按器械搜索。' : '保存训练计划后，动作会进入这里。不同变式与来源分别保留。'}/>}{selected && <ExerciseModal key={selected.id} exercise={selected} onClose={() => setSelected(null)} onSave={() => { library.reload(); setSelected(null); }} onPlay={setClip}/>} {clip && <VideoModal clip={clip} onClose={() => setClip(null)}/>}</>;
}
function ExerciseModal({ exercise, onClose, onSave, onPlay }: { exercise: Exercise; onClose: () => void; onSave: () => void; onPlay: (clip: Clip) => void }) {
// 展示并编辑单个动作的笔记与核对状态
  const [name, setName] = useState(exercise.name), [aliases, setAliases] = useState(exercise.aliases.join('，')), [notes, setNotes] = useState(exercise.notes), [verified, setVerified] = useState(exercise.verified); const action = useAction();
  const demonstrations = exercise.demonstrations?.length ? exercise.demonstrations : exercise.source_id && exercise.start_seconds != null ? [{ source_id: exercise.source_id, start_seconds: exercise.start_seconds, end_seconds: exercise.end_seconds }] : [];
  return <Modal title={exercise.name} onClose={onClose} wide><div className="exercise-context"><span className="tag quiet">{exercise.variant || '独立动作条目'}</span><span>{exercise.equipment || '无器械说明'}</span></div><form onSubmit={e => { e.preventDefault(); void action.act(async () => { await put(`/exercises/${exercise.id}`, { name, aliases: aliases.split(/[,，]/).map(s => s.trim()).filter(Boolean), notes, verified }); onSave(); }); }}><div className="field-grid"><label><span>动作名称</span><input value={name} onChange={e => setName(e.target.value)} required maxLength={150}/></label><label><span>别名（逗号分隔）</span><input value={aliases} onChange={e => setAliases(e.target.value)}/></label></div><div className="wiki-evidence"><h3>保存的讲解与依据</h3>{demonstrations.length > 0 && <div className="plan-actions">{demonstrations.map((demo, index) => <button type="button" className="button clip-button" key={`${demo.source_id}-${demo.start_seconds}`} onClick={() => onPlay({ source: demo.source_id, at: demo.start_seconds, end: demo.end_seconds, title: exercise.name })}><Play size={15}/>{demonstrations.length > 1 ? `示范 ${index + 1}` : '回看示范'}<span className="mono">{time(demo.start_seconds)}</span></button>)}</div>}{exercise.evidence.length ? exercise.evidence.map((ev, i) => <div key={i}><EvidenceView evidence={ev} source={exercise.source_id} onPlay={onPlay}/>{ev.quote && <blockquote>{ev.quote}</blockquote>}</div>) : <p className="muted">此动作尚未保存讲解证据。</p>}</div><label><span>我的动作笔记</span><textarea rows={5} value={notes} onChange={e => setNotes(e.target.value)} placeholder="记录适合自己的要点，保留与原视频讲解的区别。"/></label><label className="checkbox"><input type="checkbox" checked={verified} onChange={e => setVerified(e.target.checked)}/>我已核对这个动作，可优先用于调整建议</label>{action.feedback}<div className="modal-footer"><button className="button primary" type="submit" disabled={action.busy || !name.trim()}><Save size={16}/>保存动作笔记</button></div></form></Modal>;
}
