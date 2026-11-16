import {useEffect,useState} from 'react';
import {api,post,put} from './api';
import {id,useAction,useResource} from './ui';

interface Consent {revision:number;remote_index:boolean;remote_rerank:boolean;configuration_changed:boolean}
interface IndexJob {id:string;status:string;total:number;indexed:number;cost:number;calls:number;error?:string}
interface RetrievalStatus {consent:Consent;embedding_configured:boolean;rerank_configured:boolean;embedding_model:string;rerank_model:string;jobs:IndexJob[]}
interface Estimate {total:number;indexed:number;unique_texts_pending:number;estimated_max_cost:number|null;configured:boolean}
const names:Record<string,string>={queued:'等待中',running:'索引中',completed:'已完成',failed:'未完成',cancelled:'已取消',interrupted:'已中断'};
const collectionLabels=[['dialogue','历史原话'],['training_feedback','训练反馈'],['memories','确认记忆'],['personal_notes','个人备注'],['knowledge','动作资料']];

export default function RetrievalSettings(){
  // 显式授权远程处理；范围改变后必须重新预览，刷新或轮询不会启动付费任务。
  const resource=useResource<RetrievalStatus>(()=>api('/retrieval/status'));
  const scopes=useResource<{threads:{id:string;title:string}[];sessions:{id:string;plan_title?:string;created_at?:string}[]}>(async()=>{
    // 对话与训练使用不同命名空间，不把同一用户的不同主题混为一个检索范围。
    const [threads,sessions]=await Promise.all([api<{id:string;title:string}[]>('/chat/threads'),api<{id:string;plan_title?:string;created_at?:string}[]>('/sessions')]);
    return {threads,sessions};
  });
  const [scope,setScope]=useState('chat:legacy'),[start,setStart]=useState('2025-01-01'),[end,setEnd]=useState(new Date().toLocaleDateString('sv-SE',{timeZone:'Asia/Shanghai'}));
  const [collections,setCollections]=useState(['dialogue','training_feedback','memories','personal_notes']);
  const [body,setBody]=useState(false),[maxCost,setMaxCost]=useState('1'),[estimate,setEstimate]=useState<Estimate|null>(null),[estimateKey,setEstimateKey]=useState('');
  const action=useAction(),data=resource.data;
  const formKey=JSON.stringify([scope,start,end,collections,body,maxCost]);
  const preview=estimateKey===formKey?estimate:null;
  useEffect(()=>setEstimate(null),[formKey]);
  const active=data?.jobs.some(job=>['queued','running'].includes(job.status));
  useEffect(()=>{
    // 只观察真实未完成任务，不做后台付费重试。
    if(!active)return;const timer=setInterval(resource.reload,2500);return()=>clearInterval(timer);
  },[active]);
  const request=()=>({request_id:id(),...(scope.startsWith('training:')?{session_id:scope.slice(9)}:{thread_id:scope.slice(5)}),
    evidence:{query:'索引预览',start_date:start,end_date:end,collections,include_body_status:body,limit:5},max_cost:Number(maxCost)});
  const setConsent=(remote_index:boolean,remote_rerank:boolean)=>action.act(async()=>{
    // 每次采用服务端修订号，冲突时要求刷新，不自动覆盖另一个页面的设置。
    if(!data)return;await put('/retrieval/consent',{revision:data.consent.revision,remote_index,remote_rerank});resource.reload();
  },remote_index?'已开启远程语义处理；索引仍需手动预览和开始。':'已关闭远程语义处理并清除派生向量。');
  return <div className="settings-card retrieval-settings"><h3>长期资料检索</h3>
    <p className="muted">回忆过去为何换动作、饮食偏好等描述。开启后，选定原文会发送给向量服务；可选重排还会发送查询和候选原文。</p>
    {data&&<><p className="service-state">{data.consent.remote_index?'远程语义已开启':'当前使用本地词法检索'}</p>
      {data.consent.configuration_changed&&<p className="notice">服务配置已改变，请重新选择是否开启。</p>}
      {!data.embedding_configured&&<p className="fine-print">向量服务待配置：在项目 .env 填写 FITNESS_EMBEDDING_API_BASE_URL、密钥和 FITNESS_EMBEDDING_INPUT_PER_MILLION 后重启。价格留空会阻止收费请求。</p>}
      <label className="retrieval-toggle"><input type="checkbox" checked={data.consent.remote_index} disabled={action.busy||!data.embedding_configured} onChange={e=>void setConsent(e.target.checked,e.target.checked&&data.consent.remote_rerank)}/><span>允许远程向量索引和查询</span></label>
      <label className="retrieval-toggle"><input type="checkbox" checked={data.consent.remote_rerank} disabled={action.busy||!data.consent.remote_index||!data.rerank_configured} onChange={e=>void setConsent(true,e.target.checked)}/><span>同时允许候选重排</span></label>
      <button className="text-button" disabled={action.busy} onClick={()=>void setConsent(false,false)}>关闭并清除派生索引</button>
      <details><summary>选择范围并构建索引</summary><div className="retrieval-index-form">
        <label><span>对话或训练范围</span><select value={scope} onChange={e=>setScope(e.target.value)}><option value="chat:legacy">此前对话</option>{scopes.data?.threads.filter(thread=>thread.id!=='legacy').map(thread=><option key={thread.id} value={`chat:${thread.id}`}>{thread.title}</option>)}{scopes.data?.sessions.map(session=><option key={session.id} value={`training:${session.id}`}>训练 · {session.plan_title||session.created_at?.slice(0,10)||session.id}</option>)}</select></label>
        <div className="field-grid"><label><span>起始日期</span><input type="date" value={start} onChange={e=>setStart(e.target.value)}/></label><label><span>结束日期</span><input type="date" value={end} onChange={e=>setEnd(e.target.value)}/></label></div>
        <fieldset><legend>原文来源</legend>{collectionLabels.map(([key,label])=><label className="retrieval-toggle" key={key}><input type="checkbox" checked={collections.includes(key)} onChange={e=>setCollections(previous=>e.target.checked?[...previous,key]:previous.filter(item=>item!==key))}/><span>{label}</span></label>)}</fieldset>
        <label className="retrieval-toggle"><input type="checkbox" checked={body} onChange={e=>setBody(e.target.checked)}/><span>包含已授权的身体原话</span></label>
        <label><span>本次索引费用上限（元）</span><input type="number" min="0.001" max="10" step="0.001" value={maxCost} onChange={e=>setMaxCost(e.target.value)}/></label>
        <button className="button secondary" disabled={action.busy||!collections.length} onClick={()=>void action.act(async()=>{const result=await post<Estimate>('/retrieval/estimate',request());setEstimate(result);setEstimateKey(formKey);})}>预览数量与费用</button>
        {preview&&<><p role="status">共 {preview.total} 段，已有 {preview.indexed} 段，待处理 {preview.unique_texts_pending} 种原文。保守估计 {preview.estimated_max_cost==null?'待配置价格':`¥${preview.estimated_max_cost.toFixed(6)}`}。</p>
          <button className="button primary" disabled={action.busy||!data.consent.remote_index||!preview.configured||preview.estimated_max_cost==null||preview.estimated_max_cost>Number(maxCost)} onClick={()=>void action.act(async()=>{await post('/retrieval/jobs',request());resource.reload();setEstimate(null);},'已提交索引任务；离开页面也会继续处理。')}>开始构建索引</button></>}
        <p className="fine-print">最多 5000 个合格分块。缺少索引时助手会明确回退词法检索。查询每次最高预留 ¥0.10，索引与查询均计入本月预算；估计不是供应商精确分词。取消无法撤回已发送请求。</p>
      </div></details>
      {data.jobs.slice(0,3).map(job=><div className="retrieval-job" key={job.id}><strong>{names[job.status]||job.status} · {job.indexed}/{job.total}</strong><p className="fine-print">{job.calls} 次请求 · ¥{job.cost.toFixed(6)}</p>{job.error&&<p className="fine-print">{job.error}</p>}{['queued','running'].includes(job.status)&&<button className="text-button" disabled={action.busy} onClick={()=>void action.act(async()=>{await post(`/retrieval/jobs/${job.id}/cancel`);resource.reload();})}>取消后续批次</button>}</div>)}
      <button className="text-button" onClick={resource.reload}>刷新状态</button></>}
    {action.feedback}{resource.error&&<p role="alert">{resource.error}</p>}{scopes.error&&<p role="alert">{scopes.error}</p>}
    <p className="fine-print">关闭后清除本地派生向量与排序缓存，保留原始记录。已发送给供应商的数据仍受其数据政策约束。</p>
  </div>;
}
