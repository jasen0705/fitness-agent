import { api, post } from './api';
import { ErrorBox, useAction, useResource } from './ui';

type SyncStatus = {
  enabled: boolean; configured: Record<string, boolean>; health_days: number; training_days: number;
  worker: {status: string; checked_at: string} | null;
  queue: Array<{id: string; status: string; error?: string}>;
  reports: Array<{id: string; text: string; send_status: string; send_error?: string}>;
  notice: string;
};

const states: Record<string,string> = {ready:'等待睡眠更新',disabled:'已停用',needs_credentials:'待填写密钥',
  configuration_error:'配置需要检查',pending:'等待处理',running:'正在同步和生成',done:'推送已受理',failed:'处理失败',
  needs_attention:'需要检查推送',not_sent:'尚未发送',sending:'发送中或进程曾中断',unknown:'发送结果不明',
  accepted:'PushPlus 已受理，送达未验证',delivered:'已确认送达',rejected:'PushPlus 拒绝发送'};

export default function DailySync() {
  // 展示真实同步状态与已保存日报；读取页面不启动付费调用或发送微信。
  const resource = useResource<SyncStatus>(()=>api('/daily-sync'));
  const action = useAction();
  const data = resource.data;
  return <section className="settings-card"><div className="inline-heading"><h3>每日健康同步</h3>
    <button className="button secondary" onClick={()=>void resource.reload()}>刷新状态</button></div>
    <p className="muted">iOS 睡眠更新 → 训记与健康历史 → Agent 日报 → 微信</p>
    <ErrorBox error={resource.error}/>{action.feedback}{data && <>
      <p>{data.enabled ? (states[data.worker?.status || ''] || '接收器未报告运行状态') : '尚未启用'}</p>
      <ul>{Object.entries({xunji_api_key:'训记 API Key',pushplus_token:'PushPlus Token',health_token:'手机上传令牌'}).map(([key,label])=>
        <li key={key}>{label}：{data.configured[key]?'已配置':'未配置'}</li>)}</ul>
      <p>健康快照 {data.health_days} 天 · 训记快照 {data.training_days} 天</p>
      {data.worker && <p className="fine-print">接收器最后检查：{new Date(data.worker.checked_at).toLocaleString()}</p>}
      {data.queue.filter(row=>row.status!=='done').map(row=><div key={row.id}><p>{row.id} · {states[row.status] || row.status}{row.error && `：${row.error}`}</p>
        {(row.status==='failed' || row.status==='needs_attention') &&
          !data.reports.some(report=>report.id===row.id && ['unknown','sending','accepted','delivered'].includes(report.send_status)) &&
          <button className="button secondary" disabled={action.busy} onClick={()=>void action.act(async()=>{await post(`/daily-sync/${row.id}/retry`,{});resource.reload();})}>重试此日报</button>}</div>)}
      {data.reports.map(report=><details key={report.id}><summary>{report.id} 日报 · {states[report.send_status] || report.send_status}</summary>
        <p style={{whiteSpace:'pre-wrap'}}>{report.text}</p>{report.send_error && <p role="alert">{report.send_error}</p>}</details>)}
      <p className="fine-print">{data.notice}</p>
      <p className="fine-print">先在电脑上运行私密配置脚本，再在 iOS App 授权健康读取。安装说明：docs/daily-health-sync.md。后台送达时间由 iOS 调度。</p>
    </>}
  </section>;
}
