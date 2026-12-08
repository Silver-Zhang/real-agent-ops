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

Server 29 的生产模型选项维护在 [站点模型配置](../agent/deploy/sites/server29/agent.toml)，随 GitLab 发布更新。其他站点从各自的部署配置读取模型选项。模型凭据均在宿主 `credentials/` 目录配置。 [部署与回退](deployment.md#server-29-模型配置)

Worker 从只读任务文件取得管理员选定的配置，OpenCode 直接通过 HTTPS 访问对应端点。现有 `[agent.opencode]` 是 `default` 配置。可添加 `[agent.opencode.profiles.<名称>]` 覆盖端点、provider、模型、密钥文件和 token 限额。站点用 `default_profile` 选默认配置，已登记的项目可在 `worker.json` 项目条目中用 `model_profile` 选择配置。命名配置有独立的 OpenCode 会话存储，切换配置后可用已有讨论历史继续任务。

`provider` 选择上游协议，支持 `openai-compatible`（Chat Completions）、`openai`（Responses）和 `anthropic`（Messages）。可选的 `effort` 使用 OpenCode 原生 variant，生效值以目标模型和端点的支持为准。命名配置若省略 `effort`，使用上游默认强度。切换模型或 provider 时使用新的配置名，便于继续原配置已有的会话。

管理员将模型密钥保存在 `<paths.config_dir>/credentials/` 下。目录权限为 `0700`，文件为 `root:root 0600`。`credential` 填文件名，默认 `model-api-key`，命名配置可复用站点密钥或使用独立文件。systemd 在每次启动分析 Worker 时载入已配置的模型凭据，OpenCode 使用所选配置对应的凭据。轮换同名文件后，下一个启动的 Worker 自动使用新密钥。

模型请求时限与整项任务时限分别由 `resources.worker_policy.provider_timeout_seconds` 和 `executor_timeout_seconds` 配置。设为 `0` 时，平台不另外限制相应时长，CLI 或模型服务仍可能有自己的请求时限。

## 在 MR 讨论中选择模型

每条任务都要在评论正文里点名 `@real-agent`，包括在 Agent 回帖下说“继续”。每条通过接单检查的新评论都先交给站点配置的判断模型。它分别给出 CLI、模型和强度的处理方式，并判断任务类型和审查投递范围。任务难度只影响交给 Auto 的强度，普通续问直接沿用先前设置。用户可以用自然语言指明任意一项。未说明的项沿用本讨论上次实际使用的设置，新讨论采用项目或站点默认配置。

```text
@real-agent 这轮拿 Claude Code 搭 DeepSeek Flash，强度 high，检查这个改动。
@real-agent 接着说。工具和模型照旧，这次让它少花些推理时间。
@real-agent 按项目默认配置重新来，这次强度你判断。
```

Control 根据结构化选项沿用、恢复或切换各项配置，校验组合和任务类型后启动对应 Worker。用户指定的 CLI 在站点不可用时，Agent 在原讨论提示并结束本轮任务。组合不兼容、服务失败或响应超时时也会说明原因。同一 Webhook 重送共享任务及回执。任务仅使用 GitLab 数据时，判断模型可选择免检出。已结束的 MR 仍按 GitLab 状态处理。

项目条目中的 `"model_profile": "Auto"` 与 `"reasoning_effort": "auto"` 可分别将模型和强度交给判断模型。新讨论或恢复项目默认时，模型 Auto 选出的连接仍使用项目指定的强度设置。项目未配置强度时，使用所选模型的默认档位。已有名为 `auto` 的连接可继续使用，明确的 `Auto` 表示自动选择。两个 CLI 的基础配置及命名 profile 可设置 `allowed_efforts` 限定可选强度，空列表保留上游默认。切换 CLI、连接或强度会开启新的原生会话，并传入经核对的讨论历史。

### 判断模型和可选 Jev

仓库模板使用 DeepSeek Flash 的 Chat Completions 接口。管理员可用 `[agent.opencode]` 的 `auto_selector_profile` 指定别的已登记连接，省略时用基础连接。每个任务至多一次分类调用，最长 10 秒，请求不提供工具。它包含当条评论、已登记的公开选项、项目默认值以及上次实际选型。systemd 从站点凭据目录给 Control 提供 `task-decision-key`，执行 Worker 继续独立加载自己的模型凭据。 [DeepSeek JSON 输出](https://api-docs.deepseek.com/guides/json_mode/)

站点可在 `[agent.jev]` 配置 Jev 的 System One 连接。`endpoint` 填到 `/v1`，程序会追加 `/systemone`。使用 TypeSafe 直连时填 TypeSafe 凭据的文件名，使用 REAL 中转站时填中转站为 Jev 分组签发的凭据文件名。凭据与其他模型凭据一起保存在部署主机。`enabled = true` 启用 Jev，已有配置省略该字段时也启用。设成 `false` 后，判断模型由 `auto_selector_profile` 指定。 [TypeSafe System One](https://docs.typesafe.ai/api/system-one.md) · [判断模型评测](../agent/tests/README.md#判断模型评测)

Jev 只选择 CLI、供应商、模型和推理强度。主 Agent 理解评论、选择工具并执行任务。启用 Jev 时，评论不会自动进入旧的 MR 审查工作流。

```toml
[agent.jev]
enabled = true
endpoint = "https://api-sub2api.reallab.eu.cc/v1"
model = "jev-latest"
credential = "jev-api-key"
```

## 在 MR 中发起代码审核

在要收取总结的讨论中发送 `@real-agent 请审核这个 MR，重点检查边界条件和已有测试。` 希望本次指定模型时，可以写 `@real-agent 用 Claude Code 跑 DeepSeek Flash，推理强度设为 high，审查这次改动。` 模型与强度须已在站点登记。询问上次意见的依据会继续普通对话，要求重新审查会针对本轮核验的提交再走一次流程。

“请审查这个 MR，但只在原讨论回复总结”仍会执行完整审查，已确认的问题列在原讨论的一条回复里。普通审查默认也会发表行内意见。

如果还要求动手修复、编译、跑测试或发布，例如“请审查这个 MR 并运行相关测试”，平台会保留整条请求，交给具备编辑、计算和 GitLab 工具的普通 Worker 处理。“重点检查测试覆盖”属于静态审查。

1. Worker 固定 GitLab 提供的差异版本。两名审查员在独立 CLI 会话中并行读取同一份源码，一名检查行为和错误处理，一名检查边界和测试覆盖。两者使用本轮选定的模型。
2. 裁决者独立读取源码并逐项决定保留、合并、排除或标为待核实。Worker 核对保留意见的变更行和裁决者引用的原文。大文件等未能覆盖的内容、角色失败及超时会在总结里说明。
3. 回帖 Worker 通过 GitLab MCP 将有依据的意见发到对应差异行，再把总结和行内讨论链接发回原讨论。MR 已换版本时，停止投递剩余行内意见。GitLab 写入后连接中断时，平台凭标记和位置只读核对回执，避免重发。同一次 Webhook 重送沿用原任务。

工作流脚本随 Worker 发布。扩展入口在 [工作流登记表](../agent/real_agent/workflows.py)。工作流由判断模型选择，脚本负责限时执行、结果校验和汇总。任务输入复用已选 CLI、模型、发起评论和核验过的 MR 提交。新流程如需不同的 GitLab 写操作，还要接入对应的回执处理。现有审核流程可以直接作为将来接入 DevFlower 时的输入输出示例。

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

Claude Code 可在 `[agent.claude_code.profiles.<名称>]` 中覆盖 `endpoint`、`vendor`、`model`、`credential`、`output_tokens` 和力度设置。每个连接都使用 Anthropic Messages 协议，Worker 加载选中配置的凭据。若覆盖服务地址，请为该地址填写公开供应商名。可在 `[agent.claude_code]` 用 `default_profile` 选站点默认连接。

在 `[agent]` 中设置 `backend = "claude-code"` 会选择站点默认后端。在 `worker.json` 单个项目条目中填写同样的 `backend` 可单独切换。切换到 Claude 时，将项目 `model_profile` 改成 Claude 已登记的 profile，或移除该字段以采用 Claude 的站点默认。切换后，Agent 使用已核验的讨论历史继续任务，后续按原讨论恢复该后端的原生会话。Claude 的模型或服务地址发生变化时也从已核验的讨论历史接续。两个 CLI 都使用相同的 MR 工作区、计算、附件、发布确认和回帖入口。

Claude Code 使用非交互模式启动。Worker 显式加载公共指令，列出公共和项目 Skills 供 Claude 通过 Read 读取。项目内的 Claude Code hooks 和本地设置处于禁用状态。 [Claude Code CLI](https://code.claude.com/docs/en/headless)

## 升级 CLI 和增加后端

OpenCode 和 Claude Code 的版本及可执行文件摘要分别由 [opencode.lock.json](../agent/real_agent/opencode.lock.json) 和 [claude.lock.json](../agent/real_agent/claude.lock.json) 固定。升级 MR 更新一个 CLI 的锁文件，CI 按新锁验证任务运行、会话续接、工具和 Skills 的加载。Worker 随已验归档换版。 [定期检查和发布](deployment.md#定期检查-cli-版本)

发布脚本安装 OpenCode，并按站点配置安装 Claude Code。其他 CLI 需要先随候选 Worker RootFS 打包，再在 `worker.json` 登记。能从标准输入接收任务、向标准输出写纯文本的程序可复用 `text-command` 适配器，二进制安装在 `/opt/real-agent/adapters/<名称>`，登记时填写 SHA-256。各后端共用项目的计算镜像、资源限制和 Runtime。 [后端适配层](../agent/real_agent/agent_backend.py) · [部署验收](deployment.md#验收)

[项目接入与配置](projects.md) · [资源与时限](configuration-reference.md) · [脚本索引](../agent/tools/README.md)
