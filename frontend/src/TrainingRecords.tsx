import { useEffect, useState } from 'react';
import { RotateCcw, Trash2 } from 'lucide-react';
import { api, post } from './api';
import type { SessionDetail, TrainingSet } from './types';
import { targetLabel } from './setTargets';
import { useAction } from './ui';

export function TrainingRecords({ data, onChange, onBusyChange }: {
  data: SessionDetail; onChange: (data: SessionDetail) => void; onBusyChange: (busy: boolean) => void;
}) {
  // 只管理真实组，删除后重新读取权威进度；原预设不作为已完成记录展示。
  const action = useAction(), [deleting, setDeleting] = useState<TrainingSet | null>(null);
  const { session, plan, sets } = data;
  useEffect(() => { onBusyChange(action.busy); }, [action.busy, onBusyChange]);
  useEffect(() => () => onBusyChange(false), [onBusyChange]);
  function describe(row: TrainingSet): string {
    // 保留热身、正式、递减身份及实际缺项，不把未知组别补成正式组。
    const item = plan.items.find(item => item.id === row.item_id);
    const group = row.kind ? targetLabel({ kind: row.kind, drop_parent: row.drop_parent }, row.set_index) : `第 ${row.set_index} 组 · 组别未注明`;
    return `${item?.name || '原动作'} · ${group} · ${[row.weight_kg != null ? `${row.weight_kg} kg` : '', row.reps != null ? `${row.reps} 次` : '', row.duration_seconds != null ? `${row.duration_seconds} 秒` : ''].filter(Boolean).join(' × ')}`;
  }
  function changeRecord(row: TrainingSet, restore: boolean) {
    // 服务端版本保护防止误覆盖；操作后重新读取实际组与进度。
    void action.act(async () => {
      const path = `/sessions/${encodeURIComponent(session.id)}/records/${encodeURIComponent(row.item_id)}/${row.set_index}`;
      if (restore) await post(`${path}/restore`, { revision: session.revision || 1 });
      else await api(path, { method: 'DELETE', body: JSON.stringify({ revision: session.revision || 1 }) });
      setDeleting(null);
      onChange(await api<SessionDetail>(`/sessions/${encodeURIComponent(session.id)}`));
    }, restore ? '这一组已恢复。' : '这一组已删除，可以在下方恢复。');
  }
  const sorted = (rows: TrainingSet[]) => [...rows].sort((a, b) => plan.items.findIndex(item => item.id === a.item_id) - plan.items.findIndex(item => item.id === b.item_id) || a.set_index - b.set_index);
  return <div className="record-manager">
    <p className="muted">这里只列实际记录的组。删除后会重新统计训练表现，进行中的训练会重新定位未完成动作。</p>
    {deleting && <div className="notice neutral record-confirm"><strong>删除这一组？</strong><p>{describe(deleting)}</p><p>只删除这一组，可在“已删除的组”中恢复。</p><div className="record-controls"><button className="button secondary" disabled={action.busy} onClick={() => setDeleting(null)}>取消</button><button className="button secondary danger" disabled={action.busy} onClick={() => changeRecord(deleting, false)}>{action.busy ? '正在删除…' : '确认删除'}</button></div></div>}
    {action.feedback}
    <div className="record-list">{sorted(sets).map(row => <div className="record-row" key={row.id}><span>{describe(row)}</span><button className="icon-button danger" disabled={action.busy || !!deleting} aria-label={`删除记录：${describe(row)}`} onClick={() => setDeleting(row)}><Trash2 size={17}/></button></div>)}{!sets.length && <p className="muted">这次训练暂无实际组记录。</p>}</div>
    {!!data.deleted_sets?.length && <details className="record-trash"><summary>已删除的组 · {data.deleted_sets.length}</summary><div className="record-list">{sorted(data.deleted_sets).map(row => {
      const replaced = sets.some(current => current.item_id === row.item_id && current.set_index === row.set_index);
      return <div className="record-row" key={row.id}><span>{describe(row)}{replaced && <small>该位置已重新记录，不能覆盖新记录</small>}</span><button className="button secondary small" disabled={action.busy || !!deleting || replaced} onClick={() => changeRecord(row, true)} aria-label={`恢复记录：${describe(row)}`}><RotateCcw size={15}/>恢复</button></div>;
    })}</div></details>}
  </div>;
}
