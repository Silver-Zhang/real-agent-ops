# REAL GitLab Agent

在已接入项目的 MR 讨论中，用 `@real-agent` 交办任务。Agent 可以阅读、修改当前 MR 的源码，按需在项目的计算镜像中编译和测试。live 模式将答复或失败说明发回触发它的讨论。独立仓库从构建、CI 到一键部署和回退见[仓库运维手册](../runbooks/real-agent-repository.md)，服务与任务排查见[现场运维手册](../runbooks/real-agent.md)。

## 发起任务和追问

1. 在新评论的正文中写明目标，例如「@real-agent 请查看本 MR 如何处理空输入，补一个最小测试并运行」。GitLab 投递 Note Hook 后，Control 核对来源、Webhook 凭据、项目 ID 与路径、发起人 ID 和机器人身份。通过校验后先入库，再应答 Webhook。
2. 在原讨论继续评论，例如「@real-agent 请用上一轮的测试验证负数输入」。系统取该讨论最近至多两条已确认的问答摘要，并在后端支持时恢复该讨论的原生会话。另开讨论会使用独立的对话上下文，共用同一 MR 的源码和 build。同 MR 的评论任务串行，不同 MR 最多可并行五个任务。Agent 可以在一个任务内委派或并行执行。
3. 源分支推进时，核实过的工作区可以同步。已有提交和本地修改先保留在 Git 恢复引用中，Worker 再尝试应用到新基线。出现冲突时会向该任务的 Agent 提供恢复引用，供它在用户授权范围内处理。不确定的更新保留现场并锁住该 MR。编辑旧评论不会触发新任务，每条新评论只受理一次。

如果要追问「上轮约定的检查代号是什么」，请点原讨论下的「回复」。在另一条讨论中，Agent 可以从同一 MR 的源码或 build 读出当前值，并指出所查文件或命令。若本讨论的上下文没有那项约定，它应说明缺少记录，请用户回原讨论或补充原话。当前文件可能已经改变，提交 SHA 也不能证明先前的对话内容。

可编辑工作区支持同项目 MR 和获准目标项目下的跨 fork MR。目标项目、IID 和讨论决定工作区及回复去向，源码固定到 GitLab 核实的源提交。源项目提交、推送和合并由项目成员管理。dry-run 也可能运行模型和计算工具，结果在数据库中记为 `simulated`，不向 GitLab 投递。

## 执行链

```mermaid
flowchart TD
    G["GitLab 原讨论"] -->|"HTTP Note Hook"| C["Control · 接收、SQLite 去重和调度"]
    C -->|"GitLab API 与 git fetch"| Base["Control bare Git 缓存 · 固定 MR commit"]
    C -->|"Unix socket · 固定实例 start/stop"| L["受限 systemd 启动器"]
    L --> W["Worker · Runner 和所选 CLI"]
    Base -->|"首次 seed.bundle，经只读任务通道"| W
    W -->|"读写 /workspace"| S["本 MR 的 Worker repo"]
    W -->|"/control/job.sock · 模型或计算请求"| C
    C -->|"HTTPS · 已配置的 OpenCode 网关"| M["授权模型"]
    C -->|"Runtime Unix socket · 首个计算命令申请租约"| R["Runtime · Rootless Docker"]
    S -->|"同一目录只读挂载"| R
    R -->|"读写 /build"| B["本 MR 的持久 build"]
    B -->|"只读回看"| W
    C -->|"确认已停止、核实源码并冻结"| E["任务结果和 v1 证据"]
    E -->|"SQLite 记录待发送结果"| C
    C -->|"GitLab Discussions API · 保存回复 ID"| G
```

Control 中的任务协调器负责核实 GitLab 的目标项目、MR、源项目、源分支及固定提交，再从 bare 对象生成首次 seed。Worker 直接维护工作树和 Git 索引。每次申请续接时 Control 核对工作树文件与上次证据，Worker 核对当前 Git 历史包含基线。首个编译或运行命令才申请临时计算环境；终端、容器随任务收尾，落盘的 build 供下次使用。

