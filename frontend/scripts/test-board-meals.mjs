import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import vm from 'node:vm';
import ts from 'typescript';

// 执行真实组件的按日读取、餐次明细和编辑回执，不复制显示逻辑。
const require=createRequire(import.meta.url),states=[],calls=[];
let cursor=0,reloaded=0,cleared=0,changed=0,all=0,error='',data;
function load(name,mocks={}) {
  // 只替换网络和 Hook 调度，保留项目类型、格式化和 JSX。
  const module={exports:{}};
  const code=ts.transpileModule(readFileSync(new URL(`../src/${name}`,import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}}).outputText;
  vm.runInNewContext(code,{exports:module.exports,URLSearchParams,Intl,require:name=>mocks[name]||require(name)});
  return module.exports;
}
const RecordForm=()=>null,ErrorBox=()=>null,Loading=()=>null;
const {default:BoardMeals}=load('BoardMeals.tsx',{
  react:{useState:initial=>{const index=cursor++;if(!(index in states))states[index]=initial;return[states[index],value=>{states[index]=value;}];}},
  './api':{api:path=>{calls.push(path);return Promise.resolve(data);}},
  './PersonalRecords':{RecordForm},'./personalRecordData':load('personalRecordData.ts'),'./training-board-data':load('training-board-data.ts'),
  './ui':{ErrorBox,Loading,useResource:(loader,key)=>{void loader();calls.push(key);return {data,error,setData:value=>{data=value;cleared++;},reload:()=>reloaded++};}},
});
function nodes(value){return !value||typeof value!=='object'?[]:[value,...[value.props?.children].flat(Infinity).flatMap(nodes)];}
function text(value){return Array.isArray(value)?value.map(text).join(''):value&&typeof value==='object'?text(value.props?.children):typeof value==='string'||typeof value==='number'?String(value):'';}
const day='2026-11-17';
const meal=(id,kind,name,grams,extra={})=>({id,revision:2,deleted_at:null,record:{kind:'meal',meal:kind,event_date:day,items:[{name,grams,portion_description:'一杯',estimated:grams===null}],notes:'',...extra}});
function render(selected=day,refreshKey=0){cursor=0;return BoardMeals({day:selected,refreshKey,onChanged:()=>changed++,onAllRecords:()=>all++});}
data={range:{start_date:day,end_date:day},total:5,recorded_meals:5,truncated:false,
  records:[meal('a','breakfast','燕麦',40),meal('b','lunch','鸡肉',120),meal('c','dinner','米饭',200),meal('d','snack','牛奶',null,{notes:'包装成分稍后补充'}),meal('e','other','咖啡',250),{...meal('deleted','breakfast','已删除食物',10),deleted_at:'2026-11-17'}],
  nutrition:{protein:{known_grams:34,recorded_meals_complete:false},carbs:{known_grams:null,recorded_meals_complete:false},fat:{known_grams:0,recorded_meals_complete:true}}};
let view=render();
for(const phrase of ['早餐','午餐','晚餐','加餐','其他','燕麦','40 g','一杯','估计','包装成分稍后补充','已保存 5 条','部分份量或成分未记录','碳水 未记录','脂肪 0 g'])assert.ok(text(view).includes(phrase),phrase);
assert.ok(!text(view).includes('已删除食物'));
assert.ok(!text(view).includes('设置饮食计划'),'没有计划也能直接看实际食物');
assert.ok(calls.some(path=>path.startsWith('/personal-records?')&&path.includes('kind=meal')&&path.includes('end_date='+day)));
nodes(view).find(node=>node.props?.['aria-label']==='更正早餐：燕麦').props.onClick();
view=render();let editor=nodes(view).find(node=>node.type===RecordForm);
assert.equal(editor.props.initial.id,'a');assert.equal(editor.props.initial.revision,2);assert.equal(editor.props.kind,'meal');
editor.props.onClose();assert.equal(changed,0);assert.equal(reloaded,0);
view=render();nodes(view).find(node=>node.type==='button'&&text(node)==='记一餐').props.onClick();
view=render();editor=nodes(view).find(node=>node.type===RecordForm);assert.equal(editor.props.day,day);assert.equal(editor.props.initial,undefined);
editor.props.onSaved();assert.equal(cleared,1);assert.equal(reloaded,1);assert.equal(changed,1);
view=render();assert.ok(nodes(view).some(node=>node.type===Loading));
data={range:{start_date:day,end_date:day},records:[],total:0,truncated:false};
view=render();assert.ok(text(view).includes('这天还没有饮食记录'));
view=render('2026-11-18',2);assert.ok(!text(view).includes('这天还没有饮食记录'),'旧日期的空记录不能冒充新日期');
assert.ok(calls.at(-1).endsWith(':2'),'刷新键参与读取');
error='网络中断';view=render('2026-11-18');assert.equal(nodes(view).find(node=>node.type===ErrorBox).props.error,error);
nodes(view).find(node=>node.type==='button'&&text(node)==='重新加载饮食记录').props.onClick();assert.equal(reloaded,2);
nodes(view).find(node=>node.type==='button'&&text(node).includes('全部记录')).props.onClick();assert.equal(all,1);
console.log('饮食看板：无计划餐食、按日隔离、餐次分组、零与缺失、只读浏览、原表单更正、保存刷新和失败重试通过。');
