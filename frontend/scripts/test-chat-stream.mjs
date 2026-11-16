import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import ts from 'typescript';

// 验证实际消费函数：中文分片、CRLF 边界、终态、鉴权和异常；不访问模型或业务数据库。
const source=readFileSync(new URL('../src/api.ts',import.meta.url),'utf8');
const {outputText}=ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.ES2022,target:ts.ScriptTarget.ES2022}});
const {streamTurn}=await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`);
globalThis.sessionStorage={getItem:()=> 'test-token'};
const turns=[{id:'turn-1',status:'running',steps:[],stream_text:'先核对动作。'},{id:'turn-1',status:'completed',steps:[{agent:'knowledge',tool:'search',text:'已找到来源'}],card:{type:'answer',text:'核对完成。'}}];
const body=turns.map(turn=>`event: turn\r\ndata: ${JSON.stringify(turn)}\r\n\r\n`).join('')+'event: done\r\ndata: {}\r\n\r\n';
const bytes=new TextEncoder().encode(body);
globalThis.fetch=async(url,options)=>{
  assert.equal(url,'/api/chat/turn-1/stream');assert.equal(options.headers['X-Access-Token'],'test-token');
  let index=0;
  return new Response(new ReadableStream({pull(controller){if(index>=bytes.length)controller.close();else controller.enqueue(bytes.slice(index,index+=3));}}));
};
const received=[];
await streamTurn('turn-1',turn=>received.push(turn),new AbortController().signal);
assert.deepEqual(received,turns);
globalThis.fetch=async()=>new Response('event: turn\ndata: {"id":"wrong","status":"running","steps":[]}\n\n');
await assert.rejects(streamTurn('turn-1',()=>{},new AbortController().signal),/快照格式/);
globalThis.fetch=async()=>new Response(': keep-alive\n\n');
await assert.rejects(streamTurn('turn-1',()=>{},new AbortController().signal),/断开/);
globalThis.fetch=async(_url,{signal})=>{signal.throwIfAborted();throw new Error('should abort first');};
const controller=new AbortController();controller.abort();
await assert.rejects(streamTurn('turn-1',()=>{},controller.signal),{name:'AbortError'});
console.log('流式消费：中文跨分片、CRLF、完整快照、终态、鉴权、无终态断线和取消通过。');
