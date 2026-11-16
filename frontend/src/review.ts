import type { Draft, Evidence } from './types';

export type EvidencePath = Array<string | number>;
export interface ReviewEntry { key: string; path: EvidencePath; title: string; label: string; evidence: Evidence; priority: number; removeLabel?: string }

export function pendingEvidence(evidence: Evidence): boolean {
  // 人工确认不会把推断改成原视频事实，单独记录审核状态。
  return evidence.needs_review || (evidence.kind === 'inferred' && !evidence.reviewed && evidence.semantic_review?.status !== 'passed');
}

export function reviewEntries(draft: Draft, pendingOnly = true): ReviewEntry[] {
  // 参数与关系优先，普通要点和博主补充靠后；未说明的参数不生成审核任务。
  const entries: ReviewEntry[] = [];
  function add(path: EvidencePath, title: string, label: string, evidence: Evidence | null | undefined, priority: number, removeLabel?: string) {
    // 只收集实际存在的证据，保留位置供单条操作使用。
    if (evidence && (!pendingOnly || pendingEvidence(evidence))) entries.push({key:path.join('.'),path,title,label,evidence,priority,removeLabel});
  }
  for (const field of ['issues', 'overview', 'intensity'] as const) (draft[field] || []).forEach((e,i) => add([field,i], '全片说明', {issues:'内容冲突',overview:'总览',intensity:'整体安排'}[field], e, field === 'issues' ? 0 : 4));
  draft.items.forEach((item,i) => {
    const title = item.name + (item.variant ? ` · ${item.variant}` : '');
    for (const field of ['sets','reps','intensity','relationship','rationale','rest_seconds','duration_seconds'] as const) add(['items',i,field],title,{sets:'组数',reps:'每组次数',intensity:'次数 / RM',relationship:'替换关系',rationale:'安排理由',rest_seconds:'组间休息',duration_seconds:'计时参数'}[field],item[field], ['sets','reps','relationship','intensity'].includes(field) ? 1 : 3);
    item.cues.forEach((e,n) => add(['items',i,'cues',n],title,'动作要点',e,2));
    (item.source_notes || []).forEach((e,n) => add(['items',i,'source_notes',n],title,'博主补充',e,5));
  });
  (draft.combinations || []).forEach((group,i) => {
    add(['combinations',i,'sets'],group.title,'组合轮数',group.sets,1);
    add(['combinations',i,'evidence'],group.title,'组合关系',group.evidence,1,'解除此组合');
  });
  return entries.sort((a,b) => a.priority-b.priority);
}

export function updateReviewEvidence(draft: Draft, entry: ReviewEntry, evidence: Evidence | null): Draft {
  // 更新或移除一条当前证据；移除必填组合关系时解除组合，保留其动作。
  const next = structuredClone(draft);
  if (!evidence && entry.path[0] === 'combinations' && entry.path[2] === 'evidence') {
    next.combinations?.splice(Number(entry.path[1]),1); return next;
  }
  let parent = next as unknown as Record<string | number, unknown>;
  for (const part of entry.path.slice(0,-1)) parent = parent[part] as Record<string | number, unknown>;
  const last = entry.path[entry.path.length-1];
  if (!evidence && Array.isArray(parent)) parent.splice(Number(last),1);
  else parent[last] = evidence;
  return next;
}

export function confirmReviewEvidence(draft: Draft, entry: ReviewEntry): Draft {
  // 仅确认当前条目，不改来源、类型、原句和任何其他证据。
  return updateReviewEvidence(draft,entry,{...entry.evidence,reviewed:true,needs_review:false});
}

export function invalidateChangedReviews(previous: Draft, next: Draft): Draft {
  // 内容或动作语境改变时立即撤销界面上的机器通过标记；服务端仍独立验证。
  function signature(draft: Draft, entry: ReviewEntry): string {
    // 不把人工确认和机器凭据本身当作证据内容变更。
    const fields=['id','name','variant','equipment','role','stage','alternative_to','group'] as const;
    const item=entry.path[0]==='items'?draft.items[Number(entry.path[1])]:null;
    const group=entry.path[0]==='combinations'?draft.combinations?.[Number(entry.path[1])]:null;
    const context=item?fields.map(k=>item[k]??null):group?[group.kind,group.title,group.item_ids,group.item_ids.map(id=>{const member=draft.items.find(row=>row.id===id);return fields.map(k=>member?.[k]??null);})]:null;
    const evidence=Object.entries(entry.evidence).filter(([k])=>!['reviewed','needs_review','semantic_review'].includes(k)).sort(([a],[b])=>a.localeCompare(b));
    return JSON.stringify([draft.title,entry.label,context,evidence]);
  }
  const known=new Set(reviewEntries(previous,false).map(entry=>signature(previous,entry)));
  const result=structuredClone(next);
  for(const entry of reviewEntries(result,false)) {
    if(entry.evidence.semantic_review&&!known.has(signature(result,entry))) {
      entry.evidence.semantic_review=null;
      if(!entry.evidence.reviewed&&entry.evidence.kind!=='user')entry.evidence.needs_review=true;
    }
  }
  return result;
}
