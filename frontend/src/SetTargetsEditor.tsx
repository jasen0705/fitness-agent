import { useState } from 'react';
import type { SetTarget, SetupRow } from './types';
import { ErrorBox } from './ui';
import { targetLabel, targetsFor, withDrops, withWarmups } from './setTargets';

export default function SetTargetsEditor({ row, name, disabled, onChange }: { row: SetupRow; name: string; disabled: boolean; onChange: (patch: Partial<SetupRow>) => void }) {
  // 将热身与递减配置收进折叠面板，生成后可逐组微调且只影响本次训练。
  const [warmCount, setWarmCount] = useState(1), [warmWeight, setWarmWeight] = useState<number | null>(null), [warmReps, setWarmReps] = useState<number | null>(null);
  const [dropCount, setDropCount] = useState(2), [decrement, setDecrement] = useState(2.5), [parent, setParent] = useState<number | null>(null), [error, setError] = useState('');
  const targets = targetsFor(row), working = targets.map((target, index) => ({ ...target, index: index + 1 })).filter(target => target.kind === 'working');
  const selected = working.some(target => target.index === parent) ? parent! : working.at(-1)?.index || 0;
  const apply = (make: () => SetTarget[]) => {
    // 生成前校验边界，失败时保留用户已有的完整安排。
    setError('');
    try {
      if (!working.length) throw new Error('请先填写正式组数。');
      const next = make();
      onChange({ set_targets: next, sets: next.length });
      const ordinal = working.findIndex(target => target.index === selected);
      setParent(next.map((target, index) => ({ kind: target.kind, index: index + 1 })).filter(target => target.kind === 'working')[ordinal]?.index ?? null);
    } catch (cause) { setError(cause instanceof Error ? cause.message : '无法生成逐组安排'); }
  };
  const change = (index: number, patch: Partial<SetTarget>) => {
    // 单组重量与次数单独编辑；服务端在开始训练时检查递减顺序。
    onChange({ set_targets: targets.map((target, i) => i === index ? { ...target, ...patch } : target), sets: targets.length });
  };
  const numeric = (value: string) => {
    // 空白保持未设定，不把空输入误变成零重量。
    return value === '' ? null : Number(value);
  };
  return <details className="training-cues group-presets"><summary>热身与递减组{row.set_targets?.length ? ` · 共 ${targets.length} 组` : ' · 按需设置'}</summary>
    <p className="fine-print">先设正式重量和组数，再添加热身或递减段。递减组数指正式组之后追加的段数；每段分别勾选记录。</p>
    <fieldset disabled={disabled}><legend>热身组</legend><div className="field-grid">
      <label><span>热身组数</span><input aria-label={`${name}热身组数`} type="number" min="0" max="99" value={warmCount} onChange={e => setWarmCount(Number(e.target.value))}/></label>
      <label><span>热身重量 kg</span><input aria-label={`${name}热身重量`} type="number" min="0" max="1000" step="0.25" value={warmWeight ?? ''} onChange={e => setWarmWeight(numeric(e.target.value))}/></label>
      <label><span>热身次数（留空沿用默认）</span><input aria-label={`${name}热身次数`} type="number" min="1" max="10000" value={warmReps ?? ''} placeholder="训练中填写" onChange={e => setWarmReps(numeric(e.target.value))}/></label>
    </div><button className="button secondary small" type="button" onClick={() => apply(() => withWarmups(targets, warmCount, warmWeight, warmReps))}>设置热身组</button></fieldset>
    <fieldset disabled={disabled}><legend>递减组</legend><label><span>接在哪个正式组后</span><select aria-label={`${name}递减所属正式组`} value={selected} onChange={e => setParent(Number(e.target.value))}>{working.map(target => <option key={target.index} value={target.index}>第 {target.index} 组 · {target.weight_kg ?? '未设'} kg</option>)}</select></label>
      <div className="field-grid"><label><span>追加递减组数</span><input aria-label={`${name}递减组数`} type="number" min="0" max="99" value={dropCount} onChange={e => setDropCount(Number(e.target.value))}/></label><label><span>每次减重 kg</span><input aria-label={`${name}每次减重`} type="number" min="0.001" max="1000" step="0.25" value={decrement} onChange={e => setDecrement(Number(e.target.value))}/></label></div>
      <button className="button secondary small" type="button" onClick={() => apply(() => withDrops(targets, selected, dropCount, decrement))}>一键设置递减组</button><p className="fine-print">再次设置会替换该正式组的递减段；组数设为 0 可移除。</p></fieldset>
    <ErrorBox error={error}/>{!!row.set_targets?.length && <><div className="target-preview">{targets.map((target, index) => <div className="target-preset" key={index}><span>{targetLabel(target, index + 1)}</span><label><span>重量 kg · {{planned:"原计划",last_actual:"上次实际",user:"本人填写",suggested:"AI 建议已采用",missing:"待填写"}[target.sources?.weight_kg||"user"]}</span><input aria-label={`${name}第${index + 1}组重量`} type="number" min="0" max="1000" step="0.25" disabled={disabled} value={target.weight_kg ?? ''} onChange={e => change(index, { weight_kg: numeric(e.target.value) })}/></label><label><span>次数（留空沿用默认）</span><input aria-label={`${name}第${index + 1}组次数`} type="number" min="1" max="10000" disabled={disabled} value={target.reps ?? ''} placeholder={target.kind === 'warmup' ? '准备时填写' : row.reps == null ? '准备时填写' : String(row.reps)} onChange={e => change(index, { reps: numeric(e.target.value) })}/></label></div>)}</div><button type="button" className="text-button" disabled={disabled} onClick={() => { onChange({ set_targets: [], sets: working.length }); setError(''); }}>清除逐组安排，恢复统一正式重量</button></>}
  </details>;
}
