import { defineConfig,loadEnv } from 'vite';
import react from '@vitejs/plugin-react';
import { VitePWA } from 'vite-plugin-pwa';

export default defineConfig(({mode})=>{
  // VITE 变量会进入客户端，仅允许公开的 API 来源，禁止在这里配置模型密钥。
  const origin=(loadEnv(mode,'.','VITE_').VITE_API_ORIGIN||'').trim().replace(/\/$/,'');
  if(origin){
    const url=new URL(origin),local=url.protocol==='http:'&&['localhost','127.0.0.1'].includes(url.hostname);
    if((url.protocol!=='https:'&&!local)||url.username||url.password||url.pathname!=='/'||url.search||url.hash)throw new Error('VITE_API_ORIGIN 须为 HTTPS 来源，本机可用 HTTP 回环地址');
  }
  return {
  define:{__LIANJI_API_ORIGIN__:JSON.stringify(origin)},
  plugins: [react(), VitePWA({
    registerType: 'prompt',
    injectRegister: false,
    includeAssets: ['apple-touch-icon.png'],
    manifest: {
      id: '/', name: '练记 · 训练与饮食助手', short_name: '练记', lang: 'zh-CN',
      description: '记录训练与饮食，和了解你的 Agent 一起持续进步。',
      start_url: '/?boardStyle=overview', scope: '/', display: 'standalone',
      background_color: '#f5f7fa', theme_color: '#ffffff',
      icons: [
        {src: '/icons/pwa-192.png', sizes: '192x192', type: 'image/png'},
        {src: '/icons/pwa-512.png', sizes: '512x512', type: 'image/png'},
        {src: '/icons/pwa-maskable-512.png', sizes: '512x512', type: 'image/png', purpose: 'maskable'},
      ],
    },
    workbox: {
      // 仅缓存发布的界面文件；聊天、附件和健康数据的请求直接走网络。
      globPatterns: ['**/*.{js,css,html,woff2,png,svg}'],
      navigateFallbackDenylist: [/^\/api(?:\/|$)/],
      cleanupOutdatedCaches: true,
    },
    devOptions: {enabled: false},
  })],
  server: {proxy: {'/api': 'http://127.0.0.1:8765'}},
  build: {outDir: 'dist'},
  };
});
