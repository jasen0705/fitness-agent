import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import ts from 'typescript';

// 执行正式客户端，验证 Cookie 会话失效按状态处理，退出清除旧客户端凭据但保留草稿。
const output=ts.transpileModule(readFileSync(new URL('../src/api.ts',import.meta.url),'utf8'),{
  compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022},
}).outputText;
const store=new Map([['fitness-agent-access-token','legacy-secret'],['fitness-compose:saved','保留草稿']]);
const calls=[];let status=401,reloads=0,authEvents=0;
const module={exports:{}};
vm.runInNewContext(output,{exports:module.exports,__LIANJI_API_ORIGIN__:'',Headers,FormData,Event,
  sessionStorage:{getItem:key=>store.get(key)??null,setItem:(key,value)=>store.set(key,value),removeItem:key=>store.delete(key)},
  window:{location:{reload(){reloads++;}},dispatchEvent(event){if(event.type==='auth-required')authEvents++;}},
  fetch:async(url,init)=>{calls.push({url,init});return {ok:status===200,status,json:async()=>({ok:true})};},
});
await assert.rejects(module.exports.api('/status'),error=>error.status===401);
assert.equal(authEvents,1);
status=200;
await module.exports.logout();
assert.equal(calls.at(-1).init.method,'DELETE');
assert.equal(calls.at(-1).url,'/api/auth/session');
assert.equal(store.has('fitness-agent-access-token'),false);
assert.equal(reloads,1);
assert.equal(store.get('fitness-compose:saved'),'保留草稿');
console.log('Device session: unauthorized status, logout and draft preservation passed.');
