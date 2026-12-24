# 练记 PWA

一个给自己用的 iPhone 健身助手，做成 PWA 直接添加到主屏幕就能用，不用走 App Store 上架。界面是训练 + 饮食一体的看板，后端跑在云主机上，平时电脑关机也能正常打开。

## 主要功能

- **训练与饮食一体看板**：日常记录、计划回看和执行情况放在同一个视图里。
- **多图聊天记录**：单轮对话支持最多 10 张截图（一次多选、追加、粘贴、逐张移除），识别后自动做去重处理，详见 [多图说明](docs/chat-multiple-images.md)。
- **离线与平台边界**：界面本身可以离线缓存启动，但对话、识图和保存需要联网。受限于 PWA 形态，目前拿不到 HealthKit 原生权限，也没接推送通知。

## 在线部署情况

- **前端入口**：https://lianji-pwa.vercel.app （托管在 Vercel）
- **后端链路**：Vercel 通过 `/api/*` 反向代理，经由 ngrok 免费域名连到华为云上海的 Python 后端。
- **隐私与访问控制**：普通链接不会向未登录设备暴露数据；首次用个人私密链接打开后，设备会自动记住登录态，后面不用重复输访问码。
- **存储与成本**：SQLite 数据库、附件和 Agent 检查点都放在云主机持久磁盘里，后端和 ngrok 都配了开机自启。不过 ngrok 免费版有流量和请求数上限（每月 1GB / 20,000 次请求），超了会暂停但不会自动扣费。

目前已经用浏览器实测过 5.53MB 合成长图上传、缩略图预览、输入编辑、SSE 流式回复，以及后端配置与鉴权链路。更完整的部署踩坑记录和边界说明见 [docs/pwa-deployment.md](docs/pwa-deployment.md)。

## 目录结构

```text
frontend/                   React 前端、看板界面、PWA 配置（manifest / SW / Vercel）
backend/fitness_agent/      FastAPI 接口、Agent 逻辑、SQLite 持久化
backend/tests/              基于合成数据的回归测试
skills/agent/               Agent 提示词与领域规则
third_party/gymcoach/       参考的教练提示词及原许可
deploy/                     云端环境变量、ngrok 与 systemd 配置示例
Dockerfile                  单实例 Python 后端镜像
docs/pwa-deployment.md      部署方案、迁移步骤与已知限制
```

## 自己部署

### 1. 前端（Vercel）

导入本仓库后按下面配置：

- **Production Branch**：`main`
- **Root Directory**：`frontend`
- **Framework Preset**：`Vite`

如果沿用当前的 ngrok 免费代理方案，**不要设置 `VITE_API_ORIGIN`**。这样 `/api/*` 会走 `frontend/vercel.json` 里的代理规则，在服务端自动加上 `ngrok-skip-browser-warning` 请求头，同时保证私密链接的 Cookie 登录走同源 HTTPS。

如果以后你换成了自己备案/直连的 HTTPS 后端域名，再配这个公开变量（末尾不带 `/api`）：

```dotenv
VITE_API_ORIGIN=https://你的后端域名
```

> `VITE_` 开头的变量会打包进前端代码，**千万别往里放模型 Key 或访问码**。改完记得重新部署一次。

### 2. 后端（Docker 或 Ubuntu systemd）

准备一台带持久磁盘的云主机或容器平台，复制 `deploy/cloud.env.example` 为 `deploy/cloud.env`，填好随机访问码、允许的前端来源和模型 Key。

**Docker 方式：**

```bash
docker build -t lianji-api .
docker volume create lianji-data
docker run -d --name lianji-api --restart unless-stopped \
  --env-file deploy/cloud.env -p 127.0.0.1:8080:8080 \
  -v lianji-data:/data lianji-api
```

外层套一个 HTTPS 反向代理即可。`/healthz` 用于健康检查，业务 API 都需要设备会话或兼容的访问头。注意只跑单实例，持久目录权限给 UID `10001`。

**Ubuntu 24.04 原生方式：**

我自己在华为云上用的是 systemd，直接跑 `deploy/install-ubuntu.sh` 就能装好服务、开机自启和异常重启，数据目录归专用 `lianji` 用户管。具体步骤见 [Ubuntu 云主机直接部署](docs/pwa-deployment.md#ubuntu-云主机直接部署)。

旧数据需要通过受控备份迁移，不要把本地数据库、附件或 `.env` 提交到 Git。

## 本地测试与验收

前端检查：

```bash
cd frontend && npm ci && npm test && npm run build
```

后端检查：

```bash
python -m pip install -e './backend[dev]'
python -m pytest backend/tests/test_cloud_deployment.py -q
```

仓库 CI 会跑前端、后端、Docker 容器和 Ubuntu 原生服务的检查（全部用合成数据和脚本模型，不调用付费 API，也不涉及任何真实个人健康数据）。

其中 `Chat outcomes and published evaluation datasets (offline)` 这条流水线专门盯聊天主流程：
- **饮食更正**：按用户看到的编号回读实际库表，覆盖正常双步修改，以及“删除成功后更正冲突”的边界情况。
- **训练截图重发**：把聊天回执、入库组数和看板当天明细三方对齐，确保不重复写入。
- **训练建议兜底**：验证查完历史后不会丢掉当前问题，审核失败时也能保留可用证据。

本地想看留出题或生成审核计划，装完后端开发依赖后可以跑：

```bash
python scripts/evaluate_response_purpose.py --split heldout
python scripts/evaluate_answer_judge.py --dataset evals/chat-outcomes-v1.json
```

[回答目的题集](evals/response-purpose-v1.json)包含 8 道开发题、8 道留出题和 6 道委派对照题。比较主 Agent 单独处理与按需委派时，在相同证据、模型和调用预算下对照 `single` 与 `candidate`，逐题看最终回答是否解决问题、子 Agent 增加了什么依据，同时记录耗时和费用。真实模型运行另需显式选择 `--live` 和测试预算。

遇到用户重问或纠正时，从该聊天核对上一轮可见内容、本轮工具回执和最终数据。确认故障后，将其改写为合成案例。写入类断言具体哪些记录应改变、哪些应保留；回复类在[近期故障题集](evals/chat-outcomes-v1.json)中为同一证据标注可接受和有误的回答。保留独立问法供改完后检验。离线列出题目不代表模型答对了题。
