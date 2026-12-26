# 练记 iOS PWA 与云端部署

2026-11-16。采用用户选定的 A 清爽总览，目标是电脑关机后仍能在 iPhone 使用。

2026-11-17 当前状态：Python 后端已部署至用户购买的华为云上海 Ubuntu 24.04.4 主机，使用 systemd 与持久数据目录。用户选择先用免费入口后，已复用已有 ngrok 免费开发域名接通 Vercel，网关也在云主机上运行，电脑关机不影响这些服务。公网 HTTP 与独立 Chrome 的移动视口验收通过；个人历史未迁移，iPhone 真机和真实模型回复尚未验收。

## 可行方案

```mermaid
flowchart LR
    phone[iPhone 主屏幕 PWA] -->|HTTPS / 设备 Cookie| vercel[Vercel 静态前端与 API 外部路由]
    github[私有 GitHub 仓库] -->|推送后构建| vercel
    vercel --> gateway[ngrok 免费 HTTPS 开发网关]
    gateway --> agent[云主机 ngrok 后台服务]
    agent --> api[同机 Python 后端]
    api --> disk[持久目录\n记录、附件、检查点、费用账本]
    api --> models[模型服务]
```

PWA 安装不需要 Mac、App Store 上架或开发者年费。通过 Safari 分享菜单选择“添加到主屏幕”。manifest 使用 standalone，包含 180/192/512px 图标及 maskable 图标。

### 手机导航与看板日型颜色

