# 本地网页字体

- Inter Variable：来源 https://rsms.me/inter/ ，原始 WOFF2 未修改。
- Noto Sans SC 400–600：来源 Google Fonts 官方 CSS，保持原始 WOFF2 和 Unicode 范围；浏览器按页面文字选择需要的分片。
- `sources.json` 记录下载来源、日期、字节数及 SHA-256。字体均保留 OFL 1.1 许可；发布构建同时包含 `/assets/font-licenses/` 中的许可副本。
- 字体由本机服务提供，浏览器不访问外部字体 CDN。分片采用 `font-display: swap`，加载期间可用系统回退字体。
