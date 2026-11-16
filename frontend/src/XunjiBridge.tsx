import { useRef, useState } from 'react';
import { Check, Clipboard, Download, FileUp, MessageCircle, RefreshCw } from 'lucide-react';
import { api, post } from './api';
import type { ExternalRecordEdit, ExternalRecordField, ExternalRecordPreview, ExternalRecordRow, Plan, TemplateHandoff } from './types';
import { Empty, ErrorBox, EvidenceView, Loading, Modal, SectionHead, useAction, useResource } from './ui';
import type { Clip } from './ui';
import TrainingScreenshots from './TrainingScreenshots';
import {weightBasisLabels} from './NextTraining';

const fields: Array<[ExternalRecordField,string]> = [['date','训练日期'],['exercise','动作名称'],['weight','实际重量'],['reps','实际次数'],['unit','重量单位'],['session','训练名称']];

// 导入记录接口返回的字段保留来源与原始行，展示时只使用真实组。
interface ImportedRecords { sessions:Array<{id:string;date:string;title:string;source:{name:string}}>;
  records:Array<{id:string;session_id:string;exercise:string;date:string;weight_kg:number|null;reps:number|null;session:string;source:{name:string};source_row?:number|string;raw_text?:string;weight_basis?:string|null}>;
  summary:{recorded_sets_count:number;sessions_count:number}; notice:string }

function downloadText(text:string, filename:string, mime='text/plain;charset=utf-8') {
  // 通过浏览器下载当前确认稿，不向训记账户写入。
  const url=URL.createObjectURL(new Blob([text],{type:mime})), link=document.createElement('a');
  link.href=url;link.download=filename;link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
}

function RecordEditor({row,edit,onEdit,busy}:{row:ExternalRecordRow;edit?:ExternalRecordEdit;onEdit:(edit:ExternalRecordEdit)=>void;busy:boolean}) {
  // 原始错误始终保留；修改值交由确认接口重新校验，不在浏览器猜测导出规则。
  const current={...row,...edit};
  function change(field:ExternalRecordField,value:string) {
    // 空重量表示未记录，空日期与次数仍由服务端报错，避免补造实际表现。
    onEdit({...edit,row_id:row.row_id,[field]:field==='weight'||field==='reps'?(value===''?null:Number(value)):value});
  }
  return <details className="bridge-editor"><summary>核对 / 修改这一组{edit&&<span className="tag amber">已修改，待校验</span>}</summary><div className="field-grid">
    {fields.map(([field,label])=><label key={field}><span>{label}</span>{field==='unit'?<select aria-label={`第 ${row.source_row} 行${label}`} disabled={busy} value={current.unit||''} onChange={event=>change(field,event.target.value)}><option value="">未注明</option><option value="kg">kg</option><option value="lb">lb</option></select>:<input aria-label={`第 ${row.source_row} 行${label}`} disabled={busy} type={field==='date'?'text':field==='weight'||field==='reps'?'number':'text'} step={field==='weight'?'any':field==='reps'?1:undefined} value={current[field]??''} onChange={event=>change(field,event.target.value)} placeholder={field==='date'?'YYYY-MM-DD':field==='weight'?'未记录':undefined}/>}</label>)}
    <label><span>记录重量口径（本人核对）</span><select aria-label={`第 ${row.source_row} 行记录重量口径`} disabled={busy} value={edit?.weight_basis||''} onChange={event=>onEdit({...edit,row_id:row.row_id,weight_basis:(event.target.value||null) as ExternalRecordEdit['weight_basis']})}><option value="">未知，不推断</option>{Object.entries(weightBasisLabels).map(([key,label])=><option key={key} value={key}>{label}</option>)}</select></label>
  </div><p className="fine-print">挂片器械的0kg可能指额外挂片为0，固有重量未知；请按自己的记录方式选择口径，不按零总阻力理解。</p></details>;
}

