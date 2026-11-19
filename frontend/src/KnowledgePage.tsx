import { useRef, useState } from 'react';
import { BookOpen, FileText, Search, Upload, Pencil, ArrowUpRight, Trash2, RefreshCw, Utensils } from 'lucide-react';
import { api, post, put } from './api';
import { MemoryRetrievalPage } from './EngineeringPages';
import type { Architecture } from './engineeringTypes';
import type { RetrievedSource, RetrievalResult } from './RetrievalEvidence';
import { ErrorBox, Loading, Modal, SectionHead, date, id, useAction, useResource } from './ui';
import './knowledge.css';

export const knowledgeCategories = { technique: '动作技巧', programming: '训练编排', recording: '记录口径', nutrition: '营养资料' };
type Category = keyof typeof knowledgeCategories;
export interface KnowledgeDocument {
  id: string; title: string; category: Category; source: string; revision: number; source_version: string;
  created_at: string; updated_at: string; excerpt: string; chunk_count: number; content: string;
  chunks: Array<{ start: number; end: number | null; text: string; indexed: boolean }>;
}
interface KnowledgeList { items: KnowledgeDocument[]; total: number; offset: number; limit: number; has_more: boolean }

export async function readKnowledgeFile(file: File) {
  // 文本仅填入可修改草稿；不解析其他格式，不在选文件时写入知识库。
  if (!/\.(txt|md)$/i.test(file.name)) throw new Error('请选择 UTF-8 编码的 .txt 或 .md 文件。');
  if (file.size > 100 * 1024) throw new Error('文本文件不能超过 100 KB。');
  let content: string;
  try { content = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer()); }
  catch { throw new Error('无法读取 UTF-8 文本，请另存为 UTF-8 后重试。'); }
  if (!content.trim() || content.length > 20000) throw new Error('正文需为 1–20000 个字符。');
  return { title: file.name.replace(/\.(txt|md)$/i, '').slice(0, 120), content };
}

