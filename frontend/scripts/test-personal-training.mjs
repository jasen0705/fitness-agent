import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import vm from 'node:vm';
import ts from 'typescript';

// 运行真实卡片与事件处理器，模拟Hook与服务器回执，不复制候选确认逻辑。
const require=createRequire(import.meta.url),state=[],calls=[];
let cursor=0,pending,result,actionError,opened,changed=0,ended=0;
const module={exports:{}};
const {outputText}=ts.transpileModule(readFileSync(new URL('../src/PersonalTraining.tsx',import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}});
vm.runInNewContext(outputText,{exports:module.exports,require:name=>{
  if(name==='react')return {useEffect:()=>{},useState:initial=>{const slot=cursor++;if(!(slot in state))state[slot]=initial;return [state[slot],value=>{state[slot]=value;}];}};
  if(name==='./api')return {post:async path=>{calls.push(path);if(result instanceof Error)throw result;return result;},api:async()=>result};
  if(name==='./ui')return {Modal:()=>null,useAction:()=>({busy:false,act:fn=>{pending=fn().catch(error=>{actionError=error;});}})};
  if(name==='./NextTraining')return {weightBasisLabels:{added_load:'额外负重'}};
  return require(name);
}});
function nodes(value){
  // 递归实际JSX节点以调用按钮事件，包括尚未被DOM挂载的确认弹窗。
  return !value||typeof value!=='object'?[]:[value,...[value.props?.children].flat(Infinity).flatMap(nodes)];
}
function text(value){
  // JSX相邻文字会分成多个子节点；按呈现顺序拼接文字，不匹配JSON序列化结果。
  if(Array.isArray(value))return value.map(text).join('');
  if(value&&typeof value==='object')return text(value.props?.children);
  return typeof value==='string'||typeof value==='number'?String(value):'';
}
const value={id:'proposal/one',status:'pending',adoption_ready:true,plan:{title:'个人补充A',items:[{name:'徒手深蹲',variant:'标准',equipment:'自身体重',sets:2,reps:8,weight_kg:0,weight_basis:'added_load',rest_seconds:null}]},fallback:'不强求完成',notice:'只创建草稿'};
const confirmation={busy:false,begin:()=>true,end:()=>{ended++;}};
function render(initial=value,extra={}){
  // 同一组件保留本地状态，便于检查成功回执与失败重试边界。
  cursor=0;
  return nodes(module.exports.PersonalTrainingCard({value:initial,onChanged:()=>{changed++;},onSheet:id=>{opened=id;},confirmation,...extra}));
}
function click(fields,label){
  // 按实际可见文字触发唯一按钮，防止测试调用未接入页面的函数。
  const button=fields.find(node=>node.type==='button'&&node.props.children===label);assert.ok(button,label);button.props.onClick();
}
const knownRest=render({...value,plan:{...value.plan,items:[{...value.plan.items[0],rest_seconds:60}]}});
assert.ok(text(knownRest).includes('休息60秒'));
assert.equal(text(knownRest).includes('休息待填'),false);
for(const operation of ['adopt','reject']){
  state.length=0;calls.length=0;
  let fields=render();
  assert.ok(text(fields).includes('休息待填'));
  click(fields,operation==='adopt'?'核对并采用为个人草稿':'取消候选');
  fields=render();
  result={...value,status:operation==='adopt'?'confirmed':'rejected',adoption_ready:false,...(operation==='adopt'?{sheet_id:'saved-sheet'}:{})};
  click(fields,operation==='adopt'?'确认采用，只创建草稿':'确认取消');await pending;
  assert.deepEqual(calls,[`/personal-training/proposals/proposal%2Fone/${operation}`]);
  fields=render();assert.equal(fields.some(node=>node.props?.children==='核对并采用为个人草稿'),false);
  if(operation==='adopt'){click(fields,'打开训练单补齐与核对');assert.equal(opened,'saved-sheet');}
}
assert.equal(changed,2);assert.equal(ended,2);
state.length=0;calls.length=0;
click(render(),'核对并采用为个人草稿');
result=new Error('409 依据已变化');click(render(),'确认采用，只创建草稿');await pending;
assert.match(actionError.message,/409/);assert.equal(state[0].status,'pending');assert.equal(ended,2);
click(render(),'返回核对');assert.equal(ended,3);
for(const status of ['superseded','expired','rejected','unavailable']){
  state.length=0;
  assert.equal(render({...value,status,adoption_ready:false}).some(node=>node.props?.children==='核对并采用为个人草稿'),false);
}
state.length=0;calls.length=0;
click(render(value,{confirmation:{...confirmation,begin:()=>false}}),'核对并采用为个人草稿');
assert.equal(render().some(node=>node.props?.children==='确认采用，只创建草稿'),false);
console.log('个人训练卡：未知参数、本人采用/取消、回执导航、过期、失败与确认锁通过。');
