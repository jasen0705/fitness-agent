import { useState } from 'react';
import { ChevronRight, RefreshCw, Shuffle } from 'lucide-react';
import { api } from './api';
import { ErrorBox, Loading, Modal, useResource } from './ui';
import RunInspector from './RunInspector';
import { labels, ReplyReview, retestLabels, type RealCase } from './ReplyReview';
import { businessIssues, businessLabels, causes } from './reviewLabels';

type Overview = {
  items: RealCase[];
  calibration: { total: number; paired: number; agree: number; disagree: number; signals: number;
    matrix: Record<string, Record<string,number>>; confirmed_causes: Record<string,number>;
    blind_paired: number; blind_agree: number };
};
const filters = { all: '全部', bad: labels.bad, good: labels.good, disagree: '结论分歧', signal: '待核对', regression: '有复测要求' };
type Filter = keyof typeof filters;

function matches(row: RealCase, filter: Filter) {
  // 仅人工明确填写的同口径任务结果才计入一致率。
  return filter === 'all' || row.label === filter || row.comparison === filter || (filter === 'regression' && !!row.expectation);
}

function Calibration({ stats, automatic }: { stats: Overview['calibration']; automatic: boolean }) {
  // 区分人机对照与单纯的用户好差评，单独展示有效样本数。
  const matrix = Object.entries(stats.matrix);
  const causesSummary = Object.entries(stats.confirmed_causes).map(([key, n]) => causes[key] + ' ' + n).join(' · ');
  if (!stats.total) return null;
  if (!automatic) return causesSummary ? <p>已确认根因　{causesSummary}</p> : null;
  return <>
    <div className="rc-stats">
      <div>已收录<strong>{stats.total}</strong><small>按回复去重</small></div>
      <div>人机一致率<strong>{stats.paired ? (100 * stats.agree / stats.paired).toFixed(1) + '%' : '—'}</strong>
        <small>{stats.agree} / {stats.paired} 条可比</small></div>
      <div>结论分歧<strong>{stats.disagree}</strong><small>同一任务结果不同</small></div>
      <div>待核对<strong>{stats.signals}</strong><small>好差评与自动结果相反</small></div>
    </div>
    <details className="rc-more">
      <summary>判定对照与已确认的根因</summary>
      <p>只比较双方都明确判定的任务结果。仅评好坏、证据不足、缺少自动评审的案例不计入一致率。收录样本不能代表全部对话。</p>
      <p>首次盲审一致　{stats.blind_paired ? stats.blind_agree + ' / ' + stats.blind_paired + ' 条可比' : '暂无可比样本'}。这里保留揭晓前的选择，上方按最新评价统计。</p>
      {matrix.length > 0 && <table><thead><tr><th>人工结果</th><th>自动结果</th><th>条数</th></tr></thead>
        <tbody>{matrix.flatMap(([human, counts]) => Object.entries(counts).map(([auto, count]) =>
          <tr key={human + auto}><td>{businessLabels[human]}</td><td>{businessLabels[auto]}</td><td>{count}</td></tr>))}</tbody></table>}
      <p>已确认根因　{causesSummary || '暂无'}</p>
    </details>
  </>;
}

