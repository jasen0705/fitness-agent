import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import vm from 'node:vm';
import ts from 'typescript';

// 执行实际组件事件，验证只读浏览和失败重试边界。
const require = createRequire(import.meta.url), module = {exports:{}}, calls = [];
let pending, reloads = 0;
const data = {enabled:true, configured:{health_token:true},health_days:1,training_days:2,
  worker:{status:'ready',checked_at:'2026-10-24T00:00:00Z'},queue:[{id:'2026-10-24',status:'failed'}],reports:[],notice:'合成状态'};
const output = ts.transpileModule(readFileSync(new URL('../src/DailySync.tsx',import.meta.url),'utf8'),{
  compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}}).outputText;
vm.runInNewContext(output,{exports:module.exports,require:name=>{
  if(name==='./api') return {api:async path=>{calls.push(path);return data;},post:async path=>{calls.push(path);}};
  if(name==='./ui') return {useResource:()=>({data,reload:()=>reloads++}),useAction:()=>({busy:false,act:fn=>{pending=fn();}})};
  return require(name);
}});
function nodes(node) {
  // 展开JSX节点以调用用户真实触发的onClick。
  return !node || typeof node!=='object' ? [] : [node,...[node.props?.children].flat(Infinity).flatMap(nodes)];
}
let tree=nodes(module.exports.default());
assert.equal(calls.length,0,'查看不得生成、发送或重试');
tree.find(node=>node.type==='button' && node.props.children==='重试此日报').props.onClick();await pending;
assert.equal(calls[0],'/daily-sync/2026-10-24/retry');assert.equal(reloads,1);
for(const status of ['unknown','sending','accepted','delivered']) {
  data.queue[0].status='needs_attention';data.reports=[{id:'2026-10-24',text:'合成日报',send_status:status}];
  tree=nodes(module.exports.default());
  assert.ok(!tree.some(node=>node.type==='button' && node.props.children==='重试此日报'));
}
console.log('每日同步：只读展示、显式失败重试、未知/受理状态不重复发送通过。');
