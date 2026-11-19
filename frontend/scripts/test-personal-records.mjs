import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import vm from 'node:vm';
import ts from 'typescript';

// 执行真实候选卡和表单事件，验证核对前无事实请求、修改后提交及确认锁。
const require=createRequire(import.meta.url), stores={card:[],form:[],page:[]}, calls=[];
let group='card',cursor=0,pending,error,nextResponse,cleared=0;
function load(path,mocks={}){
  // 用仓库已有 TypeScript 转译器加载组件，外部网络和 Hook 调度由测试控制。
  const module={exports:{}};
  const {outputText}=ts.transpileModule(readFileSync(new URL(path,import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}});
  vm.runInNewContext(outputText,{exports:module.exports,structuredClone,URLSearchParams,Intl,Date,require:name=>name in mocks?mocks[name]:name.endsWith('.css')?{}:require(name)});
  return module.exports;
}
const data=load('../src/personalRecordData.ts');
assert.equal(data.blankPersonalRecord('body_status','2026-10-16').use_for_planning,false);
const food=data.emptyFood();assert.equal(food.grams,null);assert.equal(food.fat_per_100g,null);
const proposal={id:'candidate/one',status:'pending',record_id:null,source_quote:'牛奶200克',record:{...data.blankPersonalRecord('meal','2026-10-16'),items:[{...food,name:'牛奶',grams:200}]}};
const {PersonalRecordCard,default:PersonalRecordsPage}=load('../src/PersonalRecords.tsx',{
  react:{useEffect:()=>{},useState:initial=>{const slots=stores[group],slot=cursor++;if(!(slot in slots))slots[slot]=typeof initial==='function'?initial():initial;return[slots[slot],value=>{slots[slot]=typeof value==='function'?value(slots[slot]):value;}];}},
  './personalRecordData':data,'./analytics':load('../src/analytics.ts'),'./NutritionPlanner':()=>null,'./PersonalIntakes':()=>null,'./FoodLookup':()=>null,
  './api':{post:async(path,body)=>{calls.push({path,body});if(nextResponse instanceof Error)throw nextResponse;return nextResponse;}},
  './ui':{id:()=> 'frontend-record-request',SectionHead:()=>null,useResource:()=>({data:null,error:'',setData:()=>{cleared++;},reload:()=>{}}),useAction:()=>({busy:false,act:fn=>{pending=fn().catch(e=>{error=e;});}})},
});
function nodes(node){
  // 遍历实际 JSX 树，调用它注册的交互，不重写组件业务。
  if(!node||typeof node!=='object')return[];
  return[node,...[node.props?.children].flat(Infinity).flatMap(nodes)];
}
function render(extra={}){
  // 同一卡片重绘沿用状态，表单使用独立 Hook 存储。
  group='card';cursor=0;return nodes(PersonalRecordCard({proposal,onChanged:()=>{},...extra}));
}
const button=(tree,label)=>tree.find(node=>node.type==='button'&&node.props.children===label);
let ended=0,refreshed=0;
const props={onChanged:()=>{refreshed++;},confirmation:{busy:false,begin:()=>true,end:()=>{ended++;}}};
button(render(props),'核对并保存').props.onClick();assert.equal(calls.length,0);
const formNode=render(props).find(node=>typeof node.type==='function'&&node.type.name==='RecordForm');assert.ok(formNode);
group='form';cursor=0;let formTree=nodes(formNode.type(formNode.props));
const initialRecord=stores.form[0];stores.form[0]={...initialRecord,use_for_planning:false,items:[{...initialRecord.items[0],grams:250}]};
group='form';cursor=0;formTree=nodes(formNode.type(formNode.props));
nextResponse={...proposal,status:'confirmed',record:stores.form[0]};
formTree.find(node=>node.type==='form').props.onSubmit({preventDefault(){}});await pending;
assert.equal(calls.length,1);assert.equal(calls[0].path,'/personal-record-proposals/candidate%2Fone/confirm');
assert.equal(calls[0].body.record.items[0].grams,250);assert.equal(calls[0].body.use_for_planning,false);
assert.equal(stores.card[0].status,'confirmed');assert.equal(ended,1);assert.equal(refreshed,1);
assert.equal(button(render(props),'核对并保存'),undefined);
stores.card.length=0;calls.length=0;
button(render({confirmation:{busy:false,begin:()=>false,end:()=>assert.fail('未获锁不能释放')}}),'核对并保存').props.onClick();
assert.equal(stores.card[1],false);assert.equal(calls.length,0);
nextResponse=new Error('离线');
button(render(props),'取消候选').props.onClick();await pending;
assert.equal(stores.card[0].status,'pending');assert.match(error.message,/离线/);assert.equal(ended,2);
nextResponse={...proposal,status:'rejected'};
button(render(props),'取消候选').props.onClick();await pending;
assert.equal(calls.at(-1).path,'/personal-record-proposals/candidate%2Fone/reject');assert.equal(stores.card[0].status,'rejected');
assert.equal(button(render(props),'核对并保存'),undefined);
group='page';cursor=0;PersonalRecordsPage();stores.page[2]='2026-10-17';cursor=0;
let page=nodes(PersonalRecordsPage());page.find(node=>node.props?.onSelectDay).props.onSelectDay('2026-10-18');
assert.equal(cleared,0);assert.equal(stores.page[2],'2026-10-18');
cursor=0;page=nodes(PersonalRecordsPage());page.find(node=>node.type==='button'&&node.props.children==='饮食').props.onClick();
assert.equal(cleared,0);
page.find(node=>node.props?.onSelectDay).props.onSelectDay('2026-11-01');assert.equal(cleared,1);
cursor=0;page=nodes(PersonalRecordsPage({mealsOnly:true}));
assert.ok(!page.some(node=>node.props?.['aria-label']==='记录类型'));
assert.ok(page.some(node=>node.props?.title==='饮食记录'));
page.find(node=>node.type==='button'&&node.props.children?.includes?.('记一餐')).props.onClick();
cursor=0;page=nodes(PersonalRecordsPage({mealsOnly:true}));
assert.equal(page.find(node=>node.type?.name==='RecordForm').props.kind,'meal');
console.log('个人记录：未知成分、身体默认权限、核对保存、更正、确认锁、失败状态与同月日期切换不空转通过。');
