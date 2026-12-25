import { useEffect, useState } from 'react';
import { CheckCircle2, Play, RefreshCw, ArrowRight, FlaskConical, ChevronRight } from 'lucide-react';
import { api, post } from './api';
import type { EvaluationCatalog, EvaluationJob, EvaluationReport } from './engineeringTypes';
import { EventSequence, statusLabel } from './RunInspector';
import { ErrorBox, Loading, SectionHead, useAction, useResource } from './ui';
import './evaluation.css';

export function evaluationCounts(report: EvaluationReport) {
  // 按本报告实际逐题结果计数；离线机制与内容核对采用不同分母。
  return { total: report.sample_count,
    passed: report.results.filter(result => result.deterministic_status === 'passed').length,
    failed: report.results.filter(result => result.deterministic_status === 'failed').length,
    unknown: report.results.filter(result => !['passed', 'failed'].includes(result.deterministic_status)).length,
    contentUnverified: report.results.filter(result => result.content_review.status === 'unverified' || !result.content_review.status).length };
}

export default function EvaluationsPage() {
  // 目录和报告读取不启动模型或评测；只有显式运行提交服务端固定套件。
  const jobs = useResource<EvaluationJob[]>(() => api('/evaluations'));
  const catalog = useResource<EvaluationCatalog>(() => api('/evaluations/catalog'));
  const [suiteId, setSuiteId] = useState('smoke'), [selected, setSelected] = useState('');
  const action = useAction(), active = jobs.data?.some(job => ['running', 'queued'].includes(job.status));
  const suite = catalog.data?.suites?.find(item => item.id === suiteId);
  const sorted = [...jobs.data || []].sort((a, b) => (b.created_at || '').localeCompare(a.created_at || ''));
  const selectedJob = sorted.find(job => job.id === selected);
  useEffect(() => { if (!selected) { const latest = sorted.find(job => job.status === 'completed'); if (latest) setSelected(latest.id); } }, [jobs.data, selected]);
  useEffect(() => { if (!active) return; const timer = setInterval(jobs.reload, 1500); return () => clearInterval(timer); }, [active]);
  return <div className="evaluation-page">
    <SectionHead eyebrow="OFFLINE" title="离线验证" subtitle="固定脚本检查业务机制，结果与真实模型基线分开统计。"><button className="button secondary" onClick={() => { jobs.reload(); catalog.reload(); }}><RefreshCw size={15}/>刷新</button></SectionHead>
    <section className="evaluation-runner"><div className="evaluation-runner-title"><span><FlaskConical size={20}/></span><div><h2>运行离线机制验证</h2><p>合成数据 · 固定脚本 · 不调用付费模型</p></div></div>
      <div className="evaluation-runner-controls"><label><span className="sr-only">评测套件</span><select aria-label="评测套件" value={suiteId} onChange={event => setSuiteId(event.target.value)} disabled={action.busy || active}>{catalog.data?.suites?.map(item => <option key={item.id} value={item.id}>{item.title} · {item.scenario_count} 个场景</option>)}</select></label><button className="button primary" disabled={action.busy || active || !suite} onClick={() => void action.act(async () => { const job = await post<EvaluationJob>('/evaluations/offline', { suite_id: suiteId }); setSelected(job.id); jobs.reload(); })}><Play size={15}/>{active ? '离线验证运行中' : '运行所选套件'}</button></div>
      <ErrorBox error={catalog.error}/>{!catalog.data && !catalog.error && <p className="fine-print">正在加载可用题集…</p>}
      {suite && <details className="evaluation-suite"><summary>{suite.description}<span>{suite.scenario_count} 个场景 <ChevronRight size={12}/></span></summary><ul>{suite.scenarios.map(scenario => <li key={scenario.id}><span>{scenario.title}</span><code>{scenario.id}</code></li>)}</ul></details>}{action.feedback}
    </section>
    <ErrorBox error={jobs.error}/><div className="evaluation-layout">
      <aside className="report-list"><h2>运行记录 <span>{jobs.data?.length ?? '—'}</span></h2>{!jobs.data && !jobs.error && <Loading/>}{jobs.data?.length === 0 && <p className="muted">还没有报告。选择套件后运行，结果会保存在这里。</p>}{sorted.map(job => <div key={job.id}><button className={`report-row ${selected === job.id ? 'selected' : ''}`} onClick={() => setSelected(job.id)} aria-current={selected === job.id ? 'true' : undefined}><strong>{job.origin === 'synthetic_demo' ? '已保存的合成报告' : catalog.data?.suites?.find(item => item.id === job.suite_id)?.title || `离线运行 ${job.id.slice(0, 8)}`}</strong><span>{statusLabel[job.status] || job.status}{job.scenario_count != null ? ` · ${job.scenario_count} 个场景` : ''}</span><small>{job.created_at ? new Date(job.created_at).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false }) : '随仓库保存'}</small></button>{job.error && <ErrorBox error={job.error}/>}</div>)}</aside>
      {selected && selectedJob?.status === 'completed' ? <ReportDetail key={selected} identity={selected}/> : <section className="evaluation-waiting">{selectedJob && ['running', 'queued'].includes(selectedJob.status) ? <><Loading/><h2>正在验证所选题集</h2><p>执行状态将自动刷新，完成后显示本次报告。</p></> : selectedJob?.status === 'failed' ? <><h2>本次评测未完成</h2><ErrorBox error={selectedJob.error}/><p>没有将失败运行计作通过。可重新显式运行，原记录会保留。</p></> : <><span className="evaluation-illustration"><FlaskConical size={33}/></span><h2>一次运行，一份可回查的证据。</h2><p>选择所需题集，从已保存报告回看结果，或显式运行一份新的验证。</p><span className="fine-print">离线业务断言通过率不代表真实模型准确率。</span></>}</section>}
    </div>
  </div>;
}

