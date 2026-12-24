import { useEffect, useRef, useState } from 'react';
import { ArrowRight, ChevronRight, Dumbbell, KeyRound, LoaderCircle, Menu, SlidersHorizontal } from 'lucide-react';
import { api, draftKey, post, selectWorkspace } from './api';
import RealCases from './RealCases';
import ChatHome from './Conversation';
import ProfilePage from './Profile';
import SidebarNavigation from './SidebarNavigation';
import { HistoryPage, TrainingPage } from './Training';
import { PlanPage, PlansPage } from './Plans';
import LibraryPage from './Library';
import TrainingDashboard from './TrainingDashboard';
import TrainingBoard from './TrainingBoard';
import PersonalRecordsPage from './PersonalRecords';
import FoodLibrary from './FoodLibrary';
import XunjiBridge from './XunjiBridge';
import { ArchitecturePage, EvaluationsPage } from './EngineeringPages';
import KnowledgePage from './KnowledgePage';
import ObservabilityPage from './ObservabilityPage';
import BusinessDashboard from './BusinessDashboard';
import type { TrainingPending } from './Training';
import type { ChatThread, Status } from './types';
import type { Destination, Tab } from './navigation';
import { navigationLabel, navigationOwner, primaryNav } from './navigation';
import { Back, ErrorBox, id, Modal, useResource } from './ui';

