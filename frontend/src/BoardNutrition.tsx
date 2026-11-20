import {ArrowUpRight,Flame,Settings2,Utensils} from 'lucide-react';
import {boardNumber} from './training-board-data';
import {dayLabels,nutrientLabels,remainingLabel} from './nutrition';
import type {Macro,NutritionDay,NutritionPlan,NutritionState} from './nutrition';

export function targetEnergy(day?:NutritionDay) {
  // 只折算已设定的目标，不把未记录的实际摄入补成零。
  return day?.target ? day.target.macro_energy_kcal ?? day.target.protein*4+day.target.carbs*4+day.target.fat*9 : null;
}

export function dietDayLabel(day?:NutritionDay) {
  // 已取消的日历不继续显示成有效碳循环目标。
  return day?.calendar?.status==='active'&&day.target?dayLabels[day.calendar.day_type]:'未设目标';
}

export function BoardDietSchedule({period,data,day,onSelect,onEdit}:{period:'week'|'month';data:NutritionState;day:string;onSelect:(day:string)=>void;onEdit:()=>void}) {
  // 按当前日历范围展示饮食目标，点击日期与训练详情联动。
  return <section className="tb-diet-week tb-panel" data-period={period}><header className="tb-panel-head"><div><p className="tb-eyebrow">FUEL PLANNER</p><h2>{period==='month'?'本月饮食安排':'一周饮食安排'}</h2></div><button className="tb-link" onClick={onEdit}>调整计划<ArrowUpRight size={14}/></button></header><div className="tb-diet-table-wrap"><table><caption className="sr-only">每日饮食目标，点击日期查看当天</caption><thead><tr><th>日期</th><th>日型</th><th>热量 <small>kcal</small></th><th>蛋白质 <small>g</small></th><th>碳水 <small>g</small></th><th>脂肪 <small>g</small></th><th>已记</th></tr></thead><tbody>{data.days.map(item=><tr key={item.date} data-selected={item.date===day}><th scope="row"><button aria-label={`查看 ${item.date} 的饮食`} onClick={()=>onSelect(item.date)}>{item.date.slice(5)}</button></th><td><span className="tb-diet-tag" data-kind={item.calendar?.status==='active'?item.calendar.day_type:'none'}>{dietDayLabel(item)}</span></td><td>{targetEnergy(item)===null?'—':boardNumber(targetEnergy(item))}</td><td>{item.target?boardNumber(item.target.protein):'—'}</td><td>{item.target?boardNumber(item.target.carbs):'—'}</td><td>{item.target?boardNumber(item.target.fat):'—'}</td><td>{item.recorded_meals} 餐</td></tr>)}</tbody></table></div></section>;
}

export default function BoardNutrition({day,plan,onEdit,onRecords}:{day?:NutritionDay;plan?:NutritionPlan;onEdit:()=>void;onRecords:()=>void}) {
  // 看板共用原饮食接口的目标和已知摄入；只有服务端给出全天差额时才展示差额。
  const energy=targetEnergy(day),kind=day?.calendar?.status==='active'?day.calendar.day_type:'none';
  return <section className="tb-nutrition tb-panel" aria-label="当天饮食计划">
    <header className="tb-panel-head"><div><p className="tb-eyebrow">NUTRITION / 每日补给</p><h2>饮食计划 <span className="tb-diet-tag" data-kind={kind}>{dietDayLabel(day)}</span></h2></div><Utensils size={20}/></header>
    {day?.target?<>
      <div className="tb-energy"><div><span>目标热量</span><strong>{boardNumber(energy)}<small>kcal</small></strong></div><Flame size={34} strokeWidth={1.3}/></div>
      <p className="tb-plan-name">{plan?.title||'当天饮食目标'}{plan&&plan.cycle.length>1&&day.calendar?.cycle_offset!=null&&
        <small> · 周期第 {day.calendar.cycle_offset+1} / {plan.cycle.length} 天</small>}</p>
      <div className="tb-macros">{(['protein','carbs','fat'] as Macro[]).map(macro=>{
        const actual=day.actual[macro],target=day.target![macro],known=actual.known_grams;
        return <div className="tb-macro" key={macro} data-macro={macro}>
          <div><span><i/>{nutrientLabels[macro]}</span><span><b>{boardNumber(known)}</b> / {boardNumber(target)} g</span></div>
          <div className="tb-macro-track" aria-hidden="true"><i style={{width:`${known===null||target<=0?0:Math.min(100,Math.max(0,known/target*100))}%`}}/></div>
          <small>{actual.remaining_grams===null?'已知摄入 / 当天目标':remainingLabel(actual.remaining_grams)}</small>
        </div>;
      })}</div>
      <p className="tb-diet-status">已记录 {day.recorded_meals} 餐{day.contains_estimates?' · 含估计值':''} · {day.review_stale?'记录有更新，请在饮食记录中重新确认完整性':day.all_intake_recorded?'全天已记全':'全天尚未记全'}</p>
      {plan?.training_notes&&<p className="tb-diet-note">{plan.training_notes}</p>}
    </>:<div className="tb-diet-empty"><div className="tb-plate"><Utensils size={30} strokeWidth={1.2}/></div><h3>让饮食跟上训练节奏</h3><p>设定每日目标，或把高、中、低碳日安排进这一周。</p><button className="tb-primary" onClick={onEdit}>设置饮食计划<ArrowUpRight size={15}/></button>{!!day?.recorded_meals&&<small>这天已记录 {day.recorded_meals} 餐，尚未设置目标。</small>}</div>}
    <footer className="tb-panel-footer"><button onClick={onEdit}><Settings2 size={14}/>目标与碳循环</button><button onClick={onRecords}>饮食记录<ArrowUpRight size={14}/></button></footer>
  </section>;
}
