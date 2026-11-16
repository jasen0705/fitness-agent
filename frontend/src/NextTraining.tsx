import {useState} from 'react';
import {api,post,put} from './api';
import type {Proposal,SetTarget,Sheet} from './types';
import {id,useAction,useResource,ErrorBox,Loading} from './ui';

interface LoadInventory {equipment_key:string;weight_basis:string;weights_kg:number[]}
interface Policy {revision:number;origin:'local'|'external';rep_min:number;rep_max:number;increment_kg:number;minimum_rir:number;qualifying_sessions:number;max_age_days:number;deload_after_sessions?:number|null;load_inventory?:LoadInventory|null;absolute_added_load?:boolean}
interface Review {revision:number;working_set_ids:string[];complete:boolean;same_setup:boolean;weight_basis:string;equipment_key:string;technique_ok:boolean|null;symptoms:string;minimum_rir:number|null}
interface Source {origin:'local'|'external';session_id:string;date:string;source_name:string;source_version:string;expected_working_sets:number|null;review:Review|null;eligibility_gaps?:string[];planned_vs_actual?:Array<{set_index:number;kind:string;weight_kg:number|null;reps:number|null;actual_weight_kg:number|null;actual_reps:number|null}>;records:Array<{id:string;set_index:number;kind:string;weight_kg:number|null;reps:number|null;source_row:number|null}>}
interface ProgressionItem {item_id:string;name:string;variant:string;equipment:string;policy:Policy|null;sources:Source[];status:string;gaps:string[];decision:string|null;reason?:string;warnings?:string[];next_targets?:SetTarget[];weight_basis?:string;equipment_check?:{status:string;unavailable_targets?:Array<{set_index:number;kind:string;weight_kg:number|null}>}}
interface Context {memories:Array<{id:string;content:string}>;body:{constraints:Array<{id:string;record:{content:string}}>}}
interface Readiness {revision:number;status:string;id:string;current_context_version:string;current_context:Context}
export interface NextTrainingReport {sheet_id:string;sheet_revision:number;mode:'auto'|'repeat'|'lighter';assessment_version:string;readiness:Readiness;items:ProgressionItem[];gaps:string[];status:string;has_changes:boolean;notice:string;pending?:Proposal;maintenance?:Array<{memory_id:string;expires_on:string;source_quote:string}>}
export const weightBasisLabels:Record<string,string>={total_including_bar:'含杆总重',per_hand:'单只手重量',per_side:'单侧重量',machine_display:'同一器械显示值',added_load:'额外负重'};
const decisions:Record<string,string>={increase_weight:'增加一个重量步长',increase_reps:'保持重量，增加次数',repeat:'重复最近实际',lighter:'减轻一个重量步长',deload:'按本人连续未达下限规则减轻一步',maintain:'按本人阶段设置维持负荷'};
const kinds:Record<string,string>={working:'正式',warmup:'热身',drop:'递减',unknown:'组别未注明'};

