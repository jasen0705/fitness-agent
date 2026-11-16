import { useEffect, useRef, useState } from 'react';
import { Search } from 'lucide-react';
import { api, post } from './api';
import Memories from './Memories';
import RetrievalSettings from './RetrievalSettings';
import { RetrievalEvidence } from './RetrievalEvidence';
import type { RetrievalResult } from './RetrievalEvidence';
import type { Architecture } from './engineeringTypes';
import { ErrorBox, Loading, SectionHead, useAction, useResource } from './ui';

export function ArchitecturePage() {
  // 权限与规范从实际执行器读取，只读展示不提供在线 Prompt 编辑。
  const resource = useResource<Architecture>(() => api('/architecture'));
  return <><SectionHead eyebrow="SYSTEM / ARCHITECTURE" title="架构与权限" subtitle="静态架构 · 本次实际经过的节点请到运行详情查看。"/><ErrorBox error={resource.error}/>{!resource.data ? !resource.error && <Loading/> : <>
    <div className="architecture-flow" aria-label="系统架构"><span>任务输入</span><b>→</b><span>LangGraph 状态图<br/><small>主 Agent / 按需委派</small></span><b>→</b><span>项目原生 Harness<br/><small>版本 / 预算 / 重复保护</small></span><b>→</b><span>工具与领域服务<br/><small>读取 / 业务执行</small></span><b>→</b><span>真实执行回执<br/><small>SQLite / 检查点</small></span></div>
    <p className="notice neutral">{resource.data.confirmation}</p><p className="fine-print">运行上限：{Object.entries(resource.data.limits).map(([key, value]) => `${key}=${value}`).join(' · ')}。按需加载只缩小可见工具集合，不增加权限。</p>
    <p className="fine-print">应用内回答审核是独立的无工具阶段，没有业务采用权限；是否经过审核以每条运行的实际记录为准。</p>
    <div className="role-directory">{resource.data.roles.map(role => <article key={role.id}><header><h2>{role.label}</h2><code>{role.id}</code></header><p>{role.tools.length} 项代码允许的领域工具</p><details><summary>允许工具</summary><div className="tool-directory">{role.tools.map(tool => <code key={tool}>{tool}</code>)}</div></details><details><summary>只读角色规范</summary><pre className="readable-pre">{role.guidance}</pre></details></article>)}</div>
  </>}</>;
}

