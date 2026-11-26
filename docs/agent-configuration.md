# Agent 运行配置与工具

## 配置位置

| 配置 | 修改位置 | 加载位置 |
| --- | --- | --- |
| Worker 公共指令 | [Agent.md](../agent/deploy/worker/Agent.md) | 构建 RootFS 时安装为 `/opt/real-agent/share/AGENTS.md` |
| 项目指令 | 对应业务仓库根目录的 `AGENTS.md` | Worker 读取当前 MR 的 `/workspace/AGENTS.md` |
| 公共 Skills | [agent/deploy/worker/skills/](../agent/deploy/worker/skills/) 中各目录的 `SKILL.md` | 安装到 `/opt/real-agent/share/skills/` |
| 项目 Skills | 对应业务仓库的 `.opencode/skills/<名称>/SKILL.md` | Worker 从当前 MR 的 `/workspace/.opencode/skills/` 加载 |
| 后端与模型 | Server 29 的 `/etc/real-agent-platform/worker.json` | Control 读取 `backend`、`backends` 和项目级后端覆盖，再为任务生成 OpenCode 配置 |
| 资源、站点与凭据 | Server 29 的现场配置与 systemd 覆盖 | 入口包括 `control.env`、`worker.json`、[部署配置目录](../agent/deploy/README.md) |

本仓库根目录的 [AGENTS.md](../AGENTS.md) 用于开发和维护本仓库。更新线上 Worker 的公共指令或 Skills 时，修改对应源码后，随 Worker RootFS 重新构建并发布。项目指令和 Skills 跟随 GitLab 核实的 MR 工作区加载。OpenCode 的启动配置由 Worker 生成，项目的可执行 OpenCode 配置和插件加载处于禁用状态。 [RootFS 构建脚本](../agent/tools/prepare.sh) · [OpenCode 后端](../agent/real_agent/agent_backend.py)

## Agent 可用的工具

| 工具 | 用途 |
| --- | --- |
| OpenCode 内置工具 | 在隔离的 Worker 中读取和修改当前 MR 的源码 |
| [ra-compute](../agent/tools/ra-compute) | 在项目计算容器内执行编译和测试，复用该 MR 的 `/build` |
| [ra-discussions](../agent/tools/ra-discussions) | 读取当前 MR 的讨论 |
| [ra-publish](../agent/tools/ra-publish) | 将已授权的文件更新交给 Control 核验和发布 |
| [gitlab-job-diagnosis](../agent/deploy/worker/skills/gitlab-job-diagnosis/SKILL.md) | 指导 Agent 通过站点 HTTPS 通道和 `curl` 查询 GitLab 流水线及 Job 日志 |

## MCP

Server 29 的 systemd Worker 使用 `RA_EXECUTOR=worker`。systemd Worker 的 OpenCode 配置由 `agent_backend.py` 生成，其中没有 MCP server 注册项。GitLab 讨论、代码发布和编译分别使用上表中的命令。

代码另有旧版 `RA_EXECUTOR=opencode` Broker 路径。它通过本地 `agent` MCP server 暴露 `write_file`、`edit_file` 和 `compute`。定义和注册代码分别在 [job_tools.py](../agent/real_agent/job_tools.py) 与 [sandbox_client.py](../agent/real_agent/sandbox_client.py)。

## 升级 OpenCode 和增加后端

OpenCode 版本、下载地址和摘要由 [opencode.lock.json](../agent/real_agent/opencode.lock.json) 固定。升级时在同一变更中更新锁文件，按新锁准备构建输入和 Runner 的测试二进制，再验证任务运行、会话续接、工具和 Skills 的加载。

项目可在 `worker.json` 选择已经注册的后端。接入另一个 CLI 时，在后端适配层定义如何传入任务、读取输出和处理中断，并为安装的二进制固定来源和摘要。Claude Code 的接入按这一流程单独实现和验收。 [后端适配层](../agent/real_agent/agent_backend.py) · [部署验收](deployment.md#验收)

[项目接入与配置](projects.md) · [资源与时限](configuration-reference.md) · [脚本索引](../agent/tools/README.md)