export function NextTrainingSummary({report,onOpen}:{report:NextTrainingReport;onOpen?:()=>void}){
  // 保留未知余力提示；未核对状态只展示缺项和历史，不把参数当作可执行安排。
  return <section className="agent-card"><h3>下一次安排 · {report.status==='ready'?'已完成规则核对':'还需核对'}</h3>
    {!!report.gaps.length&&<ul>{report.gaps.map(gap=><li key={gap}>{gap}</li>)}</ul>}
    {report.maintenance?.map(stage=><p className="fine-print" key={stage.memory_id}>本人阶段维持至 {stage.expires_on}（含当天）：{stage.source_quote}</p>)}
    {report.items.map(item=><article key={item.item_id}><strong>{item.name} {item.variant}</strong>
      {item.status==='ready'&&report.status==='ready'?<><p>{decisions[item.decision||'']} · {weightBasisLabels[item.weight_basis||'']}</p><p>{item.reason}</p>{item.warnings?.map(warning=><p className="fine-print" key={warning}>{warning}</p>)}{item.next_targets?.map((target,index)=><p key={index}>第 {index+1} 组 · {kinds[target.kind]} · {target.weight_kg??'待填'} kg × {target.reps??'待填'} 次</p>)}</>:<ul>{item.gaps.map(gap=><li key={gap}>{gap}</li>)}</ul>}
      <p className="fine-print">参考记录：{item.sources.length?item.sources.map(source=>`${source.date}（${source.origin==='local'?'本地':'导入'}）`).join('、'):'暂无匹配记录'}</p>
      {item.equipment_check?.status==='not_configured'&&<p className="fine-print">未提供本人器械重量清单，尚未核实可装配性。</p>}
      {item.equipment_check?.status==='verified'&&<p className="fine-print">逐组重量已匹配本人确认的器械与重量口径清单；不代表器械当前空闲或身体适用性。</p>}
      {item.equipment_check?.unavailable_targets?.map(target=><p className="fine-print" key={target.set_index}>无法按清单装配：第{target.set_index}组 · {target.weight_kg??'重量未提供'}{target.weight_kg!=null?' kg':''}，须核对，不是执行安排。</p>)}
      <details><summary>计算规则与出处</summary>{item.policy&&<p className="fine-print">本人设定：{item.policy.rep_min}–{item.policy.rep_max} 次 · 步长 {item.policy.increment_kg} kg · 最低 RIR {item.policy.minimum_rir} · 加重需 {item.policy.qualifying_sessions} 次达标{item.policy.deload_after_sessions!=null&&<> · 连续 {item.policy.deload_after_sessions} 次低于下限时回退一步</>}</p>}{item.sources.map(source=><p key={source.session_id} className="fine-print" style={{overflowWrap:'anywhere'}}>{source.date} · 来源 {source.session_id} · 版本 {source.source_version.slice(0,12)}</p>)}</details></article>)}
    <p className="fine-print">{report.has_changes===false?'当前训练单已包含此安排，仍需本人确认就绪和开始。':'这是待采用安排。'}次数、重量不等于相对强度；出现不适或动作失控时停止，不强求目标。</p>
    {onOpen&&<button className="button secondary small" onClick={onOpen}>打开训练单核对与调整</button>}</section>;
}

