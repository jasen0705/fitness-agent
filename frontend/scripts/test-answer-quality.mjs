import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import vm from 'node:vm';
import {renderToStaticMarkup} from 'react-dom/server';
import {createElement} from 'react';
import Markdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import ts from 'typescript';

// 渲染正式聊天组件，核对表格、零值、缺失、转义和数据来源；不连接模型。
const source=readFileSync(new URL('../src/Conversation.tsx',import.meta.url),'utf8');
const file=ts.createSourceFile('Conversation.tsx',source,ts.ScriptTarget.ES2022,true,ts.ScriptKind.TSX);
function component(name,globals={}) {
  // 复用真实组件函数，仅注入其读取的展示依赖。
  const node=file.statements.find(item=>ts.isFunctionDeclaration(item)&&item.name?.text===name);
  assert.ok(node);
  const code=ts.transpileModule(node.getText(file),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}}).outputText;
  const module={exports:{}};
  vm.runInNewContext(`${code};exports.component=${name};`,{exports:module.exports,require:createRequire(import.meta.url),...globals});
  return module.exports.component;
}
// 读取正式口径映射，避免测试自造标签掩盖展示与业务定义不一致。
const labelSource=ts.createSourceFile('NextTraining.tsx',readFileSync(new URL('../src/NextTraining.tsx',import.meta.url),'utf8'),ts.ScriptTarget.ES2022,true,ts.ScriptKind.TSX);
const labelNode=labelSource.statements.find(item=>ts.isVariableStatement(item)&&item.declarationList.declarations.some(value=>value.name.getText(labelSource)==='weightBasisLabels'));
assert.ok(labelNode);
const labelModule={exports:{}};
vm.runInNewContext(ts.transpileModule(labelNode.getText(labelSource),{compilerOptions:{module:ts.ModuleKind.CommonJS}}).outputText,{exports:labelModule.exports});
const TrainingHistoryTable=component('TrainingHistoryTable',{date:value=>value,weightBasisLabels:labelModule.exports.weightBasisLabels});
const rows=[{set_index:1,weight_kg:0,reps:10,weight_basis:'added_load'},{set_index:2,weight_kg:null,reps:8},{set_index:3,weight_kg:20,reps:null,duration_seconds:30,kind:'warmup',weight_basis:'machine_display',raw_text:'<script>alert(1)</script>',source_row:3}];
const html=renderToStaticMarkup(TrainingHistoryTable({performances:[{name:'卧推 | 器械',date:'2026-10-14',variant:'',equipment:'',origin:'external',source_name:'用户记录.csv',sets:rows}],onSession(){}}));
assert.equal((html.match(/<tbody>/g)||[]).length,1);
assert.equal((html.match(/<tr>/g)||[]).length,4);
for(const expected of ['0 kg','重量口径','额外负重','同一器械显示值','未记录','10 次','8 次','30 秒','热身','未注明','用户记录.csv','scope="col"','scope="row"','tabindex="0"','&lt;script&gt;'])assert.ok(html.includes(expected),expected);
assert.ok(!html.includes('<script>'));
const mixed=renderToStaticMarkup(TrainingHistoryTable({performances:[{name:'夹胸',date:'2026-10-30',weight_basis:'per_side',sets:[{set_index:1,weight_kg:15,reps:12,weight_basis:'per_side'},{set_index:2,weight_kg:17,reps:10,weight_basis:null}]}],onSession(){}}));
const mixedRows=[...mixed.matchAll(/<tr>([\s\S]*?)<\/tr>/g)].slice(1).map(value=>value[1]);
assert.ok(mixedRows[0].includes('单侧重量'));
assert.ok(mixedRows[1].includes('17 kg')&&mixedRows[1].includes('未记录')&&!mixedRows[1].includes('单侧重量'),'共同口径不能反填第二组缺项');
const AnswerText=component('AnswerText',{Markdown,remarkGfm});
const markdown=renderToStaticMarkup(AnswerText({text:'| 动作 | 重量 | 次数 |\n| --- | --- | --- |\n| 卧推 | 0 kg | 10 |\n| 划船 | 未记录 | 8 |'}));
assert.ok(markdown.includes('<table>')&&markdown.includes('0 kg')&&markdown.includes('未记录'));
assert.ok(markdown.includes('role="region"')&&markdown.includes('tabindex="0"'));
const LongitudinalCard=()=>createElement('div',null,'训练汇总卡');
const ReplyCard=component('ReplyCard',{useAction:()=>({}),useState:()=>[null,()=>{}],TrainingHistoryTable,AnswerText,LongitudinalCard});
const replyProps={card:{type:'answer',text:'最近两组已经列在记录表中。',cards:[{type:'stat',text:'',show_training_records:true,performances:[{name:'推举',date:'2026-10-30',sets:rows.slice(0,2)}]}]},onSheet(){},onSession(){},onConfirmed(){},onSay(){}};
const visible=renderToStaticMarkup(createElement(ReplyCard,replyProps));
assert.equal((visible.match(/<table>/g)||[]).length,1,'正文不重复明细时，实际回答组件仍直接展示工具记录表');
assert.ok(visible.includes('0 kg')&&visible.includes('额外负重')&&visible.includes('未记录'));
const evidenceOnly=renderToStaticMarkup(createElement(ReplyCard,{...replyProps,card:{...replyProps.card,text:'建议按恢复情况安排下一次。',cards:[{...replyProps.card.cards[0],show_training_records:false}]}}));
assert.ok(evidenceOnly.includes('建议按恢复情况安排下一次。')&&!evidenceOnly.includes('<table>'));
const summaryLocator={type:'longitudinal_context',text:'',longitudinal_context:{id:'example',arguments:{domains:['training']}}};
for(const show of [false,true]){
  const html=renderToStaticMarkup(createElement(ReplyCard,{...replyProps,card:{...summaryLocator,show_training_records:show}}));
  assert.equal(html.includes('训练汇总卡'),show);
}
const withSummary=renderToStaticMarkup(createElement(ReplyCard,{...replyProps,card:{...replyProps.card,text:'| 指标 | 值 |\n| --- | --- |\n| 已记组 | 2 |'}}));
assert.equal((withSummary.match(/<table>/g)||[]).length,2,'不通过猜测或删除模型表格来隐藏可能不同的数据');
assert.ok(!source.includes('<AnswerQualityStatus'), '回答分析状态留在运行详情，不作为聊天记录标签');
console.log('聊天训练表格：真实组件渲染、逐组数据、0与缺失、时长、来源转义和Markdown表格通过。');
