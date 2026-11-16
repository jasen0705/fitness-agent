import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import vm from 'node:vm';
import React from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import ts from 'typescript';

// 驱动实际组件及Effect边界，验证刷新期间不回显旧个人数值，不依赖另一个DOM框架。
const require=createRequire(import.meta.url),states=[],effects=[],requests=[],windowEvents=new Map(),documentEvents=new Map();
let cursor=0,effectCursor=0,pendingEffects=[];
const fakeReact={useState(initial){
  // 保留同一组件重绘后的真实状态槽，不另外实现页面逻辑。
  const slot=cursor++;if(!(slot in states))states[slot]=typeof initial==='function'?initial():initial;return[states[slot],value=>{states[slot]=typeof value==='function'?value(states[slot]):value;}];
},useEffect(fn,deps){
  // 根据依赖变化执行真实Effect及清理，使过期请求检查经过实际处理器。
  const slot=effectCursor++,old=effects[slot];if(!old||deps.some((value,index)=>value!==old.deps[index]))pendingEffects.push(()=>{old?.cleanup?.();effects[slot]={deps,cleanup:fn()};});
}};
const browser={addEventListener:(name,fn)=>windowEvents.set(name,fn),removeEventListener:name=>windowEvents.delete(name)};
const document={visibilityState:'visible',addEventListener:(name,fn)=>documentEvents.set(name,fn),removeEventListener:name=>documentEvents.delete(name)};
const mocks={react:fakeReact,'./ui':{ErrorBox:({error})=>error?React.createElement('p',{role:'alert'},error):null},'./api':{api:(path,init)=>new Promise((resolve,reject)=>requests.push({path,init,resolve,reject}))},'./longitudinal.css':{}};
const source=readFileSync(new URL('../src/LongitudinalCard.tsx',import.meta.url),'utf8'),module={exports:{}};
const {outputText}=ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}});
vm.runInNewContext(outputText,{exports:module.exports,AbortController,Date,window:browser,document,require:name=>name in mocks?mocks[name]:require(name)});
const {LongitudinalCard,LongitudinalReport,LongitudinalMonths}=module.exports;
const locator={id:'original-version',arguments:{domains:['training','nutrition','measurements'],start_date:'2024-11-01',end_date:'2026-10-01'}};
const macro={known_grams:0,complete_days:1,complete_day_mean_grams:0,target_comparable_days:0,mean_target_difference_grams:null};
const point={id:'point',revision:1,event_date:'2026-01-01',value:83.125,method:'SENTINEL_METHOD',estimated:false};
const result={context_version:locator.id,effective_range:{start_date:'2024-11-01',end_date:'2026-10-01'},summary:{training:{recorded_sets:1400,training_days:700,calculable_sets:1300,missing_weight_sets:100,volume_kg_reps:344000},nutrition:{recorded_meals:700,recorded_days:700,estimated_days:0,protein:{...macro,known_grams:12000,complete_days:120,complete_day_mean_grams:20},carbs:{...macro,known_grams:null,complete_day_mean_grams:null},fat:macro},measurements:{weight_kg:{records:1,first:point,latest:point,endpoint_difference:null,comparison:'方法尚未核对'}}},months:[{start_date:'2024-11-01',end_date:'2024-11-30',training:{recorded_sets:0,training_days:0,volume_kg_reps:null},nutrition:{protein:macro,carbs:{...macro,known_grams:null},fat:macro},measurements:{weight_kg:{records:1,latest:point}}}],months_total:24,next_month_offset:2,notice:'缺失不按零；只有已授权记录',sources:{}};
let report=renderToStaticMarkup(LongitudinalReport({result}));
assert.match(report,/1,400/);assert.match(report,/344,000/);assert.match(report,/未知 g/);assert.match(report,/>0 g</);
assert.match(report,/120 天/);assert.match(report,/20 g/);assert.match(report,/暂不直接比较/);assert.match(report,/SENTINEL_METHOD/);
const monthly=renderToStaticMarkup(LongitudinalMonths({result}));
assert.match(monthly,/未知/);assert.match(monthly,/已记组/);assert.match(monthly,/体重/);assert.match(monthly,/tabindex="0"/);
function render(value=locator){
  // 重置Hook访问位置，执行实际卡片函数。
  cursor=0;effectCursor=0;return LongitudinalCard({locator:value});
}
function html(value){
  // 由React真实渲染器核对最终可见内容。
  return renderToStaticMarkup(value);
}
function flush(){
  // 在重绘后运行已排队的副作用，模拟浏览器提交时序。
  const jobs=pendingEffects;pendingEffects=[];jobs.forEach(job=>job());
}
function nodes(node){
  // 遍历真实JSX节点以寻找页面注册的按钮。
  return !node||typeof node!=='object'?[]:[node,...[node.props?.children].flat(Infinity).flatMap(nodes)];
}
function click(tree,label){
  // 调用实际可用按钮处理器，不重复写一份交互实现。
  const button=nodes(tree).find(node=>node.type==='button'&&[node.props.children].flat().includes(label));assert.ok(button,label);assert.ok(!button.props.disabled,label+'不能禁用');button.props.onClick();
}
const settle=async()=>{await Promise.resolve();await Promise.resolve();};

