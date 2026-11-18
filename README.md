# 练记 PWA

个人自用的 iPhone 主屏幕健身助手，采用 A 版训练与饮食一体看板。前端连接 Vercel，后端使用独立 Python 服务和持久磁盘，支持容器或 Ubuntu systemd 部署。

## 当前部署状态

入口：https://lianji-pwa.vercel.app 。**Vercel 前端已通过用户已有 ngrok 免费开发域名接通华为云上海后端，服务独立于电脑运行。**首次从个人私密链接打开，设备自动记住登录，无需输入访问码；普通网址不会向未登录设备开放数据。浏览器已验证 5.53MB 合成长图上传、缩略图、可编辑输入框和逐段 SSE；正式后端配置读取与鉴权通过。没有调用付费模型，也没有迁移个人历史；iPhone 真机仍待用户验收。详见 [部署记录](docs/pwa-deployment.md)。

## 部署结论

- **可行**：GitHub 保存源代码，Vercel 托管 PWA，独立云后端处理 Agent、图片识别和记录。电脑关机不影响已部署的云服务。
- **多图聊天**：每轮最多十张图片，支持一次多选、追加、粘贴和逐张移除；同轮识别与训练记录去重详见 [多图说明](docs/chat-multiple-images.md)。
- **免费开发入口已接通**：SQLite、附件和任务检查点保存在云主机持久目录，ngrok 网关与后端均启用开机启动。免费档有每月 1GB 流量、20,000 次 HTTP 请求等额度，耗尽可能暂停服务，不自动升级付费套餐。
- **不需要上架**：iPhone Safari 分享 → 添加到主屏幕。无需 Mac 或开发者年费。
- **离线边界**：缓存界面可以启动；聊天、识别和保存需要联网。PWA 不直接获得 HealthKit 原生权限，本轮未接入通知。

## 项目结构

```text
frontend/                  React、A 版看板、manifest、SW、Vercel 配置
backend/fitness_agent/     FastAPI、Agent、SQLite、云端入口
backend/tests/            合成数据回归检查
skills/agent/             Agent 提示与领域规则
third_party/gymcoach/     已有教练提示参考及原许可
deploy/cloud.env.example  后端配置示例，不含真实密钥
deploy/lianji-ngrok.service 云端免费网关的开机启动配置
deploy/ngrok.yml.example  ngrok 配置示例，不含实际凭据
Dockerfile                单实例 Python 后端
docs/pwa-deployment.md    可行性、迁移步骤、测试范围与限制
```

## Vercel 前端

导入本私有仓库，Production Branch 选 `main`，Root Directory 选 **`frontend`**，Framework 选 Vite。当前免费接入方式**保持 `VITE_API_ORIGIN` 未设置**，让 `/api/*` 经过 `frontend/vercel.json` 中的外部路由转发。该路由在服务端附加 `ngrok-skip-browser-warning`，避免免费网关返回浏览器提示页；后端校验设备会话。私密链接的 Cookie 登录要求这条同源 HTTPS 路径，不适用于跨站直连配置。

如果以后改为浏览器直连自己的 HTTPS 后端域名，再配置公开变量：

```dotenv
VITE_API_ORIGIN=https://你的后端域名
```

地址不含 `/api`。`VITE_` 内容会进入浏览器，**不能放模型 Key 或个人访问码**。修改环境变量后重新部署。

## Python 云后端

选择支持持久磁盘的容器服务或云主机，再确认费用。复制并填写 `deploy/cloud.env.example`，至少设置随机个人访问码、精确前端来源和自己的模型配置。

```bash
docker build -t lianji-api .
docker volume create lianji-data
docker run -d --name lianji-api --restart unless-stopped \
  --env-file deploy/cloud.env -p 127.0.0.1:8080:8080 \
  -v lianji-data:/data lianji-api
```

在云主机上通过 HTTPS 反向代理访问容器；托管容器平台使用平台的 HTTPS 域名。`/healthz` 用于存活检查，个人数据 API 仍需设备会话或兼容访问头。只部署一个后端实例；持久目录归 UID 10001 所有。

Ubuntu 24.04 可使用 [systemd 原生部署](docs/pwa-deployment.md#ubuntu-云主机直接部署)：`deploy/install-ubuntu.sh` 安装服务、开机启动和退出恢复，数据目录归专用 `lianji` 用户所有。本次华为云主机采用此方式。

旧数据迁移需另外执行受控备份与迁移，不能把本机数据库、附件或 `.env` 提交到 GitHub。

## 本地验证

```bash
cd frontend && npm ci && npm test && npm run build
```

```bash
python -m pip install -e './backend[dev]'
python -m pytest backend/tests/test_cloud_deployment.py -q
```

CI 检查前端、后端、Linux 容器与 Ubuntu 24.04 原生服务；不调用付费模型，不使用个人健康记录。验收边界与 GitHub/官方参考见 [部署说明](docs/pwa-deployment.md)。本项目未附带任何真实密钥、个人库或云端付费资源。

### 聊天任务如何验收

每次推送都会运行 `Chat outcomes and published evaluation datasets (offline)`。饮食更正按用户看到的编号回读实际记录，覆盖两步都成功和删除成功后更正冲突。训练截图重发后，将聊天回执、保存的组和看板同一天的明细对照。训练建议的检查覆盖查历史后保留当前问题、审核失败后保留可用证据。这些检查使用合成数据和脚本模型。

在仓库根目录安装上述后端开发依赖后，可以列出留出题，或生成未评分的审核计划：

```bash
python scripts/evaluate_response_purpose.py --split heldout
python scripts/evaluate_answer_judge.py --dataset evals/chat-outcomes-v1.json
```

[回答目的题集](evals/response-purpose-v1.json)包含 8 道开发题、8 道留出题和 6 道委派对照题。比较主 Agent 单独处理与按需委派时，在相同证据、模型和调用预算下对照 `single` 与 `candidate`，逐题看最终回答是否解决问题、子 Agent 增加了什么依据，同时记录耗时和费用。真实模型运行另需显式选择 `--live` 和测试预算。

遇到用户重问或纠正时，从该聊天核对上一轮可见内容、本轮工具回执和最终数据。确认故障后，将其改写为合成案例。写入类断言具体哪些记录应改变、哪些应保留；回复类在[近期故障题集](evals/chat-outcomes-v1.json)中为同一证据标注可接受和有误的回答。保留独立问法供改完后检验。离线列出题目不代表模型答对了题。
