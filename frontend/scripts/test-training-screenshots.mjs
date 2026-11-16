import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import vm from 'node:vm';
import ts from 'typescript';

// 驱动真实上传、识别和进入预览事件；不复制后端解析，也不发送真实图片。
const require=createRequire(import.meta.url),states=[],calls=[],effects=[];
let cursor=0,pending,response,selectedPreview,error,sequence=0;
const resources={data:{items:[],truncated:false},reload:()=>{}};
const mocks={
  react:{useState:initial=>{const slot=cursor++;if(!(slot in states))states[slot]=typeof initial==='function'?initial():initial;return[states[slot],value=>{states[slot]=typeof value==='function'?value(states[slot]):value;}];},useEffect:fn=>effects.push(fn)},
  './api':{api:async(path,options)=>{calls.push({path,...options});return response;},post:async(path,body)=>{calls.push({path,body});return response;},apiUrl:path=>'/api'+path,token:()=> 'local-secret-token'},
  './ui':{id:()=>`request-${++sequence}`,useResource:()=>resources,useAction:()=>({busy:false,act:fn=>{pending=fn().catch(cause=>{error=cause;});}})},
};
const module={exports:{}},code=ts.transpileModule(readFileSync(new URL('../src/TrainingScreenshots.tsx',import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}}).outputText;
let fetched,revoked='';
vm.runInNewContext(code,{exports:module.exports,require:name=>name in mocks?mocks[name]:require(name),File,FormData,AbortController,
  URL:{createObjectURL:()=> 'blob:local-image',revokeObjectURL:url=>{revoked=url;}},
  fetch:async(path,options)=>{fetched={path,options};return {ok:true,blob:async()=>new Blob(['image'])};}});
function nodes(node){
  // 递归真实JSX以使用组件注册的事件。
  return !node||typeof node!=='object'?[]:[node,...[node.props?.children].flat(Infinity).flatMap(nodes)];
}
function text(node){
  // 还原相邻JSX文本，避免把序列化结构当界面文字。
  if(Array.isArray(node))return node.map(text).join('');
  if(node&&typeof node==='object')return text(node.props?.children);
  return typeof node==='string'||typeof node==='number'?String(node):'';
}
function render(){
  // 状态跨重绘保留，Effect在测试里明确运行。
  cursor=0;effects.length=0;return nodes(module.exports.default({disabled:false,onPreview:value=>{selectedPreview=value;}}));
}
function button(tree,label){
  // 按可见按钮标签定位用户操作。
  return tree.find(node=>node.type==='button'&&text(node)===label);
}
let tree=render();
assert.equal(tree.find(node=>node.type==='input'&&node.props.type==='date').props.value,'');
assert.equal(button(tree,'上传到本机').props.disabled,true);
tree.find(node=>node.type==='input'&&node.props.type==='date').props.onChange({target:{value:'2026-10-20'}});
tree.find(node=>node.type==='input'&&node.props.type==='file').props.onChange({target:{files:[new File(['synthetic'],'record.png',{type:'image/png'})]}});
tree=render();response={id:'image-one',filename:'record.png',event_date:'2026-10-20',status:'uploaded',preview:null,error:'',estimate:{configured:true,upper_estimate_cny:.1,message:'发送前预估'}};
tree.find(node=>node.type==='form').props.onSubmit({preventDefault(){}});await pending;assert.equal(error,undefined);
assert.equal(calls.length,1);assert.equal(calls[0].path,'/personal-intakes');assert.equal(calls[0].body.get('purpose'),'training');
assert.equal(calls[0].body.get('event_date'),'2026-10-20');assert.equal(calls[0].body.get('file').name,'record.png');
tree=render();assert.equal(button(tree,'发送截图给模型识别').props.disabled,false);
const preview={preview_id:'screenshot-preview',source:{kind:'training_screenshot'},rows:[{row_id:'one'}]};
response={...response,status:'review',preview,excluded:[{source_row:2,exercise:'深蹲',observed_text:'计划3组',reason:'未明确完成'}]};
button(tree,'发送截图给模型识别').props.onClick();await pending;tree=render();
assert.equal(calls.length,2);assert.equal(calls[1].path,'/personal-intakes/image-one/analyze');assert.equal(selectedPreview,undefined);
assert.ok(tree.some(node=>node.type==='p'&&text(node).includes('计划3组')));
assert.equal(button(tree,'发送截图给模型识别').props.disabled,true);
button(tree,'逐组核对识别候选').props.onClick();assert.equal(selectedPreview,preview);
assert.ok(!calls.some(call=>call.path.includes('confirm')));
const cleanup=effects[0]();await new Promise(resolve=>setImmediate(resolve));
assert.equal(fetched.path,'/api/personal-intakes/image-one/media');assert.equal(fetched.options.headers['X-Access-Token'],'local-secret-token');
assert.ok(!fetched.path.includes('local-secret'));cleanup();assert.equal(revoked,'blob:local-image');
console.log('训练截图：本人日期、上传不识别、明确发送、排除项可见、候选不直接确认、鉴权媒体及Blob释放通过。');

