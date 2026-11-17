import {useEffect,useState} from 'react';
import {FileAudio,LoaderCircle,X} from 'lucide-react';
import {token,apiUrl} from './api';
import {ErrorBox,Modal} from './ui';

export interface ChatAttachment {
  id:string;kind:'image'|'audio';filename:string;thread_id?:string|null;session_id?:string|null;
  observation?:{summary?:string;observed_text?:string;transcript?:string;warnings?:string[]};
}
export interface AttachmentQuote {
  configured:boolean;allowed:boolean;upper_estimate_cny:number|null;model:string;destination:string;message:string;
  text:string;quote_id?:string;attachment_id?:string;
  chat_model?:string;chat_destination?:string;
  attachments?:AttachmentQuote[];
}
export const maxChatImages=10;
export const chatFileAccept='.jpg,.jpeg,.png,.webp,.wav,.mp3,.m4a,.ogg,.webm,.flac,.aac';

export function validateChatFile(file:File) {
  // 客户端只作即时提示，真实解码、尺寸和时长仍由服务端校验。
  if(!file.size)throw new Error('附件为空');
  if(file.size>10*1024**2)throw new Error('附件不能超过10MB');
  if(!chatFileAccept.split(',').some(extension=>file.name.toLowerCase().endsWith(extension)))throw new Error('请选择图片或语音文件，不支持视频');
}

export function validateChatFiles(files:File[],existing:ChatAttachment[]) {
  // 整批先校验，超限不偷偷截断；语音沿用单文件消息，图片可连续追加到十张。
  files.forEach(validateChatFile);
  if(files.length+existing.length>maxChatImages)throw new Error('每条消息最多上传10张图片，请移除部分图片后再添加');
  if(files.length+existing.length>1&&(existing.some(source=>source.kind!=='image')||files.some(file=>! /\.(jpe?g|png|webp)$/i.test(file.name))))throw new Error('多附件消息只支持图片，语音请单独发送');
}

export function ChatUploadPreview({file}:{file:File}) {
  // 上传期间使用本机Blob显示缩略图；结束或离开时释放，不额外上传媒体。
  const [url,setUrl]=useState('');
  useEffect(()=>{const preview=URL.createObjectURL(file);setUrl(preview);return()=>URL.revokeObjectURL(preview);},[file]);
  const image=/\.(jpe?g|png|webp)$/i.test(file.name);
  return <section className={`compose-attachment uploading ${image?'image':'audio'}`} aria-label="正在上传附件" title={file.name}>
    {image&&url?<img src={url} alt={file.name}/>:<FileAudio size={30}/>}
    <span className="compose-upload-progress" role="status"><LoaderCircle size={23}/><span className="sr-only">正在上传附件</span></span>
  </section>;
}

export function ChatAttachmentView({source,onRemove,onReuse,disabled}:{source:ChatAttachment;onRemove?:()=>void;onReuse?:()=>void;disabled?:boolean}) {
  // 已发送媒体靠右显示缩略图，原图和识别依据按需打开；卸载取消请求并释放URL。
  const [url,setUrl]=useState(''),[error,setError]=useState(''),[expanded,setExpanded]=useState(false);
  useEffect(()=>{
    const controller=new AbortController();let objectUrl='';setUrl('');setError('');
    const query=new URLSearchParams(source.session_id?{session_id:source.session_id}:{thread_id:source.thread_id||'legacy'});
    void fetch(apiUrl(`/chat/attachments/${encodeURIComponent(source.id)}/media?${query}`),{headers:{'X-Access-Token':token()},signal:controller.signal})
      .then(async response=>{if(!response.ok)throw new Error('附件预览不可用');const blob=await response.blob();if(controller.signal.aborted)return;objectUrl=URL.createObjectURL(blob);setUrl(objectUrl);})
      .catch(()=>{if(!controller.signal.aborted)setError('附件预览不可用，可重新上传');});
    return()=>{controller.abort();if(objectUrl)URL.revokeObjectURL(objectUrl);};
  },[source.id,source.session_id,source.thread_id]);
  const observation=source.observation;
  if(onRemove)return <section className={`compose-attachment ${source.kind}`} aria-label="待发送附件" title={source.filename}>
    {url?(source.kind==='image'?<img src={url} alt={source.filename}/>:<><audio src={url} controls preload="metadata" aria-label={source.filename}/><small>{source.filename}</small></>):<LoaderCircle className="attachment-loading" size={24} aria-label="加载附件预览"/>}
    <button className="compose-remove" type="button" disabled={disabled} onClick={onRemove} aria-label="移除附件" title="移除附件"><X size={13}/></button><ErrorBox error={error}/>
  </section>;
  return <section className={`sent-attachment ${source.kind}`} aria-label="已发送附件">
    {source.kind==='image'?<button type="button" className="sent-image" aria-label="查看发送的图片" onClick={()=>setExpanded(true)}>
      {url?<img src={url} alt="已发送的图片"/>:<LoaderCircle size={24} aria-label="加载图片"/>}</button>:
      url?<audio src={url} controls preload="metadata" aria-label="已发送的语音"/>:<span>语音附件</span>}
    <div className="sent-attachment-tools">{onReuse&&<button type="button" className="text-button" disabled={disabled} onClick={onReuse}>再次使用</button>}
      {source.kind==='audio'&&observation&&<button type="button" className="text-button" onClick={()=>setExpanded(true)}>查看转写</button>}</div>
    <ErrorBox error={error}/>
    {expanded&&<Modal title={source.kind==='image'?'发送的图片':'语音转写'} wide onClose={()=>setExpanded(false)}>
      {source.kind==='image'&&url&&<img className="attachment-full-image" src={url} alt="发送的原图"/>}
      {observation&&<details className="attachment-original-details"><summary>查看识别依据</summary>{observation.summary&&<p>{observation.summary}</p>}{observation.observed_text&&<p>{observation.observed_text}</p>}{observation.transcript&&<p>{observation.transcript}</p>}</details>}
    </Modal>}
  </section>;
}
