import { useState } from 'react';
import { Check, ThumbsDown, ThumbsUp } from 'lucide-react';
import { api, put } from './api';
import { ErrorBox, Loading, useResource } from './ui';
import { businessLabels, outcomes, businessIssues, causes } from './reviewLabels';
import './real-cases.css';

export type Rating = 'good' | 'bad';
type Evidence = {
  captured_at: string; event_count: number | null;
  context: {selected: number | null; runtime_omitted_turn_ids: number | null};
  events: {tool: string; success?: boolean; duration_ms?: number}[];
  receipt: {write_status?: string; imported_sets?: number; skipped_sets?: number};
  observation: null | {version: string; models: string[]; duration_ms?: number; browser_first_ms?: number;
    upstream_requests?: number; usage: {cost?: number; prompt_tokens?: number; completion_tokens?: number}; cost_estimated?: number};
};
type FollowUp = {turn_id: string; revision: string; status: string; evidence: string};
type Fields = {label?: Rating; comment: string; outcome: string; problem: string; cause: string;
  confirmed: boolean; expectation: string; retest?: FollowUp | null};
type Review = Fields & { label: Rating; revision: string; updated_at: string; snapshot?: Evidence };
export type RealCase = Omit<Review, 'snapshot'> & { turn_id: string; request: string; created_at: string;
  snapshot_at: string | null; retest_status?: string;
  automatic_status: string | null; comparison: 'signal' | 'agree' | 'disagree' | 'unknown' };
type Detail = { request: string; answer: string; history?: {request: string; answer: string}[];
  review: Review | null; automatic: { status: string; reason?: string } | null };
export const labels = { good: 'Good Case', bad: 'Bad Case' };
export const retestLabels: Record<string, string> = {
  passed: '复测符合', failed: '复测未符合', unverified: '复测证据不足', stale: '对照已变更',
};

function Snapshot({ value }: { value: Evidence }) {
  // 仅展示首次收录时确有的执行证据，缺失计时不补零。
  const trace = value.observation;
  return <details className="rc-snapshot"><summary>收录时的执行证据 · {new Date(value.captured_at).toLocaleDateString('zh-CN')}</summary>
    {trace ? <dl>
      <dt>版本与模型</dt><dd>{[trace.version, ...trace.models].join(' · ')}</dd>
      <dt>浏览器首字 / 运行耗时</dt><dd>{[trace.browser_first_ms, trace.duration_ms].map(n => n == null ? '—' : (n / 1000).toFixed(2) + ' 秒').join(' / ')}</dd>
      <dt>上游请求 / 输入 / 输出</dt><dd>{[trace.upstream_requests, trace.usage.prompt_tokens, trace.usage.completion_tokens].map(n => n ?? '—').join(' / ')}</dd>
      {trace.usage.cost != null && <><dt>模型费用</dt><dd>{trace.cost_estimated ? '含估算 ' : ''}¥{trace.usage.cost.toFixed(5)}</dd></>}
    </dl> : <p>收录时没有可用的详细计时。</p>}
    {value.context.selected != null && <p>已选历史 {value.context.selected} 轮 · 运行中移除 {value.context.runtime_omitted_turn_ids ?? '未知'} 轮</p>}
    {value.receipt.write_status && <p>训练回执 {value.receipt.write_status} · 导入 {value.receipt.imported_sets ?? '—'} 组 · 跳过 {value.receipt.skipped_sets ?? '—'} 组</p>}
    {value.events.length > 0 && <ol>{value.events.map((item, i) => <li key={i}>{item.tool} · {item.success == null ? '未判定' : item.success ? '成功' : '失败'}
      {item.duration_ms != null && ' · ' + item.duration_ms + ' ms'}</li>)}</ol>}
    {(value.event_count ?? 0) > value.events.length && <p>仅展示前 {value.events.length} 条执行事件。</p>}
  </details>;
}