export default function KnowledgePage({ threadId, onLibrary, onMeals, onAsk }: {
  threadId: string; onLibrary: () => void; onMeals: () => void; onAsk: (prompt: string) => void;
}) {
  // 检索与添加并排，文档版本维护和个人授权继续使用原有独立流程。
  const [category, setCategory] = useState(''), [offset, setOffset] = useState(0), [selected, setSelected] = useState('');
  const [detailRevision, setDetailRevision] = useState(0);
  const [query, setQuery] = useState(''), [search, setSearch] = useState<{ query: string; key: string } | null>(null);
  const [editor, setEditor] = useState<KnowledgeDocument | null>(null);
  const [personal, setPersonal] = useState(false), [capabilities, setCapabilities] = useState(false);
  const [createRevision, setCreateRevision] = useState(0);
  const documents = useResource<KnowledgeList>(() => api(`/knowledge?offset=${offset}&limit=20${category ? `&category=${category}` : ''}`), `${category}:${offset}`);
  function saved(document: KnowledgeDocument) {
    // 保存成功后才切换到持久化版本，失败时表单继续保留。
    setEditor(null); setSelected(document.id); setDetailRevision(value => value + 1);
    setSearch(current => current ? { ...current, key: id() } : null); documents.reload();
  }
  return <div className="knowledge-page">
    <SectionHead eyebrow="KNOWLEDGE OPERATIONS" title="知识库" subtitle="管理训练资料，为每次回答提供依据。">
      <span className="count-display"><strong>{documents.data?.total ?? '—'}</strong><span>份训练资料</span></span>
      <button className="button secondary" onClick={onLibrary}><BookOpen size={16}/>动作资料库</button>
      <button className="button secondary" onClick={onMeals}><Utensils size={16}/>饮食记录</button>
    </SectionHead>
    <div className="knowledge-operations">
      <section className="workspace-card knowledge-retrieval-workspace"><header className="workspace-card-heading"><h2>检索知识</h2><Search size={19}/></header>
        <form className="knowledge-search" onSubmit={event => { event.preventDefault(); if (query.trim()) setSearch({ query: query.trim(), key: id() }); }}>
          <label className="sr-only" htmlFor="knowledge-search-input">检索知识内容</label>
          <input id="knowledge-search-input" value={query} maxLength={200} onChange={event => { setQuery(event.target.value); setSearch(null); }} placeholder="例如：哑铃重量按每只还是合计记录" required/>
          <button className="button primary" disabled={!query.trim()}><Search size={14}/>搜索</button>
        </form>
        {search ? <KnowledgeSearch key={search.key} query={search.query} threadId={threadId} onAsk={onAsk}/> : <div className="workspace-empty"><BookOpen size={30}/><h3>搜索你的训练知识</h3><p>输入问题，查看相关原文、出处与当前版本。</p></div>}
      </section>
      <section className="workspace-card knowledge-ingestion-workspace" id="knowledge-add"><header className="workspace-card-heading"><h2>添加知识</h2><FileText size={19}/></header>
        <KnowledgeEditor key={createRevision} document={null} onSaved={document => { setCreateRevision(value => value + 1); saved(document); }}/>
      </section>
    </div>
    <div className="knowledge-workspace">
      <aside className="knowledge-directory">
        <header><div><p className="eyebrow">MY SOURCES</p><h2>资料目录 <span>{documents.data?.total ?? '—'}</span></h2></div><button className="icon-button" aria-label="刷新资料目录" onClick={() => { documents.reload(); setDetailRevision(value => value + 1); }}><RefreshCw size={15}/></button></header>
        <label><span className="sr-only">资料类别</span><select aria-label="资料类别" value={category} onChange={event => { setCategory(event.target.value); setOffset(0); }}><option value="">全部类别</option>{Object.entries(knowledgeCategories).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></label>
        <ErrorBox error={documents.error}/>{!documents.data && !documents.error && <Loading/>}
        {documents.data?.items.length === 0 && <div className="knowledge-empty"><FileText size={25}/><h3>{category ? '这个类别还没有资料' : '还没有训练资料'}</h3><p>填写上方表单，或从文本文件填入草稿。</p></div>}
        {documents.data?.items.map(document => <button key={document.id} className={`knowledge-row ${selected === document.id ? 'selected' : ''}`} aria-current={selected === document.id ? 'true' : undefined} onClick={() => { setSelected(document.id); setDetailRevision(value => value + 1); }}>
          <span className="knowledge-row-type">{knowledgeCategories[document.category]} · 待核对</span><strong>{document.title}</strong><p>{document.excerpt}</p><small>修订 {document.revision} · {document.chunk_count} 个片段 · {date(document.updated_at)}</small>
        </button>)}
        {documents.data && (offset > 0 || documents.data.has_more) && <div className="knowledge-pagination"><button disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - 20))}>上一页</button><span>{offset + 1}–{offset + documents.data.items.length}</span><button disabled={!documents.data.has_more} onClick={() => setOffset(offset + 20)}>下一页</button></div>}
      </aside>
      {selected ? <KnowledgeDetail key={`${selected}:${detailRevision}`} identity={selected} onEdit={setEditor} onAsk={onAsk} onWithdraw={() => { setSelected(''); documents.reload(); }}/>
        : <section className="knowledge-welcome"><BookOpen size={28}/><h2>每份资料，都能回到原文。</h2><p>选择文档查看分块、版本与出处；修订和撤回会同步检索索引。</p><small>资料待核对，不自动成为本人事实或实际训练记录。</small></section>}
    </div>
    <details className="knowledge-secondary" onToggle={event => setCapabilities(event.currentTarget.open)}><summary>Agent 已加载的领域规范 <span>只读能力，与知识资料分开</span></summary>{capabilities && <KnowledgeCapabilities/>}</details>
    <details className="knowledge-secondary" onToggle={event => setPersonal(event.currentTarget.open)}><summary>个人记忆与历史证据 <span>原话、用途与授权另行管理</span></summary>{personal && <MemoryRetrievalPage threadId={threadId}/>}</details>
    {editor && <Modal title="修改训练资料" onClose={() => setEditor(null)} wide><KnowledgeEditor key={`${editor.id}:${editor.revision}`} document={editor} onSaved={saved}/></Modal>}
  </div>;
}

