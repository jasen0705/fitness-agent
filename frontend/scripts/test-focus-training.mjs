import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import vm from 'node:vm';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import ts from 'typescript';

const require=createRequire(import.meta.url),exports={};
const {outputText}=ts.transpileModule(readFileSync(new URL('../src/FocusTraining.tsx',import.meta.url),'utf8'),{
  compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}
});
const components={
  './api':{}, './TrainingRecords':{}, './setTargets':{},
  './ui':{Back:({children})=>children,useAction:()=>({busy:false})},
};
vm.runInNewContext(outputText,{exports,require:name=>components[name]??require(name)});
const setup={item_id:'row',sets:1,reps:8,rest_seconds:60,
  set_targets:[{weight_kg:20,reps:8,kind:'work'}]};
const data={session:{id:'demo',revision:1,setup:[setup]},plan:{title:'测试训练',items:[{id:'row',name:'划船'}]},
  sets:[],previous_sets:[]};
const render=()=>renderToStaticMarkup(createElement(exports.default,{data,onBack(){},onChange(){},onPendingChange(){}}));
const page=render();
assert.doesNotMatch(page,/唤醒助手|训练助手|询问练记/);
assert.match(page,/完成这一组/);
assert.match(page,/休息 60 秒/);
setup.rest_seconds=null;
assert.doesNotMatch(render(),/休息 \d+ 秒/);
