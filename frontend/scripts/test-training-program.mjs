import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import vm from 'node:vm';
import ts from 'typescript';

// 执行真实 JSX 处理器和网络提交，只替换 Hook 调度与服务端结果。
const require=createRequire(import.meta.url),stores={card:[],completion:[]},calls=[];
let group='card',cursor=0,pending,result,error,resource=null;
const module={exports:{}};
const {outputText}=ts.transpileModule(readFileSync(new URL('../src/TrainingProgram.tsx',import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}});
vm.runInNewContext(outputText,{exports:module.exports,require:name=>name==='react'?{useEffect:()=>{},useState:initial=>{const slot=cursor++,s=stores[group];if(!(slot in s))s[slot]=initial;return[s[slot],value=>{s[slot]=value;}];}}:name==='./api'?{api:async()=>result,post:async(path,body)=>{calls.push({path,body});if(result instanceof Error)throw result;return result;}}:name==='./ui'?{Modal:()=>null,useAction:()=>({busy:false,act:fn=>{pending=fn().catch(e=>{error=e;});}}),useResource:(_loader,key)=>({data:key===undefined?{sessions:[]}:resource,error:''})}:require(name)});
function nodes(value){
  // 遍历实际注册的按钮、输入及子组件，不复制业务动作。
  return !value||typeof value!=='object'?[]:[value,...[value.props?.children].flat(Infinity).flatMap(nodes)];
}
const day={index:0,date:'2026-10-20',template_id:'template',title:'训练A',status:'next',progression_mode:'auto'};
const program={id:'program/test',type:'program',status:'active',revision:3,context_version:'c'.repeat(64),title:'周期',current:day,completed_training_days:0,calendar:[day],notice:'预测不是实际完成'};
const proposal={id:'candidate/test',type:'proposal',status:'pending',adoption_ready:true,config:{title:'两周',start_date:'2026-10-20',weeks:2,cycle:['template',null],modes:['auto',null]},preview:{calendar:[],templates:[],total_days:14,training_days:7,notice:'尚未采用'}};
let changed=0,ended=0,opened;
const confirmation={busy:false,begin:()=>true,end:()=>{ended++;}};
function render(value=proposal,extra={}){
  // 保留当前卡片本地状态，模拟采用成功后的重绘。
  group='card';cursor=0;return nodes(module.exports.TrainingProgramCard({value,onChanged:()=>{changed++;},onSheet:id=>{opened=id;},confirmation,...extra}));
}
function button(tree,label){
  // 精确定位可见按钮，缺少入口直接失败。
  return tree.find(row=>row.type==='button'&&[row.props.children].flat(Infinity).join('')===label);
}
button(render(),'核对训练周期').props.onClick();assert.equal(calls.length,0);
result=program;button(render(),'采用所示周期').props.onClick();await pending;
assert.equal(calls.length,1);assert.equal(calls[0].path,'/training-program-proposals/candidate%2Ftest/confirm');assert.equal(JSON.stringify(calls[0].body),'{}');
assert.equal(changed,1);assert.equal(ended,1);assert.ok(JSON.stringify(render()).includes('周期有效'));
button(render(),'暂停周期').props.onClick();result={...program,status:'paused',revision:4};
button(render(),'确认暂停').props.onClick();await pending;assert.equal(JSON.stringify(calls.at(-1).body),' {"revision":3,"action":"pause"}'.trim());
assert.ok(button(render(),'恢复周期'));assert.equal(button(render(),'准备当前训练草稿'),undefined);
stores.card=[];calls.length=0;
assert.equal(button(render({...proposal,adoption_ready:false}),'核对训练周期').props.disabled,true);
stores.card=[];
button(render(proposal,{confirmation:{...confirmation,begin:()=>false}}),'核对训练周期').props.onClick();assert.equal(stores.card[1],'');assert.equal(calls.length,0);
stores.card=[];button(render(),'核对训练周期').props.onClick();result=new Error('依据已变化');button(render(),'采用所示周期').props.onClick();await pending;
assert.match(error.message,/依据已变化/);assert.ok(button(render(),'采用所示周期'));assert.equal(changed,2);
stores.card=[];result={sheet:{id:'draft'}};button(render(program),'准备当前训练草稿').props.onClick();await pending;assert.equal(opened,'draft');assert.equal(JSON.stringify(calls.at(-1).body),'{}');
stores.card=[];button(render(program),'对应已导入的实际训练').props.onClick();
const editor=render(program).find(row=>typeof row.type==='function'&&row.type.name==='ProgramCompletion');assert.ok(editor);
function complete(){
  // 在同一真实子组件中选择来源；旧来源返回期间不能提交。
  group='completion';cursor=0;return nodes(editor.type(editor.props));
}
let tree=complete();assert.equal(button(tree,'确认完成对应').props.disabled,true);
tree.find(row=>row.type==='select').props.onChange({target:{value:'external'}});
resource={id:'old',source_version:'a'.repeat(64),recorded_sets:2};tree=complete();assert.equal(button(tree,'确认完成对应').props.disabled,true);
resource={id:'external',source_version:'b'.repeat(64),recorded_sets:2,date:'2026-10-20',title:'本人核对'};
tree=complete();assert.equal(button(tree,'确认完成对应').props.disabled,true);
tree.find(row=>row.type==='input').props.onChange({target:{checked:true}});tree=complete();assert.equal(button(tree,'确认完成对应').props.disabled,false);
result=program;button(tree,'确认完成对应').props.onClick();await pending;
assert.equal(calls.at(-1).path,'/training-programs/program%2Ftest/completion');assert.equal(calls.at(-1).body.source_version,'b'.repeat(64));assert.equal(calls.at(-1).body.complete,true);assert.equal(calls.at(-1).body.revision,3);
assert.equal(calls.at(-1).body.index,0);assert.equal(calls.at(-1).body.context_version,'c'.repeat(64));
assert.ok(!calls.some(row=>row.path.includes('/sets')||row.path.includes('/start')||row.path.includes('/ready')));
console.log('training program: adoption, locks, version conflict, pause, draft and user-only completion passed');