export default function XunjiBridge({onChat,onPlans,onHistory}:{onChat:()=>void;onPlans:()=>void;onHistory:()=>void}) {
  // 训练继续在训记记录，本页接收截图或导出文件，逐组核对后保存到实际历史。
  const history=useResource<ImportedRecords>(()=>api('/external-records'));
  const action=useAction(), reading=useRef(false);
  const [content,setContent]=useState(''),[sourceName,setSourceName]=useState('训记导出记录'),[format,setFormat]=useState<'csv'|'json'>('csv');
  const [encoding,setEncoding]=useState('utf-8'),[file,setFile]=useState<File|null>(null),[preview,setPreview]=useState<ExternalRecordPreview|null>(null);
  const [mapping,setMapping]=useState<Partial<Record<ExternalRecordField,string>>>({}),[mappingChanged,setMappingChanged]=useState(false);
  const [selected,setSelected]=useState<string[]>([]),[edits,setEdits]=useState<Record<string,ExternalRecordEdit>>({}),[defaultUnit,setDefaultUnit]=useState(false);
  const [result,setResult]=useState<{imported_sets:number;skipped_sets:number}|null>(null);
  function clearPreview() {
    // 文件、文本或编码改变后废弃旧预览，防止核对旧数据却提交新内容。
    setPreview(null);setSelected([]);setEdits({});setMapping({});setMappingChanged(false);setDefaultUnit(false);setResult(null);
  }
  async function readFile(value:File,codec:string) {
    // 使用标准 TextDecoder 支持常见 CSV 编码，读取失败时明确反馈。
    if(reading.current)return;
    reading.current=true;
    try {await action.act(async()=>{const next=new TextDecoder(codec,{fatal:true}).decode(await value.arrayBuffer());clearPreview();setContent(next);setSourceName(value.name);setFormat(value.name.toLowerCase().endsWith('.json')?'json':'csv');});}
    finally {reading.current=false;}
  }
  async function loadPreview() {
    // 字段映射在服务端重做完整预览，排除项与旧修改不带入新批次。
    await action.act(async()=>{const next=await post<ExternalRecordPreview>('/external-records/preview',{source_name:sourceName.trim()||'训记导出记录',content,format,...(preview?{mapping}:{})});setPreview(next);setMapping(next.mapping);setMappingChanged(false);setSelected(next.rows.filter(row=>!row.errors.length&&!row.already_imported).map(row=>row.row_id));setEdits({});setDefaultUnit(false);setResult(null);});
  }
  function screenshotPreview(next:ExternalRecordPreview) {
    // 截图候选默认不勾选；复用同一编辑与确认流程，不从识别结果直接写历史。
    clearPreview();setPreview(next);setMapping(next.mapping);
  }
  function toggle(rowId:string,checked:boolean) {
    // 仅导入明确勾选的行；已存在的来源行不能重复选择。
    setSelected(current=>checked?[...new Set([...current,rowId])]:current.filter(value=>value!==rowId));
    setDefaultUnit(false);
  }
  async function confirm() {
    // 一行是一组实际训练，错误行经修正后交给服务端原子校验与去重。
    if(!preview||mappingChanged||!selected.length)return;
    await action.act(async()=>{const next=await post<{imported_sets:number;skipped_sets:number}>('/external-records/confirm',{preview_id:preview.preview_id,accepted_row_ids:selected,default_unit_confirmed:defaultUnit,edits:selected.filter(rowId=>edits[rowId]).map(rowId=>edits[rowId])});setResult(next);setPreview(null);setSelected([]);setEdits({});history.reload();});
  }
  const requiresUnit=!!preview?.rows.some(row=>{
    const edited=edits[row.row_id],current={...row,...edited};
    return selected.includes(row.row_id)&&current.weight!=null&&(!current.unit||(row.unit_inferred&&edited?.unit==null));
  });
  const screenshot=preview?.source.kind==='training_screenshot';
  return <>
    <SectionHead eyebrow="FROM XUNJI, TO YOUR AGENT" title="训记衔接" subtitle="上传训练截图或导出记录，逐组核对后交给 Agent 复盘。"><button className="button secondary" onClick={onPlans}>查看视频模板</button><button className="text-button" onClick={onHistory}>本地旧记录</button></SectionHead>
    <TrainingScreenshots onPreview={screenshotPreview} disabled={action.busy}/>
    <section className="import-panel bridge-import"><div className="inline-heading"><h2>导入实际训练记录</h2><FileUp size={20}/></div><p className="muted bridge-intro">支持每行一组的 CSV，或每组一个对象的 JSON 记录数组。日期、动作、重量和次数可手动映射；未知的训记原生文件会明确报错。</p>
      <div className="bridge-file-controls"><label><span>选择导出文件</span><input type="file" accept=".csv,.json,text/csv,application/json" disabled={action.busy} onChange={event=>{const value=event.target.files?.[0];if(value){setFile(value);void readFile(value,encoding);}}}/></label><label><span>文件编码</span><select value={encoding} disabled={action.busy} onChange={event=>{setEncoding(event.target.value);if(file)void readFile(file,event.target.value);}}><option value="utf-8">UTF-8</option><option value="gb18030">GB18030 / GBK</option></select></label></div>
      <div className="field-grid"><label><span>来源名称</span><input value={sourceName} disabled={action.busy} onChange={event=>{setSourceName(event.target.value);clearPreview();}}/></label><label><span>内容格式</span><select value={format} disabled={action.busy} onChange={event=>{setFormat(event.target.value as 'csv'|'json');clearPreview();}}><option value="csv">CSV · 每行一组</option><option value="json">JSON · 记录数组</option></select></label></div>
      <label><span>导出内容（也可直接粘贴）</span><textarea rows={5} className="code-input" value={content} disabled={action.busy} onChange={event=>{setContent(event.target.value);setFile(null);clearPreview();}} placeholder="粘贴真实导出内容，或先选择文件"/></label>
      {!preview&&<button className="button primary" disabled={action.busy||!content.trim()} onClick={()=>void loadPreview()}><FileUp size={16}/>{action.busy?'正在读取…':'预览并核对'}</button>}
    </section>
    {preview&&<section className="bridge-preview"><div className="inline-heading"><h2>核对这次导入</h2><span className="tag quiet">{preview.source.name}</span></div><p className="muted bridge-intro">{preview.notice}</p>{!screenshot&&<><div className="bridge-mapping">{fields.map(([field,label])=><label key={field}><span>{label}{field==='date'||field==='exercise'||field==='reps'?' *':''}</span><select disabled={action.busy} value={mapping[field]||''} onChange={event=>{setMapping(current=>({...current,[field]:event.target.value}));setMappingChanged(true);}}><option value="">未映射</option>{preview.available_fields.map(value=><option key={value} value={value}>{value}</option>)}</select></label>)}</div><button className="button secondary small" disabled={action.busy} onClick={()=>void loadPreview()}><RefreshCw size={14}/>按字段映射重新预览</button>{mappingChanged&&<p className="bridge-warning" role="status">映射已修改，请重新预览后确认。</p>}</>}
      {!!preview.mapping_errors?.length&&<ul className="bridge-errors">{preview.mapping_errors.map((value,index)=><li key={index}>{value}</li>)}</ul>}
      <div className="bridge-counts"><span>共 {preview.summary.total_rows} 组</span><span>可导入 {preview.summary.valid_rows} 组</span><span>有错误 {preview.summary.invalid_rows} 组</span><span>已存在 {preview.summary.already_imported_rows} 组</span></div>
      <div className="section-toolbar"><label className="checkbox"><input type="checkbox" disabled={action.busy||mappingChanged} checked={preview.rows.some(row=>!row.already_imported&&!row.errors.length)&&preview.rows.filter(row=>!row.already_imported&&!row.errors.length).every(row=>selected.includes(row.row_id))} onChange={event=>{setSelected(event.target.checked?preview.rows.filter(row=>!row.already_imported&&!row.errors.length).map(row=>row.row_id):[]);setDefaultUnit(false);}}/>选择可导入的行</label><span className="muted">已选择 {selected.length} 组</span></div>
      <div className="bridge-records">{preview.rows.map(row=><article className={`bridge-record ${row.errors.length?'has-errors':''}`} key={row.row_id}><div className="bridge-record-head"><label className="checkbox"><input type="checkbox" aria-label={`导入第 ${row.source_row} 行`} disabled={action.busy||mappingChanged||row.already_imported} checked={selected.includes(row.row_id)} onChange={event=>toggle(row.row_id,event.target.checked)}/><span>第 {row.source_row} 行 · {row.exercise||'动作缺失'}</span></label>{row.already_imported&&<span className="tag quiet">已导入</span>}</div><p className="bridge-row-values">{row.date||'日期缺失'} · {row.session||'未命名训练'} · {row.weight==null?'重量未记录':`${row.weight} ${row.unit||'单位未注明'}`}{row.weight_kg!=null&&row.unit&&row.unit!=='kg'&&`（${row.weight_kg} kg）`} × {row.reps==null?'次数缺失':`${row.reps} 次`}</p>
        {!!row.errors.length&&<ul className="bridge-errors">{row.errors.map((value,index)=><li key={index}>{value}</li>)}</ul>}{!!row.warnings.length&&<ul className="bridge-warnings">{row.warnings.map((value,index)=><li key={index}>{value}</li>)}</ul>}
        {!row.already_imported&&<RecordEditor row={row} edit={edits[row.row_id]} busy={action.busy} onEdit={value=>{setEdits(current=>({...current,[row.row_id]:value}));setDefaultUnit(false);}}/>}<details className="bridge-raw"><summary>查看原始行</summary><pre>{row.raw_text||JSON.stringify(row.raw,null,2)}</pre></details>
      </article>)}</div>
      {requiresUnit&&<label className="checkbox bridge-unit"><input type="checkbox" checked={defaultUnit} disabled={action.busy||mappingChanged} onChange={event=>setDefaultUnit(event.target.checked)}/>我已核对，选中行未注明的重量单位按 kg 处理</label>}
      <div className="bridge-confirm"><span className="muted">仅保存选中组；错误会阻止整次提交。</span><button className="button primary" disabled={action.busy||mappingChanged||!selected.length||(requiresUnit&&!defaultUnit)} onClick={()=>void confirm()}><Check size={16}/>{action.busy?'正在校验并保存…':`确认导入 ${selected.length} 组`}</button></div>
    </section>}
    {action.feedback}
    {result&&<div className="notice success bridge-result" role="status"><Check size={18}/><div><strong>已导入 {result.imported_sets} 组{result.skipped_sets?`，跳过重复 ${result.skipped_sets} 组`:''}</strong><p>记录已进入 Agent 可读取的实际训练历史。</p><button className="button secondary small" onClick={onChat}><MessageCircle size={15}/>去对话复盘</button></div></div>}
    <section className="bridge-history"><div className="inline-heading"><h2>已导入的实际记录</h2><button className="text-button" onClick={history.reload}>刷新</button></div><ErrorBox error={history.error}/>{!history.data&&!history.error?<Loading/>:history.data?.records.length?<><p className="muted bridge-intro">{history.data.records.length} 组 · {history.data.sessions.length} 个记录分组</p><div className="bridge-records">{history.data.records.map(row=><article className="bridge-record" key={row.id}><strong>{row.exercise}</strong><p className="bridge-row-values">{row.date} · {row.session} · {row.weight_kg==null?'重量未记录':`${row.weight_kg} kg${row.weight_basis?`（${weightBasisLabels[row.weight_basis]||row.weight_basis}）`:''}`} × {row.reps==null?'次数未记录':`${row.reps} 次`}</p><small className="muted">来源：{row.source.name}{row.source_row!=null&&` · 第 ${row.source_row} 行`}</small>{row.raw_text&&<details className="bridge-raw"><summary>查看原始行</summary><pre>{row.raw_text}</pre></details>}</article>)}</div><button className="button secondary" onClick={onChat}><MessageCircle size={16}/>和 Agent 复盘这些记录</button></>:<Empty icon={<FileUp size={30}/>} title="还没有导入记录" text="导入真实训练导出文件，逐组核对后，Agent 才能据此分析表现。"/>}</section>
  </>;
}

