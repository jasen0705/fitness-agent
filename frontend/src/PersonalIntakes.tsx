import {useEffect,useRef,useState} from 'react';
import {api,post,token,apiUrl} from './api';
import {mealLabels} from './personalRecordData';
import type {MealRecord,PersonalRecordProposal} from './personalRecordData';
import {ErrorBox,id,useAction,useResource} from './ui';
import './personalIntakes.css';

interface IntakeSource {
  id:string;kind:'image'|'audio';filename:string;event_date:string;meal:MealRecord['meal'];notes:string;
  status:'uploaded'|'processing'|'review'|'no_match'|'failed';error:string;transcript?:string;warnings?:string[];
  duration_seconds?:number;proposal:PersonalRecordProposal|null;
  estimate:{configured:boolean;upper_estimate_cny:number|null;message:string};
}
const statuses={uploaded:'已保存在本机',processing:'正在识别',review:'识别候选待核对',no_match:'未识别到可核对食物',failed:'识别未完成'};
const maxBytes=10*1024*1024;

export default function PersonalIntakes({day,refreshKey,onProposal}:{day:string;refreshKey:number;onProposal:(proposal:PersonalRecordProposal)=>void}){
  // 上传和发送模型分开，录音只在本人点击后开启；识别结果复用现有核对表单。
  const resource=useResource<{items:IntakeSource[];truncated:boolean}>(()=>api('/personal-intakes'),String(refreshKey)),action=useAction();
  const [file,setFile]=useState<File|null>(null),[requestId,setRequestId]=useState(id),[date,setDate]=useState(day),[meal,setMeal]=useState<MealRecord['meal']>('other'),[notes,setNotes]=useState('');
  const [selected,setSelected]=useState(''),[preview,setPreview]=useState(''),[error,setError]=useState(''),[recording,setRecording]=useState(false);
  const recorder=useRef<MediaRecorder|null>(null),stream=useRef<MediaStream|null>(null),recordTimer=useRef<ReturnType<typeof setTimeout>|null>(null),alive=useRef(true),recordRequest=useRef(0);
  const source=resource.data?.items.find(item=>item.id===selected);
  useEffect(()=>{
    // 页面离开即释放麦克风和计时器，不留后台采集。
    alive.current=true;
    return()=>{alive.current=false;recordRequest.current++;if(recordTimer.current)clearTimeout(recordTimer.current);const current=recorder.current;if(current){current.onstop=null;current.ondataavailable=null;current.onerror=null;if(current.state!=='inactive')current.stop();}stream.current?.getTracks().forEach(track=>track.stop());};
  },[]);
  useEffect(()=>{
    // 服务端继续处理时可刷新找回；轮询只读取状态，不重复发送模型请求。
    if(action.busy||resource.data?.items.some(item=>item.status==='processing')){const timer=setTimeout(resource.reload,1500);return()=>clearTimeout(timer);}
  },[resource.data,action.busy]);
  useEffect(()=>{
    // 来源用带访问码的请求读成临时Blob，令牌不进入媒体网址或日志。
    const controller=new AbortController();let current=true,url='';setPreview('');
    if(!selected&&file){url=URL.createObjectURL(file);setPreview(url);}
    else if(source){void fetch(apiUrl(`/personal-intakes/${encodeURIComponent(source.id)}/media`),{headers:{'X-Access-Token':token()},signal:controller.signal}).then(async response=>{if(!response.ok)throw new Error('本地来源读取失败，请刷新或重新上传');const blob=await response.blob();if(current){url=URL.createObjectURL(blob);setPreview(url);}}).catch(cause=>{if(current)setError(String(cause.message));});}
    return()=>{current=false;controller.abort();if(url)URL.revokeObjectURL(url);};
  },[file,selected,source?.id]);
  function chooseFile(next:File|null){
    // 文件变更建立新的提交编号，不能把重试误当成另一餐。
    setError('');setSelected('');setRequestId(id());
    if(next&&next.size>maxBytes){setFile(null);setError('图片或语音不能超过10MB');return;}
    setFile(next);
  }
  function stopRecording(){
    // 包括尚未完成授权的请求，停止后到达的媒体流也会释放。
    recordRequest.current++;if(recordTimer.current)clearTimeout(recordTimer.current);if(recorder.current?.state==='recording')recorder.current.stop();stream.current?.getTracks().forEach(track=>track.stop());setRecording(false);
  }
  async function startRecording(){
    // 只采集音频；两分钟自动结束，得到文件后仍须本人上传和发起识别。
    const request=++recordRequest.current;setError('');setRecording(true);
    try{
      const media=await navigator.mediaDevices.getUserMedia({audio:true});
      if(!alive.current||request!==recordRequest.current){media.getTracks().forEach(track=>track.stop());return;}
      stream.current=media;
      const mime=['audio/webm;codecs=opus','audio/ogg;codecs=opus','audio/mp4'].find(type=>MediaRecorder.isTypeSupported(type));
      const capture=new MediaRecorder(media,mime?{mimeType:mime}:undefined),chunks:Blob[]=[];recorder.current=capture;
      capture.ondataavailable=event=>{if(event.data.size)chunks.push(event.data);};
      capture.onstop=()=>{media.getTracks().forEach(track=>track.stop());if(!alive.current)return;const type=capture.mimeType||'audio/webm',extension=type.includes('mp4')?'m4a':type.includes('ogg')?'ogg':'webm';chooseFile(new File(chunks,`饮食语音.${extension}`,{type}));setRecording(false);};
      capture.onerror=()=>{setError('录音未完成，可改为上传音频文件');stopRecording();};
      capture.start(1000);recordTimer.current=setTimeout(stopRecording,119000);
    }catch{stream.current?.getTracks().forEach(track=>track.stop());if(alive.current){setRecording(false);setError('未能开启麦克风，请检查权限或上传音频文件。');}}
  }
  const canRecord=typeof MediaRecorder!=='undefined'&&!!navigator.mediaDevices?.getUserMedia;
  const previewKind=source?.kind||(file?.type.startsWith('image/')?'image':'audio');
  return <details className="personal-intakes"><summary>图片 / 语音记一餐</summary><p className="muted">先识别，再核对。日期、份量与成分都可修改，采用前不会写入实际饮食。</p>
    <form onSubmit={event=>{event.preventDefault();void action.act(async()=>{if(!file)throw new Error('请先选择图片或录制语音');const body=new FormData();body.append('file',file);body.append('request_id',requestId);body.append('event_date',date);body.append('meal',meal);body.append('notes',notes);const result=await api<IntakeSource>('/personal-intakes',{method:'POST',body});setSelected(result.id);resource.reload();});}}>
      <fieldset disabled={action.busy||recording}><div className="field-grid"><label><span>这餐日期</span><input type="date" required value={date} onChange={e=>{setDate(e.target.value);setRequestId(id());}}/></label><label><span>这餐餐次</span><select value={meal} onChange={e=>{setMeal(e.target.value as MealRecord['meal']);setRequestId(id());}}>{Object.entries(mealLabels).map(([key,label])=><option key={key} value={key}>{label}</option>)}</select></label></div>
        <label><span>图片或语音文件 · 最大10MB / 语音两分钟</span><input type="file" accept="image/jpeg,image/png,image/webp,audio/*,.m4a,.ogg,.webm,.flac,.aac" onChange={e=>chooseFile(e.target.files?.[0]||null)}/></label>
        <label><span>这次输入的补充说明</span><textarea rows={2} maxLength={1000} placeholder="例如：实际吃了150克；标签每份是30克。未称重可以直接说明。" value={notes} onChange={e=>{setNotes(e.target.value);setRequestId(id());}}/></label>
        <button type="submit" className="button secondary" disabled={!file}>{action.busy?'处理中…':'上传到本机'}</button>
        <p className="fine-print">修改上方信息后请重新上传，已保存的来源不会被覆盖。</p>
      </fieldset>
    </form>
    <div className="adjustment-actions">{recording?<button type="button" className="button secondary" onClick={stopRecording}>结束录音</button>:<button type="button" className="text-button" disabled={!canRecord||action.busy} onClick={()=>void startRecording()}>录一段饮食描述</button>}{recording&&<span role="status">正在录音，最长两分钟…</span>}{!canRecord&&<span className="fine-print">此浏览器暂不能录音，可上传音频。</span>}</div>
    <ErrorBox error={error||resource.error}/>{action.feedback}
    {preview&&(previewKind==='image'?<img className="intake-preview" src={preview} alt="本次饮食来源，识别结果待核对"/>:<audio className="intake-audio" src={preview} controls/>)}
    {source&&<article className="intake-source"><div className="inline-heading"><strong>{source.filename}</strong><span className="tag quiet">{source.proposal?.status==='confirmed'?'已入账':source.proposal?.status==='rejected'?'候选已取消':statuses[source.status]}</span></div><p>{source.event_date} · {mealLabels[source.meal]}{source.notes&&` · ${source.notes}`}</p>
      <p className="fine-print">点击识别会把这份来源和补充说明发送给已配置的模型服务。来源文件保留在本机，识别内容和份量可能不准，需本人核对。{source.estimate.upper_estimate_cny!=null&&` 单次保守预估 ¥${source.estimate.upper_estimate_cny.toFixed(4)}。`}</p>
      {source.status==='uploaded'||source.status==='failed'||source.status==='no_match'?<button className="button primary" disabled={action.busy||!source.estimate.configured} onClick={()=>void action.act(async()=>{try{await post(`/personal-intakes/${encodeURIComponent(source.id)}/analyze`);}finally{resource.reload();}})}>{action.busy?'识别中…':source.status!=='uploaded'?'重试识别此来源':'发送此来源给模型识别'}</button>:null}
      {!source.estimate.configured&&<p className="fine-print">{source.estimate.message}</p>}{source.error&&<ErrorBox error={source.error}/>}
      {source.transcript&&<details><summary>自动转写 · 未核对</summary><blockquote className="personal-source">{source.transcript}</blockquote></details>}
      {source.warnings?.map((warning,index)=><p className="fine-print" key={index}>{warning}</p>)}
      {source.proposal&&<><p>{source.proposal.status==='confirmed'?'这条候选已保存为实际记录。':source.proposal.status==='rejected'?'这条候选已取消。':'识别结果尚未入账；机器读出的标签数值也未人工核实。'}</p>{source.proposal.status==='pending'&&<div className="adjustment-actions"><button className="button primary" disabled={action.busy} onClick={()=>onProposal(source.proposal!)}>核对识别的饮食记录</button><button className="text-button" disabled={action.busy} onClick={()=>void action.act(async()=>{await post(`/personal-record-proposals/${encodeURIComponent(source.proposal!.id)}/reject`);resource.reload();})}>取消识别候选</button></div>}</>}
    </article>}
    <div className="intake-history"><strong>最近输入</strong><button className="text-button" onClick={resource.reload}>刷新识别状态</button>{resource.data?.items.map(item=><button type="button" key={item.id} className={selected===item.id?'active':''} onClick={()=>{setSelected(item.id);setFile(null);setError('');}}>{item.event_date} · {item.kind==='image'?'图片':'语音'} · {item.proposal?.status==='confirmed'?'已入账':item.proposal?.status==='rejected'?'候选已取消':statuses[item.status]} · {item.filename}</button>)}{resource.data?.truncated&&<p className="fine-print">仅显示最近20份输入，较早来源仍保留在本机。</p>}</div>
  </details>;
}
