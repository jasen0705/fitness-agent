import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import vm from 'node:vm';
import ts from 'typescript';

// 驱动正式组件的查询、选择、解除和过期响应，不能用渲染截图代替保存边界检查。
const require=createRequire(import.meta.url),states=[],refs=[],calls=[];
let cursor=0,refCursor=0,response,selected;
const original={name:'米饭',grams:150,portion_description:'本人称重150克',protein_per_100g:null,carbs_per_100g:null,fat_per_100g:null,nutrition_source:'',estimated:false};
const food={id:'168930',version:'usda-sr-legacy-2018-04-v1',name:'米饭（中粒白米，熟，未强化）',description:'Rice, white, medium-grain, cooked, unenriched',
  protein_per_100g:2.38,carbs_per_100g:28.59,fat_per_100g:.21,nutrition_source:'USDA SR Legacy 2018-04，FDC 168930',energy_kcal_per_100g:130};
const result={query:'米饭',interpreted_query:'rice cooked',total:2,items:[food],truncated:false,notice:'合成行为夹具，非食物识别测评'};
const module={exports:{}},code=ts.transpileModule(readFileSync(new URL('../src/FoodLookup.tsx',import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}}).outputText;
const mocks={react:{useState:initial=>{const i=cursor++;if(!(i in states))states[i]=initial;return[states[i],value=>{states[i]=value;}];},useRef:initial=>refs[refCursor++]||=( {current:initial})},
  './api':{api:async path=>{calls.push(path);if(response instanceof Error)throw response;return response;}},'./ui':{ErrorBox:()=>null}};
vm.runInNewContext(code,{exports:module.exports,URLSearchParams,require:name=>name in mocks?mocks[name]:name.endsWith('.css')?{}:require(name)});
function nodes(node){
  // 使用真实JSX注册的事件，状态跨重绘保留。
  return !node||typeof node!=='object'?[]:[node,...[node.props?.children].flat(Infinity).flatMap(nodes)];
}
function render(item=original){
  // 查询组件不拥有实际记录写入权限，选择只更新父表单。
  cursor=0;refCursor=0;return nodes(module.exports.default({item,onChange:value=>{selected=value;}}));
}
const text=node=>[node.props.children].flat(Infinity).filter(x=>typeof x==='string').join('');
const button=(tree,label)=>tree.find(node=>node.type==='button'&&text(node)===label);
const settle=()=>new Promise(resolve=>setImmediate(resolve));
let tree=render();assert.equal(calls.length,0);assert.equal(selected,undefined);
response=result;button(tree,'查询食物库').props.onClick();await settle();tree=render();
assert.equal(calls[0],'/foods?query=%E7%B1%B3%E9%A5%AD&limit=8');assert.equal(selected,undefined);
button(tree,'选择 '+food.name).props.onClick();tree=render(selected);
assert.equal(selected.grams,150);assert.equal(selected.portion_description,original.portion_description);
assert.equal(selected.food_ref.id,'168930');assert.equal(selected.protein_per_100g,2.38);assert.equal(selected.estimated,true);
assert.equal(module.exports.selectCatalogFood({...original,grams:null},food).grams,null);
button(tree,'解除关联并手工编辑').props.onClick();assert.equal(selected.food_ref,undefined);assert.match(selected.nutrition_source,/关联已解除/);
assert.equal(selected.protein_per_100g,2.38);

let release;response=new Promise(resolve=>{release=resolve;});tree=render();button(tree,'查询食物库').props.onClick();
tree=render();tree.find(node=>node.type==='input').props.onChange({target:{value:'鸡胸肉 生'}});
release(result);await settle();tree=render();assert.equal(button(tree,'选择 '+food.name),undefined);
response={...result,query:'鸡胸肉 生',items:[],total:0};button(tree,'查询食物库').props.onClick();await settle();tree=render();
assert.ok(tree.some(node=>node.type==='p'&&text(node).includes('没有匹配条目')));
const before=selected;response=new Error('离线查询失败');button(tree,'查询食物库').props.onClick();await settle();tree=render();
assert.ok(tree.some(node=>typeof node.props?.error==='string'&&node.props.error.endsWith('离线查询失败')));assert.equal(selected,before);
assert.ok(calls.every(path=>path.startsWith('/foods?')));
console.log('食物库：显式只读查询、选择不保存、不补份量、来源绑定、解除关联、旧响应失效及失败保留通过。');