export function HandoffText({value,disabled=false}:{value:TemplateHandoff;disabled?:boolean}) {
  // 方案弹窗和对话卡共用只读交付稿与本地导出；未验证格式不会出现原生导入按钮。
  const action=useAction(), native=value.native_import_verified&&value.format==='xunji-agent';
  const missing=value.has_pending_review||value.items.some(item=>item.issues.length);
  const filename=value.title.replace(/[<>:"/\\|?*]/g,'_');
  return <><label className="bridge-text"><span>{missing?'待核对交付稿':native?'训记模板':'训记录入稿'}</span><textarea rows={9} readOnly value={value.text}/></label>{action.feedback}<div className="modal-footer"><button className="button secondary" disabled={disabled||action.busy} onClick={()=>void action.act(async()=>{await navigator.clipboard.writeText(value.text);},'交付稿已复制。')}><Clipboard size={16}/>复制文本</button><button className="button primary" disabled={disabled||action.busy} onClick={()=>downloadText(value.text,`${filename}-训记录入稿.txt`)}><Download size={16}/>下载交付稿</button>{native&&value.payload&&<button className="button secondary" disabled={disabled||action.busy} onClick={()=>downloadText(JSON.stringify(value.payload,null,2),`${filename}-训记模板.json`,'application/json')}><Download size={16}/>下载原生模板</button>}</div></>;
}

export function PlanHandoff({plan,choices,onClose,onPlay}:{plan:Plan;choices:Record<string,string>;onClose:()=>void;onPlay:(clip:Clip)=>void}) {
  // 只交付已保存方案；官方导入协议未验证时明确标记手动稿，保留缺项与原始证据。
  const preview=useResource<TemplateHandoff>(()=>post(`/xunji/templates/${encodeURIComponent(plan.id)}/preview`,{choices}),plan.id);
  const movements=useResource<{names:string[];source_url:string}>(()=>api('/xunji/movements'));
  const action=useAction(),[names,setNames]=useState<Record<string,string>>({}),[namesChanged,setNamesChanged]=useState(false);
  async function refreshNames() {
    // 标准动作名仅改当前交付稿，不覆盖视频中的原名称或方案证据。
    await action.act(async()=>{preview.setData(await post<TemplateHandoff>(`/xunji/templates/${encodeURIComponent(plan.id)}/preview`,{choices,names}));setNamesChanged(false);});
  }
  const value=preview.data, native=!!value?.native_import_verified&&value.format==='xunji-agent';
  const missing=!!value?.has_pending_review||!!value?.items.some(item=>item.issues.length);
  return <Modal title="交付到训记" wide onClose={()=>{if(!action.busy)onClose();}}><ErrorBox error={preview.error}/>{!value&&!preview.error?<Loading/>:value&&<>
    <div className="notice neutral"><Clipboard size={18}/><span>{native?'训记 Agent 模板格式已核实。':`${missing?'待核对交付稿':'手动录入稿'} · 训记原生导入格式尚未核实，请按稿在训记录入。`}</span></div>
    {!!value.warnings.length&&<ul className="bridge-warnings">{value.warnings.map((warning,index)=><li key={index}>{warning}</li>)}</ul>}
    <ErrorBox error={movements.error}/><datalist id="xunji-standard-movements">{movements.data?.names.map(name=><option key={name} value={name}/>)}</datalist>
    <div className="bridge-template-items">{value.items.map(item=><article className="bridge-template-item" key={item.id}><div className="inline-heading"><strong>{item.name}</strong><span className={`tag ${item.canonical_name?'lime':'amber'}`}>{item.canonical_name?'标准名已对齐':'名称需核对'}</span></div><label><span>训记动作名</span><input list={movements.data?'xunji-standard-movements':`xunji-names-${item.id}`} value={names[item.id]??item.canonical_name??item.name} disabled={action.busy} onChange={event=>{setNames(current=>({...current,[item.id]:event.target.value}));setNamesChanged(true);}}/>{!movements.data&&<datalist id={`xunji-names-${item.id}`}>{item.candidates?.map(name=><option key={name} value={name}/>)}</datalist>}</label><p>{item.sets??'组数待填'} 组 × {item.duration_seconds!=null?`${item.duration_seconds} 秒`:`${item.reps??'次数待填'} 次`}{item.rest_seconds!=null?` · 休息 ${item.rest_seconds} 秒`:' · 休息未说明'}</p>{!!item.issues.length&&<ul className="bridge-warnings">{item.issues.map((issue,index)=><li key={index}>{issue}</li>)}</ul>}<details className="bridge-evidence"><summary>查看参数依据</summary>{(['sets','reps','duration_seconds','rest_seconds'] as const).map(field=><div key={field}><span className="small-label">{{sets:'组数',reps:'次数',duration_seconds:'时长',rest_seconds:'休息'}[field]}</span><EvidenceView evidence={item.evidence?.[field]||plan.items.find(row=>row.id===item.id)?.[field]} source={item.source_id||plan.source_id} onPlay={onPlay}/></div>)}</details></article>)}</div>
    {namesChanged&&<div className="bridge-confirm"><span className="muted">动作名已修改，更新交付稿后可复制或下载。</span><button className="button secondary small" disabled={action.busy} onClick={()=>void refreshNames()}><RefreshCw size={14}/>更新交付稿</button></div>}
    {action.feedback}<HandoffText value={value} disabled={action.busy||namesChanged}/>
  </>}</Modal>;
}
