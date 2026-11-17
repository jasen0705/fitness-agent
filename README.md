# 练记 PWA

个人自用的 iPhone 主屏幕健身助手，采用 A 版训练与饮食一体看板。前端可连接 Vercel，后端使用独立 Python 容器和持久磁盘。

## 当前部署状态

前端已部署：https://lianji-pwa.vercel.app ，GitHub `main` 已关联 Vercel 的 `lianji-pwa` 项目。PWA 安装文件已验证。**云后端尚未部署，当前不能进行聊天、图片识别或保存记录**；后端资源和数据迁移另行确认。

## 部署结论

- **可行**：GitHub 保存源代码，Vercel 托管 PWA，独立云后端处理 Agent、图片识别和记录。电脑关机不影响已部署的云服务。
- **尚需后端资源**：现有 SQLite、附件和任务检查点必须持久保存。仅部署 Vercel 前端不构成完整可用的云端 Agent。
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
Dockerfile                单实例 Python 后端
docs/pwa-deployment.md    可行性、迁移步骤、测试范围与限制
```

## Vercel 前端

导入本私有仓库，Production Branch 选 `main`，Root Directory 选 **`frontend`**，Framework 选 Vite。配置公开变量：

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

在云主机上通过 HTTPS 反向代理访问容器；托管容器平台使用平台的 HTTPS 域名。`/healthz` 用于存活检查，`/api/*` 仍需个人访问码。只部署一个后端实例；持久目录归 UID 10001 所有。

旧数据迁移需另外执行受控备份与迁移，不能把本机数据库、附件或 `.env` 提交到 GitHub。

## 本地验证

```bash
cd frontend && npm ci && npm test && npm run build
```

```bash
python -m pip install -e './backend[dev]'
python -m pytest backend/tests/test_cloud_deployment.py -q
```

CI 检查前端与 Linux 容器；不调用付费模型，不使用个人健康记录。验收边界与 GitHub/官方参考见 [部署说明](docs/pwa-deployment.md)。本项目未附带任何真实密钥、个人库或云端付费资源。
