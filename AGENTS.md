# REAL Agent 仓库维护

- 修改前先读 `agent/README.md` 和 `runbooks/real-agent-repository.md`。
- Control、Worker 和 Runtime 的运行文件从已批准的完整提交打包。Agent 公共指令在 `agent/deploy/worker-instructions.md`，公共 Skills 在 `agent/deploy/skills/`。
- 保护已有任务、工作区、构建缓存、讨论会话与回执。服务器文件、权限、服务、Webhook 和生产数据的变更须有对应授权。
- 仓库只保存脱敏配置。测试使用合成数据、专用 RootFS 夹具和固定 OpenCode，凭据留在服务器。
- 提交 MR 前运行 Agent 单测和适用的真实隔离测试，报告跳过项。
