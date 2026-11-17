import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import { webcrypto } from 'node:crypto';
import ts from 'typescript';

// 执行正式身份切换；草稿按身份保存，换身份不展示旧草稿，内存通过刷新退出。
const module = { exports: {} }, store = {
  'fitness-agent-access-token': 'new-user-token', 'fitness-current-chat': 'old-thread',
  'fitness-compose:legacy': '私人草稿', 'fitness-compose:old-session': '另一条草稿', 'other-setting': 'keep',
};
let reloads = 0;
Object.defineProperty(store, 'removeItem', { value(key) { delete store[key]; } });
Object.defineProperty(store, 'getItem', { value(key) { return store[key] ?? null; } });
Object.defineProperty(store, 'setItem', { value(key, value) { store[key] = value; } });
const source = readFileSync(new URL('../src/api.ts', import.meta.url), 'utf8');
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } });
vm.runInNewContext(outputText, { exports: module.exports, sessionStorage: store, crypto: webcrypto, TextEncoder,
  window: { location: { reload() { reloads++; } } } });
await module.exports.enterWorkspace();
assert.equal(reloads, 1);
assert.equal(store['fitness-current-chat'], undefined);
assert.equal(store['fitness-agent-access-token'], 'new-user-token');
const first = module.exports.draftKey('legacy');
assert.notEqual(first, 'fitness-compose:legacy');
assert.equal(store[first], undefined);
store[first] = '新身份的草稿';
store['fitness-agent-access-token'] = 'second-user-token';
await module.exports.selectWorkspace();
const second = module.exports.draftKey('legacy');
assert.notEqual(first, second);
assert.equal(store[second], undefined);
store['fitness-agent-access-token'] = 'new-user-token';
await module.exports.selectWorkspace();
assert.equal(module.exports.draftKey('legacy'), first);
assert.equal(store[first], '新身份的草稿');
assert.equal(store['fitness-compose:legacy'], '私人草稿');
assert.equal(store['other-setting'], 'keep');
assert.ok(!first.includes('new-user-token'));
store['fitness-agent-access-token']='';
const cookieIdentity='a'.repeat(64);
await module.exports.selectWorkspace(cookieIdentity);
assert.equal(store['fitness-agent-workspace'],cookieIdentity);
assert.equal(store[first],'新身份的草稿');
assert.notEqual(module.exports.draftKey('legacy'),first);
const conversation = readFileSync(new URL('../src/Conversation.tsx', import.meta.url), 'utf8');
assert.ok(!conversation.includes('`fitness-compose:${context}`'));
assert.match(conversation, /sessionStorage\.getItem\(draftKey\(context\)\)/);
assert.match(conversation, /sessionStorage\.setItem\(draftKey\(context\),text\)/);
console.log('workspace login: passed');
