# GymCoach 来源与适配

- 上游：https://github.com/gymcoach-app/gymcoach
- 固定提交：`17f251f7bcf68289f9af893b3d71cb887f064dc7`
- `chat-system-prompt.ts`：上游 `lib/prompts/chat-system-prompt.ts` 原文件，未修改。
- `LICENSE`：上游 MIT 许可证，版权归 GymCoach contributors。

练记的 `backend/fitness_agent/gymcoach.py` 在运行时加载这份提示词，保留其教练角色和自由表达规范，将只读聊天限制与现场字段适配为练记实际接口。上下文装配沿用上游 `lib/coach.ts` 的本周、上周、最近八周与当前训练组织方式，数据查询和算术复用练记已有实现。

未搬入上游数据库、鉴权或前端应用。健康、饮食、计划和余力缺失时保持未知，不复制上游估算为本人的实际事实。