export function PolicyForm({sheetId,item,onSaved}:{sheetId:string;item:ProgressionItem;onSaved:()=>void}){
  // 规则由用户保存，空白不自动变成默认次数或重量步长。
  const current=item.policy,action=useAction();
  const [origin,setOrigin]=useState(current?.origin||'local');
  const [deloadAfter,setDeloadAfter]=useState(String(current?.deload_after_sessions??''));
  const [inventoryEnabled,setInventoryEnabled]=useState(!!current?.load_inventory);
  const [absoluteAdded,setAbsoluteAdded]=useState(current?.absolute_added_load??false);
  const [inventoryKey,setInventoryKey]=useState(current?.load_inventory?.equipment_key||'');
  const [inventoryBasis,setInventoryBasis]=useState(current?.load_inventory?.weight_basis||'');
  const [inventoryWeights,setInventoryWeights]=useState(current?.load_inventory?.weights_kg.join(', ')||'');
  const [values,setValues]=useState<Record<string,string>>({rep_min:String(current?.rep_min??''),rep_max:String(current?.rep_max??''),increment_kg:String(current?.increment_kg??''),minimum_rir:String(current?.minimum_rir??''),qualifying_sessions:String(current?.qualifying_sessions??''),max_age_days:String(current?.max_age_days??'')});
  const fields=[['rep_min','次数下限',1,100,1],['rep_max','次数上限',1,100,1],['increment_kg','重量步长 kg',0.001,100,'any'],['minimum_rir','最低余力 RIR',0,10,0.5],['qualifying_sessions','加重需连续达标次数',1,3,1],['max_age_days','可沿用记录天数',1,90,1]] as const;
  return <details className="training-cues"><summary>{current?'修改已设规则':'设定进阶规则'} · {item.name}</summary>
    <p className="fine-print">先增加次数，完整正式组连续达到上限且满足余力要求后才增加重量。所有数值由你设定；这是规则工具，不是个人安全评估。</p>
    <form onSubmit={event=>{event.preventDefault();void action.act(async()=>{
      const tokens=inventoryWeights.trim().split(/[,，\s]+/);
      if(inventoryEnabled&&(!inventoryKey.trim()||!inventoryBasis||!tokens.every(value=>/^(?:\d+(?:\.\d+)?|\.\d+)$/.test(value))))throw new Error('请填写具体器械、重量口径和逗号或空格分隔的kg数字档位');
      if(absoluteAdded&&(!inventoryEnabled||inventoryBasis!=='added_load'))throw new Error('绝对步长须提供额外负重口径的器械清单；不使用时请取消勾选');
      await put(`/sheets/${sheetId}/progression/${item.item_id}`,{revision:current?.revision||0,origin,...Object.fromEntries(Object.entries(values).map(([key,value])=>[key,value===''?null:Number(value)])),deload_after_sessions:deloadAfter===''?null:Number(deloadAfter),absolute_added_load:absoluteAdded,load_inventory:inventoryEnabled?{equipment_key:inventoryKey.trim(),weight_basis:inventoryBasis,weights_kg:tokens.map(Number)}:null});onSaved();});}}>
      <fieldset disabled={action.busy}><label>历史来源<select aria-label={`${item.name}历史来源`} value={origin} onChange={e=>setOrigin(e.target.value as 'local'|'external')}><option value="local">本地已完成训练</option><option value="external">已确认导入记录</option></select></label>
      <div className="field-grid">{fields.map(([key,label,min,max,step])=><label key={key}>{label}<input required type="number" aria-label={`${item.name}${label}`} min={min} max={max} step={step} value={values[key]} onChange={e=>setValues({...values,[key]:e.target.value})}/></label>)}</div>
      <label>连续低于次数下限时回退<select aria-label={`${item.name}连续未达下限回退`} value={deloadAfter} onChange={e=>setDeloadAfter(e.target.value)}><option value="">关闭（默认）</option><option value="2">连续2次，减轻一个已设重量步长</option><option value="3">连续3次，减轻一个已设重量步长</option></select></label>
      <p className="fine-print">只统计已核对、同器械口径、同重量且正式组完整的训练；有组低于规则下限才计入。仅提出待确认建议，不诊断疲劳或自动改长期规则。</p>
      <label><input type="checkbox" aria-label={`${item.name}核对器械可用重量`} checked={inventoryEnabled} onChange={e=>setInventoryEnabled(e.target.checked)}/>按本人清单核对逐组可用重量</label>
      <label><input type="checkbox" aria-label={`${item.name}按额外负重绝对步长调整`} checked={absoluteAdded} onChange={e=>setAbsoluteAdded(e.target.checked)}/>按本人设定的额外负重绝对步长调整（默认关闭）</label>
      <p className="fine-print">仅用于额外负重口径，须提供同器械可用档位。0kg表示未额外加重，固有阻力或身体负荷仍未知；启用后按设定kg步长计算，不以额外重量估计总阻力百分比，仍需核对实际表现与本人采用。</p>
      {inventoryEnabled&&<><label>具体器械身份<input required maxLength={120} aria-label={`${item.name}可用重量器械身份`} value={inventoryKey} onChange={e=>setInventoryKey(e.target.value)}/></label><label>清单重量口径<select required aria-label={`${item.name}可用重量口径`} value={inventoryBasis} onChange={e=>setInventoryBasis(e.target.value)}><option value="">请本人选择，不推断总重或单手</option>{Object.entries(weightBasisLabels).map(([key,label])=><option key={key} value={key}>{label}</option>)}</select></label><label>实际可用kg档位<input required maxLength={2000} aria-label={`${item.name}可用重量档位`} placeholder="例如：75, 80, 85" value={inventoryWeights} onChange={e=>setInventoryWeights(e.target.value)}/></label><p className="fine-print">器械身份及口径必须与实际记录核对一致。列出完整可用档位（最多128个），包含热身和递减组需要的重量；不自动计算杠铃片组合，也不把无法装配的目标取整。关闭清单后恢复未核实状态。</p></>}
      <button className="button secondary small" type="submit">保存 {item.name} 的规则</button></fieldset>{action.feedback}</form></details>;
}

