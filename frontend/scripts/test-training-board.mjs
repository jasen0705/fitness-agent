import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import vm from 'node:vm';
import ts from 'typescript';

// 执行正式数据格式和看板事件；网络与 Hooks 为测试边界，业务逻辑不重写。
const require=createRequire(import.meta.url);
const browserWindow={location:{search:'',href:'http://localhost/'},history:{replaceState(_state,_title,url){browserWindow.location.href=String(url);}}};
function load(name,mocks={}) {
  // 只编译本地 TS/TSX，复用项目实际实现。
  const module={exports:{}};
  const code=ts.transpileModule(readFileSync(new URL(`../src/${name}`,import.meta.url),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}}).outputText;
  vm.runInNewContext(code,{exports:module.exports,require:name=>mocks[name]||(name.endsWith('.css')?{}:require(name)),Intl,Date,URL,URLSearchParams,window:browserWindow,document:{getElementById:()=>null}});
  return module.exports;
}
const helper=load('training-board-data.ts'),analytics=load('analytics.ts'),nutritionHelper=load('nutrition.ts');
const dietComponents=load('BoardNutrition.tsx',{'./training-board-data':helper,'./nutrition':nutritionHelper});
assert.equal(helper.boardNumber(0),'0');
assert.equal(helper.boardNumber(null),'未记录');
assert.equal(helper.boardGroup({weight_kg:0,reps:10,duration_seconds:null,kind:'working',count:2}),'0 kg × 10 次（2 组）');
assert.equal(helper.boardGroup({weight_kg:7.5,reps:8,duration_seconds:null,kind:'drop',count:1,
  drop_stages:[{weight_kg:5,reps:10},{weight_kg:2.5,reps:12}]}),'7.5 kg × 8 次 → 5 kg × 10 次 → 2.5 kg × 12 次（1 组递减组）');
const geometry=helper.chartGeometry([25,null,0,30]);
assert.equal((geometry.path.match(/M/g)||[]).length,2);
assert.equal(geometry.points[1],null);
assert.equal(geometry.points[2].value,0);
const states=[],calls=[];let cursor=0;
const react={useState:initial=>{const index=cursor++;if(!(index in states))states[index]=typeof initial==='function'?initial():initial;return [states[index],value=>{states[index]=typeof value==='function'?value(states[index]):value;}];}};
const today=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date());
const range=analytics.analyticsRange('week',today);
const facts={recorded_sets:0,training_days:0,volume_kg_reps:null,calculable_sets:0};
const classify=(names=[],titles=[],recorded_sets=0)=>helper.boardDayKind({date:today,summary:{...facts,recorded_sets},exercises:names.map(exercise=>({exercise})),scheduled:titles.map(title=>({title}))});
assert.equal(classify(),'unknown','没有记录不自动标成休息日');
assert.equal(classify(['卧推'],[],4),'training');
assert.equal(classify([],['背部训练']),'training');
assert.equal(classify([],['休息日']),'rest');
assert.equal(classify([],['有氧 30 分钟']),'cardio');
assert.equal(classify(['跑步'],[],1),'cardio');
assert.equal(classify(['卧推','跑步'],[],5),'training','力量混合有氧保持训练日');
assert.equal(classify(['卧推'],['休息日'],4),'training','实际力量记录优先于休息标题');
const data={anchor:today,today,weeks:6,...range,summary:facts,days:[{date:today,summary:facts,exercises:[],scheduled:[]}],buckets:[],movements:[]};
const nutritionData={range,plans:[],summary:{target_days:0},days:[{date:today,target:null,calendar:null,recorded_meals:0}]};
const mealComponent=()=>null;
const board=load('TrainingBoard.tsx',{react,'./analytics':analytics,'./BoardNutrition':dietComponents,'./BoardMeals':{default:mealComponent},'./NutritionPlanner':{default:()=>null},'./training-board-data':helper,'./api':{api:path=>{calls.push(path);return Promise.resolve(data);}},'./ui':{ErrorBox:()=>null,Loading:()=>null,useResource:loader=>{void loader();return {data:calls.at(-1).startsWith('/nutrition?')?nutritionData:data,error:'',reload(){},setData(){}};}}});
function nodes(value) {return !value||typeof value!=='object'?[]:[value,...[value.props?.children].flat(Infinity).flatMap(nodes)];}
function text(value) {return Array.isArray(value)?value.map(text).join(''):value&&typeof value==='object'?text(value.props?.children):typeof value==='string'||typeof value==='number'?String(value):'';}
let chat=0,records=0,nutritionRecords=0;
function render() {cursor=0;return board.default({onChat:()=>chat++,onRecords:()=>records++,onImport(){},onNutrition:()=>nutritionRecords++});}
let view=render();
assert.ok(text(view).includes('训练看板')&&text(view).includes('这天还没有训练记录'));
assert.equal(nodes(view).find(node=>node.type===mealComponent).props.day,today);
nodes(view).find(node=>node.type==='button'&&text(node)==='饮食记录').props.onClick();
nodes(view).find(node=>node.type==='button'&&text(node).includes('完整记录与更正')).props.onClick();
nodes(view).find(node=>node.type==='button'&&text(node).includes('和 Agent 记一次训练')).props.onClick();
assert.equal(chat,1);assert.equal(records,1);
nodes(view).find(node=>node.type==='button'&&text(node)==='近 12 周').props.onClick();
view=render();
assert.ok(nodes(view).some(node=>node.props?.['aria-busy']===true));
assert.ok(text(view).includes('这天还没有训练记录'),'换趋势周期时保留有效的当天记录布局');
nodes(view).find(node=>node.type==='button'&&text(node)==='近 6 周').props.onClick();
view=render();
nodes(view).find(node=>node.props?.['aria-label']==='上一周').props.onClick();
view=render();
assert.ok(!text(view).includes('这天还没有训练记录'),'换周时不显示旧窗口内容');
assert.equal(nodes(view).find(node=>node.type===mealComponent).props.day,analytics.shiftAnalyticsDate('week',today,-1),'训练数据未返回时，餐食仍可按新日期独立加载');
assert.ok(calls.every(path=>path.startsWith('/training-board?')||path.startsWith('/nutrition?')));
assert.ok(calls.some(path=>path.includes(analytics.shiftAnalyticsDate('week',today,-1))));
console.log('训练看板：零与缺失、折线断点、真实导航、只读请求及换周防串值通过。');

