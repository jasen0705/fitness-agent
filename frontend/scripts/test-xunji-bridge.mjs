import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import vm from 'node:vm';
import ts from 'typescript';

// 执行真实组件事件，检查导入确认边界和本地交付动作，不向外部账号写入。
const require=createRequire(import.meta.url),state=[],calls=[],copied=[],downloads=[];
let cursor=0,pending,nextResponse,reloads=0;
const resources={data:{sessions:[],records:[],summary:{}},error:'',reload:()=>{reloads++;}};
const source=readFileSync(new URL('../src/XunjiBridge.tsx',import.meta.url),'utf8');
const {outputText}=ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}});
const module={exports:{}};
vm.runInNewContext(outputText,{exports:module.exports,Blob,setTimeout:callback=>callback(),URL:{createObjectURL:()=> 'blob:test',revokeObjectURL:()=>{}},document:{createElement:()=>({click(){downloads.push({filename:this.download,url:this.href});}})},navigator:{clipboard:{writeText:async value=>{copied.push(value);}}},require:name=>{
  if(name==='react')return {useRef:value=>({current:value}),useState:initial=>{const slot=cursor++;if(!(slot in state))state[slot]=initial;return[state[slot],value=>{state[slot]=typeof value==='function'?value(state[slot]):value;}];}};
  if(name==='./api')return {api:async()=>resources.data,post:async(path,body)=>{calls.push({path,body});return nextResponse;}};
  if(name==='./ui')return {useResource:()=>resources,useAction:()=>({busy:false,act:fn=>{pending=fn();},feedback:null})};
  if(name==='./TrainingScreenshots')return {default:()=>null};
  if(name==='./NextTraining')return {weightBasisLabels:{}};
  return require(name);
}});
const {default:Bridge,HandoffText}=module.exports;
function nodes(node,type) {
  // 查找 JSX 中真实控件，保留函数组件节点供调用传入的编辑事件。
  if(!node||typeof node!=='object')return[];
  const children=Array.isArray(node.props?.children)?node.props.children.flat(Infinity):[node.props?.children];
  return[...(type(node)?[node]:[]),...children.flatMap(child=>nodes(child,type))];
}
function text(node) {
  // 按渲染顺序读取按钮文字，图标不参与匹配。
  if(node==null||typeof node==='boolean')return'';
  if(typeof node!=='object')return String(node);
  return(Array.isArray(node.props?.children)?node.props.children.flat(Infinity):[node.props?.children]).map(text).join('');
}
function render() {
  // 保留 Hook 状态模拟页面重绘。
  cursor=0;return Bridge({onChat:()=>{},onPlans:()=>{},onHistory:()=>{}});
}
function button(tree,label) {
  // 根据用户实际看到的文案定位操作。
  return nodes(tree,node=>node.type==='button').find(node=>text(node).includes(label));
}
const row={row_id:'valid',source_row:2,row_index:0,date:'2026-10-05',exercise:'深蹲',weight:80,reps:8,unit:'kg',weight_kg:80,session:'腿',errors:[],warnings:['单位缺失'],unit_inferred:true,raw:{},raw_text:'2026-10-05,深蹲,80,8',already_imported:false};
const preview={preview_id:'preview-1',source:{name:'实际导出.csv'},mapping:{date:'日期',exercise:'动作',weight:'重量',reps:'次数'},available_fields:['日期','动作','重量','次数'],rows:[row,{...row,row_id:'invalid',source_row:3,reps:null,errors:['次数无效']},{...row,row_id:'duplicate',source_row:4,already_imported:true}],summary:{total_rows:3,valid_rows:2,invalid_rows:1,already_imported_rows:1},notice:'逐组核对'};
let tree=render();
nodes(tree,node=>node.type==='textarea')[0].props.onChange({target:{value:'真实CSV内容'}});
nextResponse=preview;button(render(),'预览并核对').props.onClick();await pending;
assert.equal(calls[0].path,'/external-records/preview');assert.equal(calls[0].body.content,'真实CSV内容');
assert.deepEqual([...state[8]],['valid']);
tree=render();assert.equal(button(tree,'确认导入').props.disabled,true,'单位缺失必须确认');
assert.equal(nodes(tree,node=>node.type==='input'&&node.props['aria-label']==='导入第 4 行')[0].props.disabled,true,'重复行不能导入');
nodes(tree,node=>node.type==='input'&&node.props['aria-label']==='导入第 3 行')[0].props.onChange({target:{checked:true}});
tree=render();nodes(tree,node=>typeof node.type==='function'&&node.type.name==='RecordEditor'&&node.props.row.row_id==='invalid')[0].props.onEdit({row_id:'invalid',reps:6,weight:null});
tree=render();nodes(tree,node=>node.type==='label'&&text(node).includes('我已核对'))[0].props.children[0].props.onChange({target:{checked:true}});
tree=render();assert.equal(button(tree,'确认导入').props.disabled,false);
nextResponse={imported_sets:2,skipped_sets:0};button(tree,'确认导入').props.onClick();await pending;
const confirm=calls.at(-1);assert.equal(confirm.path,'/external-records/confirm');
assert.deepEqual([...confirm.body.accepted_row_ids],['valid','invalid']);
assert.equal(confirm.body.edits.length,1);assert.equal(confirm.body.edits[0].row_id,'invalid');assert.equal(confirm.body.edits[0].weight,null);assert.equal(confirm.body.default_unit_confirmed,true);assert.equal(reloads,1);
assert.equal(state[5],null,'成功后清空旧预览');
state[5]=preview;state[8]=['valid'];state[10]=true;
// 使用实际字段映射容器，避免依赖 option 文案组合。
nodes(render(),node=>node.type==='div'&&node.props.className==='bridge-mapping')[0].props.children[0].props.children[1].props.onChange({target:{value:'动作'}});
assert.equal(button(render(),'确认导入').props.disabled,true,'映射变化必须重新预览');
state.length=0;cursor=0;
const handoff={title:'腿/计划',format:'manual',native_import_verified:false,text:'深蹲 3 × 8，重量待填',payload:{unsafe:true},warnings:[],items:[]};
tree=HandoffText({value:handoff});assert.equal(button(tree,'下载原生模板'),undefined,'未验证格式不能导出原生模板');
button(tree,'复制文本').props.onClick();await pending;assert.equal(copied[0],handoff.text);
button(tree,'下载交付稿').props.onClick();assert.equal(downloads[0].filename,'腿_计划-训记录入稿.txt');
cursor=0;tree=HandoffText({value:handoff,disabled:true});assert.equal(button(tree,'复制文本').props.disabled,true);assert.equal(button(tree,'下载交付稿').props.disabled,true);
console.log('训记衔接：默认单位确认、选中行及修改提交、重复保护、映射重预览、手动交付复制下载通过。');
