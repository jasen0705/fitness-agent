import { post } from './api';
import { useState } from 'react';
import { FlaskConical } from 'lucide-react';
import { Modal, useAction } from './ui';

export default function DemoTasks({ tasks, threadId, onThread, onExecuted }: {
  tasks: Array<{ id: string; title: string }>; threadId: string; onThread: (id: string) => void; onExecuted: () => void;
}) {
  // 场景按需打开；只有明确点击场景才执行，成功后返回对应对话。
  const action = useAction();
  const [open, setOpen] = useState(false);
  return <><button className="button secondary demo-menu-trigger" onClick={() => setOpen(true)}><FlaskConical size={15}/>演示场景</button>{open&&<Modal title="演示场景" onClose={()=>setOpen(false)}><p className="muted">固定脚本重新执行，不调用外部模型。</p><div className="demo-task-buttons demo-task-list">{tasks.map(task => <button className="button secondary" key={task.id} disabled={action.busy} onClick={() => void action.act(async () => {
    const result = await post<{ thread_id: string }>(`/demo/tasks/${encodeURIComponent(task.id)}`);
    setOpen(false); onThread(result.thread_id); onExecuted();
  })}>{task.title}</button>)}{threadId.startsWith('demo-') && threadId !== 'demo-saved' && <button className="button primary" disabled={action.busy} onClick={() => void action.act(async () => { await post(`/demo/threads/${encodeURIComponent(threadId)}/next`); setOpen(false); onExecuted(); })}>继续场景下一轮</button>}</div>{action.feedback}</Modal>}</>;
}
