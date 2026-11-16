import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import ts from 'typescript';

// 测试实际使用的生成算法，不依赖浏览器或业务数据库。
const source = readFileSync(new URL('../src/setTargets.ts', import.meta.url), 'utf8');
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2022 } });
const { targetsFor, withWarmups, withDrops } = await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`);
const base = targetsFor({ sets: 2, weight_kg: 20 });
assert.deepEqual(targetsFor({ sets: 100000000, weight_kg: 20 }), []);
assert.deepEqual(targetsFor({ sets: 1.5, weight_kg: 20 }), []);
const drops = withDrops(base, 2, 2);
assert.deepEqual(drops.map(t => t.weight_kg), [20, 20, 17.5, 15]);
assert.deepEqual(drops.slice(2).map(t => t.drop_parent), [2, 2]);
assert.deepEqual(withDrops(drops, 2, 2), drops); // 重复生成不会追加重复段。
const warmed = withWarmups(drops, 2, 10, 15);
assert.deepEqual(warmed.map(t => t.kind), ['warmup', 'warmup', 'working', 'working', 'drop', 'drop']);
assert.equal(warmed[4].drop_parent, 4);
const twoChains = withDrops(warmed, 3, 1);
assert.equal(twoChains[3].drop_parent, 3);
assert.equal(twoChains[5].drop_parent, 5);
assert.deepEqual(withDrops(drops, 2, 0), base.map(t => ({ ...t, drop_parent: null })));
assert.deepEqual(withWarmups(warmed, 0, null, null), drops);
assert.throws(() => withDrops(base, 2, 9), /小于 0/);
assert.throws(() => withDrops(base, 2, 2, 0), /有效/);
assert.throws(() => withDrops(base, 2, 1.5), /有效/);
assert.throws(() => withDrops([{ kind: 'working', weight_kg: null }], 1, 1), /填写/);
assert.throws(() => withWarmups(base, 99, 10, 15), /100/);
assert.deepEqual(base, [{ kind: 'working', weight_kg: 20 }, { kind: 'working', weight_kg: 20 }]);
console.log('逐组预设算法：默认减重、重复生成、热身重排、多递减链、移除、边界与原数据保护通过。');