function SourceReview({sheetId,item,source,onSaved}:{sheetId:string;item:ProgressionItem;source:Source;onSaved:()=>void}){
  // 核对来源快照并保留用户声明，已知正式组不能被取消以隐藏失败组。
  const previous=source.review,action=useAction();
  const [ids,setIds]=useState(previous?.working_set_ids||source.records.filter(row=>row.kind==='working').map(row=>row.id));
  const [complete,setComplete]=useState(previous?.complete||false),[same,setSame]=useState(previous?.same_setup||false);
  const [basis,setBasis]=useState(previous?.weight_basis||''),[equipment,setEquipment]=useState(previous?.equipment_key||'');
  const [technique,setTechnique]=useState(previous?.technique_ok==null?'unknown':previous.technique_ok?'yes':'no');
  const [symptoms,setSymptoms]=useState(previous?.symptoms||'unknown'),[rir,setRir]=useState(String(previous?.minimum_rir??''));
  const prefix=`${item.name}${source.date}`;
  return <details className="training-cues"><summary>核对 {source.date} 实际记录 · {source.origin==='local'?'本地':'导入'}{previous?' · 已保存核对':''}</summary>
    <p className="fine-print">{source.source_name}。请选择完整正式组；原始导入组别不因此被改写。RIR 指这些正式组中最低的剩余次数，不从 RPE 自动换算。</p>
    {!!source.planned_vs_actual?.length&&<details><summary>当时目标与实际</summary>{source.planned_vs_actual.map((row,index)=><p key={index}>第 {row.set_index} 组 · {kinds[row.kind]} · 目标 {row.weight_kg??'未知'} kg × {row.reps??'未知'} 次；实际 {row.actual_weight_kg??'未记录'} kg × {row.actual_reps??'未记录'} 次</p>)}</details>}
    <form onSubmit={event=>{event.preventDefault();void action.act(async()=>{await put(`/sheets/${sheetId}/performance-review`,{revision:previous?.revision||0,item_id:item.item_id,origin:source.origin,session_id:source.session_id,source_version:source.source_version,working_set_ids:ids,complete,same_setup:same,weight_basis:basis,equipment_key:equipment,technique_ok:technique==='unknown'?null:technique==='yes',symptoms,minimum_rir:rir===''?null:Number(rir)});onSaved();});}}>
      <fieldset disabled={action.busy}>{source.records.map(row=><label className="sheet-skip" key={row.id}><input type="checkbox" aria-label={`${prefix}第${row.set_index}条为正式组`} disabled={row.kind!=='unknown'} checked={ids.includes(row.id)} onChange={e=>setIds(e.target.checked?[...ids,row.id]:ids.filter(value=>value!==row.id))}/>{kinds[row.kind]} · 第 {row.set_index} 条 · {row.weight_kg??'未知'} kg × {row.reps??'未知'} 次{row.source_row!=null?` · 来源第 ${row.source_row} 行`:''}</label>)}
      <label className="sheet-skip"><input type="checkbox" checked={complete} onChange={e=>setComplete(e.target.checked)}/>这些正式组记录完整，没有只选最好表现</label>
      <label className="sheet-skip"><input type="checkbox" checked={same} onChange={e=>setSame(e.target.checked)}/>确认当时与本次动作变式、器械设置和重量口径可比较</label>
      <div className="field-grid"><label>重量口径<select required aria-label={`${prefix}重量口径`} value={basis} onChange={e=>setBasis(e.target.value)}><option value="">待核对</option>{Object.entries(weightBasisLabels).map(([key,label])=><option key={key} value={key}>{label}</option>)}</select></label>
      <label>具体器械身份<input required maxLength={120} aria-label={`${prefix}具体器械身份`} placeholder="例如同一健身房1号划船机" value={equipment} onChange={e=>setEquipment(e.target.value)}/></label>
      <label>动作质量<select aria-label={`${prefix}动作质量`} value={technique} onChange={e=>setTechnique(e.target.value)}><option value="unknown">不确定</option><option value="yes">符合本人预定动作要求</option><option value="no">未符合</option></select></label>
      <label>当时不适情况<select aria-label={`${prefix}当时不适情况`} value={symptoms} onChange={e=>setSymptoms(e.target.value)}><option value="unknown">不确定</option><option value="clear">这些正式组无疼痛或异常不适</option><option value="discomfort">存在不适</option></select></label>
      <label>最低剩余次数 RIR<input type="number" min="0" max="10" step="0.5" aria-label={`${prefix}最低剩余次数 RIR`} value={rir} onChange={e=>setRir(e.target.value)}/></label></div>
      <button type="submit" className="button secondary small">保存 {source.date} 的核对</button></fieldset>{action.feedback}</form>
    {!!source.eligibility_gaps?.length&&<ul className="fine-print">{source.eligibility_gaps.map(gap=><li key={gap}>{gap}</li>)}</ul>}
    <details><summary>出处与核对版本</summary><p className="fine-print" style={{overflowWrap:'anywhere'}}>来源：{source.session_id}<br/>记录版本：{source.source_version.slice(0,12)}<br/>核对版本：{previous?.revision||'尚未核对'}</p></details></details>;
}

