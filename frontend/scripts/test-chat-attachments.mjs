import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import vm from 'node:vm';
import ts from 'typescript';

// 执行实际组件事件，验证上传、报价、确认发送和上下文切换；无真实网络或收费。
const require=createRequire(import.meta.url),states=[],refs=[],effects=[],calls=[];
let cursor=0,refCursor=0,pending,error,postResult,uploadResult,historyData=[],context='one',failSend=false,actionBusy=false;
const react={useState:initial=>{const index=cursor++;if(!(index in states))states[index]=typeof initial==='function'?initial():initial;return[states[index],value=>{states[index]=typeof value==='function'?value(states[index]):value;}];},useRef:initial=>refs[refCursor++]||=( {current:initial}),useEffect:fn=>effects.push(fn)};
const ui={Modal:()=>null,ErrorBox:()=>null,date:value=>value,id:(()=>{let index=0;return()=>`request-${++index}`;})(),
  useResource:()=>({data:historyData,reload(){},setData(fn){historyData=fn(historyData);}}),useAction:()=>({busy:actionBusy,act:fn=>{if(actionBusy)return Promise.resolve();actionBusy=true;pending=fn().catch(cause=>{error=cause;}).finally(()=>{actionBusy=false;});return pending;}})};
const api={draftKey:key=>key,apiUrl:path=>'/api'+path,token:()=> 'test-only',api:async(path,options)=>{calls.push({path,...options});return typeof uploadResult==='function'?uploadResult():uploadResult;},post:async(path,body)=>{calls.push({path,body});if(failSend&&path==='/chat')throw new Error('synthetic disconnect');return typeof postResult==='function'?postResult(path,body):postResult;}};
function load(file,mocks={}){
  // 只替换Hook和外部边界，保留正式的校验函数与事件处理代码。
  const module={exports:{}};
  const code=ts.transpileModule(readFileSync(new URL(`../src/${file}`,import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}}).outputText;
  vm.runInNewContext(code,{exports:module.exports,require:name=>mocks[name]||(name.startsWith('./')?{default:()=>null}:require(name)),FormData,File,URL,AbortController,sessionStorage:{getItem:()=>null,setItem(){},removeItem(){}},setInterval,clearInterval});return module.exports;
}
const attachments=load('ChatAttachments.tsx',{react,'./api':api,'./ui':ui});
assert.throws(()=>attachments.validateChatFile(new File([],'empty.png')),/为空/);
assert.throws(()=>attachments.validateChatFile(new File(['x'],'clip.mp4')),/不支持视频/);
assert.throws(()=>attachments.validateChatFile(new File([new Uint8Array(10*1024**2+1)],'large.png')),/10MB/);
attachments.validateChatFile(new File(['x'],'voice.WAV'));
const chat=load('Conversation.tsx',{react,'./api':api,'./ui':ui,'./ChatAttachments':attachments});
function nodes(node){
  // 查找真实JSX元素及回调。
  return !node||typeof node!=='object'?[]:[node,...[node.props?.children].flat(Infinity).flatMap(nodes)];
}
function text(node){return Array.isArray(node)?node.map(text).join(''):node&&typeof node==='object'?text(node.props?.children):typeof node==='string'?node:'';}
function render(){cursor=0;refCursor=0;effects.length=0;return nodes(chat.Conversation({threadId:context,onSheet(){},onSession(){},onConfirmed(){}}));}
const button=(tree,label)=>tree.find(node=>node.type==='button'&&text(node)===label);
const submit=tree=>tree.find(node=>node.type==='form').props.onSubmit({preventDefault(){}});
const choose=(tree,file)=>{
  // 模拟手机文件控件；异步上传期间必须保留选择，完成后才能清空以支持再次选择同一张图。
  const input={files:Array.isArray(file)?file:[file],value:'synthetic'};
  return {input,done:tree.find(node=>node.type==='input'&&node.props.type==='file').props.onChange({target:input,currentTarget:input})};
};
let tree=render();const source={id:'source-1',kind:'image',filename:'image.png',thread_id:'one'};
let finishUpload;uploadResult=()=>new Promise(resolve=>{finishUpload=resolve;});const selection=choose(tree,new File(['synthetic'],'image.png',{type:'image/png'}));
tree=render();let typing=tree.find(node=>node.type==='textarea');
assert.equal(typing.props.disabled,false);assert.equal(tree.find(node=>node.props?.['aria-label']==='发送').props.disabled,true);
typing.props.onChange({target:{value:'上传时也能输入中文说明'}});tree=render();
assert.equal(tree.find(node=>node.type==='textarea').props.value,'上传时也能输入中文说明');
const duringUpload=calls.length;submit(tree);assert.equal(calls.length,duringUpload);
finishUpload(source);
assert.equal(selection.input.value,'synthetic');await selection.done;assert.equal(selection.input.value,'');
tree=render();typing=tree.find(node=>node.type==='textarea');assert.equal(typing.props.value,'上传时也能输入中文说明');
typing.props.onChange({target:{value:''}});uploadResult=source;
assert.equal(calls[0].path,'/chat/attachments');assert.equal(calls[0].body.get('thread_id'),'one');assert.equal(calls.length,1);
const multipart=new Request('http://localhost/api/chat/attachments',{method:'POST',body:calls[0].body});
assert.match(multipart.headers.get('Content-Type'),/^multipart\/form-data; boundary=/);
const uploaded=(await multipart.formData()).get('file');
assert.equal(uploaded.name,'image.png');assert.equal(uploaded.type,'image/png');assert.equal(await uploaded.text(),'synthetic');
tree=render();assert.ok(tree.some(node=>node.type===attachments.ChatAttachmentView));
postResult={configured:true,allowed:true,quote_id:'quote-1',attachment_id:'source-1',text:'请解读本次附件，说明能确定的内容和仍需核对的地方。',upper_estimate_cny:.1};
submit(tree);await pending;assert.equal(calls.at(-1).path,'/chat/attachments/source-1/quote');assert.ok(!calls.some(call=>call.path==='/chat'));
tree=render();assert.ok(button(tree,'确认识别并发送'));
postResult={id:'turn-1',text:'合成问题',status:'running',steps:[],thread_id:'one'};
failSend=true;button(tree,'确认识别并发送').props.onClick();await pending;
const request=calls.at(-1).body;assert.equal(request.attachment_id,'source-1');assert.equal(request.attachment_quote_id,'quote-1');
tree=render();assert.ok(button(tree,'确认识别并发送'));failSend=false;button(tree,'确认识别并发送').props.onClick();await pending;
assert.equal(calls.at(-1).body.request_id,request.request_id);assert.equal(calls.at(-1).body.text,request.text);
tree=render();assert.ok(!tree.some(node=>node.type===attachments.ChatAttachmentView));
historyData=[];tree=render();uploadResult=source;choose(tree,new File(['x'],'image.png'));await pending;tree=render();
postResult={configured:false,allowed:false,text:'问题',message:'离线'};submit(tree);await pending;tree=render();
assert.ok(!button(tree,'确认识别并发送'));button(tree,'返回编辑').props.onClick();tree=render();
tree.find(node=>node.type===attachments.ChatAttachmentView).props.onRemove();tree=render();assert.ok(!tree.some(node=>node.type===attachments.ChatAttachmentView));
let release;uploadResult=()=>new Promise(resolve=>{release=resolve;});const delayedSelection=choose(tree,new File(['x'],'image.png'));assert.equal(delayedSelection.input.value,'synthetic');context='two';render();release(source);await delayedSelection.done;assert.equal(delayedSelection.input.value,'');tree=render();
assert.ok(!tree.some(node=>node.type===attachments.ChatAttachmentView));
let prevented=false;const beforePaste=calls.length;
const paste=(tree,files)=>tree.find(node=>node.type==='textarea'&&node.props['aria-label']==='对训练助手说').props.onPaste({clipboardData:{items:files.map(file=>({kind:'file',getAsFile:()=>file}))},preventDefault(){prevented=true;}});
paste(tree,[]);assert.equal(prevented,false);assert.equal(calls.length,beforePaste);
uploadResult={...source,thread_id:'two'};paste(tree,[new File(['synthetic'],'image.png',{type:'image/png'})]);await pending;
assert.equal(prevented,true);assert.equal(calls.at(-1).path,'/chat/attachments');assert.equal(calls.at(-1).body.get('thread_id'),'two');
assert.equal(calls.at(-1).body.get('file').type,'image/png');assert.equal(calls.length,beforePaste+1);
tree=render();assert.ok(tree.some(node=>node.type===attachments.ChatAttachmentView));
let imageNumber=1;uploadResult=()=>({...source,id:`image-${imageNumber++}`,thread_id:'two'});
paste(tree,[new File(['a'],'one.png'),new File(['b'],'two.png')]);await pending;tree=render();
assert.equal(tree.filter(node=>node.type===attachments.ChatAttachmentView).length,3);assert.equal(calls.length,beforePaste+3);
paste(tree,[new File(['x'],'bad.mp4')]);await pending;assert.match(error.message,/不支持视频/);assert.equal(calls.length,beforePaste+3);
postResult={configured:false,allowed:false,text:'问题',message:'离线'};submit(tree);await pending;tree=render();const whileQuoted=calls.length;
paste(tree,[new File(['x'],'image.png')]);assert.equal(calls.length,whileQuoted);
const input=tree.find(node=>node.type==='textarea');let submitted=0,enterPrevented=0;
const key=(key,shiftKey=false,isComposing=false,keyCode=13)=>input.props.onKeyDown({key,shiftKey,nativeEvent:{isComposing,keyCode},preventDefault(){enterPrevented++;},currentTarget:{form:{requestSubmit(){submitted++;}}}});
key('Enter');assert.equal(submitted,1);assert.equal(enterPrevented,1);
key('Enter',true);key('Enter',false,true);key('Enter',false,false,229);assert.equal(submitted,1);assert.equal(enterPrevented,1);
const form=tree.find(node=>node.type==='form');assert.ok(nodes(form).some(node=>node.type===attachments.ChatAttachmentView));
assert.ok(tree.some(node=>node.type==='button'&&node.props['aria-label']==='发送'));
console.log('对话附件：上传/报价/确认、粘贴、幂等、隔离、附件置于输入框、多行输入与中文输入法Enter边界通过。');