移动底部导航按实际入口数等分为单行，保留底部安全区。修复了 `workspace.css` 的旧三列规则覆盖四个入口、把第四项挤到第二行的问题。参考 [Ionic Tab Bar](https://github.com/ionic-team/ionic-framework/blob/main/core/src/components/tab-bar/tab-bar.scss) 的单行导航及安全区做法，没有引入框架。

周历中的力量训练记录或安排为深蓝 `#183b70`；明确的休息安排和纯有氧动作／安排为青色 `#c8f3f2`。混合力量与有氧保持训练日，空白日期保持中性，不按缺少记录推断休息。选中状态使用外框，切换日期不覆盖日型底色；增加可见日型文字以便不依赖颜色辨认。

2026-11-17：前端完整测试、构建和 393/320/430 像素独立 Chrome 检查通过，四项导航等宽同一行、没有页面横向溢出；验证训练、休息、有氧及选中状态的实际背景色，并检查 1440 像素桌面布局。看板响应使用合成数据，不写训练记录、不调用模型；未做 iPhone 15 Pro 真机 Safari 验收。

### 看板中的实际饮食记录

周历下方直接展示所选日期的早餐、午餐、晚餐、加餐及其他已保存食物，包括份量、估计标记、备注和已知营养小计。不依赖饮食计划；缺失成分不补零，也不把小计称为全天完整摄入。顶部“饮食记录”可直接定位明细，“记一餐”和各条“更正记录”复用原表单与持久化接口，成功后刷新明细和目标统计。

参考 [wger 的按日饮食日记](https://github.com/wger-project/react/blob/master/src/components/Nutrition/screens/NutritionDiaryOverview.tsx) 将实际食物与计划目标分开呈现的组织方式；未复制 AGPL 源码或引入依赖。复用本项目 `/api/personal-records?kind=meal`，不增加后台接口或改变 Agent 写入规则。

2026-11-17：前端完整测试与构建通过；独立测试站使用合成饮食调用真实记录接口，检查 393/320/430/1440 像素布局、无目标时的明细、更正后刷新且不重复新增、日期隔离、空状态和故障重试。不调用模型、不写正式饮食数据；未做 iPhone 真机 Safari 验收。

### 私密链接免输码

用户选择私密链接直达。完整链接形如 `https://lianji-pwa.vercel.app/api/auth/entry#enter=<私密凭据>`，实际链接不保存在仓库。服务器用原访问密钥与固定用途标记派生入口凭据，原密钥不放入链接。片段不会随入口 GET 请求或 Referer 发送；引导页先清除地址栏片段，再把凭据提交到同源 `/api/auth/session`，成功后跳回首页。

后端设置 `__Host-lianji-session` Cookie：Secure、HttpOnly、SameSite=Strict、Path=/，有效期 180 天。设备之后打开普通网址即可使用；退出清除 Cookie，不删除记录。换设备、过期或清除浏览器数据后重新打开私密链接。普通 API 继续要求会话或兼容访问头；公共引导页不含密钥、记录或配置。完整私密链接等同访问权限，请勿分享；轮换服务器原访问密钥会使既有链接和 Cookie 失效。

本方式要求当前同源 HTTPS 转发，保持 `VITE_API_ORIGIN` 未设置。入口走 API 路径绕过旧 PWA 导航缓存；认证后会清除旧版浏览器访问头。后端返回非秘密身份摘要供前端隔离草稿，不把 Cookie 暴露给 JavaScript。Safari 登录后再添加到主屏幕；WebKit 文档说明 iOS/iPadOS 17.2 起会复制 Cookie 到新安装的 Web App，之后两边存储独立。本轮不声称已完成 iPhone 真机验收。

2026-11-17 私密入口实现提交 `2468934`，Vercel `dpl_HviN65WMUNmguDdLDQRJG8porGcM` 已 READY，[四项 CI](https://github.com/jasen0705/lianji-pwa/actions/runs/44040593345) 全部通过。本机相关后端测试 41 项、Ruff、前端完整测试及构建通过。独立 Chrome 验证未登录拒绝、无访问码表单、入口清除旧访问头、HttpOnly/Secure/Strict Cookie、刷新、仅 Cookie 重新打开和设备退出。合成临时实例另验证 5.53MB 图片上传、缩略图解码、继续输入及增量 SSE 均无需访问头；网关随后恢复正式 8080 服务，临时实例停止。没有模型调用、个人截图上传或正式训练记录写入。主机保留基础版本 `468bda3`，本轮仅补丁更新 `backend/fitness_agent/api.py`，补丁提交另记在 `/opt/lianji/PRIVATE_ENTRY_RELEASE`。

Vercel 适合托管 React 静态前端。现有后端依赖 SQLite WAL、附件文件、进程内后台任务和 LangGraph SQLite 检查点，不能原样当作无持久磁盘的按请求函数运行。Vercel 支持 FastAPI 不等于现有持久化与后台执行自动兼容；如以后坚持后端也放 Vercel，需要迁移数据库、对象存储和持久任务，属于另一项改造。

个人自用先保留后端设计：一个 Python 后端实例 + 持久磁盘 + HTTPS，可使用容器或下文的 Ubuntu systemd 方式。在确定供应商、地域、磁盘与备份费用后才创建付费资源。Vercel 前端额度和模型费用分别计算，不承诺所有环节永久免费。

PWA 能使用网页已有的图片上传与聊天能力。离线时只保证已缓存的应用界面可以启动，对话、识别和数据保存需要联网。不会在本地排队重放写请求，也不缓存 API、个人附件或健康记录。HealthKit、原生健康后台同步不因 PWA 安装而获得，仍需已有 iOS 工程或快捷指令配合。通知也未在本轮接入。

## Vercel 配置

导入新私有仓库，Production Branch 为 `main`，Root Directory 为 `frontend`，Framework 为 Vite。仓库的 `frontend/vercel.json` 已包含构建和 SW 更新缓存头。

当前免费方式不设置 `VITE_API_ORIGIN`，浏览器使用同源 `/api/*`，由外部路由转发到 ngrok，并以请求头 transform 设置 `ngrok-skip-browser-warning=1`。没有添加 Vercel Function，也没有向路由注入后端访问码；模型 Key、个人访问码和 ngrok Authtoken 都不进入客户端或仓库。

所有 API、流式连接、附件预览和媒体均使用同一来源函数 `apiUrl`，保持原有鉴权和 `no-store`。后端的 `FITNESS_ALLOWED_ORIGINS` 只放正式前端的精确域名，禁止 `*` 或整个 `*.vercel.app`。以后如使用自己的 HTTPS 域名直连，可设置公开变量 `VITE_API_ORIGIN=https://api.example.com`，地址不含 `/api`、凭据或路径；届时不再经过 Vercel 外部路由。

### 免费开发入口

复用用户此前创建的 ngrok 免费账号及其固定开发域名 `powdering-coping-relish.ngrok-free.dev`，不购买域名或升级套餐。官方 Linux Deb 安装 ngrok 3.39.13，安装包 SHA256 与签名 APT 元数据一致。`deploy/lianji-ngrok.service` 使用专用 `lianji` 用户启动 `/usr/local/bin/ngrok`，只转发到 `127.0.0.1:8080`，启用开机启动和退出重试，关闭请求内容检查，不额外开放 Web 入站端口。

实际凭据在服务器 `/etc/lianji-ngrok.yml`，权限 `0640 root:lianji`；仓库只保留 `deploy/ngrok.yml.example`。执行 `ngrok config check --config=/etc/lianji-ngrok.yml` 后安装并启动该 systemd 单元。前端路由里的请求标记仅跳过 ngrok 提示页，不替代后端访问码。

免费额度以账号后台为准，官方当前列出每月 1GB 传输、20,000 次 HTTP 请求等限制，耗尽可能暂停；没有自动升级付费套餐。Vercel 外部代理最长 120 秒，现有对话组件有四次流式重连和 5 秒状态轮询，重连不会重发问题。本次只验证了短流式传输，尚未单独验证超过 120 秒的公网恢复。本方式是免费开发入口，不代表已经完成自有域名的备案部署。

`f4e0b4b` 对应 Vercel 部署 `dpl_FvmQcTocLEosA6kRuyjVvHA2xv2X` 为 READY，[四项 CI](https://github.com/jasen0705/lianji-pwa/actions/runs/44024176748) 全部通过。独立临时实例 `/var/lib/lianji-gateway-acceptance` 验证了 5,534,420 字节的 600×3072 合成 PNG 经 Vercel 上传、鉴权缩略图显示、输入框继续编辑，以及相隔约一秒的增量 SSE；测试服务已停止，网关已切回正式后端。独立 Chrome 移动视口验证正式站点登录状态、模型配置完整和输入框，没有提交聊天消息或请求模型。截图保存在本机私密缓存，未上传个人图片或写入正式训练记录。

## 后端部署

1. 准备 `deploy/cloud.env.example` 中的配置；个人访问码至少 24 位，替换示例值，模型名称和计价按实际账号填写。
2. 构建 `docker build -t lianji-api .`。设置 `FITNESS_DATA_DIR=/data`，把持久磁盘挂到 `/data`，目录需允许 UID 10001 写入。
3. 单个容器、单个 Python worker 运行。不要横向扩容多个独立 SQLite 副本，也不要把数据目录放在临时容器文件系统里。
4. 后端提供 HTTPS，端口由 `PORT` 指定，默认 8080。健康检查是 `/healthz`，不公开配置、记录或预算；个人数据 API 仍需设备会话或兼容访问头，只有无数据的入口引导页公开。
5. 设置后端 `FITNESS_ALLOWED_ORIGINS=["https://your-project.vercel.app"]`；免费网关方式保持前端 `VITE_API_ORIGIN` 未设置，直连自有 HTTPS 域名时才设置该变量，随后重新部署前端。
6. 用手机 Safari 验收登录、截图上传、聊天和看板，再添加到主屏幕。云实例重启后应能读回已有记录。

本机数据迁移不在本轮自动执行。迁移时先停止写入，保留完整可恢复备份；把现有数据目录中的数据库、附件与检查点一起迁移，检查旧路径的兼容性及记录数量，再切换手机入口。不得上传个人库或备份到 GitHub，也不得只拷一个正在写入的 SQLite 主文件而漏掉 WAL。

### Ubuntu 云主机直接部署

Ubuntu 24.04 也可以直接使用系统 Python 与 systemd，不依赖 Docker 镜像拉取。将源码放在 `/opt/lianji/app`，将真实云配置单独放在 `/etc/lianji/cloud.env`，其中 `FITNESS_DATA_DIR=/var/lib/lianji`，配置不得放入 Git 或源码归档。以 root 执行 `bash /opt/lianji/app/deploy/install-ubuntu.sh`：安装 Python 虚拟环境、FFmpeg，注册 `lianji.service` 并启用开机启动和退出恢复。

服务使用专用 `lianji` 用户，数据保存在 `/var/lib/lianji`，仅监听 `127.0.0.1:8080`。当前通过上文的免费开发网关接入；正式自有域名部署时配置反向代理、HTTPS、精确前端来源及 `VITE_API_ORIGIN`，并按服务器地域办理所需备案。不将 HTTP 地址或自签名证书接到正式 PWA。

运行状态用 `systemctl status lianji.service` 检查，日志用 `journalctl -u lianji.service` 查看。重启服务不会清空数据目录。此安装方式的运行验收需在实际 Ubuntu 主机上执行，不能用脚本语法检查替代。

本次华为云主机从 `files.pythonhosted.org` 下载超时，安装进程使用 `PIP_INDEX_URL=https://repo.huaweicloud.com/repository/pypi/simple` 与 `PIP_DEFAULT_TIMEOUT=60` 后成功，没有修改全局 pip 配置或模型服务地址。安装日志在 `/var/log/lianji-install.log`。

实际部署代码版本 `468bda3e2bd6a6d9dd8cbe69df0fc0b12875f11a`，记录在服务器 `/opt/lianji/RELEASE`。正式服务的健康、未登录拒绝、配置完整性、精确 Vercel 来源和重启恢复均已检查；`lianji.service` 为 enabled/active，配置 `Restart=on-failure`，运行用户为 `lianji`。没有执行整台服务器重启测试。

720×4096 合成长截图上传、合成资料写入及重启保留在同机独立临时服务上通过，数据位于 `/var/lib/lianji-acceptance-20261117`，测试服务已停止。正式数据目录未写入这些合成记录；未调用付费模型，不据此声称真实对话质量或 iPhone 端到端验收已经完成。首次登录使用的本机临时密码文件已删除，后续运维使用独立 SSH 部署密钥，实际凭据均不进入仓库。

## 验证与边界

本轮本机：后端云入口、CORS、鉴权及相关回归 34 项通过；前端完整测试和 PWA 构建通过。无头 Chromium 验证 manifest、图标、离线界面、无 API 缓存及手动更新不自动刷新输入。浏览器断网模拟下 navigator.onLine 仍为 true，因此离线验收依据为网络禁用后的缓存启动和真实连接失败界面，不据此声称实测了 iOS 离线事件。

Docker Desktop 的 Linux daemon 未运行，本机未构建容器。新仓库 [Linux CI](https://github.com/jasen0705/lianji-pwa/actions/runs/43789279037) 已通过前端完整测试/构建、后端云入口测试、Docker 镜像构建；容器内合成资料写入与重启保持、访问码鉴权、纯色 PNG 真实解码上传均通过，没有调用模型。PWA 与前后端适配检查不等于付费模型质量、云端可用性或 iPhone 真机验收。

Vite 已升级至 6.4.6。`npm audit --omit=dev` 无已知问题；构建用 Workbox 依赖链仍报告 6 项低/中等级 advisory，未使用强制降级插件的自动修复。最终发布的是静态文件，未在 Vercel 对外运行构建工具服务。

## 评测中心

登录后打开 `/?evaluations`，在同一页查看单轮任务达成率、问题分布、召回率、人工复核、耗时与费用。点数字或分类可查看统计口径、样本和具体回复。手机上点「返回概览」可回到原来的时间范围。

展开「题库评测」查看模型基线、同卷规则复评和多轮版本对比。严格 Pass 统计整题通过数占全部题数的比例，仍有未核验题时显示「待定」。默认优先展示经同卷比对的规则复评，可切回原判。导入单批 `dashboard.json` 或 `lianji-paired-eval-v1` 对比报告只在当前页面生效，不上传文件或发起模型调用。离线验证需手动启动。

如需默认显示历史结果，可在服务端数据目录放置 `evaluation-summary.json`，以 `baseline` 和可选的 `rescore` 分别存放一份 `lianji-dashboard-v1` 统计快照。每题仅放指标，可选的 `gaps` 数组记录缺证原因。只读接口 `GET /api/evaluations/benchmark/summary` 沿用工作区鉴权，不缓存响应。未配置时可以直接导入。复评必须对应同一批答卷，原有时延和费用继续沿用。

同一快照可选填两组独立的历史合成测试汇总。二者都要求 `day`（YYYY-MM-DD）与正整数 `samples`，各自保留测试日期，缺测时显示横线。替换基线时保留仍需展示的汇总。

- `retrieval` 保存去重全文检索在有答案题上的逐题平均召回率，`at_1`、`at_3` 取 0 到 1 的比例。
- `intent` 保存多标签意图计数，`tp`、`fp`、`fn` 分别是命中、多判、漏判的标签数，召回率为 `tp / (tp + fn)`。`exact` 单独记录整句完全匹配条数。

不要将题面、金标、原答卷、审核库或个人对话放入发布文件、静态资源或 Git 仓库。盲测答卷继续在本机审核。线上人工反馈在「人工复核」中处理。动作资料库从「训练与系统」进入，饮食库保留独立入口。知识库管理页面已移除，资料检索和历史引用仍保留。

## 运行观测

「评测 → 速度与成本 → 查看分段耗时与费用」（手机上的「整轮耗时 → 详情」）查看过去 24 小时或 7 天的执行结果、耗时与账本用量。各阶段仅统计有采样的运行或请求，平均每轮费用只计有费用数据的运行。进入「运行明细与调用链」可筛选版本和模型，聊天里的「运行详情」可以查看这轮最新一次执行。同一请求的显式续接会生成新链路，断线重连只读取当前快照。

- 服务端日志输出 JSON 行。Windows 通过后台脚本启动时可到 `.cache/server/chat-site.log` 按 `trace_id` 查找，云服务器用 `journalctl -u lianji.service -o cat` 查看。记录内容限于阶段、结果、耗时、模型标识和账本用量，鉴权信息及用户内容不进入观测。
- 运行摘要与调用链在 SQLite 保留 14 天，随后由后续运行清理。浏览器首字从发送到前端正文显示计时，服务端首字从收到请求到首次发出正文计时。上游首段仅有流式调用样本，完整终态重放与离开页面的缺测都保留为空。
- 首次更新后从新运行开始统计。默认展示日常流量，可切换离线评测，比较版本时同时看样本数和测试场景。单轮账本结算含保守预估金额。

### 后台业务评审

设置 `FITNESS_BUSINESS_REVIEW_ENABLED=true` 并重启云端服务后，新完成的日常对话会自动排队评审。一次评审使用现有的无工具 JSON 接口，优先用 `FITNESS_CHAT_REVIEW_MODEL` 配置的审核模型；如配置不同模型，同时填写该模型的输入和输出费率。评审归入 `business_review` 费用类别，并遵循统一模型账本的总预算。评审在后台运行，聊天答复、SSE 与业务写入按原有流程结束。

评审使用用户原话、同一主题的近期公开前文、最终答复和精简工具结果，附件仅提供是否存在及写入摘要。运行观测独立展示业务结果，支持筛选「业务失败或部分完成」。证据不足、评审异常与预算拦截单列，历史轮次不自动回填，合成离线评测不会触发生产评审。

「线上运行表现」按北京时间汇总已完成且未删除的真实对话，按轮去重。可选近 7 天（按日）、近 30 天或全部（按周）。单轮 Pass = 当轮已达成 / 有效自动评审。分母包括已达成、合理追问、工具受阻、意图偏差和部分完成，未评审或证据不足等情况单列。没有有效评审时显示横线。运行失败或中断另在运行明细统计。自动标记取意图偏差与部分完成的轮数，不代表人工核实的错误数。同一轮的多个问题标签各计一次。运行链路保留 14 天，业务结论随原对话保留。打开看板和样本详情只查询已保存结果。

### 真实案例与人工复测

从「查看本次运行」或评审详情收录已完成的真实回复，也可以在「人工复核」选择「随机盲审」。盲审只抽未收录的真实对话，首次提交前隐藏自动结果和运行轨迹。前文只显示同主题、同训练会话下仍可查看的最近两轮。

「人工复核」统计全部已收录样本。首页通过 `GET /api/evaluations/real-cases?stats_only=true` 仅读取汇总。点「已收录」查看案例库，点「核对评价」集中处理评分冲突与任务结论分歧。「评审问题召回率」只看首次盲审和自动评审都有明确结论的样本。分母是首次盲审判为意图偏差或部分完成的轮数，分子是其中自动评审也标记为这两类之一的轮数。仅评好坏、事后改判不补入首次结果。手机可从 Recall 进入。

好差评、任务结果与原因分别记录。确认根因时需填写依据。人机一致率只纳入双方都有明确任务结果的样本，单独的好差评只提示可能的分歧。首次盲审保留揭晓前的选择，当前一致率使用最新评价。未启用自动评审也可手动收录。

首次收录固定公开问答、工具摘要和当时可获取的观测数据，已过期指标保持缺失。先保存复测要求，再选另一条已收录的后续回复，记录人工结论及依据。修改要求会清除旧关联，对照评价被修订或移除后需要重新核对。移出案例库保留原对话，以上操作不重新调用模型或执行历史写入。

## GitHub 与官方参考

- [vite-plugin-pwa React 示例](https://github.com/vite-pwa/vite-plugin-pwa/tree/main/examples/react-router)：已阅读配置、ReloadPrompt 与 MIT 许可，使用该插件生成 manifest/SW，更新采用 prompt。
- [WebKit：主屏幕 Web App](https://webkit.org/blog/13878/web-push-for-web-apps-on-ios-and-ipados/)：standalone、图标与主屏幕安装行为。
- [Vercel Vite](https://vercel.com/docs/frameworks/frontend/vite)：静态部署及前端环境变量。
- [Vercel FastAPI](https://vercel.com/docs/frameworks/backend/fastapi)：函数化运行、后台任务替代机制。
- [Vercel Functions 限制](https://vercel.com/docs/functions/limitations)：执行生命周期和请求体限制；当前方案不把个人数据上传代理放进函数。
- [Apple HealthKit 配置](https://developer.apple.com/documentation/healthkit/setting-up-healthkit)：原生能力边界。
- [ngrok 官方 v3 配置](https://github.com/ngrok/ngrok-docs/blob/main/gateway/agent/config/v3.mdx)、[后台服务](https://ngrok.com/docs/gateway/agent/service)、[免费额度及提示页](https://ngrok.com/docs/pricing-limits/free-plan-limits)：复用已有免费账号，保留应用鉴权。
- [Vercel 路由 transform](https://vercel.com/docs/project-configuration/vercel-json)、[代理时限](https://vercel.com/docs/limits)：使用平台转发与请求头设置，没有新增函数或客户端网关逻辑。
- [FastAPI Users CookieTransport](https://github.com/fastapi-users/fastapi-users/blob/master/fastapi_users/authentication/transport/cookie.py)：参考 Cookie 登录与退出做法，未引入依赖或复制账号系统。
- [WebKit Safari 17.2](https://webkit.org/blog/14787/webkit-features-in-safari-17-2/)：添加到主屏幕时复制登录 Cookie 的版本边界。

发布记录：私有仓库 https://github.com/jasen0705/lianji-pwa ，初次源代码提交 cd0f920；479 个文件的远端 Git blob/mode/type 与本地一致。2026-11-17 已连接 Vercel Hobby 项目 `jensiaos-projects/lianji-pwa`，GitHub 来源为 `jasen0705/lianji-pwa` 的 `main`，根目录 `frontend`，Vite / npm ci / npm run build / dist。

2026-11-17 生产前端：https://lianji-pwa.vercel.app 。首次 Git 部署 `dpl_C7iGWEJneq45AUVdGZbgdqSBuGKz` 为 READY，构建提交 9c281db。首页、manifest、SW 与 180/192/512 图标均返回 200；standalone 与更新缓存头正确。首次发布时云后端尚未创建，`/api/status` 为 404；之后用户购买服务器，后端部署成功；本次用户又选择免费开发入口，现已按上文接通，未登录 API 返回 JSON 401，正确访问码返回 JSON 200。没有额外购买域名或升级套餐，个人记录未迁移。

[本次完整 CI](https://github.com/jasen0705/lianji-pwa/actions/runs/44016401202) 的前端、后端、Docker 与 Ubuntu 24.04 原生安装四项任务均通过；以上实际主机结果另外验证了用户购买的服务器，二者不替代公网或真机验收。
