import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import vm from 'node:vm';
import ts from 'typescript';

// 执行来源摘要的真实 JSX，防止缺项或不适时仍暴露可执行参数。
const require=createRequire(import.meta.url),module={exports:{}};
const {outputText}=ts.transpileModule(readFileSync(new URL('../src/NextTraining.tsx',import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}});
vm.runInNewContext(outputText,{exports:module.exports,require:name=>name.startsWith('./')?{}:require(name)});
const {NextTrainingSummary}=module.exports;
const item={item_id:'row',name:'划船',variant:'绳索',status:'ready',gaps:[],decision:'increase_weight',weight_basis:'machine_display',reason:'两次完整正式组达标',sources:[{session_id:'source-1',source_version:'abcdef1234567890',date:'2026-10-12',origin:'local'}],next_targets:[{kind:'working',weight_kg:42.5,reps:8}]};
const report={status:'ready',gaps:[],items:[item]};
function nodes(node){
  // 遍历实际 JSX 并触发真实按钮处理器。
  return !node||typeof node!=='object'?[]:[node,...[node.props?.children].flat(Infinity).flatMap(nodes)];
}
let opened=false;
const view=NextTrainingSummary({report,onOpen:()=>{opened=true;}});
assert.ok(JSON.stringify(view).includes('42.5'));
assert.ok(JSON.stringify(view).includes('同一器械显示值'));
nodes(view).find(node=>node.type==='button').props.onClick();assert.equal(opened,true);
const blocked=NextTrainingSummary({report:{...report,status:'needs_input',gaps:['当前状态待核对']}});
assert.ok(JSON.stringify(blocked).includes('当前状态待核对'));
assert.ok(!JSON.stringify(blocked).includes('42.5'));
const warning='RIR未知：仅重复已核对基线，不判断进阶资格';
const repeated=NextTrainingSummary({report:{...report,items:[{...item,decision:'repeat',warnings:[warning]}]}});
assert.ok(nodes(repeated).some(node=>node.type==='p'&&node.props.children===warning));
assert.ok(JSON.stringify(repeated).includes('42.5'));
const deload=NextTrainingSummary({report:{...report,items:[{...item,decision:'deload',next_targets:[{kind:'working',weight_kg:77.5,reps:7}],
  policy:{revision:1,origin:'local',rep_min:8,rep_max:12,increment_kg:2.5,minimum_rir:2,qualifying_sessions:2,max_age_days:30,deload_after_sessions:2}}]}});
assert.ok(JSON.stringify(deload).includes('按本人连续未达下限规则减轻一步'));
assert.ok(JSON.stringify(deload).includes('77.5'));
assert.ok(!JSON.stringify(NextTrainingSummary({report:{...report,status:'needs_input',items:[{...item,decision:'deload',next_targets:[{weight_kg:77.5,reps:7}]}]}})).includes('77.5'));
const maintained=NextTrainingSummary({report:{...report,items:[{...item,decision:'maintain'}],maintenance:[{memory_id:'owner-stage',expires_on:'2026-11-02',source_quote:'接下来两周先维持'}]}});
assert.ok(JSON.stringify(maintained).includes('按本人阶段设置维持负荷'));
assert.ok(JSON.stringify(maintained).includes('2026-11-02'));
assert.ok(JSON.stringify(maintained).includes('接下来两周先维持'));

