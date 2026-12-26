import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import vm from 'node:vm';
import ts from 'typescript';

// 执行正式组件的 JSX 和事件处理器，验证对话入口、读取与执行分离及未知值。
const require = createRequire(import.meta.url), state = [], calls = [];
let cursor = 0, pending, data = null, postResponse = { id: 'new-offline' }, resourceValues = null, resourceCursor = 0;
function load(file, mocks = {}) {
  // 只替换网络和 Hook 边界；导航判断与按钮处理使用正式实现。
  const module = { exports: {} };
  const source = readFileSync(new URL(`../src/${file}`, import.meta.url), 'utf8');
  const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX } });
  vm.runInNewContext(outputText, { exports: module.exports, require: name => mocks[name] || (name.endsWith('.css') ? {} : mocks.localStubs && name.startsWith('./') ? { default: () => null } : require(name)), setInterval, clearInterval, sessionStorage: { getItem: () => null } });
  return module.exports;
}
function nodes(node) {
  // 找到真实按钮和表单，不匹配源码字符串。
  return !node || typeof node !== 'object' ? [] : [node, ...[node.props?.children].flat(Infinity).flatMap(nodes)];
}
function text(value) {
  // 按 JSX 子节点顺序收集可见文字。
  if (Array.isArray(value)) return value.map(text).join('');
  if (value && typeof value === 'object') return text(value.props?.children);
  return typeof value === 'number' || typeof value === 'string' ? String(value) : '';
}
const react = { useEffect: () => {}, useState: initial => { const slot = cursor++; if (!(slot in state)) state[slot] = typeof initial === 'function' ? initial() : initial; return [state[slot], value => { state[slot] = typeof value === 'function' ? value(state[slot]) : value; }]; } };
react.useRef = initial => { const slot=cursor++; if(!(slot in state))state[slot]={current:initial}; return state[slot]; };
const ui = { ErrorBox: () => null, Loading: () => null, Modal: () => null, SectionHead: () => null,
  useResource: () => ({ data: resourceValues ? resourceValues[resourceCursor++] : data, error: '', reload: () => calls.push('reload') }),
  useAction: () => ({ busy: false, act: fn => { pending = fn(); return pending; } }) };
const nav = load('navigation.ts');
// 只用合成指标校验云端快照。缺测不补零，复评不可替换原回答的时延。
const bench = load('benchmark.ts');
const metric = { id:'case1', variant:'workspace', category:'nutrition', difficulty:'easy', human:false,
  execution:'completed', mode:'unchanged', tool:null, state:'passed', behavior:'passed', strict:'unverified',
  judge:'graded', pending:1, failures:[], delivery:'unobserved', ttft:null, elapsed:350, calls:0, ok:0, gaps:['rule'] };
const baseline = bench.readBatch({schema:'lianji-dashboard-v1', day:'2026-01-01', model:'mock', judge:'mock',
  dataset:'synthetic', run:'a'.repeat(64), mode:'recorded', upper:null, limit:null, rows:[metric]});
assert.equal(bench.percentile(baseline.rows,'ttft',.95),null);
assert.equal(bench.percentile(baseline.rows,'elapsed',.95),350);
assert.throws(()=>bench.readBatch({...baseline,rows:[metric,metric]}));
assert.throws(()=>bench.readBatch({...baseline,rows:[{...metric,gaps:['unknown']}]}));
const rescored = bench.readBatch({...baseline,run:'b'.repeat(64),rows:[{...metric,strict:'passed',gaps:[],pending:0}],
  rescore:{parent:baseline.run,rules_sha256:'c'.repeat(64),criteria:{passed:1,failed:0,unverified:0,unbound:0},
    changes:{case1:{before:'unverified',after:'passed'}}}});
assert.ok(bench.sameAnswers(baseline,rescored));
assert.ok(!bench.sameAnswers(baseline,{...rescored,rows:[{...rescored.rows[0],elapsed:1}]}));
assert.ok(!bench.sameAnswers(baseline,{...rescored,model:'changed'}));
// 线上单轮达成、题库严格通过和多标签召回分别使用自己的分母。
const metrics = load('evaluationMetrics.ts');
const quality = metrics.taskMetrics({total:27,graded:24,failed:4,
  outcomes:{fulfilled:15,needs_clarification:3,blocked_by_tool:2,misunderstood:3,partial:1}});
