import { useState } from 'react';
import { BookOpen, ChevronRight, CookingPot, Package, Plus, Search, Sparkles, Utensils } from 'lucide-react';
import { api, post, put } from './api';
import { mealLabels } from './personalRecordData';
import { ErrorBox, id, Loading, Modal, SectionHead, useAction, useResource } from './ui';
import './foodLibrary.css';

const nutrientLabels = {kcal:'热量', protein:'蛋白质', carbs:'碳水', fat:'脂肪'};
type Nutrient = keyof typeof nutrientLabels;
type Nutrition = Record<Nutrient, number | null>;
const nutrients = Object.keys(nutrientLabels) as Nutrient[];
const sources = {estimate:'份量估算', label:'包装标签', manual:'手动填写'};
const bases = {per_serving:'每份', per_100g:'每 100 克', per_100ml:'每 100 毫升'};
type Category = 'food' | 'dish';
interface FoodInput {
  name: string; category: Category; serving: string; basis: keyof typeof bases; serving_size: number | null;
  source: keyof typeof sources; nutrition: Nutrition; notes: string;
}
interface Food extends FoodInput {id:string; revision:number; per_serving:Nutrition}
const blank:FoodInput = {name:'', category:'food', serving:'', basis:'per_serving', serving_size:null,
  source:'manual', nutrition:{kcal:null,protein:null,carbs:null,fat:null}, notes:''};
const number = new Intl.NumberFormat('zh-CN',{maximumFractionDigits:2});

function nutrientText(nutrition:Nutrition) {
  // 按已知字段显示每份数据，包装上的零值也要显示。
  return nutrients.filter(key=>nutrition[key]!=null).map(key=>
    `${nutrientLabels[key]} ${number.format(nutrition[key]!)} ${key==='kcal'?'kcal':'g'}`).join(' · ');
}

function FoodEditor({food,onClose,onSaved}:{food?:Food;onClose:()=>void;onSaved:()=>void}) {
  // 保留标签原始基准，由后端统一换算每份数值。
  const [form,setForm]=useState<FoodInput>(()=>food?{
    name:food.name,category:food.category,serving:food.serving,basis:food.basis,serving_size:food.serving_size,
    source:food.source,nutrition:{...food.nutrition},notes:food.notes,
  }:structuredClone(blank));
  const [unit,setUnit]=useState('kcal'), action=useAction();
  const hasValues=nutrients.some(key=>form.nutrition[key]!=null);
  return <Modal title={food?'编辑常用食物':'手动添加'} onClose={()=>{if(!action.busy)onClose();}}>
    <form onSubmit={event=>{event.preventDefault();void action.act(async()=>{
      const body={...form,serving_size:form.basis==='per_serving'?null:form.serving_size};
      if(food)await put(`/nutrition/foods/${food.id}`,{...body,revision:food.revision});
      else await post('/nutrition/foods',body);
      onSaved();
    });}}><fieldset disabled={action.busy} className="personal-form-fields">
      <label>名称<input required maxLength={100} placeholder="例如：二食堂番茄炒蛋套餐" value={form.name} onChange={e=>setForm({...form,name:e.target.value})}/></label>
      <div className="field-grid"><label>分类<select value={form.category} onChange={e=>setForm({...form,category:e.target.value as Category})}><option value="food">常用食品</option><option value="dish">固定餐食</option></select></label>
      <label>数据来源<select value={form.source} onChange={e=>setForm({...form,source:e.target.value as FoodInput['source']})}>{Object.entries(sources).map(([key,label])=><option key={key} value={key}>{label}</option>)}</select></label></div>
      <label>一份是什么<input required maxLength={100} value={form.serving} placeholder="例如：一盒 250 毫升、一勺或一份套餐" onChange={e=>setForm({...form,serving:e.target.value})}/></label>
      <div className="field-grid"><label>营养标示基准<select value={form.basis} onChange={e=>setForm({...form,basis:e.target.value as FoodInput['basis']})}>{Object.entries(bases).map(([key,label])=><option value={key} key={key}>{label}</option>)}</select></label>
      {form.basis!=='per_serving'&&<label>每份{form.basis==='per_100g'?'克数':'毫升数'}<input type="number" required min="0.001" max="10000" step="any" value={form.serving_size??''} onChange={e=>setForm({...form,serving_size:e.target.value===''?null:Number(e.target.value)})}/></label>}</div>
      <div><h3>{bases[form.basis]}营养</h3><p className="fine-print">至少填一项，未知可留空。</p><div className="field-grid">
        {nutrients.map(key=><label key={key}>{nutrientLabels[key]}（{key==='kcal'?unit:'g'}）<input type="number" step="any" min="0" max={key==='kcal'&&unit==='kJ'?41840:10000} value={key==='kcal'&&unit==='kJ'&&form.nutrition.kcal!=null?Number((form.nutrition.kcal*4.184).toFixed(6)):form.nutrition[key]??''} onChange={e=>setForm({...form,nutrition:{...form.nutrition,[key]:e.target.value===''?null:Number(e.target.value)/(key==='kcal'&&unit==='kJ'?4.184:1)}})}/></label>)}
      </div><label>热量单位<select value={unit} onChange={e=>setUnit(e.target.value)}><option value="kcal">千卡 kcal</option><option value="kJ">千焦 kJ</option></select></label></div>
      <label>备注（选填）<input maxLength={500} placeholder="品牌、套餐包含的菜品或估算依据" value={form.notes} onChange={e=>setForm({...form,notes:e.target.value})}/></label>
      {action.feedback}<button className="button primary" disabled={!hasValues||action.busy}>保存到饮食库</button>
    </fieldset></form>
  </Modal>;
}

