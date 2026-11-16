import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import ts from 'typescript';

// 使用页面实际的审核算法检查单条确认、优先级、原句和局部移除。
const source = readFileSync(new URL('../src/review.ts',import.meta.url),'utf8');
const {outputText} = ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.ES2022,target:ts.ScriptTarget.ES2022}});
const {reviewEntries,confirmReviewEvidence,updateReviewEvidence,invalidateChangedReviews} = await import(`data:text/javascript;base64,${Buffer.from(outputText).toString('base64')}`);
const cue = {value:'疑点',kind:'inferred',needs_review:true,quote:'原句',start_seconds:10};
const draft = {title:'教学',notes:[],issues:[{...cue,value:'全片矛盾'}],items:[{id:'a',name:'侧平举',variant:'站姿',cues:[cue],sets:null},{id:'b',name:'俯身',cues:[],role:'alternative',alternative_to:'a'}],combinations:[{id:'g',kind:'sequence',title:'组合',item_ids:['a','b'],evidence:{...cue,value:'组合关系'}}]};
const before=structuredClone(draft), entries=reviewEntries(draft);
assert.equal(entries.length,3);assert.equal(entries[0].label,'内容冲突');assert.equal(entries[1].label,'组合关系');
const confirmed=confirmReviewEvidence(draft,entries[0]);
assert.deepEqual(draft,before);assert.equal(reviewEntries(confirmed).length,2);
assert.equal(confirmed.issues[0].kind,'inferred');assert.equal(confirmed.issues[0].quote,'原句');assert.equal(confirmed.issues[0].reviewed,true);
assert.equal(confirmed.items[0].cues[0].needs_review,true);
const removed=updateReviewEvidence(draft,entries[1],null);
assert.equal(removed.combinations.length,0);assert.equal(removed.items.length,2);
const cueRemoved=updateReviewEvidence(draft,entries[2],null);
assert.equal(cueRemoved.items[0].cues.length,0);assert.equal(cueRemoved.issues.length,1);
assert.equal(reviewEntries({title:'未知处方',items:[{id:'a',name:'卧推',cues:[],sets:null,reps:null}],notes:[]}).length,0);
console.log('审核队列：疑点优先、单条确认、原句与类型保留、缺失参数不造任务、移除关系及原数据保护通过。');

// 机器通过不冒充人工确认；编辑动作语境撤销结果，移除另一条疑点不影响它。
const reviewed=structuredClone(draft);
reviewed.items[0].cues[0]={...cue,needs_review:false,reviewed:false,semantic_review:{status:'passed',risk:0.03,threshold:0.1,reason:'来源支持',model:'jev-test',evidence_hash:'fixture'}};
assert.equal(reviewEntries(reviewed).length,2);
const renamed=structuredClone(reviewed);renamed.items[0].name='卧推';
assert.equal(reviewEntries(invalidateChangedReviews(reviewed,renamed)).length,3);
const withoutIssue=structuredClone(reviewed);withoutIssue.issues=[];
assert.equal(invalidateChangedReviews(reviewed,withoutIssue).items[0].cues[0].semantic_review.status,'passed');
assert.equal(reviewed.items[0].cues[0].reviewed,false);
console.log('JEV 队列：机器通过减少人工项、上下文改动撤销结果、其他条目独立保留通过。');
