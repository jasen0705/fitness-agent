import {useRef,useState} from 'react';
import type {ReactNode} from 'react';
import type {TrainingRecordReceipt} from './types';
import {CorrectRecord} from './TrainingDashboard';
import type {RecordedSet} from './TrainingDashboard';
import {Modal} from './ui';

export function ChatRecordReceipt({value,children,onChanged}:{value:TrainingRecordReceipt;children:ReactNode;onChanged:()=>void|Promise<void>}) {
  // 本次摘要与完整记录使用同一份回执；来源和排除项默认折叠，更正复用已有版本校验。
  const [editing,setEditing]=useState(false),[selected,setSelected]=useState<RecordedSet|null>(null);
  const full=useRef<HTMLDetailsElement>(null),excluded=useRef<HTMLDetailsElement>(null);
  function edit(row:TrainingRecordReceipt['records'][number]) {
    // 原单位进入既有更正接口，未知重量保留为空，不把0公斤改写成器械自重。
    setSelected({...row,origin:'external',exercise_key:row.exercise,variant:null,equipment:null,kind:'unknown',
      duration_seconds:null,source_name:'本次训练截图',original_weight:row.weight,original_unit:row.unit});
  }
  const rows=<div className="chat-record-table"><table><thead><tr><th>动作</th><th>组次</th><th>重量 × 次数</th>{editing&&<th>操作</th>}</tr></thead><tbody>{value.records.map(row=><tr key={row.id}><th scope="row">{row.exercise}</th><td>{row.set_index}</td><td>{row.drop_description ?? (row.weight_label + " × " + row.reps + " 次")}</td>{editing&&<td><button type="button" className="text-button" onClick={()=>edit(row)}>修改这一组</button></td>}</tr>)}</tbody></table></div>;
  return <section className="chat-record-receipt" aria-label="训练记录保存结果">{children}
    {value.duplicate_warning&&<p className="chat-record-warning" role="status">{value.duplicate_warning}</p>}
    <div className="chat-receipt-actions">
      {!!value.records.length&&<button type="button" className="text-button" onClick={()=>{if(full.current)full.current.open=!full.current.open;}}>查看完整记录</button>}
      {!!value.excluded_count&&<button type="button" className="text-button" onClick={()=>{if(excluded.current)excluded.current.open=!excluded.current.open;}}>查看未计入项目（{value.excluded_count}）</button>}
      {!!value.records.length&&<button type="button" className="text-button" onClick={()=>setEditing(true)}>修改记录</button>}
    </div>
    {!!value.records.length&&<details ref={full} className="chat-record-details"><summary>完整记录 · {value.total_sets} 组</summary>{!editing&&rows}<details className="chat-record-sources"><summary>查看来源</summary>{value.records.map(row=><p key={row.id}>{row.exercise} · 原始第 {row.source_row} 行：{row.raw_text}</p>)}</details></details>}
    {!!value.excluded_count&&<details ref={excluded} className="chat-record-details"><summary>未计入项目 · {value.excluded_count} 项</summary>{value.excluded.length?<ul>{value.excluded.map((item,index)=><li key={index}><strong>{item.exercise}{item.set_label&&` · ${item.set_label}`}</strong>{item.weight!=null&&` · ${item.weight} ${item.unit||''}`}{item.reps!=null&&` × ${item.reps}`}<span>：{item.reason}</span></li>)}</ul>:<p>旧记录未保留逐项原因，可打开原截图查看。</p>}</details>}
    {editing&&!selected&&<Modal title="修改训练记录" wide onClose={()=>setEditing(false)}>{rows}</Modal>}
    {selected&&<CorrectRecord row={selected} onClose={()=>setSelected(null)} onSaved={()=>{setSelected(null);setEditing(false);void onChanged();}}/>}
  </section>;
}