function LogServing({food,onClose,onSaved}:{food:Food;onClose:()=>void;onSaved:()=>void}) {
  // 与 Agent 共用实际记餐接口，仅提交条目版本和份数。
  const [qty,setQty]=useState('1'), [date,setDate]=useState(()=>new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date()));
  const [meal,setMeal]=useState('lunch'), [requestId]=useState(id), action=useAction();
  return <Modal title={`记一餐 · ${food.name}`} onClose={()=>{if(!action.busy)onClose();}}><form onSubmit={e=>{e.preventDefault();void action.act(async()=>{
    await post('/personal-records',{request_id:requestId,record:{kind:'meal',event_date:date,meal,
      items:[{name:food.name,library_ref:{id:food.id,revision:food.revision,servings:Number(qty)}}]}});
    onSaved();
  });}}><fieldset disabled={action.busy} className="personal-form-fields">
    <p>每份为{food.serving} · {nutrientText(food.per_serving)}</p><div className="field-grid">
    <label>日期<input required type="date" value={date} onChange={e=>setDate(e.target.value)}/></label>
    <label>餐次<select value={meal} onChange={e=>setMeal(e.target.value)}>{Object.entries(mealLabels).map(([key,label])=><option key={key} value={key}>{label}</option>)}</select></label></div>
    <label>吃了几份<input type="number" min="0.001" max="10000" step="any" required value={qty} onChange={e=>setQty(e.target.value)}/></label>
    {action.feedback}<button className="button primary">保存饮食记录</button>
  </fieldset></form></Modal>;
}

export default function FoodLibrary({onImport,onDiary}:{onImport:(prompt:string)=>void;onDiary:()=>void}) {
  // 搜索本人的清单，食物和常吃的一整餐共享份量编辑和记餐入口。
  const resource=useResource(()=>api<{foods:Food[]}>('/nutrition/foods'));
  const [query,setQuery]=useState(''), [category,setCategory]=useState<Category|'all'>('all');
  const [editor,setEditor]=useState<{food?:Food}|null>(null), [logging,setLogging]=useState<Food|null>(null), [notice,setNotice]=useState('');
  const foods=(resource.data?.foods??[]).filter(f=>(category==='all'||category===f.category)&&f.name.normalize('NFKC').toLowerCase().includes(query.trim().normalize('NFKC').toLowerCase()));
  return <div className="food-library"><SectionHead title="饮食库" subtitle="保存常吃的食物和固定餐食，下次按份记录。">
    <button className="button primary" onClick={()=>onImport('帮我把下面的食物存到个人饮食库。每份是：')}><Sparkles size={16}/>Agent 导入</button>
    <button className="button secondary" onClick={()=>setEditor({})}><Plus size={16}/>手动添加</button>
  </SectionHead>
  <div className="food-library-tools"><label className="food-search"><Search size={17}/><input type="search" aria-label="搜索饮食库" placeholder="搜索食物或套餐" value={query} onChange={e=>setQuery(e.target.value)}/></label>
    <button className="text-button" onClick={onDiary}><BookOpen size={16}/>饮食记录 <ChevronRight size={14}/></button></div>
  <div className="segmented food-filters" role="group" aria-label="食物分类">{([['all','全部'],['dish','固定餐食'],['food','常用食品']] as const).map(([key,label])=><button key={key} aria-pressed={category===key} className={category===key?'active':''} onClick={()=>setCategory(key)}>{label}</button>)}</div>
  {notice&&<p role="status">{notice}</p>}{resource.error&&<><ErrorBox error={resource.error}/><button className="text-button" onClick={resource.reload}>重新加载</button></>}
  {!resource.data&&!resource.error&&<Loading/>}
  {resource.data&&(foods.length?<ul className="food-list">{foods.map(food=><li key={food.id}>
    <div className={'food-symbol '+food.category}>{food.category==='dish'?<CookingPot/>:<Package/>}</div>
    <div className="food-details"><button className="food-name" onClick={()=>setEditor({food})}>{food.name}</button><p>{food.serving}{food.serving_size!=null&&` · ${food.serving_size} ${food.basis==='per_100ml'?'ml':'g'}`} · {sources[food.source]}</p><small>{nutrientText(food.per_serving)}</small></div>
    <button className="button secondary small" aria-label={`记录${food.name}`} onClick={()=>setLogging(food)}><Plus size={15}/>记一餐</button>
  </li>)}</ul>:<section className="food-empty"><Utensils size={28}/><h2>{resource.data.foods.length?'没有匹配的食物':'还没有常吃的食物'}</h2><p>{resource.data.foods.length?'试试简称，或切换分类。':'把食堂餐盘照片或包装营养表发给 Agent，也可以手动添加。'}</p></section>)}
  {editor&&<FoodEditor food={editor.food} onClose={()=>setEditor(null)} onSaved={()=>{setEditor(null);resource.reload();setNotice('已保存到饮食库');}}/>}
  {logging&&<LogServing food={logging} onClose={()=>setLogging(null)} onSaved={()=>{setLogging(null);setNotice('已记入饮食记录');}}/>}
  </div>;
}
