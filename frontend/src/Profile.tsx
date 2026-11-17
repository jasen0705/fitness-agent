import { useEffect, useState } from 'react';
import { CheckCircle2, Circle, LogOut, Save, Wallet } from 'lucide-react';
import { api, logout, put } from './api';
import type { Profile as ProfileData, Status } from './types';
import { ErrorBox, Loading, Modal, SectionHead, useAction, useResource } from './ui';
import Memories from './Memories';
import RetrievalSettings from './RetrievalSettings';
import DailySync from './DailySync';
import {PwaInstallHelp} from './PwaStatus';
import type { ProfileSection } from './navigation';

export default function ProfilePage({section='details'}:{section?:ProfileSection}) {
// 我的资料页面展示个人档案与服务状态，导航子入口定位到相应区域。
  const profile = useResource<ProfileData>(() => api('/profile')); const status = useResource<Status>(() => api('/status'));
  const [memoriesOpen, setMemoriesOpen] = useState(false);
  const access=useAction();
  useEffect(()=>{const frame=requestAnimationFrame(()=>document.getElementById(`profile-${section}`)?.scrollIntoView({block:'start'}));return()=>cancelAnimationFrame(frame);},[section,!!status.data,!!profile.data]);
  return <><SectionHead eyebrow="BUILT AROUND YOU" title="我的资料" subtitle="按需要填写，让调整建议更贴近你的实际情况。"><button className="button secondary" onClick={() => setMemoriesOpen(true)}>助手记忆</button></SectionHead>{memoriesOpen && <Modal title="助手记忆" wide onClose={() => setMemoriesOpen(false)}><Memories/></Modal>}<div className="settings-layout"><section id="profile-details" className="profile-anchor"><ErrorBox error={profile.error}/>{profile.data ? <ProfileForm initial={profile.data}/> : !profile.error && <Loading/>}</section><aside className="settings-aside profile-anchor" id="profile-services">{status.data && <><PwaInstallHelp/><Budget status={status.data}/><ServiceStatus status={status.data}/><DailySync/><RetrievalSettings/></>}<ErrorBox error={status.error}/><div className="settings-card profile-anchor" id="profile-access"><h3>私人访问</h3><p className="muted">这台设备会自动记住登录状态。换设备或清除浏览器数据后，重新打开你的私密链接即可。</p><button className="button secondary" disabled={access.busy} onClick={() => void access.act(logout)}><LogOut size={16}/>退出当前设备</button>{access.feedback}</div></aside></div></>;
}
function ServiceStatus({ status }: { status: Status }) {
  // 只展示对话服务的实际模型和配置状态，密钥始终留在后端。
  const chatReady = status.chat_configured ?? status.configured;
  return <div className="settings-card"><h3>服务状态</h3>
    <p className={`service-state ${chatReady ? 'ready' : ''}`}>{chatReady ? <CheckCircle2 size={17}/> : <Circle size={17}/>}对话助手{chatReady ? '已配置' : '待配置'}</p>
    {status.models && <p className="fine-print">主 Agent 与子 Agent：<strong>{status.models.chat}</strong></p>}
    {status.decision && <><p className="fine-print">决策辅助：<strong>{status.decision.provider} · {status.decision.model}</strong> · {status.decision.enabled?'已启用':'未启用'}</p><p className="fine-print">{status.decision.configuration_message}</p></>}
    {!chatReady && <><p className="muted">在电脑上补齐对话配置并重启服务。</p><ul className="config-missing">{(status.chat_missing_config ?? status.missing_config).map(c => <li key={c}>{c}</li>)}</ul></>}
  </div>;
}
function Budget({ status }: { status: Status }) {
// 展示本月模型预算使用情况
  const budget = status.budget; const total = budget.spent + budget.reserved; const warning = total >= budget.warning;
  return <div className="settings-card budget-card"><div className="inline-heading"><h3>本月模型预算</h3><Wallet size={18}/></div><p className="budget-total">¥{budget.spent.toFixed(2)}<span> / ¥{budget.limit.toFixed(0)}</span></p><div className="budget-track" role="meter" aria-label="本月已用预算" aria-valuemin={0} aria-valuemax={budget.limit} aria-valuenow={Math.min(total, budget.limit)}><span className={warning ? 'warn' : ''} style={{ width: `${Math.min(100, budget.limit ? total / budget.limit * 100 : 0)}%` }}/></div><div className="budget-details"><span>处理中预留</span><strong>¥{budget.reserved.toFixed(2)}</strong></div><div className="budget-details"><span>剩余额度</span><strong>¥{Math.max(0, budget.limit - total).toFixed(2)}</strong></div>{warning && <p className="budget-warning">已达到 ¥{budget.warning} 提醒线。超出剩余额度的任务不会启动。</p>}<p className="fine-print">这里显示估算费用，实际账单以模型服务商为准。</p></div>;
}
function ProfileForm({ initial }: { initial: ProfileData }) {
// 编辑并保存个人训练档案表单
  const [form, setForm] = useState(initial), [equipment, setEquipment] = useState((initial.equipment || []).join('，')); const action = useAction();
  const textField = (name: keyof ProfileData, value: string) => setForm(prev => ({ ...prev, [name]: value }));
  // 更新表单中的文本字段
  const numberField = (name: keyof ProfileData, value: string) => setForm(prev => ({ ...prev, [name]: value === '' ? null : Number(value) }));
  // 更新表单中的数字字段
  return <form className="profile-form" onSubmit={e => { e.preventDefault(); void action.act(async () => { await put('/profile', { ...form, equipment: equipment.split(/[,，]/).map(s => s.trim()).filter(Boolean) }); }, '个人资料已保存。'); }}><div className="form-section"><h2>训练背景</h2><label><span>健身经历</span><input value={form.experience || ''} onChange={e => textField('experience', e.target.value)} placeholder="例如：练了半年，每周 3 次"/></label><label><span>当前目标</span><textarea rows={2} value={form.goal || ''} onChange={e => textField('goal', e.target.value)} placeholder="例如：稳定训练习惯，提高背部力量"/></label><div className="field-grid"><label><span>身高 cm</span><input type="number" min="1" max="300" step="0.1" value={form.height_cm ?? ''} onChange={e => numberField('height_cm', e.target.value)}/></label><label><span>体重 kg</span><input type="number" min="1" max="500" step="0.1" value={form.weight_kg ?? ''} onChange={e => numberField('weight_kg', e.target.value)}/></label></div></div><div className="form-section"><h2>现实条件</h2><label><span>可用器械（逗号分隔）</span><input value={equipment} onChange={e => setEquipment(e.target.value)} placeholder="哑铃，杠铃，高位下拉机…"/></label><label><span>每次可训练时间（分钟）</span><input type="number" min="1" max="1440" value={form.available_minutes ?? ''} onChange={e => numberField('available_minutes', e.target.value)}/></label><label><span>活动范围与动作限制</span><textarea rows={3} value={form.limitations || ''} onChange={e => textField('limitations', e.target.value)} placeholder="记录已经知道的活动限制，或专业人士建议避免的动作。"/></label><label><span>与训练有关的健康备注</span><textarea rows={3} value={form.medical_notes || ''} onChange={e => textField('medical_notes', e.target.value)} placeholder="可选。只填写你希望在调整建议中考虑的信息。"/></label><p className="fine-print">这些信息用于约束训练建议，不用于诊断或自动制定康复方案。</p></div>{action.feedback}<button className="button primary" type="submit" disabled={action.busy}><Save size={17}/>{action.busy ? '保存中…' : '保存个人资料'}</button></form>;
}
