import { useState } from 'react';
import { ChevronRight, RefreshCw } from 'lucide-react';
import { api } from './api';
import { ErrorBox, Loading, Modal, useResource } from './ui';
import RunInspector from './RunInspector';
import { labels, ReplyReview, type Rating, type RealCase } from './ReplyReview';

export default function RealCases() {
  // 单独展示人工收录的真实对话，筛选和翻页均不执行模型或计入基线。
  const { data, error, reload } = useResource<RealCase[]>(() => api('/evaluations/real-cases'));
  const [filter, setFilter] = useState<Rating | 'all'>('all');
  const [selected, setSelected] = useState('');
  const [page, setPage] = useState(0);
  const all = data ?? [];
  const rows = all.filter(row => filter === 'all' || row.label === filter);
  const pages = Math.ceil(rows.length / 12);
  const index = Math.max(0, Math.min(page, pages - 1));
  return <section className="rc-library" aria-label="真实案例库">
    <header><div><h2>真实案例</h2><p>在对话的「查看本次运行」中评价回复。人工评价独立保存，不影响自动评审或基线成绩。</p></div>
      <button type="button" aria-label="刷新案例" onClick={reload}><RefreshCw size={16}/></button></header>
    <div className="rc-tabs" role="group" aria-label="筛选案例">
      {(['all', 'bad', 'good'] as const).map(key => <button key={key} type="button" aria-pressed={key === filter}
        onClick={() => { setFilter(key); setPage(0); }}>
        {key === 'all' ? '全部' : labels[key]} <b>{key === 'all' ? all.length : all.filter(row => row.label === key).length}</b>
      </button>)}
    </div>
    <ErrorBox error={error}/>
    {!data && !error && <Loading/>}
    {data && !rows.length && <p className="rc-empty">{all.length ? '此分类下还没有案例。' : '还没有收录的回复。选择 Good Case 或 Bad Case 并保存后，就能在这里回看。'}</p>}
    {rows.slice(index * 12, index * 12 + 12).map(row =>
      <button type="button" className="rc-row" key={row.turn_id} onClick={() => setSelected(row.turn_id)}>
        <span className={'rc-tag rc-' + row.label}>{labels[row.label]}</span>
        <span className="rc-preview"><strong>{row.request || '附件消息'}</strong><small>{row.comment || '未填写评价说明'}</small></span>
        <time dateTime={row.updated_at}>{new Date(row.updated_at).toLocaleString('zh-CN', { hour12: false })}</time>
        <ChevronRight size={16}/>
      </button>)}
    {pages > 1 && <footer><button disabled={!index} onClick={() => setPage(index-1)}>上一页</button>
      {index+1} / {pages}<button disabled={index+1 >= pages} onClick={() => setPage(index+1)}>下一页</button></footer>}
    {selected && <Modal title="真实案例详情" onClose={() => setSelected('')} wide>
      <ReplyReview key={selected} turnId={selected} showConversation onChange={removed => { if (removed) setSelected(''); reload(); }}/>
      <details className="rc-trace"><summary>查看本次运行</summary><RunInspector key={selected} turnId={selected} status="completed" hideReview/></details>
    </Modal>}
  </section>;
}
