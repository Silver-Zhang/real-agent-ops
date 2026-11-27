# Agent 运行配置与工具

## 配置位置

| 配置 | 修改位置 | 加载位置 |
| --- | --- | --- |
| Worker 公共指令 | [Agent.md](../agent/deploy/worker/Agent.md) | 构建 RootFS 时安装为 `/opt/real-agent/share/AGENTS.md` |
| 项目指令 | 对应业务仓库根目录的 `AGENTS.md` | Worker 读取当前 MR 的 `/workspace/AGENTS.md` |
| 公共 Skills | [agent/deploy/worker/skills/](../agent/deploy/worker/skills/) 中各目录的 `SKILL.md` | 安装到 `/opt/real-agent/share/skills/` |
| 项目 Skills | 对应业务仓库的 `.opencode/skills/<名称>/SKILL.md` | Worker 从当前 MR 的 `/workspace/.opencode/skills/` 加载 |
| 后端与模型 | `deployment.toml` 的 `agent` 段 | Control 结合项目登记的后端覆盖，再为任务生成 OpenCode 配置 |
| 资源、站点与凭据 | 根目录的 `deployment.toml` | 发布时渲染服务单元；凭据取自受限文件 |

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

正式部署的 systemd Worker 使用 `RA_EXECUTOR=worker`。systemd Worker 的 OpenCode 配置由 `agent_backend.py` 生成，其中没有 MCP server 注册项。GitLab 讨论、代码发布和编译分别使用上表中的命令。

## 升级 OpenCode 和增加后端

OpenCode 版本、下载地址和摘要由 [opencode.lock.json](../agent/real_agent/opencode.lock.json) 固定。升级时在同一变更中更新锁文件，按新锁准备构建输入和 Runner 的测试二进制，再验证任务运行、会话续接、工具和 Skills 的加载。

当前发布脚本安装 OpenCode。其他 CLI 需要先随候选 Worker RootFS 打包，再在 `worker.json` 登记。能从标准输入接收任务、向标准输出写纯文本的程序可复用 `text-command` 适配器，二进制安装在 `/opt/real-agent/adapters/<名称>`，登记时填写 SHA-256。需要原生会话或专用工具协议的 CLI，应在 Worker 适配层实现并验收。各后端共用项目的计算镜像、资源限制和 Runtime。 [后端适配层](../agent/real_agent/agent_backend.py) · [部署验收](deployment.md#验收)

[项目接入与配置](projects.md) · [资源与时限](configuration-reference.md) · [脚本索引](../agent/tools/README.md)
