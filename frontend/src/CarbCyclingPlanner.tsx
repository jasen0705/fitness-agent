import {useState} from 'react';
import {post} from './api';
import {dayLabels} from './nutrition';
import type {CarbCycleCalculation,CarbCycleDay,CarbCycleResult,MacroTarget,NutritionProposal} from './nutrition';
import {id,Modal,useAction} from './ui';

const types:CarbCycleDay[]=['low','medium','high'];
const numberText=(value:number)=>value.toLocaleString('zh-CN',{maximumFractionDigits:2});

function cycleEnd(start:string,length:number){
  // 按日历天推进，跨月和夏令时都不改变周期天数。
  const date=new Date(start+'T00:00:00Z');
  if(Number.isNaN(date.getTime()))return '';
  date.setUTCDate(date.getUTCDate()+length-1);
  return date.toISOString().slice(0,10);
}

export default function CarbCyclingPlanner({day,currentTarget,onClose,onSaved}:{day:string;currentTarget?:MacroTarget|null;onClose:()=>void;onSaved:()=>void}){
  // 计算只形成预览，保存沿用现有候选采用接口；改输入后旧预览立即失效。
  const [title,setTitle]=useState('我的碳循环'),[start,setStart]=useState(day),[customEnd,setCustomEnd]=useState<string|null>(null);
  const [calories,setCalories]=useState(''),[protein,setProtein]=useState(''),[fat,setFat]=useState('');
  const [cycle,setCycle]=useState<CarbCycleDay[]>(['high','medium','low','high','medium','medium','low']);
  const end=customEnd??cycleEnd(start,cycle.length);
  const [weights,setWeights]=useState({low:'0.75',medium:'1',high:'1.25'}),[notes,setNotes]=useState('');
  const [preview,setPreview]=useState<{result:CarbCycleResult;proposal:NutritionProposal}|null>(null),action=useAction();
  function change(update:()=>void){
    // 展示和保存始终对应当前输入，不能把编辑前的克数作为新安排提交。
    setPreview(null);update();
  }
  return <Modal title="碳循环" wide onClose={onClose}><form className="nutrition-editor carb-cycling-editor" onSubmit={event=>{event.preventDefault();void action.act(async()=>{
    if(![calories,protein,fat,...Object.values(weights)].every(value=>value.trim()&&Number.isFinite(Number(value))))throw new Error('请填写平均热量、蛋白质、脂肪和三个日型权重。');
    if(!(Number(weights.low)<Number(weights.medium)&&Number(weights.medium)<Number(weights.high)))throw new Error('低、中、高碳水分配权重需要依次增加。');
    if(Number(calories)<=4*Number(protein)+9*Number(fat))throw new Error('平均热量需大于蛋白质和脂肪折算热量，才能分配碳水。');
    setPreview(null);
    const input:CarbCycleCalculation={title,start_date:start,end_date:end,average_kcal:Number(calories),protein_grams:Number(protein),fat_grams:Number(fat),cycle,
      carb_weights:{low:Number(weights.low),medium:Number(weights.medium),high:Number(weights.high)},training_notes:notes};
    const result=await post<CarbCycleResult>('/nutrition/carb-cycling/calculate',input);
    const proposal=await post<NutritionProposal>('/nutrition/proposals',{request_id:id(),plan:result.plan,reason:'本人设置碳循环'});
    setPreview({result,proposal});
  });}}>
    <p className="muted carb-cycling-intro">把碳水分配到更需要的日子。每日蛋白质和脂肪固定，按你设定的平均热量安排整个周期。</p>
    <fieldset disabled={action.busy} className="carb-cycling-fields">
      <label><span>安排名称</span><input required maxLength={100} value={title} onChange={e=>change(()=>setTitle(e.target.value))}/></label>
      <div className="field-grid"><label><span>开始日期</span><input type="date" required value={start} onChange={e=>change(()=>setStart(e.target.value))}/></label><label><span>结束日期</span><input type="date" required min={start} value={end} onChange={e=>change(()=>setCustomEnd(e.target.value||null))}/></label></div>
      <div className="nutrition-target-inputs">
        <label><span>平均每日热量 · kcal</span><input required type="number" inputMode="decimal" min="0.01" max="20000" step="any" value={calories} onChange={e=>change(()=>setCalories(e.target.value))} placeholder="填写你的热量目标"/></label>
        <label><span>每日蛋白质 · g</span><input required type="number" inputMode="decimal" min="0" max="1000" step="any" value={protein} onChange={e=>change(()=>setProtein(e.target.value))}/></label>
        <label><span>每日脂肪 · g</span><input required type="number" inputMode="decimal" min="0" max="1000" step="any" value={fat} onChange={e=>change(()=>setFat(e.target.value))}/></label>
      </div>
      {currentTarget&&<button type="button" className="text-button" onClick={()=>change(()=>{
        setCalories(String(currentTarget.macro_energy_kcal??4*currentTarget.protein+4*currentTarget.carbs+9*currentTarget.fat));setProtein(String(currentTarget.protein));setFat(String(currentTarget.fat));
      })}>沿用当前目标作为平均值</button>}
      <fieldset><legend>{cycle.length} 天循环 · 从开始日期起重复</legend><div className="carb-cycling-days">{cycle.map((kind,index)=>{
        const date=new Date(`${start}T00:00:00Z`);date.setUTCDate(date.getUTCDate()+index);
        return <label key={index} data-day-type={kind}><span>{Number.isNaN(date.getTime())?`第 ${index+1} 天`:new Intl.DateTimeFormat('zh-CN',{month:'numeric',day:'numeric',weekday:'short',timeZone:'UTC'}).format(date)}</span>
          <select aria-label={`第${index+1}天日型`} value={kind} onChange={e=>change(()=>setCycle(previous=>previous.map((value,n)=>n===index?e.target.value as CarbCycleDay:value)))}>{types.map(type=><option key={type} value={type}>{dayLabels[type]}</option>)}</select></label>;
      })}</div><div className="adjustment-actions">
        <button type="button" className="text-button" disabled={cycle.length>=28} onClick={()=>change(()=>setCycle(previous=>[...previous,'medium']))}>增加一天</button>
        <button type="button" className="text-button" disabled={cycle.length<=1} onClick={()=>change(()=>setCycle(previous=>previous.slice(0,-1)))}>移除末天</button>
      </div><p className="fine-print">当前 {cycle.filter(kind=>kind==='high').length} 高、{cycle.filter(kind=>kind==='medium').length} 中、{cycle.filter(kind=>kind==='low').length} 低。起始日型为示例，请按自己的训练与休息安排修改。</p></fieldset>
      <details className="carb-cycling-options"><summary>调整碳水分配权重</summary><div className="nutrition-target-inputs">{types.map(kind=><label key={kind}><span>{dayLabels[kind]}权重</span><input aria-label={`${dayLabels[kind]}权重`} required type="number" inputMode="decimal" min="0.01" max="10" step="any" value={weights[kind]} onChange={e=>change(()=>setWeights(previous=>({...previous,[kind]:e.target.value})))}/></label>)}</div><p className="fine-print">默认 0.75 / 1 / 1.25 是可修改的分配示例，低、中、高需依次增加。系统按实际天数归一化，不会因高碳日更多就自动增加总热量。</p></details>
      <label><span>训练对应 / 备注</span><textarea maxLength={400} rows={2} value={notes} onChange={e=>change(()=>setNotes(e.target.value))} placeholder="例如：高碳日对应本周训练量较大的两天"/></label>
    </fieldset>
    {preview&&<section className="carb-cycling-preview" aria-label="碳循环预览" aria-live="polite">
      <div className="inline-heading"><h3>你的碳循环安排</h3><span className="tag quiet">预览 · 尚未保存</span></div>
      <div className="carb-cycling-summary"><p><strong>{numberText(preview.result.summary.average_kcal)}</strong><span>平均 kcal / 日</span></p><p><strong>{numberText(preview.result.summary.total_kcal)}</strong><span>{preview.result.summary.days} 天总 kcal</span></p><p><strong>{numberText(preview.result.summary.total_carbs_grams)} g</strong><span>碳水总量</span></p></div>
      <div className="carb-cycling-table"><table><caption>{start} 至 {end} · 每日目标（g）</caption><thead><tr><th scope="col">日期</th><th scope="col">日型</th><th scope="col">碳水</th><th scope="col">蛋白质</th><th scope="col">脂肪</th><th scope="col">热量 kcal</th></tr></thead><tbody>{preview.result.days.map(row=><tr key={row.date}><th scope="row">{row.date.slice(5)}</th><td><span className="carb-day-label" data-day-type={row.day_type}>{dayLabels[row.day_type]}</span></td><td>{numberText(row.target.carbs)}</td><td>{numberText(row.target.protein)}</td><td>{numberText(row.target.fat)}</td><td>{numberText(row.target.macro_energy_kcal!)}</td></tr>)}</tbody></table></div>
      <p className="fine-print">蛋白质与脂肪每日固定；碳水保留两位小数，所选时段热量舍入差 {numberText(preview.result.summary.rounding_difference_kcal)} kcal。{preview.proposal.preview.replaces_days>0&&`保存将替换 ${preview.proposal.preview.replaces_days} 天的现有目标。`}实际餐记录不变。</p>
    </section>}
    <details className="carb-cycling-evidence"><summary>研究依据与使用说明</summary><p>高低碳是相对本周期的分配。可以把较多碳水留给需求较大的训练日，普通训练和休息日相应减少；具体热量与克数由你设定。</p><p>目前研究不能证明这种日型或权重是最佳方案，也不能承诺比同热量的固定饮食更减脂。</p><ul><li><a href="https://pubmed.ncbi.nlm.nih.gov/35215506/" target="_blank" rel="noreferrer">2022 · 碳水摄入与力量训练表现综述</a></li><li><a href="https://pubmed.ncbi.nlm.nih.gov/33587549/" target="_blank" rel="noreferrer">2021 · ICECAP 间歇与持续能量限制试验</a></li><li><a href="https://pubmed.ncbi.nlm.nih.gov/34001184/" target="_blank" rel="noreferrer">2021 · 耐力运动碳水周期化荟萃分析</a></li></ul></details>
    {action.feedback}<div className="adjustment-actions"><button type="submit" className="button secondary" disabled={action.busy}>{action.busy?'处理中…':preview?'重新生成预览':'生成预览'}</button>{preview&&<button type="button" className="button primary" disabled={action.busy} onClick={()=>void action.act(async()=>{
      await post(`/nutrition/proposals/${encodeURIComponent(preview.proposal.id)}/confirm`,{plan:preview.result.plan});onSaved();
    })}>保存到饮食日历</button>}<button type="button" className="text-button" disabled={action.busy} onClick={onClose}>返回</button></div>
  </form></Modal>;
}
