export type NutritionDayType='regular'|'low'|'medium'|'high';
export type Macro='protein'|'carbs'|'fat';
export interface MacroTarget {protein:number;carbs:number;fat:number;macro_energy_kcal?:number}
export interface NutritionPlan {title:string;start_date:string;end_date:string;cycle:NutritionDayType[];targets:Partial<Record<NutritionDayType,MacroTarget>>;training_notes:string}
export interface NutritionProposal {id:string;status:'pending'|'confirmed'|'rejected'|'superseded';based_on?:string;replaced_by?:string;plan:NutritionPlan;adopted_plan?:NutritionPlan;origin:string;reason:string;source_quote:string;adoption_ready?:boolean;saved_plan_id?:string|null;preview:{total_days:number;replaces_days:number;days:{date:string;day_type:NutritionDayType;target:MacroTarget}[]}}
export interface NutritionDay {date:string;calendar:{revision:number;plan_id:string;day_type:NutritionDayType;status:string;cycle_offset?:number}|null;target:MacroTarget|null;recorded_meals:number;contains_estimates:boolean;all_intake_recorded:boolean;review_stale:boolean;meals_version:string;review_revision:number;actual:Record<Macro,{known_grams:number|null;total_grams:number|null;remaining_grams:number|null;complete:boolean;recorded_meals_complete:boolean}>}
export interface NutritionState {range:{start_date:string;end_date:string};days:NutritionDay[];plans:{id:string;plan:NutritionPlan}[];summary:{target_days:number};context_version:string}
export type MacroDraft=Record<Macro,string>;
export type CarbCycleDay=Exclude<NutritionDayType,'regular'>;
export interface CarbCycleCalculation {title:string;start_date:string;end_date:string;average_kcal:number;protein_grams:number;fat_grams:number;cycle:CarbCycleDay[];carb_weights:Record<CarbCycleDay,number>;training_notes:string}
export interface CarbCycleResult {plan:NutritionPlan;days:{date:string;day_type:CarbCycleDay;target:MacroTarget}[];summary:{days:number;day_counts:Record<CarbCycleDay,number>;target_average_kcal:number;average_kcal:number;total_kcal:number;rounding_difference_kcal:number;total_carbs_grams:number};notice:string}
export const dayLabels:Record<NutritionDayType,string>={regular:'固定目标',low:'低碳日',medium:'中碳日',high:'高碳日'};
export const nutrientLabels:Record<Macro,string>={protein:'蛋白质',carbs:'碳水',fat:'脂肪'};

export function planFromDraft(title:string,start:string,end:string,cycle:NutritionDayType[],drafts:Partial<Record<NutritionDayType,MacroDraft>>,trainingNotes:string):NutritionPlan{
  // 空白不能经 Number('') 变成零；只保留填全的备用日型，服务端继续做权威校验。
  const targets:Partial<Record<NutritionDayType,MacroTarget>>={};
  for(const [type,values] of Object.entries(drafts)){
    const keys=Object.keys(nutrientLabels) as Macro[];
    const complete=keys.every(key=>values[key].trim()&&Number.isFinite(Number(values[key]))&&Number(values[key])>=0);
    if(!cycle.includes(type as NutritionDayType)&&!complete)continue;
    if(!complete)throw new Error('请填写已使用日型的全部宏量克数，未知不要填零。');
    targets[type as NutritionDayType]={protein:Number(values.protein),carbs:Number(values.carbs),fat:Number(values.fat)};
  }
  if(!title.trim()||!start||!end||start>end||!cycle.length||cycle.some(type=>!targets[type]))throw new Error('请填写名称、有效日期和完整周期。');
  return{title:title.trim(),start_date:start,end_date:end,cycle,targets,training_notes:trainingNotes};
}

export function remainingLabel(value:number|null):string{
  // 负差额是超过目标，不能夹成零，也不是继续摄入的指令。
  if(value==null)return'记录未全，暂不计算全天差额';
  return value<0?`超过目标 ${Math.abs(value).toFixed(1)} g`:`距目标 ${value.toFixed(1)} g`;
}
