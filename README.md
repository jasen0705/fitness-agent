# 练记（fitness agent）

一个个人自用的健身与饮食管理 Agent 应用。用户可以直接上传训练截图，或用自然语言记录、修改训练和饮食，系统结合历史记录给出下一次训练建议与饮食安排，并在看板里回看执行情况。

线上前端采用 PWA 形态（React + Vercel），可以添加到 iPhone 主屏幕日常使用；后端是独立的 FastAPI + LangGraph Agent 服务，数据持久化在云主机的 SQLite 中，脱离电脑也能持续运行。

> **体验说明**：线上入口（https://lianji-pwa.vercel.app）连接的是个人私有数据和自费模型额度，默认开启设备鉴权，**暂不开放免登录体验**。页面效果见下方截图；如果想本地跑通核心链路，可以使用仓库里的合成数据和脚本模型执行离线测试。

## 界面预览

### 1. Agent 对话工作台
支持自然语言提问和单轮最多 10 张训练截图/语音输入，提供“沿用上次 / 训练分析 / 记录核对”快捷入口，右上角可展开单次运行的详情追踪。

![Agent 对话工作台](docs/screenshots/chat.jpg)

### 2. 训练 × 饮食一体看板
整合月度/周视图的训练天数、实际组数、容量小计（kg·次）、饮食安排与当天热量目标，方便直接回看执行情况并快速补记训练或饮食。

![训练与饮食一体看板](docs/screenshots/training-board.jpg)

### 3. 饮食库
维护常吃食物和固定餐食，支持 **Agent 导入** 和手动添加，保留份量口径、热量与宏量营养素信息，支持一键按份记一餐。

![饮食库](docs/screenshots/food-library.jpg)

### 4. 运行观测与评测
集中记录模型请求次数、失败率、账本费用、业务评审结果，以及从上游流式输出、服务端 SSE 推送到浏览器首次渲染各阶段的 **P50 / P95 耗时分位数**。

![运行观测与评测](docs/screenshots/observability.jpg)

## 核心工程设计

- **多模态记录与写入一致性**：单轮对话支持最多 10 张训练截图（多选、追加、粘贴、移除），围绕截图识别、逐组核对与幂等去重保证记录不重不漏，详见 [多图说明](docs/chat-multiple-images.md)。
- **Agent 运行与领域规则**：用 Python + FastAPI 承接对话与业务 API，通过 LangGraph 编排工具调用与状态流转，领域规则与提示词独立维护在 `skills/agent/`。
- **可观测与离线评测**：内置分阶段延迟、上游请求数与费用账本观测；离线评测使用合成数据和脚本模型覆盖核心聊天链路（饮食更正冲突、训练截图重发去重、查历史后保留原问题与审核失败兜底），每次推送自动跑 CI 校验。
- **私有化与云端部署**：普通链接不会向未登录设备暴露数据；个人私密链接完成首次登录后由设备 Cookie 保持会话。SQLite、附件与检查点均落在云主机持久目录。

## 代码快速导航

| 模块 | 目录 / 入口 | 说明 |
| --- | --- | --- |
| 后端与 Agent 核心 | `backend/fitness_agent/` | FastAPI 接口、Agent 编排、SQLite 与云端入口 |
| 提示词与领域规则 | `skills/agent/` | 角色提示与业务边界规则 |
| 教练提示词参考 | `third_party/gymcoach/` | 引用的外部提示词及原许可证 |
| 回归测试 | `backend/tests/` | 基于合成数据的后端与部署检查 |
| 离线评测 | `scripts/evaluate_response_purpose.py`、`scripts/evaluate_answer_judge.py` | 留出题回放与审核计划生成 |
| 前端与 PWA | `frontend/` | React 一体看板、manifest、Service Worker、Vercel 配置 |
| 部署配置 | `deploy/`、`Dockerfile` | 环境变量示例、ngrok 与 systemd 开机自启配置 |

## 测试与评测复现

安装后端开发依赖后，在仓库根目录可直接复现（全程使用合成数据和脚本模型，不调用付费 API，也不含任何个人健康数据）：

```bash
# 后端部署与回归检查
python -m pip install -e './backend[dev]'
python -m pytest backend/tests/test_cloud_deployment.py -q

# 查看留出题 / 生成离线审核计划
python scripts/evaluate_response_purpose.py --split heldout
python scripts/evaluate_answer_judge.py --dataset evals/chat-outcomes-v1.json
```

前端构建与测试：

```bash
cd frontend && npm ci && npm test && npm run build
```

CI 每次推送都会跑 `Chat outcomes and published evaluation datasets (offline)`，重点验证三类容易出错的链路：
- **饮食更正**：按用户看到的编号回读实际库表，覆盖正常修改和“删除后更正冲突”的边界情况。
- **训练截图重发**：对照聊天回执、入库组数和看板当天明细，确认不会重复记账。
- **训练建议兜底**：检查查完历史后是否保留了用户原问题，以及审核失败时是否保留了可用证据。

## 在线部署说明

- **前端入口**：https://lianji-pwa.vercel.app （需登录访问）
- **部署链路**：Vercel（前端）→ `/api/*` 代理转发（经 ngrok 免费开发域名）→ 华为云上海（Ubuntu systemd + FastAPI + SQLite 持久磁盘）。
- **已验证项**：浏览器端实测 5.53MB 合成长图上传、缩略图预览、输入框编辑、SSE 流式回复，以及后端配置与鉴权链路。
- **已知边界**：PWA 界面可离线缓存，但对话、识图和保存需联网；暂不支持 HealthKit 原生权限与推送通知。ngrok 免费版有流量和请求数上限（1GB / 20,000 次请求/月），用完会暂停但不会自动扣费。

完整的部署步骤与限制见 [docs/pwa-deployment.md](docs/pwa-deployment.md)。

### 自行部署简述

- **Vercel 前端**：导入本仓库，Production Branch 选 `main`，Root Directory 选 `frontend`，Framework 选 `Vite`。走 ngrok 代理时保持 `VITE_API_ORIGIN` 未设置，让 `/api/*` 经 `frontend/vercel.json` 转发以保留同源 Cookie 和 `ngrok-skip-browser-warning` 头；如果直连自己的 HTTPS 后端域名，再配置 `VITE_API_ORIGIN=https://你的后端域名`（不含 `/api`，且不要在 `VITE_` 变量里放任何密钥）。
- **Docker 后端**：复制 `deploy/cloud.env.example` 为 `deploy/cloud.env` 填写访问码、前端来源与模型配置后启动单实例容器（持久目录归 UID `10001`）：
  ```bash
  docker build -t lianji-api .
  docker volume create lianji-data
  docker run -d --name lianji-api --restart unless-stopped \
    --env-file deploy/cloud.env -p 127.0.0.1:8080:8080 \
    -v lianji-data:/data lianji-api
  ```
- **Ubuntu systemd**：云主机可直接运行 `deploy/install-ubuntu.sh`，会自动配置开机自启、异常重启和专用 `lianji` 用户数据目录。不要将真实数据库、附件或 `.env` 提交到 Git。
