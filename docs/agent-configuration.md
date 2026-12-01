# Agent 运行配置与工具

## 配置位置

| 配置 | 修改位置 | 加载位置 |
| --- | --- | --- |
| Worker 公共指令 | [Agent.md](../agent/deploy/worker/Agent.md) | 构建 RootFS 时安装为 `/opt/real-agent/share/AGENTS.md` |
| 项目指令 | 对应业务仓库根目录的 `AGENTS.md` | Worker 读取当前 MR 的 `/workspace/AGENTS.md` |
| 公共 Skills | [agent/deploy/worker/skills/](../agent/deploy/worker/skills/) 中各目录的 `SKILL.md` | 安装到 `/opt/real-agent/share/skills/` |
| 项目 Skills | 对应业务仓库的 `.opencode/skills/<名称>/SKILL.md` | Worker 从当前 MR 的 `/workspace/.opencode/skills/` 加载 |
| 后端与模型 | `deployment.toml` 的 `agent` 段 | Control 按项目选择后端和模型配置，Worker 启动对应的 CLI |
| 资源、站点与凭据 | 根目录的 `deployment.toml` | 发布时渲染服务单元；凭据取自受限文件 |

本仓库根目录的 [AGENTS.md](../AGENTS.md) 用于开发和维护本仓库。更新线上 Worker 的公共指令或 Skills 时，修改对应源码后，随 Worker RootFS 重新构建并发布。项目指令和 Skills 跟随 GitLab 核实的 MR 工作区加载。OpenCode 的启动配置由 Worker 生成，项目的可执行 OpenCode 配置和插件加载处于禁用状态。 [RootFS 构建脚本](../agent/tools/prepare.sh) · [OpenCode 后端](../agent/real_agent/agent_backend.py)

## 管理模型与密钥

Worker 从只读任务文件取得管理员选定的配置，OpenCode 直接通过 HTTPS 访问对应端点。现有 `[agent.opencode]` 是 `default` 配置。可添加 `[agent.opencode.profiles.<名称>]` 覆盖端点、provider、模型、密钥文件和 token 限额。站点用 `default_profile` 选默认配置，已登记的项目可在 `worker.json` 项目条目中用 `model_profile` 选择配置。命名配置有独立的 OpenCode 会话存储，切换配置后可用已有讨论历史继续任务。

`provider` 选择上游协议，支持 `openai-compatible`（Chat Completions）、`openai`（Responses）和 `anthropic`（Messages）。可选的 `effort` 使用 OpenCode 原生 variant，生效值以目标模型和端点的支持为准。命名配置若省略 `effort`，使用上游默认强度。切换模型或 provider 时使用新的配置名，便于继续原配置已有的会话。

管理员将模型密钥保存在 `<paths.config_dir>/credentials/` 下。目录权限为 `0700`，文件为 `root:root 0600`。`credential` 填文件名，默认 `model-api-key`，命名配置可复用站点密钥或使用独立文件。systemd 在每次启动分析 Worker 时载入已配置的模型凭据，OpenCode 使用所选配置对应的凭据。轮换同名文件后，下一个启动的 Worker 自动使用新密钥。

模型请求时限与整项任务时限分别由 `resources.worker_policy.provider_timeout_seconds` 和 `executor_timeout_seconds` 配置。设为 `0` 时，平台不另外限制相应时长，CLI 或模型服务仍可能有自己的请求时限。

## Agent 可用的工具

| 工具 | 用途 |
| --- | --- |
| CLI 内置工具 | 在隔离的 Worker 中读取和修改当前 MR 的源码 |
| [ra-compute](../agent/tools/ra-compute) | 在项目计算容器内执行编译和测试，复用该 MR 的 `/build` |
| GitLab MCP `get_merge_request` | 分页读取当前 MR 的评论，按讨论 ID 找到对应评审线程 |
| [ra-publish](../agent/tools/ra-publish) | 将已授权的文件更新交给 Control 核验和发布 |
| [gitlab-job-diagnosis](../agent/deploy/worker/skills/gitlab-job-diagnosis/SKILL.md) | 用可用的 MCP 工具查询流水线和 Job，通过站点 HTTPS 补读原始 trace |
| [gitlab-attachments](../agent/deploy/worker/skills/gitlab-attachments/SKILL.md) | 按需读取 GitLab 评论附件，并把用户指定的结果附在原讨论回复中 |

