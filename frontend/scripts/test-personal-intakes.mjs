import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import vm from 'node:vm';
import ts from 'typescript';

// 驱动真实上传/识别/录音事件，验证确认边界和麦克风清理，不连接外部服务。
const require=createRequire(import.meta.url),calls=[],refs=[],effects=[],states=[];
let cursor=0,refCursor=0,pending,error,reloads=0,stopped=0,recorder,nextResponse,selectedProposal;
const media={getTracks:()=>[{stop:()=>{stopped++;}}]},resources={data:{items:[],truncated:false},error:'',reload:()=>{reloads++;}};
const mediaDevices={getUserMedia:async()=>media};
class FakeRecorder{
  // 模拟浏览器最后一块数据和停止回调，检查组件能释放媒体轨道。
  static isTypeSupported(type){return type==='audio/webm;codecs=opus';}
  constructor(){this.state='inactive';this.mimeType='audio/webm;codecs=opus';recorder=this;}
  start(){this.state='recording';}
  stop(){this.state='inactive';this.ondataavailable?.({data:new Blob(['synthetic-audio'])});this.onstop?.();}
}
const mocks={
  react:{useState:initial=>{const index=cursor++;if(!(index in states))states[index]=typeof initial==='function'?initial():initial;return[states[index],value=>{states[index]=typeof value==='function'?value(states[index]):value;}];},useRef:initial=>{const index=refCursor++;return refs[index]||=({current:initial});},useEffect:effect=>{effects.push(effect);}},
  './api':{apiUrl:path=>'/api'+path,token:()=> 'local-test-token',api:async(path,options)=>{calls.push({kind:'upload',path,...options});return nextResponse;},post:async(path,body)=>{calls.push({kind:'analyze',path,body});return nextResponse;}},
  './personalRecordData':{mealLabels:{breakfast:'早餐',lunch:'午餐',dinner:'晚餐',snack:'加餐',other:'其他'}},
  './ui':{id:()=> 'intake-ui-request',useResource:()=>resources,useAction:()=>({busy:false,act:fn=>{pending=fn().catch(cause=>{error=cause;});}})},
};
const module={exports:{}},code=ts.transpileModule(readFileSync(new URL('../src/PersonalIntakes.tsx',import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}}).outputText;
vm.runInNewContext(code,{exports:module.exports,require:name=>name in mocks?mocks[name]:name.endsWith('.css')?{}:require(name),URL,File,Blob,FormData,AbortController,setTimeout,clearTimeout,navigator:{mediaDevices},MediaRecorder:FakeRecorder,fetch:()=>assert.fail('预览Effect由浏览器验收执行')});
function nodes(node){
  // 遍历JSX中注册的真实事件处理器，避免复制实现逻辑。
  return !node||typeof node!=='object'?[]:[node,...[node.props?.children].flat(Infinity).flatMap(nodes)];
}
function render(){
  // 状态与Ref跨重绘保留，Effect仅在本测试明确触发时执行。
  cursor=0;refCursor=0;effects.length=0;return nodes(module.exports.default({day:'2026-10-17',refreshKey:0,onProposal:value=>{selectedProposal=value;}}));
}
const button=(tree,text)=>tree.find(node=>node.type==='button'&&node.props.children===text);
let tree=render();const unmount=effects[0]();
assert.equal(calls.length,0);
tree.find(node=>node.type==='input'&&node.props.type==='file').props.onChange({target:{files:[new File(['synthetic'],'meal.png',{type:'image/png'})]}});
tree=render();
const source={id:'source-one',filename:'meal.png',kind:'image',event_date:'2026-10-17',meal:'breakfast',notes:'合成验收',status:'uploaded',proposal:null,error:'',estimate:{configured:true,upper_estimate_cny:.1,message:''}};
nextResponse=source;tree.find(node=>node.type==='form').props.onSubmit({preventDefault(){}});await pending;
assert.equal(calls.length,1);assert.equal(calls[0].path,'/personal-intakes');assert.equal(calls[0].body.get('event_date'),'2026-10-17');
assert.ok(calls[0].body.get('file') instanceof File);assert.equal(reloads,1);
resources.data.items=[source];tree=render();
assert.equal(calls.filter(call=>call.kind==='analyze').length,0);
button(tree,'发送此来源给模型识别').props.onClick();await pending;
assert.equal(calls.at(-1).path,'/personal-intakes/source-one/analyze');
const proposal={id:'candidate-one',status:'pending',source_kind:'image',record:{kind:'meal'}};
resources.data.items=[{...source,status:'review',proposal}];tree=render();
button(tree,'核对识别的饮食记录').props.onClick();assert.equal(selectedProposal,proposal);
assert.ok(!calls.some(call=>call.path.includes('/confirm')));
resources.data.items=[{...source,status:'review',proposal:{...proposal,status:'confirmed'}}];tree=render();
assert.equal(button(tree,'核对识别的饮食记录'),undefined);
assert.ok(tree.some(node=>node.type==='span'&&node.props.className==='tag quiet'&&node.props.children==='已入账'));
resources.data.items=[{...source,status:'no_match',proposal:null}];tree=render();
assert.ok(button(tree,'重试识别此来源'));

button(tree,'录一段饮食描述').props.onClick();await new Promise(resolve=>setImmediate(resolve));
assert.equal(recorder.state,'recording');tree=render();button(tree,'结束录音').props.onClick();
assert.equal(recorder.state,'inactive');assert.ok(stopped>0);tree=render();
const localFile=states[0];assert.ok(localFile instanceof File);assert.equal(localFile.name,'饮食语音.webm');
button(tree,'录一段饮食描述').props.onClick();await new Promise(resolve=>setImmediate(resolve));
assert.equal(recorder.state,'recording');unmount();assert.equal(recorder.state,'inactive');assert.ok(stopped>=2);
states.length=0;refs.length=0;tree=render();const unmountPending=effects[0]();
let grant;mediaDevices.getUserMedia=()=>new Promise(resolve=>{grant=resolve;});
const previousRecorder=recorder,stoppedBefore=stopped;
button(tree,'录一段饮食描述').props.onClick();unmountPending();grant(media);await new Promise(resolve=>setImmediate(resolve));
assert.equal(recorder,previousRecorder);assert.ok(stopped>stoppedBefore);
assert.equal(error,undefined);
console.log('图片/语音输入：上传不识别、显式发送、候选不入账、已确认不可重复采用、录音文件及离开释放麦克风通过。');
