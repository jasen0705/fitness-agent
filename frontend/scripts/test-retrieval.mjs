import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import vm from 'node:vm';
import ts from 'typescript';

// 执行真实来源组件，检查引用定位、空结果和“历史不是当前限制”的提示。
const require=createRequire(import.meta.url),module={exports:{}};
const {outputText}=ts.transpileModule(readFileSync(new URL('../src/RetrievalEvidence.tsx',import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}});
vm.runInNewContext(outputText,{exports:module.exports,require});
const {RetrievalEvidence}=module.exports;
function nodes(node){
  // 遍历实际 JSX，按钮调用组件注册的真实处理器。
  if(!node||typeof node!=='object')return[];
  return[node,...[node.props?.children].flat(Infinity).flatMap(nodes)];
}
let prompt='';
const item={id:'source-1234567890',collection:'personal_notes',source_id:'record-1',source_version:'abcdef1234567890',title:'已确认个人记录',event_date:'2026-10-01',quote:'用户提供的原话',metadata:{kind:'body_status'}};
const rendered=RetrievalEvidence({result:{items:[item]},onRead:value=>{prompt=value;}});
const tree=nodes(rendered);
tree.find(node=>node.type==='button').props.onClick();
assert.match(prompt,/source-1234567890/);assert.match(prompt,/已授权/);assert.doesNotMatch(prompt,/get_retrieval_source/);
assert.ok(JSON.stringify(rendered).includes('历史身体描述，不能直接当作当前限制。'));
assert.ok(JSON.stringify(rendered).includes('abcdef123456'));
const empty=RetrievalEvidence({result:{items:[],index:{oversize_sentences_omitted:2}},onRead:()=>assert.fail('空结果没有来源按钮')});
assert.equal(nodes(empty).filter(node=>node.type==='button').length,0);
assert.ok(JSON.stringify(empty).includes('所选范围内没有匹配资料'));
assert.ok(JSON.stringify(empty).includes('当前检索不能视为完整覆盖'));
const hybrid=RetrievalEvidence({result:{items:[item],method:'hybrid_rrf60_rerank',coverage:{eligible:8,indexed:8}},onRead:()=>{}});
assert.ok(JSON.stringify(hybrid).includes('词法与向量混合检索 · 已重排'));
const multiple=RetrievalEvidence({result:{items:[item],method:'multiquery_hybrid_rrf60_rerank'},onRead:()=>{}});
assert.ok(JSON.stringify(multiple).includes('多说法查询'));
assert.ok(JSON.stringify(multiple).includes('词法与向量混合检索 · 已重排'));
const limited=RetrievalEvidence({result:{items:[item],method:'multiquery_lexical_rrf60',candidate_pool:{candidate_truncated:true}},onRead:()=>{}});
assert.ok(JSON.stringify(limited).includes('候选达到本次上限'));
const fallback=RetrievalEvidence({result:{items:[],method:'lexical_fts5_bm25',degradation:'向量索引不完整',coverage:{eligible:8,indexed:2}},onRead:()=>{}});
assert.ok(JSON.stringify(fallback).includes('向量索引不完整'));
assert.ok(JSON.stringify(fallback).includes('本地词法检索'));
console.log('检索来源：原文、出处、当前状态复核、历史身体边界、空结果与覆盖缺口通过。');
