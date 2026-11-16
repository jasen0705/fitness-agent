import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import vm from 'node:vm';
import ts from 'typescript';
import './test-carb-cycling.mjs';

// 执行真实数据转换与候选核对组件，网络和 Hook 调度由隔离测试驱动。
const require=createRequire(import.meta.url),stores={card:[],editor:[]},calls=[];
let group='card',cursor=0,pending,nextResponse,error;
function load(path,mocks={}){
  // 复用已安装的编译器，不引入额外测试框架。
  const module={exports:{}};
  const {outputText}=ts.transpileModule(readFileSync(new URL(path,import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}});
  vm.runInNewContext(outputText,{exports:module.exports,Intl,Date,require:name=>name in mocks?mocks[name]:name.endsWith('.css')?{}:require(name)});
  return module.exports;
}
const data=load('../src/nutrition.ts');
assert.throws(()=>data.planFromDraft('目标','2026-10-17','2026-10-17',['regular'],{regular:{protein:'',carbs:'200',fat:'60'}},''),/请填写/);
const fixed=data.planFromDraft('目标','2026-10-17','2026-10-17',['regular'],{regular:{protein:'140',carbs:'200',fat:'60'},high:{protein:'',carbs:'',fat:''}},'');
assert.equal(fixed.targets.regular.protein,140);assert.equal(fixed.targets.high,undefined);
assert.match(data.remainingLabel(null),/未全/);assert.match(data.remainingLabel(-12),/超过目标 12.0/);
const ui=load('../src/NutritionPlanner.tsx',{
  react:{useEffect:()=>{},useState:initial=>{const slots=stores[group],slot=cursor++;if(!(slot in slots))slots[slot]=typeof initial==='function'?initial():initial;return[slots[slot],value=>{slots[slot]=typeof value==='function'?value(slots[slot]):value;}];}},
  './nutrition':data,'./analytics':{},
  './CarbCyclingPlanner':{default:()=>null},
  './api':{post:async(path,body)=>{calls.push({path,body});if(nextResponse instanceof Error)throw nextResponse;return nextResponse;}},
  './ui':{id:()=> 'nutrition-ui-request',useAction:()=>({busy:false,act:fn=>{pending=fn().catch(e=>{error=e;});}}),Modal:()=>null},
});
function nodes(node){
  // 遍历 JSX 中真实注册的处理器，不另写一份提交逻辑。
  return !node||typeof node!=='object'?[]:[node,...[node.props?.children].flat(Infinity).flatMap(nodes)];
}
let saved=0,ended=0;
const proposal={id:'nutrition/candidate',status:'pending',plan:fixed,source_quote:'请安排一天',reason:'合成测试',origin:'model_proposed',adoption_ready:true,preview:{total_days:1,replaces_days:0,days:[]}};
const props={proposal,onChanged:()=>{saved++;},confirmation:{busy:false,begin:()=>true,end:()=>{ended++;}}};
function card(extra={}){
  // 保留同一张卡的 Hook 状态，模拟真实确认后重绘。
  group='card';cursor=0;return nodes(ui.NutritionPlanCard({...props,...extra}));
}
card().find(node=>node.type==='button'&&node.props.children==='核对饮食安排').props.onClick();
assert.equal(calls.length,0);
let editor=card().find(node=>typeof node.type==='function'&&node.type.name==='PlanEditor');assert.ok(editor);
function edit(){
  // 核对弹窗与父卡分别维护状态，使用实际输入事件修改数值。
  group='editor';cursor=0;return nodes(editor.type(editor.props));
}
let tree=edit();tree.find(node=>node.type==='input'&&node.props.type==='number').props.onChange({target:{value:'150'}});
tree=edit();nextResponse={...proposal,status:'confirmed',adopted_plan:{...fixed,targets:{regular:{protein:150,carbs:200,fat:60}}}};
tree.find(node=>node.type==='form').props.onSubmit({preventDefault(){}});await pending;
assert.equal(calls.length,1);assert.equal(calls[0].path,'/nutrition/proposals/nutrition%2Fcandidate/confirm');
assert.equal(calls[0].body.plan.targets.regular.protein,150);assert.equal(proposal.plan.targets.regular.protein,140);
assert.equal(saved,1);assert.equal(ended,1);assert.ok(JSON.stringify(card()).includes('已采用'));
assert.ok(!calls.some(call=>call.path.includes('personal-records')));
stores.card.length=0;stores.editor.length=0;calls.length=0;
assert.equal(card({proposal:{...proposal,adoption_ready:false}}).find(node=>node.type==='button'&&node.props.children==='核对饮食安排').props.disabled,true);
stores.card.length=0;
card({confirmation:{busy:false,begin:()=>false,end:()=>assert.fail('未取得锁')}}).find(node=>node.type==='button'&&node.props.children==='核对饮食安排').props.onClick();
assert.equal(stores.card[1],false);assert.equal(calls.length,0);
stores.card.length=0;card().find(node=>node.type==='button'&&node.props.children==='核对饮食安排').props.onClick();
editor=card().find(node=>typeof node.type==='function'&&node.type.name==='PlanEditor');
nextResponse=new Error('饮食依据已变化');tree=edit();tree.find(node=>node.type==='form').props.onSubmit({preventDefault(){}});await pending;
assert.match(error.message,/依据已变化/);assert.ok(!JSON.stringify(card()).includes('已采用'));
stores.card.length=0;stores.editor.length=0;
const superseded=card({proposal:{...proposal,status:'superseded',adoption_ready:false,replaced_by:'nutrition-new'}});
assert.ok(JSON.stringify(superseded).includes('已被新候选替代'));
assert.ok(!superseded.some(node=>node.type==='button'&&node.props.children==='核对饮食安排'));
const scheduleUi=load('../src/TrainingScheduleCard.tsx',{
  react:{useEffect:()=>{},useState:initial=>{const slots=stores.card,slot=cursor++;if(!(slot in slots))slots[slot]=initial;return[slots[slot],value=>{slots[slot]=value;}];}},
  './nutrition':data,
  './AdjustmentValue':load('../src/AdjustmentValue.tsx'),
  './api':{post:async(path,body)=>{calls.push({path,body});if(nextResponse instanceof Error)throw nextResponse;return nextResponse;}},
  './ui':{Modal:()=>null,useAction:()=>({busy:false,act:fn=>{pending=fn().catch(e=>{error=e;});}})},
});
const schedule={id:'schedule/candidate',sheet_id:'sheet-1',status:'pending',adoption_ready:true,from_date:'2026-10-19',target_date:'2026-10-20',swap_nutrition:true,source_quote:'训练挪到明天，交换饮食',reason:'本人要求',preview:{title:'训练单',notice:'不改实际记录',nutrition_changes:[{date:'2026-10-19',before:{day_type:'high',target:{protein:140,carbs:300,fat:50}},after:{day_type:'medium',target:{protein:140,carbs:200,fat:60}}}]}};
function scheduleCard(extra={}){
  // 真实核对事件必须先打开预览；提交载荷不能夹带另外的宏量或日期。
  cursor=0;return nodes(scheduleUi.TrainingScheduleCard({proposal:schedule,onChanged:()=>{saved++;},onSheet:()=>{},confirmation:props.confirmation,...extra}));
}
stores.card.length=0;calls.length=0;
let scheduleTree=scheduleCard();assert.ok(JSON.stringify(scheduleTree).includes('300'));
scheduleTree.find(node=>node.type==='button'&&node.props.children==='核对排期变更').props.onClick();
assert.equal(calls.length,0);
nextResponse={...schedule,status:'confirmed',adoption_ready:false};
scheduleCard().find(node=>node.type==='button'&&node.props.children==='一起采用训练与饮食变更').props.onClick();await pending;
assert.equal(calls.length,1);assert.equal(calls[0].path,'/training-schedule-proposals/schedule%2Fcandidate/confirm');
assert.equal(Object.keys(calls[0].body).length,0);assert.ok(JSON.stringify(scheduleCard()).includes('已采用的历史变更'));
stores.card.length=0;calls.length=0;
scheduleCard({confirmation:{busy:false,begin:()=>false,end:()=>assert.fail('未取得锁')}}).find(node=>node.type==='button'&&node.props.children==='核对排期变更').props.onClick();
assert.equal(stores.card[1],false);assert.equal(calls.length,0);
stores.card.length=0;
scheduleCard().find(node=>node.type==='button'&&node.props.children==='核对排期变更').props.onClick();nextResponse=new Error('联合依据已变化');
scheduleCard().find(node=>node.type==='button'&&node.props.children==='一起采用训练与饮食变更').props.onClick();await pending;
assert.match(error.message,/联合依据已变化/);assert.ok(!JSON.stringify(scheduleCard()).includes('已采用的历史变更'));
stores.card.length=0;
assert.ok(!scheduleCard({proposal:{...schedule,status:'superseded',adoption_ready:false}}).some(node=>node.type==='button'&&node.props.children==='核对排期变更'));
stores.card.length=0;calls.length=0;
const bundled={...schedule,preview:{...schedule.preview,training_update:{id:'training-update',reason:'按表现调整',fallback:'失控退回80kg',missing:['仍需补齐休息时间'],diff:[
  {name:'深蹲',field:'weight_kg',label:'重量 kg',before:80,after:82.5},
  {name:'深蹲',field:'set_targets',label:'逐组安排',before:[],after:[{kind:'warmup',weight_kg:40,reps:10},{kind:'working',weight_kg:82.5,reps:9}]}]}}};
let bundledTree=scheduleCard({proposal:bundled});
assert.ok(JSON.stringify(bundledTree).includes('失控退回80kg'));
assert.ok(JSON.stringify(bundledTree).includes('仍需补齐休息时间'));
const values=bundledTree.filter(node=>typeof node.type==='function'&&node.type.name==='AdjustmentValue');
assert.ok(values.some(node=>JSON.stringify(nodes(node.type(node.props))).includes('82.5')));
assert.ok(values.some(node=>JSON.stringify(nodes(node.type(node.props))).includes('热身')));
bundledTree.find(node=>node.type==='button'&&node.props.children==='核对排期变更').props.onClick();
assert.equal(calls.length,0);
nextResponse={...bundled,status:'confirmed',adoption_ready:false};
scheduleCard({proposal:bundled}).find(node=>node.type==='button'&&node.props.children==='一起采用训练与饮食变更').props.onClick();await pending;
assert.equal(calls.length,1);assert.equal(Object.keys(calls[0].body).length,0);
assert.equal(calls[0].path,'/training-schedule-proposals/schedule%2Fcandidate/confirm');
console.log('饮食与联合改期：核对前不写入、完整预览、用户一次采用、候选失效、确认锁与失败保留通过。');