function FollowUpAnswer({ value, change, busy }: {value: FollowUp; change: (next: FollowUp)=>void; busy: boolean}) {
  // 仅打开选中的真实答复，不重新执行模型或写入业务数据。
  const {data, error} = useResource<Detail>(()=>api('/runs/'+encodeURIComponent(value.turn_id)+'/review'),value.turn_id);
  if (error) return <ErrorBox error={error}/>;
  if (!data) return <Loading/>;
  if (data.review?.revision!==value.revision) return <p>对照回复已变更，请刷新案例后重新选择。</p>;
  return <div className="rc-answer">
    <h3>后续提问</h3><p>{data.request || '附件消息'}</p>
    <h3>后续回复</h3><p>{data.answer || '没有文字回复'}</p>
    {data.review.snapshot && <Snapshot value={data.review.snapshot}/>}
    <label>人工复测结论<select disabled={busy} value={value.status} onChange={e=>change({...value,status:e.target.value})}>
      <option value="">请选择</option><option value="passed">符合要求</option><option value="failed">仍有问题</option>
      <option value="unverified">证据不足或条件不同</option>
    </select></label>
    <label>复测依据<textarea rows={2} maxLength={600} disabled={busy} value={value.evidence}
      onChange={e=>change({...value,evidence:e.target.value})} placeholder="说明两次条件是否可比、结果有什么变化。"/></label>
  </div>;
}

