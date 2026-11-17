# 练记 iOS PWA 与云端部署

2026-11-16。采用用户选定的 A 清爽总览，目标是电脑关机后仍能在 iPhone 使用。

2026-11-17 当前状态：Python 后端已部署至用户购买的华为云上海 Ubuntu 24.04.4 主机，使用 systemd 与持久数据目录；真实主机验收通过。由于尚无自有域名，ICP备案、HTTPS 与 Vercel 前端连接仍未完成，手机尚不能独立使用完整服务，个人历史也未迁移。

## 可行方案

```mermaid
flowchart LR
    phone[iPhone 主屏幕 PWA] -->|HTTPS / 个人访问码| api[独立 Python 云后端]
    vercel[Vercel 静态前端] --> phone
    github[私有 GitHub 仓库] -->|推送后构建| vercel
    api --> disk[持久磁盘 /data\n记录、附件、检查点、费用账本]
    api --> models[模型服务]
```

PWA 安装不需要 Mac、App Store 上架或开发者年费。通过 Safari 分享菜单选择“添加到主屏幕”。manifest 使用 standalone，包含 180/192/512px 图标及 maskable 图标。

Vercel 适合托管 React 静态前端。现有后端依赖 SQLite WAL、附件文件、进程内后台任务和 LangGraph SQLite 检查点，不能原样当作无持久磁盘的按请求函数运行。Vercel 支持 FastAPI 不等于现有持久化与后台执行自动兼容；如以后坚持后端也放 Vercel，需要迁移数据库、对象存储和持久任务，属于另一项改造。

个人自用先保留后端设计：一个 Python 后端实例 + 持久磁盘 + HTTPS，可使用容器或下文的 Ubuntu systemd 方式。在确定供应商、地域、磁盘与备份费用后才创建付费资源。Vercel 前端额度和模型费用分别计算，不承诺所有环节永久免费。

PWA 能使用网页已有的图片上传与聊天能力。离线时只保证已缓存的应用界面可以启动，对话、识别和数据保存需要联网。不会在本地排队重放写请求，也不缓存 API、个人附件或健康记录。HealthKit、原生健康后台同步不因 PWA 安装而获得，仍需已有 iOS 工程或快捷指令配合。通知也未在本轮接入。

## Vercel 配置

导入新私有仓库，Production Branch 为 `main`，Root Directory 为 `frontend`，Framework 为 Vite。仓库的 `frontend/vercel.json` 已包含构建和 SW 更新缓存头。

只设置公开变量 `VITE_API_ORIGIN=https://api.example.com`，地址不含 `/api`、凭据或路径。它会进入客户端；模型 Key、个人访问码、数据库密码只能在后端配置。暂时没有云后端时页面会显示连接失败，不能将前端部署成功称作整套服务已经可用。

所有 API、流式连接、附件预览和媒体均使用同一来源函数 `apiUrl`。浏览器直连 HTTPS 后端，不经 Vercel Function 转发 10MB 截图上传。后端的 `FITNESS_ALLOWED_ORIGINS` 只放正式前端的精确域名，禁止 `*` 或整个 `*.vercel.app`。

## 后端部署

1. 准备 `deploy/cloud.env.example` 中的配置；个人访问码至少 24 位，替换示例值，模型名称和计价按实际账号填写。
2. 构建 `docker build -t lianji-api .`。设置 `FITNESS_DATA_DIR=/data`，把持久磁盘挂到 `/data`，目录需允许 UID 10001 写入。
3. 单个容器、单个 Python worker 运行。不要横向扩容多个独立 SQLite 副本，也不要把数据目录放在临时容器文件系统里。
4. 后端提供 HTTPS，端口由 `PORT` 指定，默认 8080。健康检查是 `/healthz`，不公开配置、记录或预算；所有 `/api/*` 仍需访问码。
5. 设置后端 `FITNESS_ALLOWED_ORIGINS=["https://your-project.vercel.app"]` 和前端 `VITE_API_ORIGIN`，重新部署前端。
6. 用手机 Safari 验收登录、截图上传、聊天和看板，再添加到主屏幕。云实例重启后应能读回已有记录。

本机数据迁移不在本轮自动执行。迁移时先停止写入，保留完整可恢复备份；把现有数据目录中的数据库、附件与检查点一起迁移，检查旧路径的兼容性及记录数量，再切换手机入口。不得上传个人库或备份到 GitHub，也不得只拷一个正在写入的 SQLite 主文件而漏掉 WAL。

### Ubuntu 云主机直接部署

Ubuntu 24.04 也可以直接使用系统 Python 与 systemd，不依赖 Docker 镜像拉取。将源码放在 `/opt/lianji/app`，将真实云配置单独放在 `/etc/lianji/cloud.env`，其中 `FITNESS_DATA_DIR=/var/lib/lianji`，配置不得放入 Git 或源码归档。以 root 执行 `bash /opt/lianji/app/deploy/install-ubuntu.sh`：安装 Python 虚拟环境、FFmpeg，注册 `lianji.service` 并启用开机启动和退出恢复。