## 评论附件

Worker 使用 GitLab Markdown Uploads API 收发附件，复用 `gitlab-mcp-token`。为该细粒度令牌在目标项目授权 `Projects → Markdown Upload → Read` 和 `Create`。GitLab 会继续校验账号在项目中的权限。

下载文件存放在该 Worker 的临时目录，随任务结束回收。单次下载最多使用当前剩余临时空间的一半。Agent 可直接读取文本附件。图片和 PDF 可原样收发，OpenCode 原生识别这些文件还需配置对应的模型输入能力。回帖附件存放在 GitLab 项目的上传存储，可从原讨论打开。需要额外留存计算结果时，仍可使用 `ra-compute keep`。 [GitLab 附件 API](https://docs.gitlab.com/api/project_markdown_uploads/) · [细粒度令牌权限](https://docs.gitlab.com/auth/tokens/fine_grained_access_tokens_rest/#markdown-upload)

## MCP

在站点 `deployment.toml` 中设置 `gitlab.mcp_enabled = true` 后，OpenCode 和 Claude Code 都直接连接 `<gitlab.url>/api/v4/mcp`。该配置默认关闭。Control 负责接单和回执，Worker 执行 GitLab MCP 调用，Runtime 负责计算。

使用站点的 GitLab Agent 账号创建细粒度个人访问令牌，添加用户级 `MCP tool → Execute`。管理员将令牌保存为 `<paths.config_dir>/credentials/gitlab-mcp-token`，文件由 root 所有，权限为 `0600`。systemd 启动分析 Worker 和回帖 Worker 时加载凭据。轮换时在同目录原子替换文件，下一次启动的 Worker 使用新令牌。核对读工具和回帖都可用后，再撤销旧令牌。 [GitLab MCP 认证](https://docs.gitlab.com/user/model_context_protocol/mcp_server/#authentication)

Claude Code 的 MCP 静态请求头来自任务私有临时配置，使用 `0600` 权限，随 Worker 退出回收。演练任务默认没有授权的 GitLab MCP 或 HTTPS 凭据。需要在演练中查询 GitLab 时，创建一枚独立的细粒度令牌，仅授予用户级 `MCP tool → Execute` 和所需的 `Read` 权限。将令牌保存为 `<paths.config_dir>/credentials/gitlab-mcp-dry-run-token`，文件由 root 所有，权限为 `0600`，并在站点配置中设置 `gitlab.mcp_dry_run_enabled = true`。Worker 在演练中对 MCP 和附件读取使用这枚令牌，GitLab 校验每项操作的权限。 [GitLab MCP 工具授权](https://docs.gitlab.com/development/duo_agent_platform/mcp/#authorize-fine-grained-tokens)

正式任务遭 GitLab 拒绝 MCP 访问时，Job 日志仍可通过原有 HTTPS 查询。如果回帖也被拒绝，未确认的 MR 回复会保留在现有投递记录中。更换有效令牌后，新 Worker 可以恢复 MCP。

按需读取 GitLab 上的评审评论需要启用 MCP。Worker 收到当前项目、MR、原讨论和触发评论的编号，按需查询。已留存的 Agent 对话继续按原讨论续接。

正式任务提供 27 项读取工具和 10 项写入工具。Agent 根据发起评论的自然语言请求选择工具，写入遵循该评论授权的操作和目标。配置只读令牌的演练任务提供 27 项读取工具。GitLab 按令牌及其账号的实际权限校验调用。项目资料可跨项目查阅。同一 MR 的任务依次运行，不同 MR 受站点并发上限调度。

发起 GitLab 任务的评论示例。

```text
@real-agent 请在当前测试项目创建一个标题为「流水线日志验收」的 Issue。
```

写入所需的细粒度令牌权限随动作变化。创建分支和提交分别使用 `Branch → Create` 和 `Commit → Create`，Fork 使用 `Project → Fork`，创建和重试流水线分别使用 `Pipeline → Create` 和 `Pipeline → Update`，创建工作项和原讨论评论使用 `Work Item → Create`。MR 的创建、更新、批准和合并分别使用 `Merge Request` 对应的动作。 [GitLab REST 权限](https://docs.gitlab.com/auth/tokens/fine_grained_access_tokens_rest/) · [GitLab GraphQL 权限](https://docs.gitlab.com/auth/tokens/fine_grained_access_tokens_graphql/)

Control 登记最终回复后，通过本机 socket 启动一个回帖 Worker。这个 Worker 使用与分析 Worker 相同的账号和 RootFS，校验令牌身份后直接调用官方 `save_note`，再把回复 ID 交回 Control。Control 保存回执和去重标记，回执丢失时通过 REST 核对原讨论。Issue 回帖和代码发布沿用已有流程。GitLab 按 `@real-agent` 在目标项目中的权限校验 MCP 调用。 [19.5.8 MCP 工具定义](https://gitlab.com/gitlab-org/gitlab/-/blob/v19.5.8-ee/app/services/mcp/tools/notes/save_note_service.rb)

## Claude Code

在 `deployment.toml` 增加 `[agent.claude_code]`，填写 `binary`、`endpoint`、`model`、`output_tokens` 和可选的 `effort`。`binary` 指向管理员准备的固定版本 Linux 二进制。部署时核对 [Claude Code 锁文件](../agent/real_agent/claude.lock.json) 中的 SHA-256，再装入 Worker RootFS。Claude Code 连接 Anthropic Messages 兼容接口。例如 DeepSeek Flash 使用 `https://api.deepseek.com/anthropic` 和 `deepseek-flash`。[DeepSeek 接入文档](https://api-docs.deepseek.com/guides/anthropic_api/)

模型凭据使用与 OpenCode 相同的受限目录。Claude Code 的默认文件名为 `claude-api-key`，可用 `credential` 改成站点已有的文件名。CLI 使用固定的 `apiKeyHelper` 读取本次 systemd 凭据。输出 token 仍受目标模型和 Claude Code 的上限约束。普通任务的评论用法不变。

在 `[agent]` 中设置 `backend = "claude-code"` 会选择站点默认后端。在 `worker.json` 单个项目条目中填写同样的 `backend` 可单独切换。切换到 Claude 时，同一次配置更新应移除该项目原有的 OpenCode `model_profile`。切换后，Agent 使用已核验的讨论历史继续任务，后续按原讨论恢复该后端的原生会话。Claude 的模型或服务地址发生变化时也从已核验的讨论历史接续。两个 CLI 都使用相同的 MR 工作区、计算、附件、发布确认和回帖入口。

Claude Code 使用非交互模式启动。Worker 显式加载公共指令，列出公共和项目 Skills 供 Claude 通过 Read 读取。项目内的 Claude Code hooks 和本地设置处于禁用状态。 [Claude Code CLI](https://code.claude.com/docs/en/headless)

## 升级 CLI 和增加后端

OpenCode 和 Claude Code 的版本及可执行文件摘要分别由 [opencode.lock.json](../agent/real_agent/opencode.lock.json) 和 [claude.lock.json](../agent/real_agent/claude.lock.json) 固定。升级 MR 更新一个 CLI 的锁文件，CI 按新锁验证任务运行、会话续接、工具和 Skills 的加载。Worker 随已验归档换版。 [定期检查和发布](deployment.md#定期检查-cli-版本)

发布脚本安装 OpenCode，并按站点配置安装 Claude Code。其他 CLI 需要先随候选 Worker RootFS 打包，再在 `worker.json` 登记。能从标准输入接收任务、向标准输出写纯文本的程序可复用 `text-command` 适配器，二进制安装在 `/opt/real-agent/adapters/<名称>`，登记时填写 SHA-256。各后端共用项目的计算镜像、资源限制和 Runtime。 [后端适配层](../agent/real_agent/agent_backend.py) · [部署验收](deployment.md#验收)

[项目接入与配置](projects.md) · [资源与时限](configuration-reference.md) · [脚本索引](../agent/tools/README.md)
