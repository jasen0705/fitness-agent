import type {Plan} from './types';
import {Modal} from './ui';
import type {Clip} from './ui';
import {PreparePlan} from './Sheets';

export default function TrainingSetupModal({plan,onClose,onSession,initialChoices}: {plan:Plan;initialChoices?:Record<string,string>;onClose:()=>void;onSession:(id:string)=>void;onPlay:(clip:Clip)=>void}) {
  // 原方案入口统一进入持久化训练单，不再绕过就绪检查直接开始。
  return <Modal title="准备这次训练" wide onClose={onClose}><PreparePlan initialChoices={initialChoices} plan={plan} onSession={onSession}/></Modal>;
}
