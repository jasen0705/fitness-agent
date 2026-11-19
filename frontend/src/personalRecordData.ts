export interface FoodPortion {
  name: string; grams: number | null; portion_description: string;
  protein_per_100g: number | null; carbs_per_100g: number | null; fat_per_100g: number | null;
  nutrition_source: string; estimated: boolean;
  food_ref?: {id:string;version:string};
  library_ref?: {id:string;revision:number;servings:number};
  per_serving?: Record<'kcal'|'protein'|'carbs'|'fat',number|null>;
}
interface RecordBase { event_date: string; use_for_planning: boolean }
export interface MealRecord extends RecordBase { kind: 'meal'; meal: 'breakfast'|'lunch'|'dinner'|'snack'|'other'; items: FoodPortion[]; notes: string }
export interface MeasurementRecord extends RecordBase { kind: 'measurement'; metric: keyof typeof measurementLabels; value: number; method: string; estimated: boolean }
export interface BodyStatusRecord extends RecordBase { kind: 'body_status'; category: keyof typeof bodyLabels; content: string; valid_until: string|null; resolved: boolean; source_description: string }
export type PersonalPayload = MealRecord | MeasurementRecord | BodyStatusRecord;
export type RecordKind = PersonalPayload['kind'];
export interface MacroTotal { known_grams: number|null; complete: boolean; known_items: number; total_grams: number|null }
export interface PersonalRecord { id: string; revision: number; record: PersonalPayload; source_text: string; created_at: string; updated_at: string; deleted_at: string|null; totals?: {known_energy_kcal?:number} & Record<'protein'|'carbs'|'fat', MacroTotal> }
export interface PersonalRecordProposal { id: string; status: 'pending'|'confirmed'|'rejected'; record: PersonalPayload; source_quote: string; record_id: string|null; saved_record?: PersonalRecord;source_kind?:'text'|'image'|'audio';source_intake_id?:string }
export interface PersonalRecordData { range: {start_date:string;end_date:string}; total:number; records:PersonalRecord[]; truncated:boolean; nutrition:Record<'protein'|'carbs'|'fat', {known_grams:number|null;recorded_meals_complete:boolean}>; recorded_meals:number }
export const recordLabels = {meal:'饮食', measurement:'身体测量', body_status:'身体状况'};
export const mealLabels = {breakfast:'早餐', lunch:'午餐', dinner:'晚餐', snack:'加餐', other:'其他'};
export const measurementLabels = {weight_kg:'体重 · kg', height_cm:'身高 · cm', waist_cm:'腰围 · cm', chest_cm:'胸围 · cm', hip_cm:'臀围 · cm', arm_cm:'臂围 · cm', thigh_cm:'腿围 · cm', body_fat_percent:'体脂率 · %'};
export const bodyLabels = {history:'既往状况', posture:'体态自述', current_limitation:'当前限制', professional_note:'提供的专业记录'};
export const macroLabels = {protein:'蛋白质', carbs:'碳水', fat:'脂肪'};

export function emptyFood(): FoodPortion {
  // 每次返回独立份量对象，空白不转成零或默认克数。
  return {name:'', grams:null, portion_description:'', protein_per_100g:null, carbs_per_100g:null, fat_per_100g:null, nutrition_source:'', estimated:true};
}

export function blankPersonalRecord(kind: RecordKind, day: string): PersonalPayload {
  // 身体状况默认只保存，用户另行选择是否供建议使用。
  if (kind === 'meal') return {kind, event_date:day, meal:'other', items:[emptyFood()], notes:'', use_for_planning:true};
  if (kind === 'measurement') return {kind, event_date:day, metric:'weight_kg', value:0, method:'', estimated:false, use_for_planning:true};
  return {kind, event_date:day, category:'current_limitation', content:'', valid_until:null, resolved:false, source_description:'', use_for_planning:false};
}

export function recordSummary(record: PersonalPayload): string {
  // 核对与历史共享可读摘要，保留份量描述及未知克数。
  if (record.kind === 'meal') return `${mealLabels[record.meal]} · ${record.items.map(item => `${item.name} ${item.grams == null ? item.portion_description || '份量未填' : `${item.grams} g`}`).join('、')}`;
  if (record.kind === 'measurement') return `${measurementLabels[record.metric]} · ${record.value}${record.estimated ? '（估计）' : ''}`;
  return `${bodyLabels[record.category]} · ${record.content}`;
}