export function ReplyReview({ turnId, showConversation = false, blind = false, hideAutomatic = false, onChange, later }: {
  turnId: string; showConversation?: boolean; blind?: boolean; hideAutomatic?: boolean;
  onChange?: (removed: boolean) => void; later?: RealCase[];
}) {
  // 盲审提交后再加载自动结果，评分与自动结果分开保留。
  const path = '/runs/' + encodeURIComponent(turnId) + '/review';
  const [revealed, setRevealed] = useState(!blind);
  const url = path + (!revealed ? '?blind=true' : showConversation ? '?conversation=true' : '');
  const { data, setData, error, reload } = useResource<Detail>(() => api(url), url);
  const [edits, edit] = useState<Partial<Fields>>({});
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState('');
  const [removed, setRemoved] = useState(false);
  const [confirmRemove, setConfirmRemove] = useState(false);
  const saved = data?.review;
  const initial: Fields = { label: saved?.label, comment: saved?.comment ?? '', outcome: saved?.outcome ?? '',
    problem: saved?.problem ?? '', cause: saved?.cause ?? '', confirmed: !!saved?.confirmed,
    expectation: saved?.expectation ?? '', retest:saved?.retest };
  const fields = {...initial, ...edits};
  const { label, comment, outcome, problem, cause, confirmed, expectation, retest } = fields;
  const stale = retest && later && !later.some(r=>r.turn_id===retest.turn_id && r.revision===retest.revision);
  const dirty = (Object.keys(edits) as (keyof Fields)[]).some(k => initial[k] !== fields[k]);
  function change(values: Partial<Fields>) {
    // 开始编辑就退出移除确认，避免误删。
    edit(prev => ({ ...prev, ...values })); setConfirmRemove(false); setFailure('');
  }
  async function save(value: Rating | null) {
    // 只提交标注，版本冲突时保留本地输入。
    if (!data || busy) return;
    if (value && edits.retest && (!edits.retest.status || !edits.retest.evidence.trim())) {
      setFailure('请填写复测结论和依据，或取消关联后保存。'); return;
    }
    if (value && confirmed && !comment.trim()) { setFailure('请在评价说明中填写确认根因的依据。'); return; }
    setBusy(true); setFailure('');
    try {
      const review = await put<Review | null>(revealed ? path : path+'?blind=true', { label: value, revision: saved?.revision ?? null,
        ...(value && edits.retest!==undefined && expectation===initial.expectation ? {retest:edits.retest} : {}),
        ...(value ? { comment, outcome: outcome || null, problem: problem || null, cause: cause || null, confirmed, expectation } : {}) });
      setData({ ...data, review }); setRevealed(true);
      edit({}); setRemoved(!review); setConfirmRemove(false);
      onChange?.(!review);
    } catch (e) { setFailure(e instanceof Error ? e.message : '保存失败，请重试'); }
    finally { setBusy(false); }
  }
  if (error) return <div><ErrorBox error={error}/><button className="text-button" onClick={reload}>重新读取评价</button></div>;
  if (!data) return <p className="muted">读取人工评审…</p>;
  return <>
    {showConversation && <div className="rc-answer">
      {!!data.history?.length && <details className="rc-more">
        <summary>查看同一对话的前 {data.history.length} 轮</summary>
        {data.history.map((turn, i)=><div key={i}><p><b>用户</b>　{turn.request || '附件消息'}</p>
          <p><b>Agent</b>　{turn.answer || '无文字回复'}</p></div>)}
      </details>}
      <h3>用户原话</h3><p>{data.request || '本轮仅发送了附件'}</p>
      <h3>Agent 回复</h3><p>{data.answer || '本轮没有文字回复，请查看运行详情。'}</p>
      {saved?.snapshot && <Snapshot value={saved.snapshot}/>}
    </div>}
    <section className="rc-form" aria-label="人工评审">
      <div className="rc-head"><strong>{revealed ? '人工评审' : '随机盲审'}</strong>
        <span role="status">{dirty ? '尚未保存' : saved ? <><Check size={14}/>已收录 · {labels[saved.label]}</> : removed ? '已移出案例库' : '未评价'}</span>
      </div>
      <div className="rc-options" role="group" aria-label="评价这条回复">
        {(['good', 'bad'] as const).map(value => <button type="button" className={'rc-' + value} key={value}
          aria-pressed={label === value} disabled={busy} onClick={() => change({ label: value })}>
          {value === 'good' ? <ThumbsUp size={16}/> : <ThumbsDown size={16}/>} {labels[value]}
        </button>)}
      </div>
      {label && <>
        <label>任务结果<select value={outcome} disabled={busy} onChange={e => change({outcome:e.target.value})}>
          <option value="">只评好坏，暂不判断任务结果</option>
          {Object.entries(outcomes).map(([key, text]) => <option key={key} value={key}>{text}</option>)}
        </select></label>
        <label>评价说明{confirmed ? '（填写定位依据）' : '（选填）'}<textarea maxLength={1000} rows={2} value={comment} disabled={busy}
          placeholder={label === 'bad' ? '哪里没有处理好？' : '哪些地方值得保留？'} onChange={e => change({comment:e.target.value})}/></label>
        <details className="rc-more">
          <summary>问题归因与复测要求{(problem || cause || expectation) && ' · 已填写'}</summary>
          <label>问题表现<select value={problem} disabled={busy} onChange={e => change({problem:e.target.value})}>
            <option value="">暂不分类</option>{Object.entries(businessIssues).map(([key, text]) => <option key={key} value={key}>{text}</option>)}
          </select></label>
          <label>原因<select value={cause} disabled={busy} onChange={e => change({cause:e.target.value, confirmed:false})}>
            <option value="">未定位</option>{Object.entries(causes).map(([key, text]) => <option key={key} value={key}>{text}</option>)}
          </select></label>
          {cause && <label className="rc-confirm"><input type="checkbox" checked={confirmed} disabled={busy}
            onChange={e => change({confirmed:e.target.checked})}/> 已根据证据确认，未勾选时仅为推测</label>}
          <label>复测时应该满足什么条件？<textarea rows={2} maxLength={600} value={expectation} disabled={busy}
            placeholder="例如只改指定食物，同一餐的其他食物和来源保持不变。" onChange={e => change({expectation:e.target.value})}/></label>
          {saved?.retest && expectation!==initial.expectation && <p>修改要求后，原复测结论将失效。</p>}
        </details>
        {later && saved?.expectation && expectation===initial.expectation && <details className="rc-more">
          <summary>对照后续回复 · {stale ? '需重新核对' : retestLabels[retest?.status ?? ''] || '待复测'}</summary>
          <p>要求　{expectation}</p>
          {later.length===0 && <p>还没有后续收录的回复。可从新回复的「查看本次运行」收录后再对照。</p>}
          {stale && <p>原对照已修订或移除，原结论不再有效。</p>}
          {(later.length>0 || retest) && <label>选择对照回复<select value={stale?'stale':retest?.turn_id ?? ''} disabled={busy}
            onChange={e=>{
              const target=later.find(r=>r.turn_id===e.target.value);
              change({retest:target?{turn_id:target.turn_id,revision:target.revision,status:'',evidence:''}:null});
            }}>
            <option value="">不关联</option>{stale && <option value="stale" disabled>原对照已变更</option>}
            {later.map(r=><option key={r.turn_id} value={r.turn_id}>{new Date(r.created_at).toLocaleString('zh-CN')} · {r.request || '附件消息'}</option>)}
          </select></label>}
          {retest && !stale && <FollowUpAnswer key={retest.turn_id} value={retest} busy={busy} change={v=>change({retest:v})}/>}
        </details>}
        <div className="rc-actions">
          {confirmRemove ? <>
            <span>移除评价和快照并保留原对话？</span>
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
      {!revealed && <p className="muted">先独立判断，保存后才能查看自动评审。</p>}
      {!hideAutomatic && revealed && data.automatic && <details className="rc-auto">
        <summary>自动评审 · {businessLabels[data.automatic.status] || data.automatic.status}</summary>
        <p>{data.automatic.reason || '暂无评审理由'}</p></details>}
      <ErrorBox error={failure}/>
    </section>
  </>;
}
