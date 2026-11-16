import {useRef,useState} from 'react';
import {api} from './api';
import type {FoodPortion} from './personalRecordData';
import {ErrorBox} from './ui';
import './foodLookup.css';

export interface CatalogFood {
  id:string;version:string;name:string;description:string;source_url:string;nutrition_source:string;
  protein_per_100g:number|null;carbs_per_100g:number|null;fat_per_100g:number|null;energy_kcal_per_100g:number|null;
}
interface SearchResult {query:string;interpreted_query:string;version:string;total:number;items:CatalogFood[];truncated:boolean;notice:string}

export function selectCatalogFood(item:FoodPortion,food:CatalogFood):FoodPortion{
  // 成分来自明确条目，实际克数与本人份量说明独立保留，不由食物库补齐。
  return {...item,name:food.name,protein_per_100g:food.protein_per_100g,carbs_per_100g:food.carbs_per_100g,
    fat_per_100g:food.fat_per_100g,nutrition_source:food.nutrition_source,estimated:true,food_ref:{id:food.id,version:food.version}};
}

export function detachFood(item:FoodPortion):FoodPortion{
  // 手动改成分后解除可验证关联，保留原编号线索，不能继续冒充原条目值。
  const {food_ref:reference,...rest}=item;
  return {...rest,estimated:true,nutrition_source:reference?`手工成分，原FDC ${reference.id}关联已解除`:item.nutrition_source};
}

export default function FoodLookup({item,onChange}:{item:FoodPortion;onChange:(item:FoodPortion)=>void}){
  // 搜索完全在本机目录中进行，结果只能显式选择，不随名称输入覆盖当前成分。
  const [query,setQuery]=useState(item.food_ref?.id||item.name),[result,setResult]=useState<SearchResult|null>(null);
  const [busy,setBusy]=useState(false),[error,setError]=useState(''),request=useRef(0);
  async function search(){
    // 查询变化使旧响应失效，失败仍保留已填写的实际份量与成分。
    const current=++request.current;setBusy(true);setError('');setResult(null);
    try{const found=await api<SearchResult>(`/foods?${new URLSearchParams({query,limit:'8'})}`);if(current===request.current)setResult(found);}
    catch(cause){if(current===request.current)setError(cause instanceof Error?cause.message:String(cause));}
    finally{if(current===request.current)setBusy(false);}
  }
  return <div className="food-lookup">
    {item.food_ref&&<div className="food-reference"><p>已关联 FDC {item.food_ref.id} · 每100克 · {item.food_ref.version}</p><p className="fine-print">通用库成分仍含估计，请核对生熟与做法；更改克数不会改变成分来源。</p><a href={`https://fdc.nal.usda.gov/food-details/${encodeURIComponent(item.food_ref.id)}/nutrients`} target="_blank" rel="noreferrer">查看 USDA 原条目</a><button type="button" className="text-button" onClick={()=>onChange(detachFood(item))}>解除关联并手工编辑</button></div>}
    <details><summary>从食物库选成分</summary><p className="fine-print">离线 USDA 历史库 · 支持常见中文词、英文或FDC编号。包装标签与具体配方优先核对；搜索不会保存饮食。</p>
      <div className="food-search"><label><span>搜索食物</span><input maxLength={120} value={query} placeholder="例如：白米饭、鸡胸肉 生、banana" onChange={e=>{request.current++;setQuery(e.target.value);setResult(null);setBusy(false);setError('');}} onKeyDown={e=>{if(e.key==='Enter'){e.preventDefault();void search();}}}/></label><button className="button secondary" type="button" disabled={busy} onClick={()=>void search()}>{busy?'查询中…':'查询食物库'}</button></div>
      <ErrorBox error={error}/>{result&&<><p className="fine-print">“{result.query||'常见条目'}” · {result.total}个候选{result.interpreted_query!==result.query&&` · 检索词 ${result.interpreted_query}`}。请按生熟、部位和做法选择。</p>
        <div className="food-search-results">{result.items.map(food=><article key={food.id}><strong>{food.name}</strong><p className="fine-print">{food.description}</p><p>每100克：蛋白质 {food.protein_per_100g??'未知'}g · 碳水 {food.carbs_per_100g??'未知'}g · 脂肪 {food.fat_per_100g??'未知'}g</p><p className="fine-print">FDC {food.id} · 源能量 {food.energy_kcal_per_100g??'未知'} kcal/100g（不等同4/4/9折算）</p><button type="button" className="button secondary small" onClick={()=>{onChange(selectCatalogFood(item,food));setResult(null);}}>选择 {food.name}</button></article>)}</div>
        {!result.items.length&&<p>没有匹配条目。可换英文关键词，或保留未知、按包装标签手工填写。</p>}{result.truncated&&<p className="fine-print">仅展示前8项，请补充生熟或做法缩小范围。</p>}<p className="fine-print">{result.notice}</p></>}
    </details>
  </div>;
}