// 一次多选和分次追加共用十张上限；移除只影响指定图片，全部报价绑定同一轮发送。
button(tree,'返回编辑').props.onClick();tree=render();
assert.equal(tree.find(node=>node.type==='input'&&node.props.type==='file').props.multiple,true);
const seven=Array.from({length:7},(_,index)=>new File(['synthetic'],`add-${index}.png`));
await choose(tree,seven).done;tree=render();
assert.equal(tree.filter(node=>node.type===attachments.ChatAttachmentView).length,10);
const beforeLimit=calls.length;await choose(tree,new File(['x'],'eleven.png')).done;
assert.match(error.message,/最多上传10张/);assert.equal(calls.length,beforeLimit);
tree=render();const previews=tree.filter(node=>node.type===attachments.ChatAttachmentView);
const removed=previews[3].props.source.id;previews[3].props.onRemove();tree=render();
assert.equal(tree.filter(node=>node.type===attachments.ChatAttachmentView).length,9);
assert(!tree.some(node=>node.type===attachments.ChatAttachmentView&&node.props.source.id===removed));
postResult=(path,body)=>path.endsWith('/quote')?{configured:true,allowed:true,quote_id:`quote-${path}`,attachment_id:path.split('/')[3],text:body.text,upper_estimate_cny:.1}:{id:'multi-turn',text:body.text,status:'running',steps:[],thread_id:'two'};
submit(tree);await pending;tree=render();
button(tree,'确认识别并发送').props.onClick();await pending;
const multiRequest=calls.at(-1).body;assert.equal(multiRequest.attachments.length,9);
assert.equal(new Set(multiRequest.attachments.map(value=>value.attachment_id)).size,9);
assert(!('attachment_id' in multiRequest));
tree=render();assert.equal(tree.filter(node=>node.type===attachments.ChatAttachmentView).length,0);
console.log('多图：批量选择、粘贴追加、十张上限、逐张移除及整轮发送通过。');