function ReadinessForm({state,onSaved}:{state:Readiness;onSaved:()=>void}){
  // 当日自述与有效约束分开，改动记忆后需要重新核对，未知不会默认正常。
  const [value,setValue]=useState(state.status),action=useAction();
  return <section className="training-cues"><h3>准备训练时的状态 · {state.id}</h3>
    <p className="fine-print">请先核对有效记忆与自愿身体资料是否适用于本次安排；这不是医学放行，有当前身体限制时不自动推进负荷。</p>
    {state.current_context.memories.map(memory=><p key={memory.id}>已确认记忆：{memory.content}</p>)}
    {state.current_context.body.constraints.map(constraint=><p key={constraint.id}>当前身体描述：{constraint.record.content}</p>)}
    {!state.current_context.memories.length&&!state.current_context.body.constraints.length&&<p className="fine-print">当前没有已授权的有效记忆或身体限制；不代表系统已确认没有健康问题。</p>}
    <label>本人当前状态<select aria-label="本人当前训练状态" value={value} onChange={event=>setValue(event.target.value)}><option value="unknown">尚未确定</option><option value="normal">已核对上述资料，本次无疼痛或异常不适，所设规则适用</option><option value="discomfort">存在疼痛或异常不适</option></select></label>
    <button className="button secondary small" disabled={action.busy} onClick={()=>void action.act(async()=>{await put('/training-readiness',{revision:state.revision,status:value,context_version:state.current_context_version});onSaved();})}>保存本人今日状态</button>{action.feedback}</section>;
}

