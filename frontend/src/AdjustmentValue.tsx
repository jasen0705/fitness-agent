import type {SetTarget} from './types';

export function AdjustmentValue({value,field}:{value:unknown;field:string}) {
  // 前后值按训练语义展示，逐组安排折叠查看，避免用原始 JSON 占满手机页面。
  if(field==='set_targets'&&Array.isArray(value)){
    const targets=value as SetTarget[];
    if(!targets.length)return <span>沿用默认参数</span>;
    const kinds={warmup:'热身',working:'正式',drop:'递减'};
    return <details><summary>{targets.length} 组 · {(['warmup','working','drop'] as const).filter(kind=>targets.some(row=>row.kind===kind)).map(kind=>`${kinds[kind]} ${targets.filter(row=>row.kind===kind).length}`).join(' / ')}</summary>{targets.map((row,index)=><p key={index}>第 {index+1} 组 · {kinds[row.kind]} · {row.weight_kg??'待填'} kg × {row.reps??'默认'} 次{row.kind==='drop'?`（接第 ${row.drop_parent} 组）`:''}</p>)}</details>;
  }
  if(Array.isArray(value))return <span>{value.length?value.join(' → '):'无'}</span>;
  return <span>{value==null||value===''?'未设置':String(value)}</span>;
}
