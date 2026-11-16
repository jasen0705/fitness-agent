import {useEffect,useState} from 'react';
import {RefreshCw,WifiOff,X} from 'lucide-react';
import {useRegisterSW} from 'virtual:pwa-register/react';
import './pwa.css';

export default function PwaStatus() {
  // 更新由本人点击触发，避免自动刷新打断正在编辑的消息或训练记录。
  const [online,setOnline]=useState(navigator.onLine);
  const {needRefresh:[needRefresh,setNeedRefresh],updateServiceWorker}=useRegisterSW();
  useEffect(()=>{
    const update=()=>setOnline(navigator.onLine);
    window.addEventListener('online',update);window.addEventListener('offline',update);
    return()=>{window.removeEventListener('online',update);window.removeEventListener('offline',update);};
  },[]);
  if(online&&!needRefresh)return null;
  return <aside className="pwa-status" aria-label="练记连接与更新" role="status">
    {!online?<><WifiOff size={17}/><span>当前离线，联网后可继续对话和保存记录。</span></>:<><RefreshCw size={17}/><span>练记有新版本，保存当前内容后再更新。</span><button onClick={()=>void updateServiceWorker(true)}>更新</button><button className="pwa-dismiss" aria-label="稍后更新" onClick={()=>setNeedRefresh(false)}><X size={15}/></button></>}
  </aside>;
}

export function PwaInstallHelp() {
  // iOS 使用 Safari 系统菜单安装，独立窗口运行时隐藏安装说明。
  const [installed]=useState(()=>window.matchMedia('(display-mode: standalone)').matches||Boolean((navigator as Navigator&{standalone?:boolean}).standalone));
  return <section className="settings-card"><h3>{installed?'已添加到桌面':'添加到 iPhone 桌面'}</h3><p className="muted">{installed?'从桌面打开练记，继续你的训练和饮食记录。':'用 Safari 打开练记网址，点击分享按钮，选择“添加到主屏幕”，然后从桌面图标打开。'}</p><p className="fine-print">聊天、图片识别和记录保存需要联网。</p></section>;
}