export function EvaluationSummary({ report, onCase }: { report: EvaluationReport; onCase: (identity: string) => void }) {
  // 问题清单来自具体失败断言；未运行的内容审核不伪造成优化建议。
  const counts = evaluationCounts(report);
  const issues = report.results.flatMap(result => result.checks.filter(check => check.status === 'failed').map(check => ({ id: result.scenario_id, title: result.title, name: check.name, detail: check.detail })));
  const firstUnverified = report.results.find(result => result.content_review.status === 'unverified' || !result.content_review.status);
  return <><div className="evaluation-scoreboard"><div className="evaluation-score-primary"><span>业务断言通过率</span><strong>{counts.total ? Math.round(counts.passed / counts.total * 1000) / 10 : '—'}{counts.total > 0 && <small>%</small>}</strong><p>{counts.passed} / {counts.total} 个场景通过 · {report.mode === 'offline' ? '离线机制' : '本次业务断言'}</p>{!counts.total && <p>暂无可计算的场景</p>}</div><div><span>失败场景</span><strong className={counts.failed ? 'has-failures' : ''}>{counts.failed}</strong><p>{counts.unknown} 个机制结果未验证</p></div><div><span>内容待核对</span><strong>{counts.contentUnverified}</strong><p>独立内容审核未验证的场景</p></div><div><span>本次费用</span><strong>{report.cost_cny == null ? '—' : `¥${report.cost_cny.toFixed(4)}`}</strong><p>{report.cost_cny == null ? '报告未采集费用' : '报告记录金额'}</p></div></div>
    <section className="evaluation-findings"><div className="inline-heading"><h3>需要处理</h3><span className="fine-print">直接定位到具体场景</span></div>{issues.length ? issues.slice(0, 8).map((issue, index) => <button key={`${issue.id}:${index}`} onClick={() => onCase(issue.id)}><span className="finding-marker">!</span><span><strong>{issue.title}</strong><small>{issue.name} · {issue.detail}</small></span><ArrowRight size={15}/></button>) : <p className="evaluation-no-failure"><CheckCircle2 size={16}/>本报告没有失败的业务断言。</p>}{firstUnverified && <button onClick={() => onCase(firstUnverified.scenario_id)}><span className="finding-marker unverified">?</span><span><strong>{counts.contentUnverified} 个场景的独立内容审核尚未验证</strong><small>查看输入、回答与审核范围；离线脚本输出不证明模型回答质量。</small></span><ArrowRight size={15}/></button>}{report.results.length === 0 && <p className="muted">本报告没有可展示的逐题结果。</p>}</section>
  </>;
}

