# REAL Agent 仓库维护

- 改代码时从 `agent/README.md` 找入口。修改部署或运维流程时查 `docs/deployment.md` 与相关手册。
- 发布须使用经过审查的完整提交。Worker 公共指令在 `agent/deploy/worker/Agent.md`，公共 Skills 在 `agent/deploy/worker/skills/`。两者随 RootFS 发布。
- 保留已有任务、工作区、构建缓存、讨论会话与回执。修改生产文件、权限、服务、Webhook 或数据前取得相应授权。
- 示例配置须脱敏。凭据留在服务器。测试使用合成数据、专用 RootFS 夹具和固定的 OpenCode 二进制。
- 提交 MR 前运行 Agent 单测和适用的隔离验证，说明跳过项。
