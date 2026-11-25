# REAL Agent 运维

本仓库维护 Server 29 上 REAL Agent 的 Control、Worker、Runtime、部署与回退工具、站点模板和验收测试。GitLab 主站、74 的升级与备份记录继续由 `gitlab-ops` 维护。

- 了解 Agent 的执行链、目录和权限，请读 [Agent 说明](agent/README.md)。
- 发布制品、CI 前提和部署回退步骤见 [部署手册](runbooks/real-agent-repository.md)。
- 项目接入、任务核对和现场排查见 [现场运维手册](runbooks/real-agent.md)。

首批源码来自已做隔离部署与回退验证的独立源码包，应用基线是 Server 29 曾读回的 `0599cab90f50ed83120a95a386cf18e685974bdd`。仓库保存脱敏模板和合成测试材料。现场凭据和任务状态由 Server 29 按现有目录权限管理。首次现场发布单独核对当前服务版本并完成验收。

在仓库根目录进行本地部署检查。

```bash
cd agent
python3 -B -m unittest -v tests.test_server29_deploy tests.test_service_layout
```