Agent 按任务需要选择命令、依赖及并行方式。普通阅读不启动容器。普通 `ra-compute run` 使用镜像和原有 build。Agent 可用 `ra-compute prepare` 准备固定依赖，或用 `ra-compute run --with-dependencies` 准备并只读挂载依赖文件。同项目和提交复用缓存。用 `ra-compute info` 查看有效预算，用 `sources` 查看获准的软件下载来源，用 `fetch` 获取所需文件。启用条件和验收见[运维手册](../runbooks/real-agent.md#按需准备-git-子模块)。

## 服务、目录与权限

以下是正式模板布局。`<sha>` 表示发布提交全长，`<mr>` 表示 `<项目 ID>/mr-<MR IID>`。现场已安装版本以运维手册中的实测记录为准。

| 入口或路径 | 运行者及用途 |
|---|---|
| `real-agent-control.service` | Control（997:983）处理 Webhook、GitLab REST、数据库、bare Git 和证据；以同一进程协调 Worker 与 Runtime。服务输出在 `/data/real-agent-control/state/logs/service.log` |
| `real-agent-worker-launch.socket` / `real-agent-worker-launch@.service` | root 所有的 `/run/real-agent-worker-launch.sock` 允许 Control 通信，helper 校验 UID 并只对指定 Worker 实例执行 start/stop |
| `real-agent-worker@.service` / `real-agent-workers.slice` | Worker（993:979）在只读 RootFS、私有网络与 cgroup 内运行每条任务。程序、CLI、公共规则随同一发布安装 |
| `real-agent-runtime.service` | Runtime（994:981）经 `/run/real-agent-runtime/runtime.sock` 接收 Control RPC，通过自己账户的 `/run/user/994/docker.sock` 管理无特权计算容器 |
| `/etc/real-agent-platform/control.env`、`worker.json` | root 管理。env 供 systemd 装载，JSON 供 Control 读取。Control 的 GitLab 凭据和模型密钥由 Control 持有。Server 29 另为 Worker 配置独立的 GitLab API 认证头，Worker 经固定 TLS socket 按需读取 Job 日志 |
| `/data/real-agent-compute/releases/<sha>/` | root 拥有的只读发布。含 Control/Runtime Python 包和 `worker-root/`。Worker 沙箱内的 CLI、Runner 和 `ra-compute` 在 `/opt/real-agent/` |
| `/data/real-agent-control/state/database/agent.sqlite3` | Control 写入任务身份、讨论和工作区关联、状态、回复正文及 GitLab 回复 ID。该库决定是否发送或核对回复 |
| `/data/real-agent-control/state/tasks/repos/<项目 ID>.git` | Control 的 bare Git 缓存。按提交保留基线引用，供后续比对和恢复 |
| `/data/real-agent-control/state/tasks/jobs/note-<ID>/` | Control 保存执行恢复状态（含本次 Agent 发布 SHA）、`agent.stdout.log`、`agent.stderr.log`、`source.tar`、`changes.patch` 和 `evidence.json`。历史任务的后端专用日志名仍可读取。内容相同的新 tar 硬链接到同文件系统的只读摘要对象，单条历史结果仍可独立校验 |
| `/data/real-agent-control/state/channels/<mr>/` | Control 写入任务请求、首次 seed 和工作区指针。Worker 只读挂载到 `/control`，经 `job.sock` 传输本任务请求。确认收尾后移除本次传输文件 |
| `/data/real-agent-worker/workspaces/<mr>/repo/`、`home/` | Worker 唯一可编辑源码及该 MR 的私有 Home，分别读写挂载到 `/workspace` 和 `/home/agent`。Control 和 Runtime 仅获 repo 的只读及必要父目录穿越 ACL |
| `/data/real-agent-runtime/environments/<mr>/build/`、`logs/` | Runtime 写 build 和计算日志。计算容器只读挂载同一 Worker repo、读写挂载同一 build。Worker 沙箱仅对 build 有只读视图。租约、容器状态及服务日志另在 `/data/real-agent-runtime/runtime-state/` |

## 接入项目和选择后端

维护者以 `RA_EXECUTOR=worker` 启用这条执行链。`control.env` 配置 GitLab 地址、Webhook 来源、机器人及获准的人类用户 ID；`RA_WORKER_CONFIG` 指向同一份 `worker.json`。在 `projects` 中登记项目的数字 ID、完整 namespace/path 和受控 Git URL。根配置选择默认 `backend` 与 `compute.image`，项目可覆盖后端和已授权的镜像 digest。参照准备脚本为项目审批一次槽位准备权限，从而按 MR 准备工作区、build 和通道，再按运维手册加载配置。新项目共用同一发布与服务。[Control 模板](deploy/control/control.env.example) · [Worker 配置模板](deploy/worker/worker.example.json) · [部署与项目授权](../runbooks/real-agent.md)

项目开启 `"allow_developer_members": true` 后，目标项目的 Developer、Maintainer 和 Owner 可在 MR 用 `@real-agent` 发起任务。直接和继承的角色均由 GitLab 核实。个人项目由所有者选择是否接入，维护者登记项目和 Webhook。使用固定发起人名单的试点可以沿用原配置。

仅授权部分 MR 时，在项目项中配置 `"merge_requests": [1]`（使用实际 IID）。入口先核对项目 ID、路径、用户和 MR，Broker 再次核对任务范围。Git 超级项目可启用 `"source_profile": "large-review"`。Control 从指定提交读取子模块路径和固定提交号，核对工作区 Git 索引、HEAD 和空目录，并将引用纳入 v1 证据。已检出或改变的子模块需要另行处理。各 Worker 项目的证据容量和其他大小限制见[部署手册](../runbooks/real-agent.md#首次导入较大-git-历史)。

对已经授权的目标项目配置 `"allow_forks": true` 后，Control 从 GitLab 读取 MR 的差异版本，再从目标仓库取对应的 `refs/merge-requests/<IID>/head` 并校验提交。成员授权以目标项目的 Developer 及以上角色为准。源码使用目标项目的 bare 缓存，结果发回目标项目的原讨论。

| 后端 | 调用、规则与本地数据 | 验证范围 |
|---|---|---|
| OpenCode 1.19.5 | 共享安装并核对固定二进制摘要。使用回环 Provider 经 Control 访问批准的模型。Worker 向 CLI 明确传入只读 `/opt/real-agent/share/AGENTS.md` 和当前仓库 `AGENTS.md`，skills 从 `/opt/real-agent/share/skills/<名称>/SKILL.md` 和 `/workspace/.opencode/skills/<名称>/SKILL.md` 加载。项目可执行配置关闭。原生会话数据沿用本 MR Home 下的 `.local/share/opencode/`，按讨论记录的会话 ID 精确续接 | 固定 CLI、本地 OCI、合成 Provider 已验证工具调用、规则与 skills 加载，以及 A/B/A 三条评论选回正确的会话。当前发布的实机模型和 GitLab 验收另见运维手册 |
| 受控文本命令适配 | `backends.<名称>` 显式登记 `type=text-command`、同一发布 RootFS 下的 `/opt/real-agent/adapters/<名称>` 对应宿主绝对路径及 `sha256`。包装程序从 stdin 接收当前任务（有历史时为含 `previous_notes`、`current_goal` 的 JSON），stdout 写纯文本最终回复，stderr 写诊断，非零退出记失败。使用本 MR `home/backends/<名称>/` 下的 HOME 和 XDG 目录 | 合成包装程序走同一 Control、Worker 和收尾链路。该协议提供文字上下文；包装程序本身不提供原生会话恢复 |
| Claude Code、Codex CLI | 尚未接入。引入具有不同认证、会话或输出语义的 CLI 时，在后端模块中实现对应的启动和结果解析，在 Control 中登记安装位置和身份校验，补真实 CLI 验收 | 无真实调用验收 |

同一 MR 的讨论共享源码和 Worker Home。会话选择按讨论和后端隔离；文件系统沙箱隔离的单位是 MR。切换后端继续使用已核实的文件和本讨论文字摘要，原生会话 ID 只在相同后端使用。后端入口、公共规则和计算工具分别见[后端模块](real_agent/agent_backend.py)、[公共规则](deploy/worker/Agent.md)和[计算客户端](real_agent/compute_terminal.py)。

在评审评论所在讨论里用 `@real-agent` 请 Agent 评估意见。Agent 可按需只读查阅该讨论的评审原文及当前 MR 的其他讨论，平台将结果回复到发起任务的讨论。

## 核对任务与维护

- 从 GitLab 的 Webhook delivery 查 HTTP 状态、`queued`、`duplicate` 或 `ignored` 原因，按 note ID 对照 SQLite 的 `state` 和 `reply_note_id`。`GET /healthz` 可看服务和队列状态。live 送达以 GitLab 原讨论中的回复 ID 为准。
- Worker 有 stdout 原始输出和 stderr 阶段记录，包含原生 CLI 与 Python Worker 的退出状态。只有证据完整、清理确定的成功执行才发送成功回复。发送结果不明时，Control 按任务标记在原讨论核对已有回复；确认曾被 GitLab 拒绝且核查未送达才允许重发。待复核任务保留执行记录、源码和日志供维护人检查。
- 程序更新按提交安装完整的新发布并核验摘要。准备、停止接单、数据库一致性迁移、切换、故障回退和历史归档复核见[运维手册](../runbooks/real-agent.md)。构建资源与证据有预算限制，正式 RMC 大源码、核数据挂载及高负载计算需要单独验收。
- 本地回归在仓库的 `agent/` 下执行 `python3 -m unittest discover -s tests -t . -v`。固定 CLI、rootless OCI、systemd 和历史 CMake 兼容测试使用手册中列出的相应 fixture；报告测试结论时须检查跳过项。真实 GitLab Webhook、模型、Docker 挂载、跨评论 build 和最终回复均须在目标部署上单独验证。