// 正式总览移除方案选择，旧饮食窗口仍不得串到另一周。
assert.equal(nodes(view).some(node=>node.props?.['aria-label']==='看板排版'),false);
assert.equal(nodes(view).some(node=>node.type===dietComponents.default),false,'换周不显示旧饮食窗口');

// 从闰月月底切到月历：旧周数据不串入月报，翻页按月，返回周历时保留所选日期。
const calendarRadio=(tree,value)=>nodes(tree).find(node=>node.type==='label'&&text(node)===value).props.children[0];
nodes(view).find(node=>node.props?.['aria-label']==='看板日期').props.onChange({target:{value:'2024-02-29'}});
view=render();
calendarRadio(view,'本月').props.onChange();
view=render();
assert.equal(calendarRadio(view,'本月').props.checked,true);
assert.ok(calls.some(path=>path.startsWith('/training-board?')&&path.includes('period=month')&&path.includes('2024-02-29')));
assert.ok(calls.some(path=>path.startsWith('/nutrition?')&&path.includes('start_date=2024-02-01')&&path.includes('end_date=2024-02-29')));
assert.ok(!nodes(view).some(node=>node.props?.className==='tb-month-days'));
const february=analytics.analyticsRange('month','2024-02-29');
Object.assign(data,february,{anchor:'2024-02-29',days:Array.from({length:29},(_,i)=>({...data.days[0],date:`2024-02-${String(i+1).padStart(2,'0')}`}))});
view=render();
const dates=nodes(view).find(node=>node.props?.className==='tb-month-days').props.children;
assert.equal(dates.length,29);assert.equal(dates[0].props.style.gridColumnStart,4);
nodes(view).find(node=>node.props?.['aria-label']==='上个月').props.onClick();
assert.equal(nodes(render()).find(node=>node.props?.['aria-label']==='看板日期').props.value,'2024-01-29');
nodes(render()).find(node=>node.props?.['aria-label']==='下个月').props.onClick();
view=render();
dates[3].props.onClick();
view=render();
assert.equal(nodes(view).find(node=>node.type===mealComponent).props.day,'2024-02-04');
calendarRadio(view,'本周').props.onChange();
view=render();
assert.ok(calls.some(path=>path.startsWith('/training-board?')&&path.includes('period=week')&&path.includes('2024-02-04')));

const actual={known_grams:80,total_grams:null,remaining_grams:null,complete:false};
const food={date:today,calendar:{status:'active',day_type:'high'},target:{protein:120,carbs:240,fat:60},actual:{protein:actual,carbs:{...actual,known_grams:null},fat:{...actual,known_grams:0}},recorded_meals:2,contains_estimates:true,all_intake_recorded:false,review_stale:false};
assert.equal(dietComponents.targetEnergy(food),1980);
assert.equal(dietComponents.targetEnergy(),null);
let edits=0;
let dietView=dietComponents.default({day:food,onEdit:()=>edits++,onRecords:()=>nutritionRecords++});
assert.ok(text(dietView).includes('高碳日')&&text(dietView).includes(helper.boardNumber(1980)));
assert.ok(text(dietView).includes('未记录')&&text(dietView).includes('0 / 60 g'));
assert.ok(!text(dietView).includes('距目标'),'全天未记全时不捏造精确剩余量');
nodes(dietView).find(node=>node.type==='button'&&text(node).includes('目标与碳循环')).props.onClick();
nodes(dietView).find(node=>node.type==='button'&&text(node).includes('饮食记录')).props.onClick();
assert.equal(edits,1);assert.equal(nutritionRecords,1);
const over={...food,actual:{...food.actual,protein:{...actual,known_grams:150,remaining_grams:-30}}};
dietView=dietComponents.default({day:over,onEdit(){},onRecords(){}});
assert.ok(text(dietView).includes('超过目标 30.0 g'));
assert.equal(nodes(dietView).find(node=>node.props?.className==='tb-macro-track').props.children.props.style.width,'100%');
assert.equal(dietComponents.dietDayLabel({...food,calendar:{status:'cleared',day_type:'high'}}),'未设目标');
dietView=dietComponents.default({onEdit(){},onRecords(){}});
assert.ok(text(dietView).includes('设置饮食计划')&&!text(dietView).includes('目标热量'));
let selectedDate='';
const table=dietComponents.BoardDietSchedule({period:'week',data:{days:[food]},day:today,onSelect:day=>selectedDate=day,onEdit(){}});
nodes(table).find(node=>node.props?.['aria-label']===`查看 ${today} 的饮食`).props.onClick();
assert.equal(selectedDate,today);
console.log('饮食看板：目标折算、未知/零值、未记全、超目标、真实入口、周表联动及正式总览入口通过。');
