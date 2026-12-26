import type {ChatTurn} from './types';

const TOKEN_KEY = 'fitness-agent-access-token';
const WORKSPACE_KEY = 'fitness-agent-workspace';
const API_ORIGIN = typeof __LIANJI_API_ORIGIN__ === 'string' ? __LIANJI_API_ORIGIN__ : '';
export function apiUrl(path:string) {
  // 免费云入口保留同源 API 转发；自有 HTTPS 后端可配置公开来源直连。
  return `${API_ORIGIN}/api${path}`;
}
// 从会话存储中读取访问令牌
export const token = () => sessionStorage.getItem(TOKEN_KEY) || '';
export async function selectWorkspace(workspaceId?:string) {
  // 已验证身份才切换草稿命名空间；Cookie 登录使用后端返回的非秘密身份摘要。
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(token()));
  const workspace = workspaceId||Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
  if (sessionStorage.getItem(WORKSPACE_KEY) !== workspace) sessionStorage.removeItem('fitness-current-chat');
  sessionStorage.setItem(WORKSPACE_KEY, workspace);
}
export function draftKey(context: string) {
  // 已验证的工作空间下保存草稿；旧版无身份草稿留存但不自动展示。
  return `fitness-compose:${sessionStorage.getItem(WORKSPACE_KEY) || 'unverified'}:${context}`;
}
export function appendChatDraft(prompt: string) {
  // 尚未进入对话时先分配主题编号，实际创建沿用此编号，避免写进旧的 legacy 草稿。
  const threadId = sessionStorage.getItem('fitness-current-chat') || crypto.randomUUID();
  const key = draftKey(`thread:${threadId}`), previous = sessionStorage.getItem(key);
  sessionStorage.setItem(key, previous ? `${previous}\n\n${prompt}` : prompt);
  return threadId;
}
export async function logout() {
  // 服务端清除 HttpOnly Cookie 后退出当前页面，保留已经保存的记录及各身份草稿。
  await api('/auth/session',{method:'DELETE'});
  sessionStorage.removeItem(TOKEN_KEY);
  window.location.reload();
}
export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
// 发送带鉴权的 API 请求并处理错误与响应
  const headers = new Headers(init.headers);
  if (token()) headers.set('X-Access-Token', token());
  if (init.body && !(init.body instanceof FormData)) headers.set('Content-Type', 'application/json');
  const response = await fetch(apiUrl(path), { ...init, headers });
  if (response.status === 401) { window.dispatchEvent(new Event('auth-required')); throw Object.assign(new Error('请从你的私密入口重新打开练记。'),{status:401}); }
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(typeof body.detail === 'string' ? body.detail : body.detail ? JSON.stringify(body.detail) : `请求失败（${response.status}）`);
  }
  if (response.status === 204) return undefined as T;
  return response.json() as Promise<T>;
}
export const post = <T>(path: string, body: unknown = {}) => api<T>(path, { method: 'POST', body: JSON.stringify(body) });
// 发送 POST 请求
export const put = <T>(path: string, body: unknown) => api<T>(path, { method: 'PUT', body: JSON.stringify(body) });
// 发送 PUT 请求
export async function streamTurn(turnId:string,onTurn:(turn:ChatTurn)=>void,signal:AbortSignal):Promise<void> {
  // 用设备会话或兼容访问头接收只读回答快照；支持分片 UTF-8、换行边界与页面离开取消。
  const response=await fetch(apiUrl(`/chat/${encodeURIComponent(turnId)}/stream`),{headers:{'X-Access-Token':token()},signal});
  if(response.status===401){window.dispatchEvent(new Event('auth-required'));throw Object.assign(new Error('请从你的私密入口重新打开练记。'),{status:401});}
  if(!response.ok||!response.body)throw new Error(`流式连接失败（${response.status}）`);
  const reader=response.body.getReader(),decoder=new TextDecoder();let buffer='';
  try{
    while(true){
      const {value,done}=await reader.read();buffer+=decoder.decode(value,{stream:!done});
      let boundary:RegExpExecArray|null;
      while((boundary=/\r?\n\r?\n/.exec(buffer))){
        const frame=buffer.slice(0,boundary.index);buffer=buffer.slice(boundary.index+boundary[0].length);
        const lines=frame.split(/\r?\n/),event=lines.find(line=>line.startsWith('event:'))?.slice(6).trim();
        const data=lines.filter(line=>line.startsWith('data:')).map(line=>line.slice(5).replace(/^ /,'')).join('\n');
        if(event==='done')return;
        if(event==='turn'&&data){const turn=JSON.parse(data) as ChatTurn;if(turn.id!==turnId||!Array.isArray(turn.steps)||typeof turn.status!=='string')throw new Error('流式快照格式错误');onTurn(turn);}
      }
      if(done)throw new Error('流式连接已断开');
    }
  }finally{await reader.cancel().catch(()=>{});reader.releaseLock();}
}
export async function downloadWiki() {
// 导出动作资料库压缩包并触发浏览器下载
  const response = await fetch(apiUrl('/export/wiki'), { headers: { 'X-Access-Token': token() } });
  if (!response.ok) throw new Error('导出失败，请检查服务连接。');
  const url = URL.createObjectURL(await response.blob());
  const a = document.createElement('a'); a.href = url; a.download = '练记-动作资料库.zip'; a.click(); URL.revokeObjectURL(url);
}