assert.equal(quality.pass,'62.5%');
assert.equal(quality.excluded,3);
assert.equal(quality.clarification+quality.blocked,5);
assert.equal(metrics.taskMetrics({total:3,graded:0,outcomes:{}}).pass,'—');
assert.equal(metrics.taskMetrics({total:2,graded:2,outcomes:{partial:2}}).pass,'0.0%');
assert.equal(metrics.strictMetrics(baseline.rows).pass,'待定');
assert.equal(metrics.strictMetrics(rescored.rows).pass,'100.0%');
assert.equal(metrics.strictMetrics([...baseline.rows,...rescored.rows]).unknown,1);
assert.equal(metrics.strictMetrics([...rescored.rows,{strict:'failed'}]).pass,'50.0%');
const intents = metrics.intentMetrics({samples:20,tp:30,fp:2,fn:3,exact:15});
assert.equal(intents.recall,'90.91%');
assert.equal(intents.precision,'93.75%');
assert.equal(intents.f1,'92.31%');
assert.equal(metrics.intentMetrics({tp:0,fp:1,fn:0}).recall,'—');
assert.deepEqual(Array.from(nav.primaryNav, item => item.id), ['chat', 'board', 'meals', 'evaluations']);
assert.equal(nav.navigationOwner('board'),'board');
assert.equal(nav.navigationLabel({tab:'board'}),'训练看板');
assert.equal(nav.navigationOwner('analytics'),'board');
for (const tab of ['plans', 'history', 'bridge']) assert.equal(nav.navigationOwner(tab), 'chat');
assert.equal(nav.navigationOwner('personal'), 'meals');
assert.equal(nav.navigationOwner('meals'), 'meals');
assert.equal(nav.navigationLabel({tab:'meals'}), '饮食库');
assert.equal(nav.navigationLabel({tab:'meals',mealDiary:true}), '饮食记录');
assert.equal(nav.navigationOwner('library'), 'board');
assert.equal(nav.navigationOwner('evaluations'), 'evaluations');
assert.equal(nav.navigationOwner('observability'), 'evaluations');
assert.equal(nav.navigationLabel({tab:'observability'}), '运行观测');
assert.equal(nav.navigationOwner('architecture'), 'chat');
const sidebar = load('SidebarNavigation.tsx', { react, './navigation': nav });
state.length = 0; cursor = 0;
const destinations = [];
let navigation = sidebar.default({ current: { tab: 'chat', threadId: 'one' }, expanded: { chat: true },
  threads: [{ id: 'one', title: '现有对话' }], error: '', busy: false,
  onNavigate: value => destinations.push(value), onToggle() {}, onRetry() {} });
