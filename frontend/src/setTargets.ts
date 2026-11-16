import type { SetTarget, SetupRow } from './types';

export function targetsFor(row: SetupRow): SetTarget[] {
  // 旧预设按统一重量展开，已设置的逐组安排保持独立副本。
  if (row.set_targets?.length) return row.set_targets.map(target => ({ ...target }));
  const count = row.sets && Number.isInteger(row.sets) && row.sets > 0 && row.sets <= 100 ? row.sets : 0;
  return Array.from({ length: count }, () => ({ kind: 'working', weight_kg: row.weight_kg }));
}

export function withWarmups(targets: SetTarget[], count: number, weight: number | null, reps: number | null): SetTarget[] {
  // 替换热身组并重算递减段所属正式组的序号，保留已有正式训练安排。
  const kept = targets.map((target, index) => ({ target, oldIndex: index + 1 })).filter(({ target }) => target.kind !== 'warmup');
  if (!Number.isInteger(count) || count < 0 || kept.length + count > 100) throw new Error('总组数需在 1–100 组内。');
  if (count && (weight == null || !Number.isFinite(weight) || weight < 0 || weight > 1000)) throw new Error('请填写有效的热身重量（0–1000 kg）。');
  const positions = new Map(kept.map(({ oldIndex }, index) => [oldIndex, index + count + 1]));
  return [...Array.from({ length: count }, (): SetTarget => ({ kind: 'warmup', weight_kg: weight, reps })), ...kept.map(({ target }) => ({ ...target, drop_parent: target.drop_parent ? positions.get(target.drop_parent) : null }))];
}

export function withDrops(targets: SetTarget[], parent: number, count: number, decrement = 2.5): SetTarget[] {
  // 为指定正式组重新生成连续递减段；拒绝负重量，不悄悄截断或重复追加。
  const anchor = targets[parent - 1];
  if (!anchor || anchor.kind !== 'working' || anchor.weight_kg == null) throw new Error('请先填写所选正式组的重量。');
  if (!Number.isInteger(count) || count < 0 || !Number.isFinite(decrement) || decrement <= 0) throw new Error('请填写有效的递减组数与每次减重。');
  const kept = targets.map((target, index) => ({ target, oldIndex: index + 1 })).filter(({ target }) => !(target.kind === 'drop' && target.drop_parent === parent));
  if (kept.length + count > 100) throw new Error('总组数不能超过 100 组。');
  if (anchor.weight_kg - count * decrement < 0) throw new Error('递减后重量小于 0 kg，请减少递减组数或每次减重。');
  const result: SetTarget[] = [], positions = new Map<number, number>();
  for (const { target, oldIndex } of kept) {
    positions.set(oldIndex, result.length + 1);
    result.push({ ...target, drop_parent: target.drop_parent ? positions.get(target.drop_parent) : null });
    if (oldIndex === parent) {
      const drop_parent = result.length;
      for (let step = 1; step <= count; step++) result.push({ kind: 'drop', drop_parent, weight_kg: Math.round((anchor.weight_kg! - step * decrement) * 1000) / 1000 });
    }
  }
  return result;
}

export function targetLabel(target: Pick<SetTarget, 'kind' | 'drop_parent'>, index: number): string {
  // 让训练页与历史记录使用同一套组别称呼，递减段注明所属正式组。
  return target.kind === 'drop' ? `第 ${index} 组 · 递减（接第 ${target.drop_parent} 组）` : `第 ${index} 组 · ${target.kind === 'warmup' ? '热身' : '正式'}`;
}
