import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import ts from 'typescript';

// 验证实际导入采样函数：未知音轨不猜测，错误与超时均释放地址且不继续使用旧事件。
const source = readFileSync(new URL('../src/importSample.ts', import.meta.url), 'utf8');
const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ES2022, target: ts.ScriptTarget.ES2022 } });
const { readVideoSample } = await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`);
let video, timeout, revoked = 0, cleared = 0;
globalThis.document = { createElement: () => video };
globalThis.window = { setTimeout: fn => { timeout = fn; return 1; }, clearTimeout: () => { cleared++; } };
URL.createObjectURL = () => 'blob:sample'; URL.revokeObjectURL = url => { assert.equal(url, 'blob:sample'); revoked++; };
function sample() {
  // 模拟浏览器的媒体元素；只改变真实事件输入，不复制被测采样算法。
  video = { duration: 300, videoWidth: 640, videoHeight: 480, removeAttribute() {}, load() {} };
  return readVideoSample({ size: 10000 });
}
let result = sample(); video.onloadedmetadata();
assert.deepEqual(await result, { duration_seconds: 300, size_bytes: 10000, width: 640, height: 480, has_audio: null });
result = sample(); video.audioTracks = { length: 0 }; video.onloadedmetadata(); assert.equal((await result).has_audio, false);
result = sample(); video.audioTracks = { length: 1 }; video.onloadedmetadata(); assert.equal((await result).has_audio, true);
result = sample(); video.duration = Infinity; video.onloadedmetadata(); await assert.rejects(result, /有效视频参数/);
result = sample(); video.onerror(); await assert.rejects(result, /无法读取/);
result = sample(); timeout(); await assert.rejects(result, /超时/);
assert.equal(revoked, 6); assert.equal(cleared, 6); assert.equal(video.onloadedmetadata, null); assert.equal(video.onerror, null);
console.log('导入采样：真实时长、音轨未知、无音轨、错误、超时及地址清理通过。');