// 上传失败也不清空在等待期间输入的文字，成功附件仍留在草稿中。
historyData=[];tree=render();uploadResult=source;await choose(tree,new File(['x'],'kept.png')).done;
let rejectUpload;uploadResult=()=>new Promise((_,reject)=>{rejectUpload=reject;});tree=render();
const failed=choose(tree,new File(['x'],'failed.png'));tree=render();typing=tree.find(node=>node.type==='textarea');
assert.equal(typing.props.disabled,false);typing.props.onChange({target:{value:'失败后仍保留的训练说明'}});
rejectUpload(new Error('synthetic upload failure'));await failed.done;tree=render();
assert.equal(tree.find(node=>node.type==='textarea').props.value,'失败后仍保留的训练说明');
assert.equal(tree.filter(node=>node.type===attachments.ChatAttachmentView).length,1);
assert.equal(failed.input.value,'');
console.log('上传输入：上传中可编辑中文、发送被拦截、成功及失败均保留文字和已上传附件通过。');

// 直接执行发送后的缩略图展开与复用事件，确保依据不占满消息区。
states.length=0;cursor=0;effects.length=0;
let reused=0;
const sent=()=>{cursor=0;return nodes(attachments.ChatAttachmentView({source:{...source,observation:{observed_text:'合成识别依据'}},onReuse:()=>reused++}));};
let media=sent();
assert.ok(!text(media).includes('image.png'));
assert.ok(!media.some(node=>node.type===ui.Modal));
media.find(node=>node.props?.['aria-label']==='查看发送的图片').props.onClick();
media=sent();assert.ok(media.some(node=>node.type===ui.Modal));
assert.ok(text(media).includes('查看识别依据'));
button(media,'再次使用').props.onClick();assert.equal(reused,1);
media.find(node=>node.type===ui.Modal).props.onClose();
assert.ok(!sent().some(node=>node.type===ui.Modal));