export default function RealCases() {
  // 真实案例独立于合成基线；随机抽审不提前展示自动结果。
  const { data, error, reload } = useResource<Overview>(() => api('/evaluations/real-cases?overview=true'));
  const [filter, setFilter] = useState<Filter>('all');
  const [selected, setSelected] = useState<{ id: string; blind: boolean }>();
  const [page, setPage] = useState(0);
  const [loading, setLoading] = useState(false);
  const [notice, setNotice] = useState('');
  const all = data?.items ?? [];
  const origin = all.find(item=>item.turn_id===selected?.id);
  const later = origin && !selected?.blind ? all.filter(item=>item.snapshot_at &&
    Date.parse(item.created_at)>Date.parse(origin.created_at)) : undefined;
  const automatic = all.some(row=>row.automatic_status!=null && row.automatic_status!=='ungraded');
  const active = !automatic && (filter==='signal' || filter==='disagree') ? 'all' : filter;
  const tabs = (Object.keys(filters) as Filter[]).filter(key => automatic || (key!=='signal' && key!=='disagree'));
  const rows = all.filter(row => matches(row, active));
  const pages = Math.ceil(rows.length / 12);
  const index = Math.max(0, Math.min(page, pages - 1));
  async function sample() {
    // 在尚未人工评价的真实轮次里抽取，不触发模型。
    setLoading(true); setNotice('');
    try {
      const { turn_id } = await api<{ turn_id: string | null }>('/evaluations/real-cases/sample');
      if (turn_id) setSelected({ id: turn_id, blind: true });
      else setNotice('当前没有尚未评价的真实回复。');
    } catch (e) { setNotice(e instanceof Error ? e.message : '抽取失败，请重试'); }
    finally { setLoading(false); }
  }
  return <section className="rc-library" aria-label="真实案例库">
    <header><div><h2>真实案例</h2><p>从「查看本次运行」收录回复，也可以随机抽取一条独立评审。</p></div>
      <button className="rc-sample" type="button" disabled={loading} onClick={() => void sample()}><Shuffle size={16}/>随机盲审</button>
      <button type="button" aria-label="刷新案例" onClick={() => { setNotice(''); reload(); }}><RefreshCw size={16}/></button></header>
    {notice && <p role="status">{notice}</p>}
    <ErrorBox error={error}/>
    {!data && !error && <Loading/>}
    {data && <Calibration stats={data.calibration} automatic={automatic}/>}
    {all.length>0 && <div className={'rc-tabs' + (automatic ? '' : ' rc-manual')} role="group" aria-label="筛选案例">
      {tabs.map(key => <button key={key} type="button" aria-pressed={key === active}
        onClick={() => { setFilter(key); setPage(0); }}>{filters[key]} <b>{all.filter(row => matches(row, key)).length}</b></button>)}
    </div>}
    {data && !rows.length && <p className="rc-empty">{all.length ? '此分类下还没有案例。' : '暂无收录的回复。保存评价后就能在这里回看。'}</p>}
    {rows.slice(index * 12, index * 12 + 12).map(row =>
      <button type="button" className="rc-row" key={row.turn_id} onClick={() => setSelected({ id: row.turn_id, blind: false })}>
        <span className={'rc-tag rc-' + row.label}>{labels[row.label]}</span>
        <span className="rc-preview"><strong>{row.request || '附件消息'}</strong>
          <small>{[row.comparison === 'signal' ? '待核对' : row.comparison === 'disagree' ? '结论分歧' : '',
            row.outcome && '人工 ' + businessLabels[row.outcome], row.automatic_status && '自动 ' + businessLabels[row.automatic_status],
            row.expectation && (retestLabels[row.retest_status ?? ''] || '待复测'),
            businessIssues[row.problem], row.cause && (row.confirmed ? '已确认 ' : '推测 ') + causes[row.cause], row.comment].filter(Boolean).join(' · ') || '未填写评价说明'}</small></span>
        <time dateTime={row.updated_at}>{new Date(row.updated_at).toLocaleString('zh-CN', { hour12: false })}</time>
        <ChevronRight size={16}/>
      </button>)}
    {pages > 1 && <footer><button disabled={!index} onClick={() => setPage(index-1)}>上一页</button>
      {index+1} / {pages}<button disabled={index+1 >= pages} onClick={() => setPage(index+1)}>下一页</button></footer>}
    {selected && <Modal title={selected.blind ? '随机盲审' : '真实案例详情'} onClose={() => setSelected(undefined)} wide>
      <ReplyReview key={selected.id} turnId={selected.id} blind={selected.blind} showConversation later={later} onChange={removed => {
        setSelected(removed ? undefined : { id: selected.id, blind: false }); reload();
      }}/>
      {!selected.blind && <details className="rc-trace"><summary>查看本次运行</summary><RunInspector key={selected.id} turnId={selected.id} status="completed" hideReview/></details>}
    </Modal>}
  </section>;
}
