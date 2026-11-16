import {useEffect,useState} from 'react';
import {api,post,token,apiUrl} from './api';
import type {ExternalRecordPreview} from './types';
import {ErrorBox,id,useAction,useResource} from './ui';

interface ScreenshotSource {
  id:string;filename:string;event_date:string;status:'uploaded'|'processing'|'review'|'no_match'|'failed';error:string;
  preview:ExternalRecordPreview|null;warnings?:string[];excluded?:Array<{source_row:number;exercise:string;observed_text:string;reason:string}>;
  estimate:{configured:boolean;upper_estimate_cny:number|null;message:string};
}
const statuses={uploaded:'已存本机，尚未识别',processing:'正在识别',review:'候选待逐组核对',no_match:'没有可导入的明确完成次数组',failed:'识别失败，可重试'};

export default function TrainingScreenshots({onPreview,disabled}:{onPreview:(preview:ExternalRecordPreview)=>void;disabled:boolean}){
  // 上传、发送模型、核对导入分开；刷新后可找回来源，不自动采用识别结果。
  const resource=useResource<{items:ScreenshotSource[];truncated:boolean}>(()=>api('/personal-intakes?purpose=training')),action=useAction();
  const [file,setFile]=useState<File|null>(null),[date,setDate]=useState(''),[notes,setNotes]=useState(''),[requestId,setRequestId]=useState(id);
  const [source,setSource]=useState<ScreenshotSource|null>(null),[image,setImage]=useState(''),[error,setError]=useState('');
  useEffect(()=>{
    // 使用鉴权请求读取本地截图；令牌不放进网址，切换来源和离开时释放Blob。
    const controller=new AbortController();let current=true,url='';setImage('');
    if(source)void fetch(apiUrl(`/personal-intakes/${encodeURIComponent(source.id)}/media`),{headers:{'X-Access-Token':token()},signal:controller.signal}).then(async response=>{if(!response.ok)throw new Error('截图读取失败，请重新选择来源');const blob=await response.blob();if(current){url=URL.createObjectURL(blob);setImage(url);}}).catch(cause=>{if(current)setError(String(cause.message));});
    return()=>{current=false;controller.abort();if(url)URL.revokeObjectURL(url);};
  },[source?.id]);
  async function upload(){
    // 日期由本人明确填写，不默认今天；上传本身不向第三方发送图片。
    await action.act(async()=>{if(!file)throw new Error('请选择训练记录截图');if(file.size>10*1024*1024)throw new Error('截图不能超过10MB');const body=new FormData();body.append('file',file);body.append('purpose','training');body.append('request_id',requestId);body.append('event_date',date);body.append('notes',notes);setSource(await api<ScreenshotSource>('/personal-intakes',{method:'POST',body}));resource.reload();});
  }
  async function analyze(){
    // 用户看到单次预估后才发送截图；只返回候选，实际历史仍走逐组确认。
    if(!source)return;
    await action.act(async()=>{setSource(await post<ScreenshotSource>(`/personal-intakes/${source.id}/analyze`,{}));resource.reload();});
  }
  const busy=disabled||action.busy;
  return <section className="import-panel bridge-import"><h2>上传训练记录截图</h2><p className="muted">支持单张 JPG / PNG / WebP，最大10MB。长截图建议分段且避免重叠，以免缩小后字迹不清或重复计组。逐组对照原图再确认保存；计划组、未完成组、状态不明和计时组暂不导入次数记录。</p>
    <form onSubmit={event=>{event.preventDefault();void upload();}}><fieldset disabled={busy}><div className="field-grid"><label><span>训练日期（本人确认）</span><input type="date" required value={date} onChange={event=>{setDate(event.target.value);setRequestId(id());}}/></label><label><span>训练记录截图</span><input type="file" accept="image/jpeg,image/png,image/webp" required onChange={event=>{setFile(event.target.files?.[0]||null);setRequestId(id());setError('');}}/></label></div><label><span>补充说明（可选）</span><textarea maxLength={1000} value={notes} onChange={event=>{setNotes(event.target.value);setRequestId(id());}}/></label><button className="button secondary" type="submit" disabled={!file||!date}>上传到本机</button></fieldset></form>
    <ErrorBox error={error||resource.error}/>{action.feedback}
    {!!resource.data?.items.length&&<label><span>最近训练截图{resource.data.truncated?'（仅展示最近20张）':''}</span><select value={source?.id||''} disabled={busy} onChange={event=>{setSource(resource.data!.items.find(item=>item.id===event.target.value)||null);setError('');}}><option value="">选择已上传截图</option>{resource.data.items.map(item=><option key={item.id} value={item.id}>{item.event_date} · {item.filename} · {statuses[item.status]}</option>)}</select></label>}
    {source&&<><p role="status">{statuses[source.status]}</p>{image&&<details><summary>对照识别用图（已去元数据并缩放）</summary><img src={image} alt="本人的训练截图（识别用图）" style={{maxWidth:'100%',maxHeight:800}}/></details>}<ErrorBox error={source.error}/><p className="muted">{source.estimate.message}{source.estimate.upper_estimate_cny!=null&&` · 单次上限预估 ¥${source.estimate.upper_estimate_cny}`}</p>
      <button className="button secondary" disabled={busy||!source.estimate.configured||source.status==='processing'||source.status==='review'} onClick={()=>void analyze()}>发送截图给模型识别</button>{source.status==='processing'&&<button className="text-button" disabled={busy} onClick={()=>void action.act(async()=>{setSource(await api<ScreenshotSource>(`/personal-intakes/${source.id}`));resource.reload();})}>刷新识别状态</button>}
      {!!source.warnings?.length&&<ul className="bridge-warnings">{source.warnings.map((warning,index)=><li key={index}>{warning}</li>)}</ul>}
      {!!source.excluded?.length&&<details><summary>未进入导入预览的 {source.excluded.length} 项</summary>{source.excluded.map(item=><p key={item.source_row}>{item.exercise||'动作不明'} · {item.observed_text||'无可核对原文'} · {item.reason}</p>)}</details>}
      {source.preview&&<button className="button primary" disabled={busy} onClick={()=>onPreview(source.preview!)}>逐组核对识别候选</button>}</>}
  </section>;
}
