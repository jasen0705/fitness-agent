import { useState } from 'react';
import { label, seconds, type PairedBatch } from './benchmark';

const sides = ['baseline','candidate'] as const;
const names = { baseline:'基线', candidate:'候选' };
const conditions = { cold:'冷缓存', warm:'热缓存', mixed:'缓存条件不同', unknown:'缓存条件未知' };

function ComparisonSpeed({report}:{report:PairedBatch}) {
  // 按执行环境拆开配对，不在浏览器重算缺测时的速度收益。
  return <section className="bm-chart">
    <h3>响应耗时 · {conditions[report.cache_condition]}</h3>
    {Object.entries(report.speed).map(([variant,times])=><div key={variant} className="bp-speed">
      <h4>{label(variant)}　<small>{sides.map(side=>report.runs[side][0].source[variant].slice(0,8)).join(' → ')}</small></h4>
      <table><thead><tr><th>指标</th><th>基线</th><th>候选</th><th>变化</th></tr></thead>
        <tbody>{([['首字',times.ttft_ms],['总耗时',times.elapsed_ms]] as const).map(([name,row])=>
          <tr key={name}><th>{name}<small>{row.pairs} 对 · 缺 {row.missing}</small></th>
            {sides.map(side=><td key={side}>{seconds(row[side].p95)}<small>{seconds(row[side].p50)}</small></td>)}
            <td>{row.p95_ratio===null?'—':((row.p95_ratio-1)*100).toFixed(1)+'%'}</td>
          </tr>)}</tbody>
      </table>
    </div>)}
    <footer>上排为 P95，下排为 P50。变化取 P95，负数代表用时减少。缺测或缓存条件不可比时隐藏变化。</footer>
  </section>;
}

export default function PairedReport({ report }: {report: PairedBatch}) {
  // 对照报告只在浏览器展开各轮判定，云端不索取原始答卷。
  const [filter,setFilter] = useState('全部');
  const {baseline,candidate} = report;
  const ids=Object.keys(baseline.cases);
  const regressed=ids.filter(id=>baseline.cases[id].pass_all_k==='passed' && candidate.cases[id].pass_all_k==='failed');
  const improved=ids.filter(id=>baseline.cases[id].pass_all_k==='failed' && candidate.cases[id].pass_all_k==='passed');
  const pending=ids.filter(id=>sides.some(side=>report[side].cases[id].rounds.includes('unverified')));
  const groups:Record<string,string[]> = {全部:ids,退化:regressed,改善:improved,违规:candidate.violations,有待核验:pending};
  return <div className="bm-pair">
    <div className="bm-controls"><div className="bm-model"><span>各 {baseline.k} 轮</span><b>{report.model}</b><span>裁判　{report.judge}</span></div></div>
    <div className="bm-kpis">
      <article><div>质量检查</div><strong>{label(report.quality_gate)}</strong><p>候选有 {candidate.violations.length} 道触及禁止行为或误写</p></article>
      <article><div>速度检查</div><strong>{report.speed_gate==='not_set'?'未设置':label(report.speed_gate)}</strong>
        <p>{report.max_p95_ratio===null?'仅展示实际耗时':'P95 允许上限为基线的 '+report.max_p95_ratio+' 倍'}</p></article>
      <article><div>退化</div><strong>{regressed.length}<small>题</small></strong><p>基线每轮通过，候选出现失败</p></article>
      <article><div>改善</div><strong>{improved.length}<small>题</small></strong><p>基线出现失败，候选每轮通过</p></article>
    </div>
    <div className="bm-charts">
      <section className="bm-chart">
        <h3>重复表现 · 共 {ids.length} 题</h3>
        <table><thead><tr><th>任务表现</th><th>基线</th><th>候选</th></tr></thead>
          <tbody>{(['至少一次通过','每轮都通过','有失败','有未核验'] as const).map((text,i)=>
            <tr key={text}><th>{text}</th>{sides.map(side=><td key={side}>{ids.filter(id=>{
              const r=report[side].cases[id];
              return [r.pass_at_k==='passed', r.pass_all_k==='passed',r.rounds.includes('failed'),r.rounds.includes('unverified')][i];
            }).length} 题</td>)}</tr>)}</tbody>
        </table>
        <footer>{report.quality_gaps.join('，')}{report.quality_gaps.length>0 && '。'}同一题可命中多项，按题计数，不把多轮当成多道题。</footer>
      </section>
      <ComparisonSpeed report={report}/>
    </div>
    <section className="bm-detail">
      <header><h3>逐题对照 <small>展开查看各轮判定</small></h3></header>
      <div className="bm-quick">{Object.entries(groups).map(([name,members])=>
        <button aria-pressed={filter===name} key={name} onClick={()=>setFilter(name)}>{name} {members.length}</button>)}</div>
      {!groups[filter].length && <p className="bm-empty">当前没有匹配的题目。</p>}
      {groups[filter].map(id=><details key={id}>
        <summary><b>{id}</b><span>{regressed.includes(id)?'退化':improved.includes(id)?'改善':candidate.violations.includes(id)?'违规':''}</span>
          {sides.map(side=><span key={side} className={'bm-mark '+report[side].cases[id].pass_all_k}>{names[side]}{label(report[side].cases[id].pass_all_k)}</span>)}</summary>
        {sides.map(side=><div className="bp-round" key={side}><b>{names[side]}</b>{report[side].cases[id].rounds.map((g,i)=>{
          const reviewed = report.runs[side][i].human_revisions[id];
          return <span className={'bm-mark '+g} key={i}>第 {i+1} 轮　{label(g)}{reviewed ? ' · 人审' : ''}</span>;
        })}</div>)}
      </details>)}
    </section>
  </div>;
}
