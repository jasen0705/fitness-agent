import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import ts from 'typescript';

// 执行实际 API 客户端，验证普通请求与媒体共用云端来源并携带原鉴权。
const code=ts.transpileModule(readFileSync(new URL('../src/api.ts',import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022}}).outputText;
const calls=[],module={exports:{}};
vm.runInNewContext(code,{exports:module.exports,__LIANJI_API_ORIGIN__:'https://api.example.com',
  sessionStorage:{getItem:()=> 'synthetic-token'},Headers,FormData,
  fetch:async(url,init)=>{calls.push({url,init});return {ok:true,status:200,json:async()=>({ok:true})};}});
assert.equal(module.exports.apiUrl('/chat/attachments/id/media'),'https://api.example.com/api/chat/attachments/id/media');
await module.exports.api('/profile');
assert.equal(calls[0].url,'https://api.example.com/api/profile');
assert.equal(calls[0].init.headers.get('X-Access-Token'),'synthetic-token');
console.log('云端 API 来源：实际客户端地址、媒体路径与访问码传递通过。');