let tree=render();assert.match(html(tree),/正在读取/);assert.equal(requests.length,0);flush();
assert.equal(requests.length,1);assert.equal(requests[0].path,'/longitudinal-context');assert.equal(JSON.parse(requests[0].init.body).month_limit,0);
requests[0].resolve(result);await settle();tree=render();assert.match(html(tree),/1,400/);
click(tree,'查看月趋势');tree=render();assert.doesNotMatch(html(tree),/SENTINEL_METHOD/);flush();
assert.equal(JSON.parse(requests.at(-1).init.body).month_limit,12);requests.at(-1).resolve(result);await settle();tree=render();
click(tree,'下一页月份');tree=render();flush();assert.equal(JSON.parse(requests.at(-1).init.body).month_offset,2);
requests.at(-1).resolve({...result,next_month_offset:4});await settle();tree=render();click(tree,'上一页月份');render();flush();
assert.equal(JSON.parse(requests.at(-1).init.body).month_offset,0);requests.at(-1).resolve(result);await settle();tree=render();

click(tree,'重新读取');render();flush();const old=requests.at(-1);
windowEvents.get('blur')();tree=render();assert.doesNotMatch(html(tree),/SENTINEL_METHOD/);assert.match(html(tree),/返回此窗口/);flush();assert.equal(old.init.signal.aborted,true);
windowEvents.get('focus')();tree=render();assert.doesNotMatch(html(tree),/1,400/);flush();
const revoked={...result,context_version:'new-authorized-version',summary:{...result.summary,measurements:{}},months:result.months.map(month=>({...month,measurements:{}}))};
requests.at(-1).resolve(revoked);await settle();tree=render();assert.match(html(tree),/记录已变化/);assert.doesNotMatch(html(tree),/SENTINEL_METHOD|83\.125/);
old.resolve(result);await settle();tree=render();assert.doesNotMatch(html(tree),/SENTINEL_METHOD/);

const nextLocator={...locator,id:'another-card'};tree=render(nextLocator);assert.doesNotMatch(html(tree),/1,400/);flush();
requests.at(-1).reject(new Error('读取已失败'));await settle();tree=render(nextLocator);assert.match(html(tree),/role="alert"/);assert.doesNotMatch(html(tree),/SENTINEL_METHOD/);
document.visibilityState='hidden';documentEvents.get('visibilitychange')();tree=render(nextLocator);flush();assert.match(html(tree),/返回此窗口/);
document.visibilityState='visible';documentEvents.get('visibilitychange')();render(nextLocator);flush();
assert.ok(requests.every(request=>request.path==='/longitudinal-context'&&request.init.method==='POST'));
effects.forEach(effect=>effect.cleanup?.());assert.equal(requests.at(-1).init.signal.aborted,true);
assert.equal(windowEvents.size,0);assert.equal(documentEvents.size,0);
console.log('Longitudinal card: current-authorized reads, zero/unknown, monthly paging, focus hiding, stale-response cancellation and errors passed.');