服务使用专用 `lianji` 用户，数据保存在 `/var/lib/lianji`，仅监听 `127.0.0.1:8080`。正式接入前配置反向代理、HTTPS、精确前端来源和 Vercel 的 `VITE_API_ORIGIN`；中国内地服务器按要求完成备案再开放网站访问。没有正式域名时可以经 SSH 隧道做内部验收，不将 HTTP 地址或自签名证书接到正式 PWA。

运行状态用 `systemctl status lianji.service` 检查，日志用 `journalctl -u lianji.service` 查看。重启服务不会清空数据目录。此安装方式的运行验收需在实际 Ubuntu 主机上执行，不能用脚本语法检查替代。

本次华为云主机从 `files.pythonhosted.org` 下载超时，安装进程使用 `PIP_INDEX_URL=https://repo.huaweicloud.com/repository/pypi/simple` 与 `PIP_DEFAULT_TIMEOUT=60` 后成功，没有修改全局 pip 配置或模型服务地址。安装日志在 `/var/log/lianji-install.log`。

实际部署代码版本 `468bda3e2bd6a6d9dd8cbe69df0fc0b12875f11a`，记录在服务器 `/opt/lianji/RELEASE`。正式服务的健康、未登录拒绝、配置完整性、精确 Vercel 来源和重启恢复均已检查；`lianji.service` 为 enabled/active，配置 `Restart=on-failure`，运行用户为 `lianji`。没有执行整台服务器重启测试。

720×4096 合成长截图上传、合成资料写入及重启保留在同机独立临时服务上通过，数据位于 `/var/lib/lianji-acceptance-20261117`，测试服务已停止。正式数据目录未写入这些合成记录；未调用付费模型，不据此声称真实对话质量或 iPhone 端到端验收已经完成。首次登录使用的本机临时密码文件已删除，后续运维使用独立 SSH 部署密钥，实际凭据均不进入仓库。

## 验证与边界

本轮本机：后端云入口、CORS、鉴权及相关回归 34 项通过；前端完整测试和 PWA 构建通过。无头 Chromium 验证 manifest、图标、离线界面、无 API 缓存及手动更新不自动刷新输入。浏览器断网模拟下 navigator.onLine 仍为 true，因此离线验收依据为网络禁用后的缓存启动和真实连接失败界面，不据此声称实测了 iOS 离线事件。

Docker Desktop 的 Linux daemon 未运行，本机未构建容器。新仓库 [Linux CI](https://github.com/jasen0705/lianji-pwa/actions/runs/43789279037) 已通过前端完整测试/构建、后端云入口测试、Docker 镜像构建；容器内合成资料写入与重启保持、访问码鉴权、纯色 PNG 真实解码上传均通过，没有调用模型。PWA 与前后端适配检查不等于付费模型质量、云端可用性或 iPhone 真机验收。

Vite 已升级至 6.4.6。`npm audit --omit=dev` 无已知问题；构建用 Workbox 依赖链仍报告 6 项低/中等级 advisory，未使用强制降级插件的自动修复。最终发布的是静态文件，未在 Vercel 对外运行构建工具服务。

## GitHub 与官方参考

- [vite-plugin-pwa React 示例](https://github.com/vite-pwa/vite-plugin-pwa/tree/main/examples/react-router)：已阅读配置、ReloadPrompt 与 MIT 许可，使用该插件生成 manifest/SW，更新采用 prompt。
- [WebKit：主屏幕 Web App](https://webkit.org/blog/13878/web-push-for-web-apps-on-ios-and-ipados/)：standalone、图标与主屏幕安装行为。
- [Vercel Vite](https://vercel.com/docs/frameworks/frontend/vite)：静态部署及前端环境变量。
- [Vercel FastAPI](https://vercel.com/docs/frameworks/backend/fastapi)：函数化运行、后台任务替代机制。
- [Vercel Functions 限制](https://vercel.com/docs/functions/limitations)：执行生命周期和请求体限制；当前方案不把个人数据上传代理放进函数。
- [Apple HealthKit 配置](https://developer.apple.com/documentation/healthkit/setting-up-healthkit)：原生能力边界。

发布记录：私有仓库 https://github.com/jasen0705/lianji-pwa ，初次源代码提交 cd0f920；479 个文件的远端 Git blob/mode/type 与本地一致。2026-11-17 已连接 Vercel Hobby 项目 `jensiaos-projects/lianji-pwa`，GitHub 来源为 `jasen0705/lianji-pwa` 的 `main`，根目录 `frontend`，Vite / npm ci / npm run build / dist。

2026-11-17 生产前端：https://lianji-pwa.vercel.app 。首次 Git 部署 `dpl_C7iGWEJneq45AUVdGZbgdqSBuGKz` 为 READY，构建提交 9c281db。首页、manifest、SW 与 180/192/512 图标均返回 200；standalone 与更新缓存头正确。首次前端发布时云后端尚未创建；此后后端已部署，当前等待域名、备案和 HTTPS，仍未设置 VITE_API_ORIGIN，因此前端 `/api/status` 为 404，聊天、识别和数据保存尚不可用。用户自行购买了本次服务器，本轮没有额外创建付费资源，个人记录未迁移。

[本次完整 CI](https://github.com/jasen0705/lianji-pwa/actions/runs/44016401202) 的前端、后端、Docker 与 Ubuntu 24.04 原生安装四项任务均通过；以上实际主机结果另外验证了用户购买的服务器，二者不替代公网或真机验收。
