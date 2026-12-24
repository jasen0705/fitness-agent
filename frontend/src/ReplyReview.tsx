import { useState } from 'react';
import { Check, ThumbsDown, ThumbsUp } from 'lucide-react';
import { api, put } from './api';
import { ErrorBox, useResource } from './ui';
import './real-cases.css';

export type Rating = 'good' | 'bad';
type Review = { label: Rating; comment: string; revision: string; updated_at: string };
export type RealCase = Review & { turn_id: string; request: string; created_at: string };
type Detail = { request: string; answer: string; review: Review | null; automatic: { status: string; reason?: string } | null };
export const labels = { good: 'Good Case', bad: 'Bad Case' };
const autoLabels: Record<string, string> = {
  fulfilled: '已达成', needs_clarification: '合理追问', partial: '部分完成', misunderstood: '意图偏差',
  blocked_by_tool: '工具受阻已说明', insufficient_evidence: '证据不足', unavailable: '评审未完成',
  budget_blocked: '预算拦截', ungraded: '未评审', queued: '待评审', running: '评审中',
};

export function ReplyReview({ turnId, showConversation = false, onChange }: {
  turnId: string; showConversation?: boolean; onChange?: (removed: boolean) => void;
}) {
  // 标注只绑定当前轮次，首次读取或改判后均以服务端回执为准。
  const path = '/runs/' + encodeURIComponent(turnId) + '/review';
  const { data, setData, error, reload } = useResource<Detail>(() => api(path), turnId);
  const [choice, setChoice] = useState<Rating>();
  const [note, setNote] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState('');
  const [removed, setRemoved] = useState(false);
  const [confirmRemove, setConfirmRemove] = useState(false);
  const saved = data?.review;
  const label = choice ?? saved?.label;
  const comment = note ?? saved?.comment ?? '';
  const dirty = label !== saved?.label || comment.trim() !== (saved?.comment ?? '');
  async function save(value: Rating | null) {
    // 保存失败保留输入；撤销只移除人工标注。
    if (!data || busy) return;
    setBusy(true); setFailure('');
    try {
      const review = await put<Review | null>(path, { label: value, comment: value ? comment : '', revision: saved?.revision ?? null });
      setData({ ...data, review });
      setChoice(undefined); setNote(undefined); setRemoved(!review); setConfirmRemove(false);
      onChange?.(!review);
    } catch (e) { setFailure(e instanceof Error ? e.message : '保存失败，请重试'); }
    finally { setBusy(false); }
  }
  if (error) return <div><ErrorBox error={error}/><button className="text-button" onClick={reload}>重新读取评价</button></div>;
  if (!data) return <p className="muted">读取人工评审…</p>;
  return <>
    {showConversation && <div className="rc-answer">
      <h3>用户原话</h3><p>{data.request || '本轮仅发送了附件'}</p>
      <h3>Agent 回复</h3><p>{data.answer || '本轮没有文字回复，请查看运行详情。'}</p>
    </div>}
    <section className="rc-form" aria-label="人工评审">
      <div className="rc-head"><strong>人工评审</strong>
        <span role="status">{dirty ? '尚未保存' : saved ? <><Check size={14}/>已收录 · {labels[saved.label]}</> : removed ? '已移出案例库' : '未评价'}</span>
      </div>
      {data.automatic && <details className="rc-auto"><summary>自动评审 · {autoLabels[data.automatic.status] || data.automatic.status}</summary>
        <p>{data.automatic.reason || '暂无评审理由'}</p></details>}
      <div className="rc-options" role="group" aria-label="评价这条回复">
        {(['good', 'bad'] as const).map(value => <button type="button" className={'rc-' + value} key={value}
          aria-pressed={label === value} disabled={busy} onClick={() => { setChoice(value); setConfirmRemove(false); }}>
          {value === 'good' ? <ThumbsUp size={16}/> : <ThumbsDown size={16}/>} {labels[value]}
        </button>)}
      </div>
      {label && <>
        <label>评价说明（选填）<textarea maxLength={1000} rows={3} value={comment} disabled={busy}
          placeholder={label === 'bad' ? '哪里答错了？你期望它怎么处理？' : '哪些地方做得好，值得保留？'}
          onChange={e => setNote(e.target.value)}/></label>
        <div className="rc-actions">
          {confirmRemove ? <>
            <span>移除评价并保留原对话？</span>
            <button type="button" disabled={busy} onClick={() => setConfirmRemove(false)}>取消</button>
            <button type="button" disabled={busy} className="rc-bad" onClick={() => void save(null)}>确认移除</button>
          </> : <>
            {saved && <button type="button" disabled={busy} onClick={() => setConfirmRemove(true)}>移出案例库</button>}
            <button type="button" className="rc-save" disabled={!dirty || busy} onClick={() => void save(label)}>
              {busy ? '保存中…' : saved ? '更新评价' : '保存到真实案例'}
            </button>
          </>}
        </div>
      </>}
      <ErrorBox error={failure}/>
    </section>
  </>;
}
