export interface BoardFacts {recorded_sets:number;training_days:number;volume_kg_reps:number|null;calculable_sets:number}
export interface BoardGroup {weight_kg:number|null;reps:number|null;duration_seconds:number|null;kind:string;weight_basis:string|null;count:number;drop_stages?:Array<{weight_kg:number|null;reps:number}>}
export interface BoardExercise {key:string;exercise:string;origin:string;session_id:string;recorded_sets:number;groups:BoardGroup[]}
export interface BoardDay {date:string;summary:BoardFacts;exercises:BoardExercise[];scheduled:Array<{id:string;title:string;status:string}>}
export interface BoardMovement {key:string;exercise:string;variant:string|null;equipment:string|null;origin:string;weight_basis:string|null;points:Array<{weight_kg:number|null;recorded_sets:number}>}
export interface BoardData {anchor:string;today:string;weeks:number;start_date:string;end_date:string;trend_end_date:string;summary:BoardFacts;days:BoardDay[];buckets:Array<BoardFacts&{start_date:string}>;movements:BoardMovement[];schedule_has_more:boolean}

export function boardDayKind(day:BoardDay):'training'|'rest'|'cardio'|'unknown' {
  // 只按实际动作或明确安排上色；混合力量与有氧仍是训练日，空白不冒充休息。
  const names=[...day.exercises.map(item=>item.exercise),...day.scheduled.map(item=>item.title)].map(name=>name.trim()).filter(Boolean);
  const rest=/^(休息|休整|恢复日|rest\b)/i,cardio=/^(有氧|跑步|快走|步行|骑行|游泳|cardio\b)/i;
  if(names.length&&names.every(name=>rest.test(name)||cardio.test(name)))return names.some(name=>cardio.test(name))?'cardio':'rest';
  return day.summary.recorded_sets>0||names.length>0?'training':'unknown';
}

export function boardNumber(value:number|null) {
  // 缺失值不补零，保留原始的零重量和小数。
  return value===null?'未记录':new Intl.NumberFormat('zh-CN',{maximumFractionDigits:1}).format(value);
}
export function boardGroup(group:BoardGroup) {
  // 只有数值、组别与重量口径相同的实际组才合并计数。
  const weight=group.weight_kg===null?'重量未记录':`${boardNumber(group.weight_kg)} kg`;
  const result=group.reps===null?`${weight} · 次数未记录`:`${weight} × ${group.reps} 次`;
  if(group.drop_stages?.length){
    const stages=group.drop_stages.map(stage=>`${stage.weight_kg===null?'重量未记录':boardNumber(stage.weight_kg)+' kg'} × ${stage.reps} 次`);
    return `${[result,...stages].join(' → ')}（${group.count} 组递减组）`;
  }
  return `${result}${group.duration_seconds===null?'':` · ${group.duration_seconds} 秒`}（${group.count} 组${group.kind==='warmup'?' · 热身':''}）`;
}
export function movementLabel(row:BoardMovement) {
  // 相同名称的不同来源、器械和重量口径保持可区分。
  const basis:Record<string,string>={unknown:'口径未注明',per_hand:'单手',per_side:'单侧',total:'总重量',added_load:'额外负重'};
  return [row.exercise,row.variant,row.equipment,row.origin==='external'?'导入':'本地',basis[row.weight_basis||'unknown']||row.weight_basis].filter(Boolean).join(' · ');
}
export function chartGeometry(values:Array<number|null>) {
  // 空白周断开折线，不连接成连续进步，也不把未知重量画成零。
  const max=Math.max(1,...values.filter((value):value is number=>value!==null));
  const points=values.map((value,index)=>value===null?null:{x:42+index*650/Math.max(1,values.length-1),y:174-value/max*135,value});
  let drawing=false;
  const path=points.map(point=>{if(!point){drawing=false;return '';}const part=`${drawing?'L':'M'}${point.x},${point.y}`;drawing=true;return part;}).join(' ');
  return {points,path,max};
}