export function KnowledgeEditor({ document, onSaved }: { document: KnowledgeDocument | null; onSaved: (document: KnowledgeDocument) => void }) {
  // 新增和修订使用同一表单；版本冲突或网络失败不清空用户草稿。
  const [title, setTitle] = useState(document?.title || ''), [content, setContent] = useState(document?.content || '');
  const [category, setCategory] = useState<Category>(document?.category || 'technique'), [source, setSource] = useState(document?.source || '');
  const fileInput = useRef<HTMLInputElement>(null), request = useRef(id()), action = useAction();
  return <form className="knowledge-editor" onSubmit={event => { event.preventDefault(); if (!title.trim() || !content.trim()) return; void action.act(async () => {
    const body = { title: title.trim(), content: content.trim(), category, source: source.trim() };
    onSaved(document ? await put<KnowledgeDocument>(`/knowledge/${encodeURIComponent(document.id)}`, { ...body, revision: document.revision }) : await post<KnowledgeDocument>('/knowledge', { ...body, request_id: request.current }));
  }); }}>
    {!document && <div className="knowledge-import"><button type="button" className="button secondary" disabled={action.busy} onClick={() => fileInput.current?.click()}><Upload size={15}/>从文本文件填入</button><span>.txt / .md · UTF-8 · 保存前可修改</span><input type="file" hidden ref={fileInput} accept=".txt,.md,text/plain,text/markdown" onChange={event => { const file = event.target.files?.[0]; event.target.value = ''; if (file) void action.act(async () => { const draft = await readKnowledgeFile(file); setContent(draft.content); if (!title.trim()) setTitle(draft.title); }); }}/></div>}
    <div className="field-grid"><label><span>资料标题</span><input aria-label="资料标题" value={title} onChange={event => setTitle(event.target.value)} maxLength={120} required disabled={action.busy}/></label><label><span>类别</span><select aria-label="编辑资料类别" value={category} onChange={event => setCategory(event.target.value as Category)} disabled={action.busy}>{Object.entries(knowledgeCategories).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></label></div>
    <label><span>来源说明或链接 <small>可选</small></span><input aria-label="来源说明" value={source} onChange={event => setSource(event.target.value)} placeholder="如：本人笔记、书籍章节、原文链接" maxLength={500} disabled={action.busy}/></label>
    <label><span>资料正文 <small>{content.length} / 20000</small></span><textarea aria-label="资料正文" value={content} onChange={event => setContent(event.target.value)} maxLength={20000} rows={7} required disabled={action.busy} placeholder="保留原文与适用条件，未知组数、次数和重量不要补全。"/></label>
    <p className="fine-print">存为待核对的训练资料，供检索引用。本人事实与实际训练记录请在对应业务中确认。</p>{action.feedback}
    <div className="knowledge-editor-footer"><span>{document ? `修订基于版本 ${document.revision}` : '文件选入不会自动保存'}</span><button className="button primary" disabled={action.busy || !title.trim() || !content.trim()}>{action.busy ? '正在保存…' : document ? '保存修订' : '保存资料'}</button></div>
  </form>;
}

function KnowledgeDetail({ identity, onEdit, onAsk, onWithdraw }: { identity: string; onEdit: (document: KnowledgeDocument) => void; onAsk: (prompt: string) => void; onWithdraw: () => void }) {
  // 原文详情与修订绑定当前版本；撤回只移除知识引用，不动实际训练账本。
  const resource = useResource<KnowledgeDocument>(() => api(`/knowledge/${encodeURIComponent(identity)}`), identity);
  const [withdrawing, setWithdrawing] = useState(false), action = useAction(), document = resource.data;
  return <section className="knowledge-detail"><ErrorBox error={resource.error}/>{!document ? !resource.error && <Loading/> : <>
    <div className="knowledge-detail-heading"><span className="tag quiet">{knowledgeCategories[document.category]} · 待核对</span><button className="button secondary" onClick={() => onEdit(document)}><Pencil size={14}/>修改资料</button></div>
    <h2>{document.title}</h2><p className="knowledge-source">{document.source || '来源说明未填写'}</p>
    <dl className="knowledge-metadata"><div><dt>当前修订</dt><dd>v{document.revision}</dd></div><div><dt>可检索片段</dt><dd>{document.chunk_count}</dd></div><div><dt>更新日期</dt><dd>{date(document.updated_at)}</dd></div></dl>
    <div className="knowledge-body"><h3>资料原文</h3><div>{document.content}</div></div>
    <button className="button secondary" onClick={() => onAsk(`请检索知识库中“${document.title}”的当前原文（来源编号 ${document.id}），说明适用条件和未知项，并标明出处；先不要保存任何实际训练记录。`)}><ArrowUpRight size={15}/>带到对话中核对</button>
    <details className="knowledge-chunks"><summary>检索片段与来源版本 <span>{document.chunk_count} 个</span></summary><p className="mono fine-print">{document.source_version}</p>{document.chunks.map((chunk, index) => <article key={index}><small>片段 {index + 1} · 字符 {chunk.start}–{chunk.end ?? '未裁剪'} · {chunk.indexed ? '可检索' : '超长整句未索引'}</small><p>{chunk.text}</p></article>)}</details>
    <div className="knowledge-withdraw">{withdrawing ? <><p>撤回后这份资料不再参与检索。已有回答仍保留，但旧引用不能作为当前依据。</p><button className="button secondary" disabled={action.busy} onClick={() => setWithdrawing(false)}>暂不撤回</button><button className="button danger" disabled={action.busy} onClick={() => void action.act(async () => { await api(`/knowledge/${encodeURIComponent(identity)}`, { method: 'DELETE', body: JSON.stringify({ revision: document.revision }) }); onWithdraw(); })}>确认撤回资料</button></> : <button className="text-button" onClick={() => setWithdrawing(true)}><Trash2 size={13}/>撤回此资料</button>}{action.feedback}</div>
  </>}</section>;
}

export function KnowledgeSearch({ query, threadId, onAsk }: { query: string; threadId: string; onAsk: (prompt: string) => void }) {
  // 只在提交检索时挂载，命中原文可经过原有来源接口再次读取当前资格。
  const body = { thread_id: threadId, evidence: { query, collections: ['knowledge'], start_date: '2020-01-01', end_date: new Date().toLocaleDateString('sv-SE', { timeZone: 'Asia/Shanghai' }), limit: 10 } };
  const resource = useResource<RetrievalResult>(() => post('/evidence/search', body));
  const [current, setCurrent] = useState<RetrievedSource | null>(null), action = useAction();
  return <section className="knowledge-detail knowledge-results"><p className="eyebrow">RETRIEVAL / 当前有效资料</p><h2>“{query}”的知识片段</h2><p className="fine-print">本地检索 · 原文与出处 · 相关性排序不代表内容正确率</p><ErrorBox error={resource.error}/>{!resource.data && !resource.error && <Loading/>}
    {resource.data?.items.length === 0 && <div className="knowledge-empty"><Search size={25}/><h3>未找到匹配资料</h3><p>试试动作名或记录口径，也可先补充这方面的知识。</p></div>}
    {resource.data?.items.map(item => <article className="knowledge-hit" key={item.id}><span className="tag quiet">资料摘录 · 待核对</span><h3>{item.title}</h3><blockquote>{item.quote}</blockquote><p className="mono fine-print">来源 {item.source_id} · 版本 {item.source_version.slice(0, 12)}</p><button className="text-button" disabled={action.busy} onClick={() => void action.act(async () => { setCurrent(null); const source = await post<RetrievedSource>('/evidence/source', { body, locator: { id: item.id } }); setCurrent(source); })}>核对当前原文 <ArrowUpRight size={13}/></button></article>)}
    {action.feedback}{current && <div className="knowledge-readback" role="status"><h3>当前有效原文 · {current.title}</h3><blockquote>{current.quote}</blockquote><p className="mono fine-print">{current.source_version}</p><button className="button secondary" onClick={() => onAsk(`请根据知识库资料“${current.title}”（来源编号 ${current.source_id}）的当前原文解释“${query}”，保留出处与未知项。`)}>带到对话中核对</button></div>}
    {!!resource.data?.index?.oversize_sentences_omitted && <p className="fine-print">有 {resource.data.index.oversize_sentences_omitted} 个超长整句未索引，请到原文查看。</p>}
  </section>;
}

function KnowledgeCapabilities() {
  // 规范直接读取运行器目录；不把静态角色能力计作用户知识条目。
  const resource = useResource<Architecture>(() => api('/architecture'));
  return <><ErrorBox error={resource.error}/>{!resource.data && !resource.error && <Loading/>}<div className="knowledge-capabilities">{resource.data?.roles.map(role => <details key={role.id}><summary>{role.label}<span>{role.tools.length} 项领域工具</span></summary><pre className="readable-pre">{role.guidance}</pre></details>)}</div></>;
}