function NextTrainingContent({sheetId,onApplied}:{sheetId:string;onApplied:(sheet:Sheet)=>void}){
  // 沿用实际训练单和候选确认接口；计算、核对、采用三步分开。
  const [mode,setMode]=useState<NextTrainingReport['mode']>('auto'),[proposal,setProposal]=useState<Proposal|null>(null),action=useAction();
  const resource=useResource<NextTrainingReport>(()=>api(`/sheets/${sheetId}/next-training?mode=${mode}`),`${sheetId}:${mode}`),report=resource.data;
  const visibleProposal=proposal||report?.pending||null;
  function reload(){
    // 任何规则或来源核对变化后重读评估，旧候选仍由后端版本规则判定失效。
    setProposal(null);resource.reload();
  }
  return <div><ErrorBox error={resource.error}/>{!report&&!resource.error&&<Loading/>}{report&&<>
    <ReadinessForm key={`${report.readiness.revision}:${report.readiness.current_context_version}`} state={report.readiness} onSaved={reload}/>
    <label>这次怎样安排<select aria-label="下次安排模式" disabled={action.busy||!!visibleProposal} value={mode} onChange={e=>setMode(e.target.value as NextTrainingReport['mode'])}><option value="auto">按已设规则双进阶</option><option value="repeat">重复最近实际正式组</option><option value="lighter">按已设步长减轻</option></select></label>
    {report.items.map(item=><section className="setup-item" key={item.item_id}><PolicyForm key={item.policy?.revision||0} sheetId={sheetId} item={item} onSaved={reload}/>{item.sources.map(source=><SourceReview key={`${source.session_id}:${source.source_version}:${source.review?.revision||0}`} sheetId={sheetId} item={item} source={source} onSaved={reload}/>)}</section>)}
    {!visibleProposal&&<NextTrainingSummary report={report}/>}
    {!visibleProposal&&<><button className="button primary" disabled={action.busy||report.status!=='ready'||!report.has_changes} onClick={()=>void action.act(async()=>{setProposal(await post<Proposal>(`/sheets/${sheetId}/next-training/proposal`,{id:sheetId,revision:report.sheet_revision,assessment_version:report.assessment_version,mode,request_id:id()}));})}>生成待采用安排</button>{report.status==='ready'&&!report.has_changes&&<p className="fine-print">当前训练单已是这一安排，无需重复生成。</p>}</>}
    {visibleProposal&&<section className="notice neutral"><div><strong>尚未采用 · 请核对本次变更</strong><p>{visibleProposal.reason}</p>{visibleProposal.diff?.map((change,index)=><article key={index}><strong>{change.name} · {change.label}</strong>{change.field==='set_targets'&&Array.isArray(change.after)?(change.after as SetTarget[]).map((target,n)=><p key={n}>第 {n+1} 组 · {kinds[target.kind]} · {target.weight_kg??'待填'} kg × {target.reps??'待填'} 次</p>):<p>{String(change.before??'未设置')} → {String(change.after??'未设置')}</p>}</article>)}<p>{visibleProposal.fallback}</p><button className="button primary small" disabled={action.busy} onClick={()=>void action.act(async()=>{await post(`/proposals/${visibleProposal.id}/confirm`,{revision:visibleProposal.revision});const saved=await api<Sheet>(`/sheets/${sheetId}`);setProposal(null);onApplied(saved);resource.reload();},'已采用本次安排，仍需确认就绪和开始。')}>采用本次安排</button><button className="button secondary small" disabled={action.busy} onClick={()=>void action.act(async()=>{await post(`/proposals/${visibleProposal.id}/reject`,{revision:visibleProposal.revision});reload();})}>取消候选</button></div></section>}
    <button className="text-button" disabled={action.busy} onClick={reload}>重新读取依据</button>{action.feedback}
  </>}</div>;
}

export function NextTrainingPanel({sheetId,disabled,onApplied}:{sheetId:string;disabled:boolean;onApplied:(sheet:Sheet)=>void}){
  // 用户展开时才读取进阶资料；未保存草稿不能用旧版本计算。
  const [open,setOpen]=useState(false);
  return <details className="training-cues" onToggle={event=>setOpen(event.currentTarget.open)}><summary>参考历史，安排下一次</summary>{disabled?<p>请先保存当前草稿，再读取历史安排。</p>:open&&<NextTrainingContent sheetId={sheetId} onApplied={onApplied}/>}</details>;
}
