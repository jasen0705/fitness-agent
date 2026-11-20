import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import vm from 'node:vm';
import ts from 'typescript';

// 使用正式组件和事件处理器，网络响应替换为合成数据，不调用模型或个人数据库。
const require=createRequire(import.meta.url),state=[],calls=[];
let cursor=0,pending,error,busy=false,saved=0;
function load(file,mocks={}){
  // 只隔离 Hook 和 HTTP 边界，不重新实现表单提交或失效逻辑。
  const module={exports:{}};
  const {outputText}=ts.transpileModule(readFileSync(new URL(file,import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}});
  vm.runInNewContext(outputText,{exports:module.exports,Intl,Date,require:name=>name in mocks?mocks[name]:require(name)});
  return module.exports;
}
const nutrition=load('../src/nutrition.ts');
const plan={title:'我的碳循环',start_date:'2026-11-05',end_date:'2026-11-11',cycle:['high','medium','low','high','medium','medium','low'],
  targets:{low:{protein:140,carbs:187.5,fat:60},medium:{protein:140,carbs:250,fat:60},high:{protein:140,carbs:312.5,fat:60}},training_notes:''};
const result={plan,days:plan.cycle.map((kind,index)=>({date:`2026-11-${String(5+index).padStart(2,'0')}`,day_type:kind,target:{...plan.targets[kind],macro_energy_kcal:1100+4*plan.targets[kind].carbs}})),
  summary:{days:7,average_kcal:2100,total_kcal:14700,total_carbs_grams:1750,rounding_difference_kcal:0}};
let failure=null;
const Component=load('../src/CarbCyclingPlanner.tsx',{
  react:{useState:initial=>{const slot=cursor++;if(!(slot in state))state[slot]=typeof initial==='function'?initial():initial;return[state[slot],value=>{state[slot]=typeof value==='function'?value(state[slot]):value;}];}},
  './nutrition':nutrition,
  './api':{post:async(path,body)=>{calls.push({path,body});if(failure)throw failure;return path.endsWith('/calculate')?result:path.endsWith('/confirm')?{status:'confirmed'}:{id:'cycling/preview',preview:{replaces_days:2}};}},
  './ui':{Modal:()=>null,id:()=> 'cycling-ui-request',useAction:()=>({busy,act:fn=>{error=null;pending=fn().catch(e=>{error=e;});return pending;}})},
}).default;
function nodes(node){
  // 递归读取 JSX 与其真实事件，不依靠源码字符串判断用户可操作项。
  return !node||typeof node!=='object'?[]:[node,...[node.props?.children].flat(Infinity).flatMap(nodes)];
}
function render(){
  // 保持同一个弹窗的状态，重绘与用户编辑使用同一套 Hook 数据。
  cursor=0;return nodes(Component({day:'2026-11-05',currentTarget:{protein:140,carbs:250,fat:60},onClose:()=>{},onSaved:()=>{saved++;}}));
}
function submit(){
  // 等待组件真实异步提交结束再检查结果。
  render().find(node=>node.type==='form').props.onSubmit({preventDefault(){}});return pending;
}
assert.equal(render().filter(node=>node.type==='select').length,7);
assert.ok(render().some(node=>node.type==='a'&&node.props.href.includes('pubmed')));
await submit();assert.match(error.message,/请填写/);assert.equal(calls.length,0);
render().find(node=>node.type==='button'&&node.props.children==='沿用当前目标作为平均值').props.onClick();
await submit();assert.equal(error,null);assert.equal(calls.length,2);
assert.equal(calls[0].path,'/nutrition/carb-cycling/calculate');assert.equal(calls[0].body.average_kcal,2100);
assert.equal(calls[1].path,'/nutrition/proposals');assert.deepEqual(calls[1].body.plan,plan);
assert.equal(render().filter(node=>node.type==='tbody')[0].props.children.length,7);
assert.ok(!calls.some(call=>call.path.endsWith('/confirm')));
// 修改均值后旧预览及保存入口失效，不把旧克数保存成新的输入。
render().find(node=>node.type==='input'&&node.props.placeholder==='填写你的热量目标').props.onChange({target:{value:'2200'}});
assert.ok(!render().some(node=>node.type==='button'&&node.props.children==='保存到饮食日历'));
await submit();assert.equal(calls.at(-2).body.average_kcal,2200);
const save=()=>render().find(node=>node.type==='button'&&node.props.children==='保存到饮食日历');
failure=new Error('饮食依据已变化');save().props.onClick();await pending;assert.match(error.message,/已变化/);
assert.equal(saved,0);assert.ok(save());
failure=null;save().props.onClick();await pending;
assert.equal(calls.at(-1).path,'/nutrition/proposals/cycling%2Fpreview/confirm');assert.equal(saved,1);
// 追加两天会更新自动结束日，第八、九天的选择随真实表单一起发送。
for(let day=0;day<2;day++){
  render().find(node=>node.type==='button'&&node.props.children==='增加一天').props.onClick();
}
assert.equal(render().filter(node=>node.type==='select').length,9);
render().find(node=>node.props?.['aria-label']==='第9天日型').props.onChange({target:{value:'low'}});
await submit();
assert.equal(calls.at(-2).body.end_date,'2026-11-13');
assert.equal(calls.at(-2).body.cycle.length,9);
assert.equal(calls.at(-2).body.cycle.at(-1),'low');
// 提交期间禁用输入；错误权重和无余额在发请求前用可读信息提示。
busy=true;assert.equal(render().find(node=>node.type==='fieldset').props.disabled,true);busy=false;
render().find(node=>node.type==='input'&&node.props['aria-label']==='低碳日权重').props.onChange({target:{value:'1.5'}});
const before=calls.length;await submit();assert.match(error.message,/依次增加/);assert.equal(calls.length,before);
render().find(node=>node.type==='input'&&node.props['aria-label']==='低碳日权重').props.onChange({target:{value:'0.75'}});
render().find(node=>node.type==='input'&&node.props.placeholder==='填写你的热量目标').props.onChange({target:{value:'1000'}});
await submit();assert.match(error.message,/才能分配碳水/);assert.equal(calls.length,before);
console.log('碳循环：空值、生成预览、编辑失效、保存与失败重试、来源链接、可读输入错误通过。');