assert.match(text(navigation), /新对话.*工作空间.*对话.*训练看板.*饮食库.*评测.*最近对话.*现有对话.*训练与系统/s);
assert.ok(!text(navigation).includes('视频'));
assert.doesNotMatch(text(navigation), /知识库/);
assert.match(text(navigation), /动作资料库/);
for (const label of ['候选与方案', '实际训练记录', '饮食与身体', '架构与权限']) assert.ok(text(navigation).includes(label));
nodes(navigation).find(node => node.props?.['aria-label'] === '新建对话').props.onClick();
nodes(navigation).find(node => node.type === 'button' && text(node) === '现有对话').props.onClick();
assert.equal(destinations[0].newChat, true);
assert.equal(destinations[1].threadId, 'one');
const chat = load('Conversation.tsx', { react, './ui': ui, './api': { draftKey: key => key }, localStubs: true });
state.length = 0; cursor = 0;
const home = chat.default({ threadId: 'one', onHistoryChange() {}, onSession() {}, onThread() {} });
assert.equal(home.props.className, 'chat-home');
assert.ok(!nodes(home).some(node => node.type === 'button'));
assert.ok(nodes(home).some(node => node.type === chat.Conversation));
const chatProps = { threadId: 'one', onSheet() {}, onSession() {}, onConfirmed() {} };
function conversationView() {
  // 请求选择只控制并排详情，主对话始终保留完整消息。
  cursor = 0; return chat.Conversation(chatProps);
}
state.length = 0; data = [];
let conversation = conversationView();
assert.match(text(conversation), /今天，想怎样训练/);
assert.equal(nodes(conversation).find(node => node.type === 'button' && text(node)==='运行详情').props.disabled, true);
assert.ok(!nodes(conversation).some(node => node.props?.className === 'workbench-detail'));
nodes(conversation).find(node => node.type === 'button' && text(node).startsWith('沿用上次')).props.onClick();
assert.equal(nodes(conversationView()).find(node => node.type === 'textarea').props.value, '按我上次的训练记录整理这次安排');
assert.ok(!nodes(conversation).some(node => node.type === ui.Modal));
data = ['first', 'second'].map((id, index) => ({ id, text: `问题${index}`, status: 'completed', steps: [], thread_id: 'one', card: { type: 'answer', text: '合成回答' } }));
state.length = 0; conversation = conversationView();
assert.equal(nodes(conversation).filter(node => node.type === 'article').length, 2);
nodes(conversation).filter(node => node.type === 'button' && text(node) === '查看本次运行')[0].props.onClick();
conversation = conversationView();
assert.ok(!nodes(conversation).some(node => node.type === ui.Modal));
assert.ok(nodes(conversation).some(node => node.props?.turnId === 'first' && node.key === 'first'));
nodes(conversation).find(node => node.type === 'select').props.onChange({ target: { value: 'second' } });
conversation = conversationView();
assert.ok(nodes(conversation).some(node => node.props?.turnId === 'second'));
assert.equal(nodes(conversation).filter(node => node.type === 'article').length, 2);
nodes(conversation).find(node => node.type === 'button' && node.props['aria-label']==='关闭运行详情').props.onClick();
conversation=conversationView();
assert.ok(!nodes(conversation).some(node => node.props?.className === 'workbench-detail'));
nodes(conversation).find(node => node.type === 'button' && text(node)==='运行详情').props.onClick();
assert.ok(nodes(conversationView()).some(node => node.props?.turnId === 'second' && node.key === 'second'));
state.length = 0; cursor = 0;
const postedBodies = [];
const api = { api: async path => { calls.push(path); return data; }, post: async (path, body) => { calls.push(path); postedBodies.push(body); return postResponse; } };
const observationPage = load('ObservabilityPage.tsx', { './reviewLabels':load('reviewLabels.ts'), react, './api': api, './ui': ui });
const inspector = load('RunInspector.tsx', { './ReplyReview': { ReplyReview: () => null }, react, './api': api, './ui': ui, './ObservabilityPage': observationPage });
const event = { ordinal: 1, agent: 'training', tool: 'get_history', success: false, summary: '读取实际历史', arguments: {}, duration_ms: null, error: '来源版本已变化' };
let output = inspector.EventSequence({ events: [event] });
assert.match(text(output), /阻断.*来源版本已变化/s);
assert.ok(!text(output).includes('0.0 ms'));
output = inspector.EventSequence({ events: [{ ...event, success: true, duration_ms: 0 }] });
assert.ok(text(output).includes('0.0 ms'));
data = { id: 'old-run', status: 'completed', mode: 'real_execution', usage: { model_calls: null, tool_calls: null, delegations: null }, quality: {}, events: null, event_count: null, context: { selected: null, retrieval_sources: null }, model_attempts: null };
output = inspector.default({ turnId: 'old-run', status: 'completed' });
assert.match(text(output), /未采集/); assert.match(text(output), /old-run/); assert.ok(!text(output).includes('0 /'));
assert.match(text(output), /对话模型方法调用/);
data.context = { selected: Array.from({ length: 40 }, (_, index) => ({ id: `turn-${index}`, source_version: 'v', private_projection: false, invalidated_tools: [], reason: '预算内完整轮次' })), candidate_count: 40, candidate_limit: 40, omitted_turn_ids: [], retrieval_sources: null };
output = inspector.default({ turnId: 'old-run', status: 'completed' });
assert.match(text(output), /选入 40 个历史轮次.*候选 40 轮（最多 40 轮）/s);
assert.ok(text(output).includes('turn-39'));
const evaluations = load('EvaluationPage.tsx', { react, './api': api, './ui': ui, './RunInspector': inspector });
const pages = load('EngineeringPages.tsx', { react, './api': api, './ui': ui, './Memories': {}, './RetrievalSettings': {}, './RetrievalEvidence': {}, './RunInspector': inspector, './EvaluationPage': evaluations });
const catalog = { suites: [{ id: 'smoke', title: '核心机制', description: '固定合成题集', scenario_count: 5, scenarios: [{ id: 'test', title: '场景一' }] }, { id: 'knowledge', title: '知识生命周期', description: '资料新增至撤回', scenario_count: 1, scenarios: [{ id: 'knowledge.lifecycle', title: '知识资料生命周期' }] }] };
function evaluationView() {
  // 真实页面事件走当前套件，目录读取本身不运行评测。
  cursor = 0; resourceCursor = 0; resourceValues = [data, catalog]; return pages.EvaluationsPage();
}
data = [{ id: 'old-report', status: 'completed', mode: 'offline' }];
cursor = 0; state.length = 0; calls.length = 0;
output = evaluationView();
assert.equal(calls.length, 0);
nodes(output).find(node => node.type === 'button' && text(node).includes('离线运行 old-repo')).props.onClick();
output = evaluationView();
assert.equal(calls.length, 0);
assert.ok(nodes(output).some(node => typeof node.type === 'function' && node.props.identity === 'old-report' && node.key === 'old-report'));
nodes(output).find(node => node.type === 'select' && node.props['aria-label'] === '评测套件').props.onChange({ target: { value: 'knowledge' } });
output = evaluationView();
nodes(output).find(node => node.type === 'button' && text(node).includes('运行所选套件')).props.onClick();
await pending;
assert.deepEqual(calls, ['/evaluations/offline', 'reload']);
assert.equal(postedBodies.at(-1).suite_id, 'knowledge');
data = [{ id: 'busy', status: 'running', mode: 'offline' }];
output = evaluationView();
assert.equal(nodes(output).find(node => node.type === 'button' && text(node).includes('离线验证运行中')).props.disabled, true);
resourceValues = null;
const selectedCases = [], report = { mode: 'offline', sample_count: 2, cost_cny: 0, results: [
  { scenario_id: 'pass', title: '通过案例', deterministic_status: 'passed', checks: [], content_review: { status: 'unverified' } },
  { scenario_id: 'fail', title: '撤回失效', deterministic_status: 'failed', checks: [{ name: 'revoked', status: 'failed', detail: '旧资料仍命中' }], content_review: { status: 'unverified' } },
] };
output = evaluations.EvaluationSummary({ report, onCase: value => selectedCases.push(value) });
assert.match(text(output), /业务断言通过率50%/);
assert.match(text(output), /1 \/ 2 个场景通过 · 离线机制/);
assert.match(text(output), /撤回失效.*旧资料仍命中/s);
assert.ok(!text(output).includes('准确率'));
nodes(output).find(node => node.type === 'button' && text(node).includes('撤回失效')).props.onClick();
assert.deepEqual(selectedCases, ['fail']);
output = evaluations.EvaluationSummary({ report: { ...report, cost_cny: null, sample_count: 0, results: [] }, onCase() {} });
assert.match(text(output), /暂无可计算的场景/); assert.match(text(output), /报告未采集费用/); assert.ok(!text(output).includes('NaN'));
state.length=0;calls.length=0;data=[{id:'current-thread',title:'当前对话'}];
function memoryView(){
  // 重渲染正式检索页，测试表单范围和旧异步响应的隔离。
  cursor=0;return pages.MemoryRetrievalPage({threadId:'current-thread'});
}
output=memoryView();
nodes(output).find(node=>node.type==='input'&&node.props['aria-label']==='证据查询内容').props.onChange({target:{value:'划船'}});
output=memoryView();
const source={id:'evidence-id',source_id:'wiki-one',source_version:'old-version',title:'合成动作',quote:'合成原文',metadata:{},collection:'knowledge'};
postResponse={items:[source],method:'lexical_fts5_bm25'};
nodes(output).find(node=>node.type==='form').props.onSubmit({preventDefault(){}});await pending;
output=memoryView();
let sources=nodes(output).find(node=>node.props.result?.items?.[0]?.id==='evidence-id');
assert.ok(sources);
postResponse={...source,source_version:'new-version',quote:'更正后的当前原文'};
sources.props.onRead('引用编号：evidence-id）');await pending;
assert.match(text(memoryView()),/来源版本已变化/);
let resolveRead;postResponse=new Promise(resolve=>{resolveRead=resolve;});
sources.props.onRead('引用编号：evidence-id）');
output=memoryView();nodes(output).find(node=>node.type==='input'&&node.props['aria-label']==='证据查询内容').props.onChange({target:{value:'深蹲'}});
memoryView();resolveRead({...source,source_version:'stale-response'});await pending;
assert.ok(!nodes(memoryView()).some(node=>node.props.result?.items?.[0]?.source_version==='stale-response'));
const plansUi = { ...ui, Empty: () => null };
const plansPage = load('Plans.tsx', { react, './api': api, './ui': plansUi, localStubs: true });
state.length=0;data=[];cursor=0;resourceValues=null;
let plansView=plansPage.PlansPage({onOpen(){}});
assert.ok(!text(plansView).includes('导入视频'));
assert.ok(!text(plansView).includes('导入第一个视频'));
assert.match(nodes(plansView).find(node=>node.type===plansUi.Empty).props.text,/Agent.*手动编排/);
nodes(plansView).find(node=>node.type==='button'&&text(node)==='手动编排个人方案').props.onClick();cursor=0;
plansView=plansPage.PlansPage({onOpen(){}});
assert.ok(nodes(plansView).some(node=>node.type===plansUi.Modal&&node.props.title==='手动编排个人方案'));
console.log('工程工作台：对话入口映射、历史数据兼容、未知观测、真实耗时、阻断原因、报告只读与显式离线执行通过。');

