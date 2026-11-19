import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import vm from 'node:vm';
import ts from 'typescript';

// 执行正式表单事件与文本导入函数；只替换Hook和HTTP边界。
const require = createRequire(import.meta.url), state = [], calls = [], saved = [];
let cursor = 0, pending, error = '', rejectNext = false, resourceData = null, requestSequence = 0;
const react = { useState(initial) { const slot = cursor++; if (!(slot in state)) state[slot] = typeof initial === 'function' ? initial() : initial; return [state[slot], value => { state[slot] = typeof value === 'function' ? value(state[slot]) : value; }]; }, useRef(initial) { const slot = cursor++; if (!(slot in state)) state[slot] = { current: initial }; return state[slot]; } };
const sample = { id: 'knowledge:sample', title: '哑铃重量口径', content: '20 kg指每只哑铃，未知重量不补。', category: 'recording', source: '本人笔记', revision: 3, chunk_count: 1, updated_at: '2026-10-24T00:00:00Z', excerpt: '合成原文' };
const ui = { id: () => `knowledge-request-${++requestSequence}`, date: value => value, Modal() {}, SectionHead() {}, ErrorBox() {}, Loading() {},
  useResource: () => ({ data: resourceData || { items: [sample], total: 1, offset: 0, limit: 20, has_more: false }, error: '', reload() {} }),
  useAction: () => ({ busy: false, act(fn) { pending = fn().catch(caught => { error = caught.message; }); return pending; } }),
};
const retrieved = { id: 'chunk-one', source_id: sample.id, source_version: 'version-original', title: sample.title, quote: '每只20 kg。', collection: 'knowledge' };
const network = { async post(path, body) { calls.push({ path, body }); if (rejectNext) { rejectNext = false; throw new Error('网络失败'); } return path === '/evidence/source' ? retrieved : { ...sample, ...body }; }, async put(path, body) { calls.push({ path, body }); return { ...sample, ...body }; } };
const module = { exports: {} };
const { outputText } = ts.transpileModule(readFileSync(new URL('../src/KnowledgePage.tsx', import.meta.url), 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX } });
vm.runInNewContext(outputText, { exports: module.exports, require: name => name === 'react' ? react : name === './ui' ? ui : name === './api' ? network : name === './EngineeringPages' ? { MemoryRetrievalPage() {} } : name.endsWith('.css') ? {} : require(name), TextDecoder, console });
const page = module.exports;
function nodes(node) {
  // 保留真实JSX和按钮处理器，不用源码字符串代替行为。
  return !node || typeof node !== 'object' ? [] : [node, ...[node.props?.children].flat(Infinity).flatMap(nodes)];
}
function render(document = null) { cursor = 0; return page.KnowledgeEditor({ document, onSaved: value => saved.push(value) }); }
function field(tree, name) { return nodes(tree).find(node => node.props?.['aria-label'] === name); }
const file = { name: '哑铃记录.md', size: 64, async arrayBuffer() { return new TextEncoder().encode('每只20 kg，未知重量保持未知。').buffer; } };
assert.equal((await page.readKnowledgeFile(file)).title, '哑铃记录');
await assert.rejects(page.readKnowledgeFile({ ...file, name: 'notes.pdf' }), /txt/);
await assert.rejects(page.readKnowledgeFile({ ...file, size: 102401 }), /100 KB/);
await assert.rejects(page.readKnowledgeFile({ ...file, async arrayBuffer() { return new Uint8Array([255]).buffer; } }), /UTF-8/);
await assert.rejects(page.readKnowledgeFile({ ...file, async arrayBuffer() { return new TextEncoder().encode(' ').buffer; } }), /20000/);

