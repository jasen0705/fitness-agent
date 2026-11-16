import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import vm from 'node:vm';
import ts from 'typescript';

// 执行实际设置组件的事件，不用字符串匹配代替授权和索引行为。
const require=createRequire(import.meta.url),module={exports:{}},states=[],calls=[];
let cursor=0,pending,response;
const status={consent:{revision:3,remote_index:false,remote_rerank:false},embedding_configured:true,rerank_configured:true,jobs:[]};
const resources=[{data:status,reload:()=>{}},{data:{threads:[{id:'topic',title:'训练回忆'}],sessions:[]}}];
let resourceCursor=0;
const {outputText}=ts.transpileModule(readFileSync(new URL('../src/RetrievalSettings.tsx',import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}});
vm.runInNewContext(outputText,{exports:module.exports,require:name=>{
  if(name==='react')return{useEffect:()=>{},useState:initial=>{const slot=cursor++;if(!(slot in states))states[slot]=initial;return[states[slot],value=>{states[slot]=typeof value==='function'?value(states[slot]):value;}];}};
  if(name==='./api')return{post:async(path,body)=>{calls.push({path,body});return response;},put:async(path,body)=>{calls.push({path,body});return response;}};
  if(name==='./ui')return{id:()=> 'ui-request-01',useResource:()=>resources[resourceCursor++],useAction:()=>({busy:false,act:fn=>{pending=fn();}})};
  return require(name);
}});
function nodes(node){
  // 展开实际 JSX 树，直接调用用户触发的处理器。
  return !node||typeof node!=='object'?[]:[node,...[node.props?.children].flat(Infinity).flatMap(nodes)];
}
function render(){
  // 状态跨重绘保留，但不运行轮询；轮询本身不应创建索引。
  cursor=0;resourceCursor=0;return nodes(module.exports.default());
}
let tree=render();
assert.equal(calls.length,0);
const toggles=tree.filter(node=>node.type==='input'&&node.props.type==='checkbox');
assert.equal(toggles[1].props.disabled,true);
toggles[0].props.onChange({target:{checked:true}});await pending;
assert.deepEqual(JSON.parse(JSON.stringify(calls[0])),{path:'/retrieval/consent',body:{revision:3,remote_index:true,remote_rerank:false}});
status.consent.remote_index=true;
tree=render();tree.find(node=>node.type==='select').props.onChange({target:{value:'chat:topic'}});
tree=render();response={total:12,indexed:2,unique_texts_pending:10,estimated_max_cost:.004,configured:true};
tree.find(node=>node.type==='button'&&node.props.children==='预览数量与费用').props.onClick();await pending;
assert.equal(calls.at(-1).path,'/retrieval/estimate');assert.equal(calls.at(-1).body.thread_id,'topic');
tree=render();const start=tree.find(node=>node.type==='button'&&node.props.children==='开始构建索引');assert.equal(start.props.disabled,false);
start.props.onClick();await pending;assert.equal(calls.at(-1).path,'/retrieval/jobs');
tree=render();assert.ok(!tree.some(node=>node.type==='button'&&node.props.children==='开始构建索引'));
tree.find(node=>node.type==='button'&&node.props.children==='关闭并清除派生索引').props.onClick();await pending;
assert.equal(calls.at(-1).body.remote_index,false);assert.equal(calls.at(-1).body.remote_rerank,false);
response={total:12,indexed:2,unique_texts_pending:10,estimated_max_cost:2,configured:true};
tree=render();tree.find(node=>node.type==='button'&&node.props.children==='预览数量与费用').props.onClick();await pending;
tree=render();assert.equal(tree.find(node=>node.type==='button'&&node.props.children==='开始构建索引').props.disabled,true);
tree.find(node=>node.type==='select').props.onChange({target:{value:'chat:legacy'}});
tree=render();assert.ok(!tree.some(node=>node.type==='button'&&node.props.children==='开始构建索引'));
console.log('检索设置：主动授权、范围绑定、费用预览、显式启动、上限阻止、范围更改失效和关闭清理通过。');