// 再走实际父页面，确认截图进入同一个逐组编辑器且不会默认全选或调用文本重解析。
const parentState=[],parentCalls=[];let parentCursor=0,parentPending;
const ScreenshotMarker=()=>null,parentModule={exports:{}};
const parentMocks={react:{useRef:initial=>({current:initial}),useState:initial=>{const slot=parentCursor++;if(!(slot in parentState))parentState[slot]=typeof initial==='function'?initial():initial;return[parentState[slot],value=>{parentState[slot]=typeof value==='function'?value(parentState[slot]):value;}];}},
  './api':{api:async()=>({records:[],sessions:[]}),post:async(path,body)=>{parentCalls.push({path,body});return{imported_sets:1,skipped_sets:0};}},
  './ui':{useResource:()=>({data:{records:[],sessions:[]},reload:()=>{}}),useAction:()=>({busy:false,act:fn=>{parentPending=fn();}})},
  './TrainingScreenshots':{default:ScreenshotMarker,__esModule:true},'./NextTraining':{weightBasisLabels:{added_load:'额外负重'}}};
const parentCode=ts.transpileModule(readFileSync(new URL('../src/XunjiBridge.tsx',import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}}).outputText;
vm.runInNewContext(parentCode,{exports:parentModule.exports,require:name=>name in parentMocks?parentMocks[name]:require(name)});
function parentRender(){
  // 父页面保留实际状态变更，组件子树不重复实现。
  parentCursor=0;return nodes(parentModule.exports.default({onChat(){},onPlans(){},onHistory(){}}));
}
let parentTree=parentRender();const row={row_id:'source-one',source_row:1,exercise:'深蹲',date:'2026-10-20',weight:0,weight_kg:0,reps:8,unit:'kg',errors:[],warnings:[],already_imported:false};
parentTree.find(node=>node.type===ScreenshotMarker).props.onPreview({...preview,source:{kind:'training_screenshot',name:'训练截图'},mapping:{},available_fields:[],rows:[row],summary:{total_rows:1,valid_rows:1,invalid_rows:0,already_imported_rows:0}});
parentTree=parentRender();const choose=parentTree.find(node=>node.type==='input'&&node.props['aria-label']==='导入第 1 行');
assert.equal(choose.props.checked,false);assert.ok(!parentTree.some(node=>node.type==='button'&&text(node).includes('按字段映射重新预览')));
assert.equal(button(parentTree,'确认导入 0 组').props.disabled,true);
const editor=parentTree.find(node=>typeof node.type==='function'&&node.type.name==='RecordEditor');
nodes(editor.type(editor.props)).find(node=>node.type==='select'&&node.props['aria-label']==='第 1 行记录重量口径').props.onChange({target:{value:'added_load'}});
choose.props.onChange({target:{checked:true}});parentTree=parentRender();button(parentTree,'确认导入 1 组').props.onClick();await parentPending;
assert.equal(parentCalls.length,1);assert.equal(parentCalls[0].path,'/external-records/confirm');assert.deepEqual([...parentCalls[0].body.accepted_row_ids],['source-one']);
assert.equal(parentCalls[0].body.edits[0].weight_basis,'added_load');assert.equal(row.weight,0);
console.log('训记父页面：截图不默认勾选、不重走文本映射、本人选组后通过既有确认接口保存。');