// 实际记录直接展示表格，无需展开；具体数值来自服务端记录。
states.length=0;refs.length=0;
historyData=[{id:'feedback-turn',text:'合成记录',thread_id:context,status:'completed',steps:[],card:{type:'stat',text:'这次训练已经记好。',performances:[{name:'卧推',date:'2026-10-14',sets:[{weight_kg:20,reps:10,kind:'working',set_index:1}]}]}}];
tree=render();const reply=tree.find(node=>node.props?.card?.performances);cursor=0;
const tableComponent=nodes(reply.type(reply.props)).find(node=>node.type===chat.TrainingHistoryTable);
assert.ok(tableComponent);
const detail=nodes(tableComponent.type(tableComponent.props));
assert.ok(text(detail).includes('20 kg')&&text(detail).includes('10 次'));

// 分析失败时保存回执及表格直接可见，不用展开，也不渲染分析核验标签。
cursor=0;
const receiptNodes=nodes(reply.type({...reply.props,card:{type:'record_receipt',text:'',record_receipt:{text:'已记录，共 4 组。',records:[],excluded:[]}}}));
assert.ok(receiptNodes.some(node=>node.props?.value?.text==='已记录，共 4 组。'));
assert.ok(receiptNodes.some(node=>node.props?.text?.includes('共 4 组')));
assert.ok(!receiptNodes.some(node=>node.type==='details'));

// 分析失败时历史是可展开的参考依据，不冒充本轮建议；成功的历史查询仍直接展示表格。
cursor=0;
const incomplete=nodes(reply.type({...reply.props,card:{type:'answer',text:'本次分析未完成，可重新分析。',response_incomplete:true,cards:[{type:'stat',text:'',performances:reply.props.card.performances}]}}));
const supporting=incomplete.find(node=>node.props?.card?.type==='stat');
assert.equal(supporting.props.supportingRecords,true);cursor=0;
const supportingNodes=nodes(supporting.type(supporting.props));
assert.ok(supportingNodes.some(node=>node.type==='details'&&text(node).includes('查看已读取的参考记录')));
assert.ok(supportingNodes.some(node=>node.type===chat.TrainingHistoryTable));
assert.ok(!detail.some(node=>node.type==='summary'&&text(node).includes('查看已读取的参考记录')));
