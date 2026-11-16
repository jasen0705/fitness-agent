import {useDeferredValue,useState} from 'react';
import {BookOpen,ChevronLeft,ChevronRight,ExternalLink} from 'lucide-react';
import {api} from './api';
import type {ReferenceDetail,ReferenceSearch,ReferenceSummary} from './types';
import {Empty,ErrorBox,Loading,Modal,SectionHead,useResource} from './ui';

export function ReferenceDetailView({item}:{item:ReferenceDetail}) {
  // 展示数据集文字步骤及独立出处，不把通用说明变成视频证据或训练处方。
  const steps=item.instruction_steps.zh?.length?item.instruction_steps.zh:item.instruction_steps.en;
  return <div className="reference-detail"><div className="exercise-context"><span className="tag quiet">独立参考 · 未经个人核对</span><span>{item.equipment_label} · {item.body_part_label} · {item.target_label}</span></div>
    <h3>动作步骤{!item.instructions.zh?'（英文原文）':''}</h3>{steps?.length?<ol>{steps.map((step,index)=><li key={index}>{step}</li>)}</ol>:<p>{item.instructions.zh||item.instructions.en||'未提供文字步骤'}</p>}
    <details><summary>查看英文原文</summary><p>{item.instructions.en}</p></details><p className="muted">目标与协同肌群是数据集的分类，不代表与你已保存的动作等价，也不包含个人重量或推荐组次。</p>
    <div className="reference-source"><a href={item.source_url} target="_blank" rel="noopener noreferrer"><ExternalLink size={14}/>查看固定版本数据源</a><small>{item.copyright} · 文字资料 MIT</small><small>图片及 GIF 属于 Gym visual，当前未启用。版本 {item.commit.slice(0,12)}</small></div>
  </div>;
}

export function ReferenceModal({id,onClose}:{id:string;onClose:()=>void}) {
  // 详情按需加载，避免一次发送全部动作说明。
  const item=useResource<ReferenceDetail>(()=>api(`/reference-exercises/${encodeURIComponent(id)}`),id);
  return <Modal title={item.data?.name||'动作参考'} wide onClose={onClose}><ErrorBox error={item.error}/>{item.data?<ReferenceDetailView item={item.data}/>:!item.error&&<Loading/>}</Modal>;
}

export default function ReferenceLibrary() {
  // 分页浏览独立参考库，中文器械和部位筛选不影响个人视频 Wiki。
  const [query,setQuery]=useState(''),[bodyPart,setBodyPart]=useState(''),[equipment,setEquipment]=useState(''),[offset,setOffset]=useState(0),[selected,setSelected]=useState<ReferenceSummary|null>(null);
  const delayed=useDeferredValue(query),limit=20;
  const key=JSON.stringify([delayed,bodyPart,equipment,offset]);
  const library=useResource<ReferenceSearch>(()=>api(`/reference-exercises?query=${encodeURIComponent(delayed)}&body_part=${encodeURIComponent(bodyPart)}&equipment=${encodeURIComponent(equipment)}&offset=${offset}&limit=${limit}`),key);
  return <><SectionHead eyebrow="EXERCISE REFERENCE" title="动作参考库" subtitle="用文字步骤、器械和肌群补充知识，保留与视频讲解的区别。"/>
    <div className="reference-filters"><label><span>搜索动作</span><input aria-label="搜索参考动作" value={query} placeholder="哑铃划船 / 深蹲 / bench press…" onChange={e=>{setQuery(e.target.value);setOffset(0);}}/></label>
      <label><span>部位</span><select aria-label="参考动作部位" value={bodyPart} onChange={e=>{setBodyPart(e.target.value);setOffset(0);}}><option value="">全部部位</option>{library.data?.facets.body_part.map(part=><option value={part.value} key={part.value}>{part.label}</option>)}</select></label>
      <label><span>器械</span><select aria-label="参考动作器械" value={equipment} onChange={e=>{setEquipment(e.target.value);setOffset(0);}}><option value="">全部器械</option>{library.data?.facets.equipment.map(part=><option value={part.value} key={part.value}>{part.label}</option>)}</select></label></div>
    <ErrorBox error={library.error}/>{!library.data&&!library.error?<Loading/>:library.data&&<><p className="muted">{library.data.library_total} 个参考动作 · 匹配 {library.data.total} 个 · 文字资料 MIT</p>{library.data.items.length?<div className="library-list">{library.data.items.map(item=><button className="exercise-row" key={item.id} onClick={()=>setSelected(item)}><div className="exercise-icon"><BookOpen size={20}/></div><div><h3>{item.name}</h3><p>{item.equipment_label} · {item.body_part_label} · {item.target_label}</p>{item.name_terms.length>0&&<small>{item.name_terms.join(' · ')}</small>}</div><span className="tag quiet">参考</span></button>)}</div>:<Empty icon={<BookOpen size={32}/>} title={library.data.library_total?'没有匹配的参考动作':'参考库尚未导入'} text="调整名称或筛选条件；参考资料与保存的视频动作分别维护。"/>}
      <div className="reference-pages"><button className="button secondary" disabled={offset===0} onClick={()=>setOffset(Math.max(0,offset-limit))}><ChevronLeft size={16}/>上一页</button><span>{library.data.total?Math.floor(offset/limit)+1:0} / {Math.ceil(library.data.total/limit)}</span><button className="button secondary" disabled={offset+limit>=library.data.total} onClick={()=>setOffset(offset+limit)}>下一页<ChevronRight size={16}/></button></div></>}
    {selected&&<ReferenceModal id={selected.id} onClose={()=>setSelected(null)}/>}
  </>;
}