export function MemoryRetrievalPage({ threadId }: { threadId: string }) {
  // 检索由用户显式提交；本地词法入口不触发远程索引或模型调用。
  const [query, setQuery] = useState(''), [start, setStart] = useState('2025-01-01'), [end, setEnd] = useState(new Date().toLocaleDateString('sv-SE', { timeZone: 'Asia/Shanghai' }));
  const [scope, setScope] = useState(threadId), [body, setBody] = useState(false), [collection, setCollection] = useState('knowledge');
  const [result, setResult] = useState<RetrievalResult | null>(null), [submitted, setSubmitted] = useState(''), [readback, setReadback] = useState<RetrievalResult | null>(null);
  const [readbackNotice,setReadbackNotice] = useState('');
  const [showMemories, setShowMemories] = useState(false), action = useAction();
  const threads = useResource<Array<{ id: string; title: string }>>(() => api('/chat/threads'));
  const evidence = { query, start_date: start, end_date: end, collections: [collection], include_body_status: body, limit: 5 };
  const formKey = JSON.stringify([scope, evidence]);
  const currentForm = useRef(formKey); currentForm.current = formKey;
  useEffect(() => { setResult(null); setReadback(null); }, [formKey]);
  async function search() {
    // 范围与结果绑定，不把修改后的表单误标成上一次检索条件。
    await action.act(async () => { setReadback(null); const data = await post<RetrievalResult>('/evidence/search', { thread_id: scope, evidence }); if(currentForm.current !== formKey)return; setSubmitted(formKey); setResult(data); });
  }
  async function reread(text: string) {
    // 复用来源卡定位，当前来源再次经过主题、授权、版本校验。
    const identity = text.match(/引用编号：([^）]+)/)?.[1];
    if (!identity) return;
    await action.act(async () => {
      setReadback(null);
      const item = await post<RetrievalResult['items'][number]>('/evidence/source', { body: { thread_id: scope, evidence }, locator: { id: identity, include_body_status: body } });
      if(currentForm.current !== formKey)return;
      const previous = result?.items.find(source=>source.id===identity);
      setReadbackNotice(previous && previous.source_version!==item.source_version?'来源版本已变化：以下为当前内容，旧摘录不能直接用于本次决策。':'已读取当前有效版本；检索命中仍不等于执行授权。');
      setReadback({ items: [item] });
    });
  }
  return <><SectionHead eyebrow="MEMORY & RETRIEVAL / 03" title="记忆与检索" subtitle="原话、历史与授权事实如何成为上下文。检索命中不自动成为当前身体限制。"/>
    <div className="memory-workspace"><section className="evidence-query"><h2>查询证据</h2><p className="fine-print">显式查询 · 本地 FTS5 / BM25 · 无模型费用</p><form onSubmit={event => { event.preventDefault(); void search(); }}>
      <label><span>查询内容</span><input aria-label="证据查询内容" value={query} maxLength={200} onChange={e => setQuery(e.target.value)} required placeholder="如：深蹲、换动作、上次反馈"/></label>
      <div className="field-grid"><label><span>对话范围</span><select value={scope} onChange={e => setScope(e.target.value)}>{!threads.data?.some(thread => thread.id === scope) && <option value={scope}>当前对话</option>}{threads.data?.map(thread => <option key={thread.id} value={thread.id}>{thread.title}</option>)}</select></label>
      <label><span>来源类别</span><select value={collection} onChange={e => setCollection(e.target.value)}><option value="knowledge">动作资料</option><option value="dialogue">用户原话</option><option value="training_feedback">训练反馈</option><option value="memories">已确认记忆</option><option value="personal_notes">已授权个人记录</option></select></label></div>
      <div className="field-grid"><label><span>事件开始日期</span><input type="date" value={start} onChange={e => setStart(e.target.value)} required/></label><label><span>事件结束日期</span><input type="date" value={end} onChange={e => setEnd(e.target.value)} required/></label></div>
      <label className="retrieval-toggle"><input type="checkbox" checked={body} onChange={e => setBody(e.target.checked)}/><span>本次包含已授权身体描述</span></label><button className="button primary" disabled={action.busy || !query.trim()}><Search size={16}/>检索当前有效来源</button>
    </form>{action.feedback}<ErrorBox error={threads.error}/>
    {result && submitted === formKey && <><h3>本次命中</h3><p className="fine-print">排名分数表示相关性排序，不是答案正确率。未采集的向量覆盖和重排分数保持未知。</p><RetrievalEvidence result={result} onRead={text => void reread(text)}/></>}
    {readback && <div className="notice neutral"><h3>当前来源核对结果</h3><p>{readbackNotice}</p><RetrievalEvidence result={readback} onRead={text => void reread(text)}/></div>}</section>
    <aside className="memory-maintenance"><h2>个人事实与用途</h2><p>仅已确认且仍有效的事实参与对应用途。更正、撤回和用途变化由后端重新校验。</p><button className="button secondary" onClick={() => setShowMemories(!showMemories)}>{showMemories ? '收起个人记忆' : '读取并维护本人记忆'}</button>{showMemories && <Memories/>}
      <details><summary>索引覆盖、授权与维护</summary><RetrievalSettings/></details><p className="fine-print">本轮选入和因预算省略的历史来源在实验台的请求详情中查看；旧运行没有选择记录时不补造。</p>
    </aside></div>
  </>;
}

export { default as EvaluationsPage } from './EvaluationPage';