// 同一条自动通过的回答允许独立判差，前端只提交标注和版本。
const submissions = [];
state.length=0;
const sample = { request:'合成问题', answer:'合成答复', automatic:{status:'fulfilled'}, review:null };
const reviewUi = { ...ui, useResource:()=>({data:sample, setData:next=>Object.assign(sample,next)}) };
const feedback = load('ReplyReview.tsx',{'./reviewLabels':load('reviewLabels.ts'),react, './ui':reviewUi, './api':{
  put:async(path,body)=>{ submissions.push({path,body}); return {...body,revision:'saved'}; }
}});
function reviewForm(){
  // 复用真实表单组件，按用户操作依次重新渲染。
  cursor=0;
  return feedback.ReplyReview({turnId:'sample-run',showConversation:true});
}
function clickReview(name){
  // 由按钮文本定位，确保真实交互能触发状态变化。
  nodes(reviewForm()).find(node=>node.type==='button' && text(node).trim()===name).props.onClick();
}
assert.match(text(reviewForm()),/合成问题.*合成答复/);
clickReview('Bad Case');
nodes(reviewForm()).find(node=>node.type==='select').props.onChange({target:{value:'partial'}});
nodes(reviewForm()).find(node=>node.type==='textarea').props.onChange({target:{value:'漏记'}});
assert.equal(submissions.length,0);
clickReview('保存到真实案例');
await new Promise(setImmediate);
assert.deepEqual(JSON.parse(JSON.stringify(submissions)),[{path:'/runs/sample-run/review',body:{label:'bad',revision:null,comment:'漏记',outcome:'partial',problem:null,cause:null,confirmed:false,expectation:''}}]);
assert.match(text(reviewForm()),/已收录/);
assert.equal(sample.automatic.status,'fulfilled');
assert.equal(nav.navigationOwner('realCases'),'evaluations');