// 执行本人规则表单：默认关闭，选择启用/关闭时提交明确数值/null，不连带改其他规则。
const formModule={exports:{}},state=[],writes=[];
let cursor=0,pending,saves=0;
vm.runInNewContext(outputText,{exports:formModule.exports,require:name=>{
  if(name==='react')return {useState:initial=>{const slot=cursor++;if(!(slot in state))state[slot]=initial;return [state[slot],value=>{state[slot]=value;}];}};
  if(name==='./api')return {put:async(path,body)=>{writes.push({path,body});}};
  if(name==='./ui')return {useAction:()=>({busy:false,act:fn=>{pending=fn();return pending;}})};
  return name.startsWith('./')?{}:require(name);
}});
const policy={revision:1,origin:'local',rep_min:8,rep_max:12,increment_kg:2.5,minimum_rir:2,qualifying_sessions:2,max_age_days:30};
function policyNodes(current=policy){
  // 重绘正式组件，保持模拟Hook状态；调用真实onChange和onSubmit。
  cursor=0;
  return nodes(formModule.exports.PolicyForm({sheetId:'sheet-1',item:{...item,policy:current},onSaved:()=>{saves++;}}));
}
let fields=policyNodes();
let selector=fields.find(node=>node.props?.['aria-label']==='划船连续未达下限回退');
assert.equal(selector.props.value,'');
selector.props.onChange({target:{value:'2'}});
fields=policyNodes();
fields.find(node=>node.type==='form').props.onSubmit({preventDefault(){}});await pending;
assert.equal(writes.at(-1).body.deload_after_sessions,2);
assert.equal(writes.at(-1).body.rep_min,8);
assert.equal(writes.at(-1).path,'/sheets/sheet-1/progression/row');
fields.find(node=>node.props?.['aria-label']==='划船连续未达下限回退').props.onChange({target:{value:''}});
fields=policyNodes();fields.find(node=>node.type==='form').props.onSubmit({preventDefault(){}});await pending;
assert.equal(writes.at(-1).body.deload_after_sessions,null);
state.length=0;fields=policyNodes({...policy,deload_after_sessions:3});
assert.equal(fields.find(node=>node.props?.['aria-label']==='划船连续未达下限回退').props.value,'3');
fields.find(node=>node.type==='form').props.onSubmit({preventDefault(){}});await pending;
assert.equal(writes.at(-1).body.deload_after_sessions,3);
assert.equal(saves,3);
assert.equal(writes.at(-1).body.load_inventory,null);
state.length=0;fields=policyNodes();
fields.find(node=>node.props?.['aria-label']==='划船核对器械可用重量').props.onChange({target:{checked:true}});
fields=policyNodes();
fields.find(node=>node.props?.['aria-label']==='划船可用重量器械身份').props.onChange({target:{value:' 同一绳索架 '}});
fields.find(node=>node.props?.['aria-label']==='划船可用重量口径').props.onChange({target:{value:'machine_display'}});
fields.find(node=>node.props?.['aria-label']==='划船可用重量档位').props.onChange({target:{value:'80， 82.5 85'}});
fields=policyNodes();fields.find(node=>node.type==='form').props.onSubmit({preventDefault(){}});await pending;
assert.deepEqual(JSON.parse(JSON.stringify(writes.at(-1).body.load_inventory)),{equipment_key:'同一绳索架',weight_basis:'machine_display',weights_kg:[80,82.5,85]});
for(const invalid of ['', '80 kg', '0x50', '80 / 85']){
  fields.find(node=>node.props?.['aria-label']==='划船可用重量档位').props.onChange({target:{value:invalid}});
  fields=policyNodes();const count=writes.length;
  fields.find(node=>node.type==='form').props.onSubmit({preventDefault(){}});
  await assert.rejects(pending,/kg数字档位/);assert.equal(writes.length,count);
}
fields.find(node=>node.props?.['aria-label']==='划船核对器械可用重量').props.onChange({target:{checked:false}});
fields=policyNodes();fields.find(node=>node.type==='form').props.onSubmit({preventDefault(){}});await pending;
assert.equal(writes.at(-1).body.load_inventory,null);
state.length=0;fields=policyNodes({...policy,load_inventory:{equipment_key:'原绳索架',weight_basis:'machine_display',weights_kg:[40,42.5]}});
assert.equal(fields.find(node=>node.props?.['aria-label']==='划船核对器械可用重量').props.checked,true);
fields.find(node=>node.type==='form').props.onSubmit({preventDefault(){}});await pending;
assert.deepEqual(JSON.parse(JSON.stringify(writes.at(-1).body.load_inventory)),{equipment_key:'原绳索架',weight_basis:'machine_display',weights_kg:[40,42.5]});
assert.equal(writes.at(-1).body.absolute_added_load,false);
state.length=0;fields=policyNodes({...policy,load_inventory:{equipment_key:'同一挂片器械',weight_basis:'added_load',weights_kg:[0,2.5,5]}});
const absoluteLabel='划船按额外负重绝对步长调整';
assert.equal(fields.find(node=>node.props?.['aria-label']===absoluteLabel).props.checked,false);
fields.find(node=>node.props?.['aria-label']===absoluteLabel).props.onChange({target:{checked:true}});
fields=policyNodes({...policy,load_inventory:{equipment_key:'同一挂片器械',weight_basis:'added_load',weights_kg:[0,2.5,5]}});
fields.find(node=>node.type==='form').props.onSubmit({preventDefault(){}});await pending;
assert.equal(writes.at(-1).body.absolute_added_load,true);
assert.deepEqual(JSON.parse(JSON.stringify(writes.at(-1).body.load_inventory.weights_kg)),[0,2.5,5]);
fields.find(node=>node.props?.['aria-label']==='划船核对器械可用重量').props.onChange({target:{checked:false}});
fields=policyNodes();let count=writes.length;
fields.find(node=>node.type==='form').props.onSubmit({preventDefault(){}});
await assert.rejects(pending,/绝对步长须提供额外负重/);assert.equal(writes.length,count);
fields.find(node=>node.props?.['aria-label']===absoluteLabel).props.onChange({target:{checked:false}});
fields=policyNodes();fields.find(node=>node.type==='form').props.onSubmit({preventDefault(){}});await pending;
assert.equal(writes.at(-1).body.absolute_added_load,false);
assert.equal(writes.at(-1).body.load_inventory,null);
state.length=0;fields=policyNodes({...policy,absolute_added_load:true,load_inventory:{equipment_key:'已保存器械',weight_basis:'added_load',weights_kg:[0,2.5]}});
assert.equal(fields.find(node=>node.props?.['aria-label']===absoluteLabel).props.checked,true);
const noEquipment=NextTrainingSummary({report:{...report,items:[{...item,equipment_check:{status:'not_configured'}}]}});
assert.ok(JSON.stringify(noEquipment).includes('尚未核实可装配性'));
const impossible=NextTrainingSummary({report:{...report,status:'needs_input',items:[{...item,equipment_check:{status:'unavailable',unavailable_targets:[{set_index:1,kind:'working',weight_kg:42.5}]}}]}});
assert.ok(JSON.stringify(impossible).includes('不是执行安排'));
assert.ok(!JSON.stringify(impossible).includes('第 1 组'));
console.log('下次安排：重量口径、日期、核对入口、未知状态参数隐藏与重复模式的未知余力提示通过。');
