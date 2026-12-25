import { useState } from 'react';
import { ChevronDown, ChevronRight, LoaderCircle, Plus } from 'lucide-react';
import type { ChatThread } from './types';
import type { Destination } from './navigation';
import { navigationOwner, primaryNav } from './navigation';

export default function SidebarNavigation({ current, threads, error, busy, scope = 'desktop', onNavigate, onRetry }: {
  current: Destination; threads: ChatThread[] | null; error: string; busy: boolean;
  scope?: string; onNavigate: (destination: Destination) => void; onRetry: () => void;
}) {
  // 主入口与历史分区排列，训练业务收在可直接打开的次级导航中。
  const [showAll, setShowAll] = useState(false);
  const visibleThreads = showAll ? threads : threads?.slice(0, 5);
  const secondary = navigationOwner(current.tab) !== 'evaluations' && !primaryNav.some(item => item.id === current.tab);
  return <nav className="sidebar-nav" aria-label={scope === 'desktop' ? '主导航' : '展开导航'}>
    <button type="button" className="rail-new-chat" aria-label="新建对话" disabled={busy} onClick={() => onNavigate({ tab: 'chat', newChat: true })}>
      {busy ? <LoaderCircle className="spin" size={17}/> : <Plus size={17}/>}<span>新对话</span>
    </button>
    <span className="nav-caption">工作空间</span>
    <div className="view-nav">{primaryNav.map(item => <button key={item.id} type="button" className={navigationOwner(current.tab) === item.id ? 'active' : ''} aria-current={navigationOwner(current.tab) === item.id ? 'page' : undefined} onClick={() => onNavigate({ tab: item.id })}>
      <item.icon size={18}/><span>{item.title}</span><ChevronRight className="nav-chevron" size={12}/>
    </button>)}</div>
    <section className="history-nav" aria-label="最近对话"><span className="nav-caption">最近对话</span>
      {error ? <div className="nav-error" role="alert">历史加载失败<button onClick={onRetry}>重试</button></div> : !threads ? <span className="nav-empty" role="status">加载历史…</span> : !threads.length ? <span className="nav-empty">还没有历史对话</span> : visibleThreads?.map(thread => <button type="button" className={`nav-child nav-thread ${current.tab === 'chat' && current.threadId === thread.id ? 'selected' : ''}`} key={thread.id} title={thread.title} aria-current={current.tab === 'chat' && current.threadId === thread.id ? 'page' : undefined} onClick={() => onNavigate({ tab: 'chat', threadId: thread.id })}>
        <span className="nav-child-title">{thread.title}</span>{thread.running && <span className="thread-running" aria-label="处理中"/>}
      </button>)}
      {!!threads && threads.length > 5 && <button type="button" className="nav-history-more" aria-expanded={showAll} onClick={() => setShowAll(!showAll)}><ChevronDown size={12}/>{showAll ? '收起历史' : `展开更多 · ${threads.length - 5}`}</button>}
    </section>
    <details className="business-links" open={secondary} aria-label="业务与系统入口"><summary>训练与系统<ChevronDown size={12}/></summary>{([
      ['plans', '候选与方案'], ['history', '实际训练记录'], ['analytics', '训练趋势'], ['personal', '饮食与身体'], ['bridge', '训记衔接'], ['library', '动作资料库'], ['architecture', '架构与权限'], ['profile', '个人设置'],
    ] as const).map(([tab, label]) => <button key={tab} className={`nav-child ${current.tab === tab ? 'selected' : ''}`} aria-current={current.tab === tab ? 'page' : undefined} onClick={() => onNavigate({ tab })}>{label}</button>)}</details>
  </nav>;
}
