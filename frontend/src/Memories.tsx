import { useEffect, useState } from 'react';
import { Plus } from 'lucide-react';
import { api, post, put } from './api';
import type { Memory, MemoryProposal } from './types';
import { ErrorBox, Loading, Modal, useAction, useResource } from './ui';

const scopeLabels = { session: '仅当次', stage: '阶段记忆', long_term: '长期记忆' };
const statusLabels = { pending: '待你确认', active: '已生效', revoked: '已撤销', rejected: '已取消', expired: '已过期' };

export function memoryStatus(memory: Memory, now = new Date()): Memory['status'] {
  // 按中国日期判断阶段记忆是否到期，保留服务端撤销与取消状态。
  const today = now.toLocaleDateString('en-CA', { timeZone: 'Asia/Shanghai' });
  return (memory.status === 'active' || memory.status === 'pending') && memory.expires_on && memory.expires_on < today ? 'expired' : memory.status;
}

export function MemoryCard({ memory, onChanged, onEdit, confirmation }: {
  memory: Memory; onChanged: () => void | Promise<void>; onEdit?: (memory: Memory) => void;
  confirmation?: { busy: boolean; begin: () => boolean; end: () => void };
}) {
  // 对话与管理页复用同一确认卡；只有后端保存成功才展示生效或撤销。
  const [current, setCurrent] = useState(memory), action = useAction();
  useEffect(() => setCurrent(memory), [memory]);
  const status = memoryStatus(current), locked = action.busy || !!confirmation?.busy;
  async function change(operation: 'confirm' | 'reject' | 'revoke' | 'planning-use', maintainLoad?: boolean) {
    // 生命周期和本人用途选择共用确认锁，收到服务器回执后才刷新显示。
    await action.act(async () => {
      if (confirmation && !confirmation.begin()) return;
      try {
        const path = `/memories/${encodeURIComponent(current.id)}/${operation}`;
        setCurrent(operation === 'planning-use'
          ? await put<Memory>(path, { revision: current.planning_revision ?? 0, use_for_planning: maintainLoad === undefined ? current.use_for_planning === false : true, ...(maintainLoad === undefined ? {} : { maintain_load: maintainLoad }) })
          : await post<Memory>(path));
        await onChanged();
      } finally { confirmation?.end(); }
    });
  }
  return <div className="agent-card memory-card">
    <div className="inline-heading"><strong>助手记忆</strong><span className={`tag ${status === 'pending' ? 'amber' : 'quiet'}`}>{statusLabels[status]}</span></div>
    <p className="memory-content">{current.content}</p>
    <p className="muted">{scopeLabels[current.scope]}{current.scope === 'session' && ` · ${current.context?.kind === 'session' || current.source?.session_id ? '当前训练' : '当前对话'}`}{current.expires_on ? ` · 有效至 ${current.expires_on}` : current.scope === 'long_term' ? ' · 可随时撤销' : ''}</p>
    {status === 'active' && <p className="fine-print">{current.use_for_planning === false ? '仅检索参考：按需查找，不作为安排约束。身体资料的授权设置独立生效。' : '参与安排核对：每次安排需考虑这条记忆。仅作历史参考的内容可由你更改用途。'}</p>}
    {status === 'active' && current.scope === 'stage' && current.use_for_planning !== false && <p className="fine-print">阶段维持{current.maintain_load ? '已启用' : '未启用'}：开启后，在结束日期（含当天）内，所有支持的动作沿用已核对实际负荷，不自动加重或加次数；仍可明确选择减轻。到期重新核对状态，不追赶进度。</p>}
    {current.replaces_id && status === 'pending' && <p className="fine-print">采用后替换原记忆；确认前原记忆继续生效。</p>}
    <details className="memory-source"><summary>查看记忆来源</summary><blockquote>{current.source_quote || current.source?.text || '本人手工填写'}</blockquote>{current.source?.text && current.source.text !== current.source_quote && <p className="muted">完整原话：{current.source.text}</p>}<p className="fine-print">创建于 {new Date(current.created_at.endsWith('Z') || current.created_at.includes('+') ? current.created_at : `${current.created_at}Z`).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai' })}</p></details>
    {action.feedback}
    <div className="adjustment-actions">
      {status === 'active' && current.scope === 'stage' && current.use_for_planning !== false && <button className="text-button" disabled={locked} onClick={() => void change('planning-use', !current.maintain_load)}>{current.maintain_load ? '关闭本阶段维持负荷' : '本阶段维持已核对负荷'}</button>}
      {status === 'pending' && <><button className="button primary" disabled={locked} onClick={() => void change('confirm')}>采用这条记忆</button><button className="text-button" disabled={locked} onClick={() => void change('reject')}>取消</button></>}
      {status === 'active' && <><button className="text-button" disabled={locked} onClick={() => void change('planning-use')}>{current.use_for_planning === false ? '改为参与安排核对' : '改为仅检索参考'}</button><button className="text-button danger" disabled={locked} onClick={() => void change('revoke')}>撤销记忆</button>{onEdit && current.scope !== 'session' && <button className="text-button" disabled={locked} onClick={() => onEdit(current)}>修改</button>}</>}
    </div>
  </div>;
}

function MemoryForm({ initial, onSaved, onClose }: { initial: Memory | null; onSaved: () => void; onClose: () => void }) {
  // 手工管理只创建阶段或长期候选；修改采用后才替换原记忆。
  const [content, setContent] = useState(initial?.content || ''), [scope, setScope] = useState<'stage' | 'long_term'>(initial?.scope === 'stage' ? 'stage' : 'long_term');
  const [expiresOn, setExpiresOn] = useState(initial?.expires_on || ''), action = useAction();
  const today = new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Shanghai' });
  return <Modal title={initial ? '修改助手记忆' : '新增助手记忆'} onClose={() => { if (!action.busy) onClose(); }}><form onSubmit={event => {
    event.preventDefault();
    void action.act(async () => {
      const body: MemoryProposal = { content: content.trim(), source_quote: content.trim(), scope, expires_on: scope === 'stage' ? expiresOn : null, replaces_id: initial?.id || null };
      await post<Memory>('/memories', body); onSaved();
    });
  }}>
    <label><span>希望助手记住什么</span><textarea autoFocus required maxLength={300} rows={3} value={content} disabled={action.busy} onChange={event => setContent(event.target.value)} placeholder="例如：训练建议中优先使用哑铃动作"/></label>
    <div className="field-grid"><label><span>适用范围</span><select value={scope} disabled={action.busy} onChange={event => setScope(event.target.value as 'stage' | 'long_term')}><option value="long_term">长期记忆 · 直到撤销</option><option value="stage">阶段记忆 · 到指定日期</option></select></label>{scope === 'stage' && <label><span>有效至（含当天）</span><input type="date" required min={today} value={expiresOn} disabled={action.busy} onChange={event => setExpiresOn(event.target.value)}/></label>}</div>
    <p className="fine-print">保存后生成待确认候选，点击采用才会在后续对话中生效。{initial && '原记忆在采用新内容后撤销。'}</p>
    {action.feedback}<div className="modal-footer"><button type="button" className="button secondary" disabled={action.busy} onClick={onClose}>返回</button><button type="submit" className="button primary" disabled={action.busy || !content.trim() || scope === 'stage' && (!expiresOn || expiresOn < today)}>{action.busy ? '保存中…' : '保存候选'}</button></div>
  </form></Modal>;
}

export default function Memories() {
  // 集中查看记忆的范围、来源和实际状态，可新增、确认、修改及撤销。
  const memories = useResource<Memory[]>(() => api('/memories'));
  const [filter, setFilter] = useState<'current' | 'all'>('current'), [editor, setEditor] = useState<{ initial: Memory | null } | null>(null);
  const visible = memories.data?.filter(memory => filter === 'all' || ['pending', 'active'].includes(memoryStatus(memory)));
  return <section className="memory-manager">
    <div className="section-toolbar"><div className="segmented"><button type="button" className={filter === 'current' ? 'active' : ''} onClick={() => setFilter('current')}>生效与待确认</button><button type="button" className={filter === 'all' ? 'active' : ''} onClick={() => setFilter('all')}>全部记忆</button></div><button className="button secondary small" onClick={() => setEditor({ initial: null })}><Plus size={16}/>新增记忆</button></div>
    <p className="muted">只有已确认、未过期的记忆会用于对应范围的建议；当次记忆留在所属训练或对话。</p>
    <ErrorBox error={memories.error}/>{memories.error && <button className="text-button" onClick={memories.reload}>重新加载</button>}
    {!memories.data && !memories.error && <Loading/>}
    {visible?.map(memory => <MemoryCard key={memory.id} memory={memory} onChanged={memories.reload} onEdit={initial => setEditor({ initial })}/>)}
    {visible && !visible.length && <p className="memory-empty muted">{filter === 'current' ? '暂无生效或待确认记忆。' : '暂无记忆。'}可手工新增，也可在对话里告诉助手你希望记住的偏好。</p>}
    {editor && <MemoryForm initial={editor.initial} onClose={() => setEditor(null)} onSaved={() => { setEditor(null); memories.reload(); }}/ >}
  </section>;
}