export default function App() {
  // 四个主入口共用训练离开保护，饮食库与知识库内的入口共用个人食物目录。
  const [auth, setAuth] = useState<'loading' | 'login' | 'ready' | 'offline'>('loading');
  const [status, setStatus] = useState<Status | null>(null), [error, setError] = useState('');
  const [chatThread, setChatThread] = useState(() => sessionStorage.getItem('fitness-current-chat') || 'legacy');
  const [destination, setDestination] = useState<Destination>(() => new URLSearchParams(window.location.search).has('boardStyle') ? {tab:'board'} : {tab:'chat',threadId:chatThread});
  const [drawer, setDrawer] = useState(false);
  const [trainingPending, setTrainingPending] = useState<TrainingPending>({ dirty: false, busy: false });
  const [leavePrompt, setLeavePrompt] = useState<{ destination: Destination; waiting: boolean } | null>(null);
  const [navBusy, setNavBusy] = useState(false), [navError, setNavError] = useState('');
  const navigating = useRef(false);
  const initialChoiceApplied = useRef(false);
  const [threadReady,setThreadReady] = useState(false);
  const threads = useResource<ChatThread[]>(() => auth === 'ready' ? api('/chat/threads') : Promise.resolve([]), auth);
  const { tab, sessionId } = destination;
  const evaluationArea = navigationOwner(tab) === 'evaluations';
  const knowledgeMeals = tab === 'memory' && destination.knowledgeSection === 'meals';

  async function check() {
    // 直接使用私密入口建立的设备 Cookie，无须手工输入凭据。
    setError('');
    try {
      const current=await api<Status>('/status');
      setStatus(current);await selectWorkspace(current.workspace_id);setAuth('ready');
    }
    catch (e) {
      if (e instanceof Error && 'status' in e && e.status === 401) setAuth('login');
      else { setAuth('offline'); setError('暂时连接不到练记服务，请检查网络或后端部署状态。'); }
    }
  }
  useEffect(() => {
    const login = () => { setAuth('login'); setStatus(null); };
    window.addEventListener('auth-required', login);void check();
    return () => window.removeEventListener('auth-required', login);
  }, []);
  useEffect(() => {
    if (auth !== 'ready') return;
    const timer = setInterval(() => { if (!document.hidden) threads.reload(); }, 5000);
    return () => clearInterval(timer);
  }, [auth]);
  useEffect(() => {
    if (auth !== 'ready' || !threads.data || initialChoiceApplied.current) return;
    initialChoiceApplied.current = true;
    const savedThread = sessionStorage.getItem('fitness-current-chat');
    if (savedThread && threads.data.some(thread => thread.id === chatThread)) { setThreadReady(true); return; }
    // 空主题不在历史目录，通过原幂等创建接口恢复当前草稿；首次进入才分配新编号。
    void post<ChatThread>('/chat/threads', { request_id: savedThread && savedThread !== 'legacy' ? savedThread : id() }).then(thread => {
      setChatThread(thread.id); sessionStorage.setItem('fitness-current-chat', thread.id);
      setDestination(current => current.tab === 'chat' ? { ...current, threadId: thread.id } : current);
      setThreadReady(true); threads.reload();
    }).catch(error => { initialChoiceApplied.current = false; setNavError(error instanceof Error ? error.message : '新建主题失败'); });
  }, [threads.data, auth]);

  async function applyNavigation(target: Destination) {
    // 导航获准后才创建空对话，避免取消离开训练仍产生主题；网络重试由编号幂等。
    if (navigating.current) return;
    navigating.current = true; setNavBusy(true); setNavError('');
    try {
      const next = { ...target };
      if (next.newChat) {
        const thread = await post<ChatThread>('/chat/threads', { request_id: id() });
        next.threadId = thread.id; delete next.newChat; threads.reload();
      }
      if (next.tab === 'chat') {
        next.threadId ||= chatThread;
        setChatThread(next.threadId); sessionStorage.setItem('fitness-current-chat', next.threadId);
      }
      setDestination(next); setLeavePrompt(null); setDrawer(false); window.scrollTo({ top: 0 });
    } catch (e) { setNavError(e instanceof Error ? e.message : '导航失败，请重试。'); }
    finally { navigating.current = false; setNavBusy(false); }
  }
  function requestNavigation(target: Destination) {
    // 侧栏、手机导航和新建按钮共用原有训练离开保护。
    if (navigating.current) return;
    if (trainingPending.busy || trainingPending.dirty) {
      setDrawer(false); setLeavePrompt({ destination: target, waiting: trainingPending.busy }); return;
    }
    void applyNavigation(target);
  }
  function navigate(next: Tab) {
    // 打开一级入口，普通对话继续选中的主题。
    requestNavigation({ tab: next, ...(next === 'chat' ? { threadId: chatThread } : {}) });
  }
  function openSession(session: string) {
    // 打开训练记录或现场执行，不把其对话混入普通主题。
    requestNavigation({ tab: 'history', sessionId: session, historyFilter: destination.historyFilter });
  }
  function askAgent(prompt: string) {
    // 将导入或查询请求放入当前对话草稿，保留用户已经输入的内容。
    const key = draftKey(`thread:${chatThread}`), previous = sessionStorage.getItem(key);
    sessionStorage.setItem(key, previous ? `${previous}\n\n${prompt}` : prompt);
    requestNavigation({ tab: 'chat', threadId: chatThread });
  }
  const navigationProps = { current: { ...destination, threadId: chatThread }, threads: threads.data,
    error: threads.error, busy: navBusy, onNavigate: requestNavigation, onRetry: threads.reload };

  if (auth === 'loading') return <main className="launch-state"><Brand/><LoaderCircle className="spin" size={24}/><p>连接你的训练空间…</p></main>;
  if (auth === 'offline') return <main className="launch-state"><Brand/><ErrorBox error={error}/><button className="button primary" onClick={() => { setAuth('loading'); void check(); }}>重新连接</button></main>;
  if (auth === 'login') return <PrivateEntry onRetry={()=>void check()}/>;
  return <div className="app-shell">
    <aside className="sidebar"><Brand/>
      <div className="sidebar-scroll"><SidebarNavigation {...navigationProps}/></div>
      <div className="sidebar-bottom"><button className="workspace-user" onClick={() => navigate('profile')}><span className="workspace-avatar">练</span><span><strong>本机工作空间</strong><small>个人资料与会话</small></span><SlidersHorizontal size={16}/></button></div>
    </aside>
    <div className="workspace">
      <header className="topbar"><div className="mobile-brand"><button className="mobile-menu-button" aria-label="展开导航与对话历史" onClick={() => setDrawer(true)}><Menu size={20}/></button><Brand/></div>
        <span className="breadcrumb">工作空间<ChevronRight size={13}/>{evaluationArea && tab !== 'evaluations' && <>评测<ChevronRight size={13}/></>}{(knowledgeMeals || tab === 'library') && <>知识库<ChevronRight size={13}/></>}<strong>{navigationLabel(destination)}</strong></span>
        <div className="topbar-tools"><span className="connection-status"><i/>已连接</span><span className="runtime-chip">{status?.execution_mode === 'scripted_offline' ? '离线脚本' : 'Python · LangGraph'}</span><button className="icon-button" aria-label="服务与连接设置" onClick={() => navigate('profile')}><SlidersHorizontal size={17}/></button></div>
      </header>
      <main className={`main-content ${tab==='chat'?'chat-content':''}`} id="main-content"><ErrorBox error={navError}/>{status?.execution_mode==='scripted_offline'&&<details className="demo-mode-banner"><summary>离线脚本演示 <span>合成数据</span></summary><p>固定脚本驱动，非自由模型回答。工具与业务接口执行真实代码，不调用外部模型。</p></details>}
        {status && !status.chat_configured && status.execution_mode !== 'scripted_offline' && tab !== 'profile' && tab !== 'board' && tab !== 'meals' && !knowledgeMeals && <button className="configuration-banner" onClick={() => navigate('profile')}><span>对话模型尚未配置 · 请先查看服务设置</span><span>查看配置<ArrowRight size={14}/></span></button>}
        {tab === 'chat' && !threadReady && <><ErrorBox error={threads.error}/><p>{threads.error || navError ? '任务空间尚未就绪，请重新读取。' : '准备空白任务空间…'}</p>{(threads.error || navError) && <button className="button secondary" onClick={threads.reload}>重新读取主题</button>}</>}
        {tab === 'chat' && threadReady && <ChatHome key={chatThread} threadId={chatThread} demoTasks={status?.demo_tasks} onThread={threadId=>requestNavigation({tab:'chat',threadId})} onHistoryChange={threads.reload} onSession={openSession}/>}
        {evaluationArea && <nav className="evaluation-sections" aria-label="评测栏目">
          <button type="button" aria-current={tab === 'evaluations' ? 'page' : undefined} onClick={() => navigate('evaluations')}>评测报告</button>
          <button type="button" aria-current={tab === 'realCases' ? 'page' : undefined} onClick={() => navigate('realCases')}>真实案例</button>
          <button type="button" aria-current={tab === 'observability' ? 'page' : undefined} onClick={() => navigate('observability')}>运行观测</button>
          <button type="button" aria-current={tab === 'businessReviews' ? 'page' : undefined} onClick={() => navigate('businessReviews')}>业务评审</button>
          <button type="button" aria-current={tab === 'memory' || tab === 'library' ? 'location' : undefined} onClick={() => navigate('memory')}>知识库</button>
        </nav>}
        {(knowledgeMeals || tab === 'library') && <Back onClick={() => navigate('memory')}>返回知识库</Back>}
        {tab === 'memory' && !knowledgeMeals && <KnowledgePage key={chatThread} threadId={chatThread} onLibrary={() => navigate('library')} onMeals={() => requestNavigation({tab:'memory',knowledgeSection:'meals'})} onAsk={askAgent}/>}
        {tab === 'evaluations' && <EvaluationsPage/>}
        {tab === 'realCases' && <RealCases/>}
        {tab === 'observability' && <div className="evaluation-page"><ObservabilityPage/></div>}
        {tab === 'businessReviews' && <BusinessDashboard/>}
        {tab === 'board' && <TrainingBoard onNutrition={() => requestNavigation({tab:'meals',mealDiary:true})} onChat={() => navigate('chat')} onRecords={() => navigate('analytics')} onImport={() => navigate('bridge')}/>}
        {(tab === 'meals' || knowledgeMeals) && (destination.mealDiary ? <><Back onClick={()=>navigate('meals')}>返回饮食库</Back><PersonalRecordsPage mealsOnly/></> : <FoodLibrary onImport={askAgent} onDiary={()=>requestNavigation({tab:'meals',mealDiary:true})}/>)}
        {tab === 'architecture' && <ArchitecturePage/>}
        {tab === 'plans' && (destination.planId ? <PlanPage key={destination.planId} planId={destination.planId} onBack={() => navigate('plans')} onOpen={planId => requestNavigation({ tab: 'plans', planId })} onSession={openSession}/> : <PlansPage onOpen={planId => requestNavigation({ tab: 'plans', planId })} filter={destination.planFilter || 'all'} onFilterChange={planFilter => requestNavigation({ tab: 'plans', planFilter })}/>)}
        {tab === 'library' && <LibraryPage mode={destination.libraryMode || 'saved'} onModeChange={libraryMode => requestNavigation({ tab: 'library', libraryMode })}/>}
        {tab === 'history' && !sessionId && <HistoryPage onSession={openSession} onPlans={() => navigate('plans')} filter={destination.historyFilter || 'all'} onFilterChange={historyFilter => requestNavigation({ tab: 'history', historyFilter })}/>}
        {tab === 'history' && sessionId && <TrainingPage key={sessionId} sessionId={sessionId} onPendingChange={setTrainingPending} onBack={() => navigate('chat')}/>}
        {tab === 'analytics' && <TrainingDashboard onImport={() => navigate('bridge')} onChat={() => navigate('chat')} onSession={openSession}/>}
        {tab === 'personal' && <PersonalRecordsPage/>}
        {tab === 'bridge' && <XunjiBridge onChat={() => navigate('chat')} onPlans={() => navigate('plans')} onHistory={() => navigate('history')}/>}
        {tab === 'profile' && <><button className="back" onClick={() => navigate('chat')}>返回对话</button><ProfilePage section={destination.profileSection || 'services'}/></>}
      </main>
    </div>
    <nav className="mobile-nav" aria-label="移动主导航">{primaryNav.map(item => <button key={item.id} className={navigationOwner(tab) === item.id ? 'active' : ''} aria-current={navigationOwner(tab) === item.id ? 'page' : undefined} onClick={() => navigate(item.id)}><item.icon size={18}/><span>{item.title}</span></button>)}</nav>

    {drawer && <Modal title="导航与对话" onClose={() => setDrawer(false)}><SidebarNavigation {...navigationProps} scope="mobile"/></Modal>}
    {leavePrompt && <Modal title={leavePrompt.waiting ? '训练记录正在保存' : '离开这次训练？'} onClose={() => setLeavePrompt(null)}>
      {leavePrompt.waiting ? <><p className="muted">训练记录正在保存，请等待保存完成后再离开。你可以先返回训练页面查看进度。</p><div className="modal-footer"><button type="button" className="button primary" onClick={() => setLeavePrompt(null)}>返回训练</button></div></> :
        <><p className="muted">还有未保存的训练填写内容。离开会丢弃这些内容，已经记录的组数会保留。</p><div className="modal-footer"><button type="button" className="button secondary danger" disabled={trainingPending.busy || navBusy} onClick={() => { if (!trainingPending.busy) void applyNavigation(leavePrompt.destination); }}>放弃未保存内容并离开</button><button type="button" className="button primary" onClick={() => setLeavePrompt(null)}>继续填写</button></div></>}
    </Modal>}
  </div>;
}

function Brand() {
  // 渲染练记品牌标识。
  return <div className="brand"><span className="brand-mark"><Dumbbell size={20} strokeWidth={2}/></span><span className="brand-name">练记</span></div>; }
function PrivateEntry({onRetry}:{onRetry:()=>void}) {
  // 未授权设备只提示打开私密入口，不再要求用户输入或复制访问码。
  return <main className="login-page"><section className="login-intro"><Brand/><div><p className="eyebrow">你的私人训练空间</p><h1>每次训练，<br/>都有迹可循。</h1><p>记录训练与饮食，<br/>让助手了解你的长期进步。</p></div></section><section className="login-form-panel"><div className="login-form-wrap"><span className="login-key"><KeyRound size={24}/></span><h2>请从你的私密入口打开</h2><p>首次打开私密链接后，这台设备会自动记住登录状态。</p><button className="button primary" onClick={onRetry}>重新连接</button></div></section></main>;
}
