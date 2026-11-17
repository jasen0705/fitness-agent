import {useState} from 'react';
import {ArrowUpRight,Plus,Utensils} from 'lucide-react';
import {api} from './api';
import {RecordForm} from './PersonalRecords';
import {macroLabels,mealLabels} from './personalRecordData';
import type {MealRecord,PersonalRecord,PersonalRecordData} from './personalRecordData';
import {boardNumber} from './training-board-data';
import {ErrorBox,Loading,useResource} from './ui';

export default function BoardMeals({day,refreshKey,onChanged,onAllRecords}:{day:string;refreshKey:number;onChanged:()=>void;onAllRecords:()=>void}) {
  // 实际饮食独立于计划读取；新增与更正复用原表单，保存成功后再更新看板。
  const [editor,setEditor]=useState<{initial?:PersonalRecord}|null>(null);
  const params=new URLSearchParams({start_date:day,end_date:day,kind:'meal',limit:'200'}).toString();
  const resource=useResource<PersonalRecordData>(()=>api(`/personal-records?${params}`),`${params}:${refreshKey}`);
  const data=resource.data?.range.start_date===day&&resource.data.range.end_date===day?resource.data:null;
  const meals=data?.records.filter((row):row is PersonalRecord&{record:MealRecord}=>row.record.kind==='meal'&&!row.deleted_at)||[];
  function saved() {
    // 只在真实写入回执后清掉旧明细，同时刷新饮食目标中的已知摄入。
    setEditor(null);resource.setData(null);resource.reload();onChanged();
  }
  return <section className="tb-meals tb-panel" id="training-board-meals" aria-label="当天饮食记录">
    <header className="tb-panel-head"><div><p className="tb-eyebrow">FOOD JOURNAL / 吃过什么</p><h2>饮食记录 <time>{day}</time></h2></div><button className="tb-link" onClick={()=>setEditor({})}><Plus size={15}/>记一餐</button></header>
    <ErrorBox error={resource.error}/>{resource.error&&<button className="tb-link" onClick={resource.reload}>重新加载饮食记录</button>}
    {!data&&!resource.error&&<Loading/>}
    {data&&(!meals.length?<div className="tb-meals-empty"><Utensils size={24}/><div><h3>这天还没有饮食记录</h3><p>把吃过的食物告诉 Agent，或在这里记一餐。</p></div><button className="tb-link" onClick={()=>setEditor({})}>记下第一餐<ArrowUpRight size={14}/></button></div>:<>
      <div className="tb-meal-groups">{Object.entries(mealLabels).map(([kind,label])=>{
        const rows=meals.filter(row=>row.record.meal===kind);
        if(kind==='other'&&!rows.length)return null;
        return <section className="tb-meal-group" key={kind} aria-label={label}><h3>{label}</h3>{rows.length?rows.map(row=><div className="tb-meal-entry" key={row.id}>
          <ul>{row.record.items.map((food,index)=><li key={index}><span>{food.name}{food.estimated&&<small className="tb-food-estimate">估计</small>}</span><span>{food.grams===null?food.portion_description||'份量未记录':`${boardNumber(food.grams)} g`}</span></li>)}</ul>
          {row.record.notes&&<p className="tb-meal-note">{row.record.notes}</p>}
          <button className="tb-link" aria-label={`更正${label}：${row.record.items.map(food=>food.name).join('、')}`} onClick={()=>setEditor({initial:row})}>更正记录</button>
        </div>):<p className="tb-meal-missing">暂无记录</p>}</section>;
      })}</div>
      <div className="tb-meals-totals"><span>已保存 {data.total} 条 · 已知营养小计</span><div>{Object.entries(macroLabels).map(([key,label])=>{
        const total=data.nutrition[key as keyof typeof macroLabels];
        return <span key={key}>{label} <b>{boardNumber(total.known_grams)}</b>{total.known_grams!==null&&' g'}</span>;
      })}</div>{Object.values(data.nutrition).some(total=>!total.recorded_meals_complete)&&<small>部分份量或成分未记录，小计仅包含已知数据。</small>}</div>
    </>)}
    {data?.truncated&&<p className="tb-meal-note">已展示最近 200 条，营养小计覆盖当天全部记录；其余明细可到全部记录中查看。</p>}
    <footer className="tb-panel-footer"><span>随所选日期查看</span><button onClick={onAllRecords}>全部记录<ArrowUpRight size={14}/></button></footer>
    {editor&&<RecordForm initial={editor.initial} kind="meal" day={day} onClose={()=>setEditor(null)} onSaved={saved}/>}
  </section>;
}