let output = render();
assert.equal(calls.length, 0);
assert.equal(nodes(output).find(node => node.type === 'button' && node.props.type !== 'button').props.disabled, true);
nodes(output).find(node => node.type === 'input' && node.props.type === 'file').props.onChange({ target: { files: [file], value: 'chosen' } });
await pending; output = render();
assert.equal(field(output, '资料标题').props.value, '哑铃记录');
assert.match(field(output, '资料正文').props.value, /未知重量/);
assert.equal(calls.length, 0, '选文件仅填草稿，不能自动写库');
field(output, '资料标题').props.onChange({ target: { value: '修改后的标题' } });
field(output, '来源说明').props.onChange({ target: { value: '本人训练笔记' } });
output = render(); rejectNext = true;
output.props.onSubmit({ preventDefault() {} }); await pending;
assert.equal(saved.length, 0); assert.equal(error, '网络失败');
output = render(); assert.equal(field(output, '资料标题').props.value, '修改后的标题');
output.props.onSubmit({ preventDefault() {} }); await pending;
assert.equal(saved.length, 1); assert.equal(calls[1].body.request_id, calls[0].body.request_id);
assert.equal(calls[1].body.source, '本人训练笔记');

state.length = 0; calls.length = 0; output = render(sample);
field(output, '资料正文').props.onChange({ target: { value: '现在明确为22 kg。' } });
output = render(sample); output.props.onSubmit({ preventDefault() {} }); await pending;
assert.equal(calls[0].path, '/knowledge/knowledge%3Asample'); assert.equal(calls[0].body.revision, 3);
assert.equal(calls[0].body.content, '现在明确为22 kg。'); assert.ok(!('request_id' in calls[0].body));

state.length = 0; cursor = 0;
let mealsOpened = 0;
output = page.default({ threadId: 'legacy', onLibrary() {}, onMeals() { mealsOpened++; }, onAsk() {} });
nodes(output).find(node => node.type === 'button' && node.props.children.includes('饮食记录')).props.onClick();
assert.equal(mealsOpened, 1);
nodes(output).find(node => node.props?.className?.startsWith('knowledge-row ')).props.onClick();
cursor = 0; output = page.default({ threadId: 'legacy', onLibrary() {}, onAsk() {} });
const selectedDetail = nodes(output).find(node => node.props?.identity === sample.id);
assert.ok(selectedDetail);
nodes(output).find(node => node.props?.id === 'knowledge-search-input').props.onChange({ target: { value: '哑铃' } });
cursor = 0; output = page.default({ threadId: 'legacy', onLibrary() {}, onAsk() {} });
nodes(output).find(node => node.type === 'form' && node.props.className === 'knowledge-search').props.onSubmit({ preventDefault() {} });
cursor = 0; output = page.default({ threadId: 'legacy', onLibrary() {}, onAsk() {} });
const originalSearch = nodes(output).find(node => node.type === page.KnowledgeSearch);
selectedDetail.props.onEdit(sample);
cursor = 0; output = page.default({ threadId: 'legacy', onLibrary() {}, onAsk() {} });
nodes(output).find(node => node.type === page.KnowledgeEditor && node.props.document?.id === sample.id).props.onSaved({ ...sample, revision: 4, content: '现在明确为22 kg。' });
cursor = 0; output = page.default({ threadId: 'legacy', onLibrary() {}, onAsk() {} });
const revisedDetail = nodes(output).find(node => node.props?.identity === sample.id);
assert.notEqual(revisedDetail.key, selectedDetail.key, '同文档保存修订后必须重新读取详情，不能沿用旧revision');
assert.notEqual(nodes(output).find(node => node.type === page.KnowledgeSearch).key, originalSearch.key, '保存修订后检索结果必须刷新，不能保留旧版本片段');
assert.equal(calls.length, 1, '查看目录或选择资料不创建新文档');
state.length = 0; resourceData = { items: [retrieved] };
function searchView() { cursor = 0; return page.KnowledgeSearch({ query: '哑铃', threadId: 'legacy', onAsk() {} }); }
output = searchView();
nodes(output).find(node => node.type === 'button').props.onClick(); await pending; output = searchView();
assert.ok(nodes(output).some(node => node.props?.className === 'knowledge-readback'));
rejectNext = true; nodes(output).find(node => node.props?.className === 'text-button').props.onClick(); await pending;
output = searchView();
assert.ok(!nodes(output).some(node => node.props?.className === 'knowledge-readback'), '来源撤回或重读失败后不能保留旧的当前有效原文');
console.log('知识库：导入只填草稿、格式边界、显式保存、失败保留、幂等重试、版本修订与资料选择通过。');
