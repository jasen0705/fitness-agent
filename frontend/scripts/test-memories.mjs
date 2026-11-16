import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import vm from 'node:vm';
import ts from 'typescript';

// 执行真实记忆卡组件，替换外部请求与 Hook 调度，检查生命周期和日期边界。
const require = createRequire(import.meta.url), state = [], calls = [];
let cursor = 0, pending, actionError, nextResponse, nextError;
const writes = [];
const source = readFileSync(new URL('../src/Memories.tsx', import.meta.url), 'utf8');
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX } });
const module = { exports: {} };
vm.runInNewContext(outputText, { exports: module.exports, require: name => {
  if (name === 'react') return { useEffect: () => {}, useState: initial => { const slot = cursor++; if (!(slot in state)) state[slot] = initial; return [state[slot], value => { state[slot] = value; }]; } };
  if (name === './api') return {
    post: async path => { calls.push(path); return nextResponse; },
    put: async (path, body) => { writes.push({ path, body }); if (nextError) throw nextError; return nextResponse; },
  };
  if (name === './ui') return { useAction: () => ({ busy: false, act: fn => { pending = fn().catch(error => { actionError = error; }); } }) };
  return require(name);
} });
const { memoryStatus, MemoryCard } = module.exports;
const memory = { id: 'memory/1', content: '优先哑铃', source_quote: '优先哑铃', scope: 'stage', expires_on: '2999-10-04', status: 'pending', context: null, source: { text: '以后优先哑铃', session_id: null }, created_at: '2026-10-04T08:00:00' };
assert.equal(memoryStatus({ ...memory, status: 'active', expires_on: '2026-10-04' }, new Date('2026-10-04T15:59:59Z')), 'active');
assert.equal(memoryStatus({ ...memory, status: 'active', expires_on: '2026-10-04' }, new Date('2026-10-04T16:00:00Z')), 'expired');
for (const status of ['revoked', 'rejected', 'expired']) assert.equal(memoryStatus({ ...memory, status, expires_on: '2000-01-01' }), status);
assert.equal(memoryStatus({ ...memory, scope: 'long_term', status: 'active', expires_on: null }), 'active');

function buttons(node) {
  // 查找实际 JSX 输出中的按钮，直接调用其事件处理器。
  if (!node || typeof node !== 'object') return [];
  const children = Array.isArray(node.props?.children) ? node.props.children.flat(Infinity) : [node.props?.children];
  return [...(node.type === 'button' ? [node] : []), ...children.flatMap(buttons)];
}
function render(initial = memory, extra = {}) {
  // 保留组件状态模拟重绘；新卡片在场景之间显式清空状态。
  cursor = 0;
  return buttons(MemoryCard({ memory: initial, onChanged: () => {}, ...extra }));
}
for (const [label, operation, status] of [['采用这条记忆', 'confirm', 'active'], ['取消', 'reject', 'rejected'], ['撤销记忆', 'revoke', 'revoked']]) {
  state.length = 0; calls.length = 0;
  const initial = { ...memory, status: operation === 'revoke' ? 'active' : 'pending' };
  nextResponse = { ...initial, status };
  let ended = 0, refreshed = 0;
  render(initial, { onChanged: () => { refreshed++; }, confirmation: { busy: false, begin: () => true, end: () => { ended++; } } }).find(button => button.props.children === label).props.onClick();
  await pending;
  assert.deepEqual(calls, [`/memories/memory%2F1/${operation}`]);
  assert.equal(ended, 1); assert.equal(refreshed, 1); assert.equal(state[0].status, status);
  assert.equal(render(initial).some(button => button.props.children === '采用这条记忆'), false);
}
state.length = 0; calls.length = 0;
render(memory, { confirmation: { busy: false, begin: () => false, end: () => assert.fail('未获得锁不能释放') } }).find(button => button.props.children === '采用这条记忆').props.onClick();
await pending; assert.equal(calls.length, 0);
state.length = 0; nextResponse = { ...memory, status: 'active' };
render(memory, { onChanged: () => { throw new Error('刷新失败'); } }).find(button => button.props.children === '采用这条记忆').props.onClick();
await pending; assert.equal(state[0].status, 'active'); assert.match(actionError.message, /刷新失败/);
for (const status of ['revoked', 'rejected', 'expired']) { state.length = 0; assert.equal(render({ ...memory, status }).length, 0); }
state.length = 0; assert.equal(render({ ...memory, status: 'active', scope: 'session' }, { onEdit: () => {} }).some(button => button.props.children === '修改'), false);
for (const planning of [undefined, false]) {
  state.length = 0; writes.length = 0;
  const initial = { ...memory, status: 'active', use_for_planning: planning, planning_revision: 3 };
  nextResponse = { ...initial, use_for_planning: planning === false, planning_revision: 4 };
  render(initial).find(button => button.props.children === (planning === false ? '改为参与安排核对' : '改为仅检索参考')).props.onClick();
  await pending;
  assert.equal(writes[0].path, '/memories/memory%2F1/planning-use');
  assert.equal(writes[0].body.revision, 3); assert.equal(writes[0].body.use_for_planning, planning === false);
  assert.equal(state[0].use_for_planning, nextResponse.use_for_planning);
}
state.length = 0; writes.length = 0; nextError = new Error('409 用途已变化');
render({ ...memory, status: 'active' }).find(button => button.props.children === '改为仅检索参考').props.onClick();
await pending;
assert.equal(state[0].use_for_planning, undefined); assert.match(actionError.message, /409/);
nextError = undefined;
state.length = 0; writes.length = 0;
render({ ...memory, status: 'active' }, { confirmation: { busy: false, begin: () => false, end: () => assert.fail('未获锁不能释放') } }).find(button => button.props.children === '改为仅检索参考').props.onClick();
await pending; assert.equal(writes.length, 0);
for (const enabled of [false, true]) {
  state.length = 0; writes.length = 0;
  const initial = { ...memory, status: 'active', maintain_load: enabled, planning_revision: 2 };
  nextResponse = { ...initial, maintain_load: !enabled, planning_revision: 3 };
  render(initial).find(button => button.props.children === (enabled ? '关闭本阶段维持负荷' : '本阶段维持已核对负荷')).props.onClick();
  await pending;
  assert.deepEqual(JSON.parse(JSON.stringify(writes[0].body)), { revision: 2, use_for_planning: true, maintain_load: !enabled });
  assert.equal(state[0].maintain_load, !enabled);
}
for (const patch of [{ scope: 'long_term' }, { scope: 'session' }, { use_for_planning: false }, { status: 'pending' }]) {
  state.length = 0;
  assert.equal(render({ ...memory, status: 'active', ...patch }).some(button => String(button.props.children).includes('维持')), false);
}
state.length = 0; writes.length = 0; nextError = new Error('409 阶段用途已变化');
render({ ...memory, status: 'active' }).find(button => button.props.children === '本阶段维持已核对负荷').props.onClick();
await pending;
assert.equal(state[0].maintain_load, undefined); assert.match(actionError.message, /409/);
nextError = undefined;
console.log('记忆卡：生命周期、日期、用途与阶段维持双向切换、版本/失败保留状态和确认锁通过。');