export function ReportDetail({ identity }: { identity: string }) {
  // 报告按编号独立挂载，切换案例和问题定位不启动新的评测或模型请求。
  const resource = useResource<EvaluationReport>(() => api(`/evaluations/${encodeURIComponent(identity)}`));
  const [caseId, setCaseId] = useState(''), [failuresOnly, setFailuresOnly] = useState(false), report = resource.data;
  const results = report?.results.filter(result => !failuresOnly || result.deterministic_status === 'failed' || result.turns.some(turn => turn.status === 'failed' || turn.events.some(event => event.success === false))) || [];
  const current = results.find(result => result.scenario_id === caseId) || results[0];
  function focusCase(identity: string) {
    // 清除失败筛选，使未验证项也能定位；原报告保持只读。
    setFailuresOnly(false); setCaseId(identity);
  }
  return <section className="report-detail"><ErrorBox error={resource.error}/>{!report ? !resource.error && <Loading/> : <>
    <div className="inline-heading"><div><p className="eyebrow">RUN REPORT</p><h2>{report.mode === 'offline' ? '离线机制验证报告' : '运行报告'}</h2></div><span className="tag quiet">{report.mode === 'offline' ? '离线脚本' : report.mode === 'live' ? '真实模型' : '模式未采集'}</span></div>
    <dl className="report-metadata"><div><dt>运行时间</dt><dd>{report.at ? new Date(report.at).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false }) : '未采集'}</dd></div><div><dt>题集 / fixture</dt><dd>{report.configuration.controls.fixture_version ?? '未采集'}</dd></div><div><dt>范围 / 分母</dt><dd>{report.sample_count} 个场景 · {report.configuration.techniques.tool_mode || '模式未采集'}</dd></div><div><dt>运行时 / 模型</dt><dd>{report.configuration.controls.runtime_version ?? '未采集'} · {report.configuration.controls.model ?? '未采集'}</dd></div></dl>
    <EvaluationSummary report={report} onCase={focusCase}/>
    <div className="verification-dimensions"><div><strong>确定性业务断言</strong><span>逐题检查</span></div><div><strong>应用内回答审核</strong><span>逐轮查看</span></div><div><strong>独立 Judge</strong><span>{report.configuration.controls.judge === true ? '已执行 · 看逐题结果' : report.configuration.controls.judge === false ? '未执行' : '未采集'}</span></div><div><strong>人工核对</strong><span>未验证</span></div></div>
    <details><summary>复现配置与版本</summary><p className="fine-print">{report.scope}</p><dl className="parameter-list">{Object.entries(report.configuration.controls).map(([key, value]) => <div key={key}><dt>{key}</dt><dd>{value == null ? '未采集' : String(value)}</dd></div>)}</dl><p className="fine-print">{report.comparison_notice}</p></details>
    <div className="evaluation-cases-heading"><h3>逐题结果</h3><label className="retrieval-toggle"><input type="checkbox" checked={failuresOnly} onChange={event => setFailuresOnly(event.target.checked)}/><span>只看失败或阻断</span></label></div>
    <div className="case-tabs">{results.map(result => <button key={result.scenario_id} className={current?.scenario_id === result.scenario_id ? 'selected' : ''} onClick={() => setCaseId(result.scenario_id)}>{result.title || result.scenario_id}<small>{statusLabel[result.deterministic_status] || '未验证'}</small></button>)}</div>
    {!current ? <p className="muted">当前筛选没有案例。</p> : <article className="evaluation-case"><code>{current.scenario_id}</code><h3>{current.title}</h3><ul className="assertion-list">{current.checks.map((check, index) => <li key={index}><span className={`assertion-status ${check.status}`}>{statusLabel[check.status] || '未验证'}</span><div><strong>{check.name}</strong><p>{check.detail}</p></div></li>)}</ul>
      <p>独立内容审核：{statusLabel[current.content_review.status] || '未验证'} · {current.content_review.reason}</p>{current.content_review.issues?.map((issue, index) => <p key={index}>{issue}</p>)}
      {current.turns.map((turn, index) => <details className="evaluation-turn" key={index}><summary>第 {index + 1} 轮 · {turn.prompt}</summary><p className="fine-print">执行 {statusLabel[turn.status] || turn.status} · 应用审核 {statusLabel[turn.quality || ''] || '未采集'}</p><p className="readable-pre">{turn.answer || '未采集回答'}</p><EventSequence events={turn.events}/><h4>知识与检索来源</h4>{turn.retrieval_evidence?.length ? turn.retrieval_evidence.map((source, number) => <div className="evaluation-source" key={number}><strong>{source.title}</strong><blockquote>{source.quote}</blockquote><p className="mono fine-print">来源 {source.source_id} · 版本 {source.source_version}</p></div>) : <p className="fine-print">{turn.retrieval_evidence == null ? '本报告未采集检索来源原文' : '本轮检索没有命中有效资料'}。</p>}<h4>时间戳证据</h4>{turn.evidence?.length ? turn.evidence.map((evidence, number) => <div key={number}><blockquote>{evidence.quote || evidence.value}</blockquote><p className="fine-print">来源 {evidence.source_id || '未采集'} · {evidence.start_seconds == null ? '时间点未采集' : `${evidence.start_seconds}–${evidence.end_seconds ?? '未采集'} 秒`} · {evidence.kind} · {evidence.reviewed ? '已人工核对' : evidence.needs_review ? '待核对' : '未记录人工核对'}</p></div>) : <p className="fine-print">{turn.evidence == null ? '本报告未采集可展示证据' : '本轮没有视频证据卡'}。</p>}</details>)}
    </article>}
  </>}</section>;
}
