export interface RetrievedSource {
  id:string;collection:'dialogue'|'training_feedback'|'personal_notes'|'memories'|'knowledge';source_id:string;
  source_version:string;title:string;event_date:string;known_at:string|null;quote:string;rank_score?:number;
  metadata:{kind?:string;verified?:boolean;estimated?:boolean;resolved?:boolean;valid_until?:string|null};
}
export interface RetrievalResult {items:RetrievedSource[];method?:string;degradation?:string|null;coverage?:{eligible:number;indexed:number};index?:{oversize_sentences_omitted:number};candidate_pool?:{candidate_truncated:boolean}}
const labels={dialogue:'历史原话',training_feedback:'训练反馈',personal_notes:'个人记录',memories:'已确认记忆',knowledge:'动作资料'};

export function RetrievalEvidence({result,onRead}:{result:RetrievalResult;onRead:(text:string)=>void}){
  // 展示检索时的来源摘录，用户可要求重查当前状态；旧卡不能冒充实时记录。
  const multiple=result.method?.startsWith('multiquery_'),method=result.method?.replace(/^multiquery_/,'');
  return <details className="agent-source-list retrieval-sources"><summary>回看检索依据（{result.items.length}）</summary>
    {result.method&&<p className="fine-print">{multiple&&'多说法查询 · '}{method==='hybrid_rrf60_rerank'?'词法与向量混合检索 · 已重排':method==='hybrid_rrf60'?'词法与向量混合检索':'本地词法检索'}</p>}
    {result.degradation&&<p className="fine-print">{result.degradation}</p>}
    {result.coverage&&<p className="fine-print">选定范围向量覆盖：{result.coverage.indexed}/{result.coverage.eligible} 段</p>}
    {result.candidate_pool?.candidate_truncated&&<p className="fine-print">候选达到本次上限，结果可能遗漏；可缩小日期或使用更具体的查询。</p>}
    {!result.items.length&&<p className="muted">所选范围内没有匹配资料。可尝试更具体的动作、事件或日期。</p>}
    {result.items.map(item=><article className="agent-evidence" key={item.id}><strong>{item.title}</strong><p className="fine-print">{labels[item.collection]}{item.event_date&&` · ${item.event_date}`}{item.metadata.verified===false&&' · 未人工核对'}{item.metadata.estimated&&' · 包含估计'}</p><blockquote style={{whiteSpace:'pre-wrap',overflowWrap:'anywhere'}}>{item.quote}</blockquote>
      {item.metadata.kind==='body_status'&&<p className="fine-print">历史身体描述，不能直接当作当前限制。</p>}
      <button className="text-button" onClick={()=>onRead(`请核对这条资料的当前内容和状态（引用编号：${item.id}）${item.metadata.kind==='body_status'?'，这次查询我已授权的身体描述':''}，说明是否仍可用或已变化。`)}>核对当前来源</button>
      {item.rank_score != null && <p className="fine-print">排序分数（{method==='lexical_fts5_bm25'?'-BM25':method==='lexical_rrf60'||method==='hybrid_rrf60'?'RRF 排名融合':'检索排序'}）：{item.rank_score} · 不是答案正确率</p>}
      <details><summary>出处信息</summary><p className="fine-print">来源编号：{item.source_id}<br/>保存版本：{item.source_version.slice(0,12)}<br/>事件日期：{item.event_date||'未采集'}<br/>记录知晓时间：{item.known_at||'未采集'}<br/>有效至：{item.metadata.valid_until||'未采集'}</p></details></article>)}
    {!!result.index?.oversize_sentences_omitted&&<p className="fine-print">有 {result.index.oversize_sentences_omitted} 个超长句段未进入索引，当前检索不能视为完整覆盖。</p>}
    <p className="fine-print">以上是本次检索时的资料摘录，记录更正或权限变化后需重新核对。</p></details>;
}
