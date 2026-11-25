# REAL Agent 限制与配置检查

适用于 Server 29 的现役系统 Worker 链路。管理员在排查超时、调整并发或变更资源前，用本手册定位限值所处的层，再读回服务实际生效的值。

下方数值来自 2026-11-22（北京时间）的只读核验，部署提交为 `b19341a168a8668d5d3fb05737bffd9eae55173a`。发布或设置变更后，用复核命令确认运行版本与限值。未部署的代码以及示例配置仅供准备候选。发布、切换和回退见[部署与维护](real-agent.md)。

## 本地候选配置

| 范围 | 候选行为和维护位置 |
| --- | --- |
| 模型 | `worker.json` 的 `backends.opencode.provider.max_calls` 与 `timeout` 用 `0` 取消平台的每任务次数和单次请求时限。已有显式正值继续生效。协议转发模型原始生成选项。OpenCode 按配置的具体模型能力处理上下文，不由网关统一截断。 |
| 工具与回帖 | 不再用归档的 Worker 日志预览长度决定答复是否可用，也取消平台的 64 KiB 回帖上限。GitLab 接口仍有单条 Note 限制。原生 Shell 的单次等待可通过 `ra-compute run --detach` 与 `ra-compute attach <session> --no-input` 分段处理，原命令继续执行。工具的分页和读取块大小仍然适用。 |
| 调度 | 部署模板默认无任务总时限、计算租约截止时间和 Worker 进程运行时限。显式有限配置仍可使用。`max_workers` 与 `--max-environments` 独立设置为正整数，默认均为 1，移除两项的固定最大值 5。同一 MR 仍串行，每条评论按现行机制去重。调整实际并发前核对 Worker slice、Runtime 容器和共享主机的预算。 |
| 计算 | 移除平台对容器单文件 1 GiB、文件描述符 1,024、单任务终端数量和命令参数长度的固定上限。文件描述符和命令行由系统处理。`/tmp` 与 `/dev/shm` 随该容器的内存配置调整，共享同一内存额度。CPU、内存、PID 和无额外 swap 的配置继续生效。 |
| 存储 | 在系统 Worker 的共享 Runtime 中，`task_bytes`、`cache_bytes`、`total_bytes` 和 `max_entries` 缺省或设为 JSON `null` 时不启用相应额度。显式数值仍生效。仅配置余量时，准入只检查可用磁盘，无需扫描整个缓存。计算终端在磁盘充足时保留完整输出，低于配置的余量时标记输出截断并保留命令退出码。 |
| 源码和依赖 | 系统 Worker 交接与取证取消源码条目、Git 索引大小、清单大小、子模块数量和深度的固定上限，继续校验固定提交、依赖循环和已批准来源。v1 归档仅在成员路径或大小超出 USTAR 表示能力时使用 PAX 扩展。旧版内嵌传输路径沿用既有容量。 |

文件系统容量和余量、上游模型额度、GitLab 评论接口、原生 OpenCode 工具行为与进程间控制消息仍有各自边界。这里的配置变动需要随完整发布部署，之后重新读回生效值。

回退前核对候选已写入的证据和配置。含 PAX 扩展成员或超过旧版容量的 v1 证据，应由兼容这些证据的版本读取。回退到带旧容量检查的版本可能触发启动复核。保留原证据、工作区和 GitLab 回执。

## 配置位置

| 要调整的项目 | 维护位置 |
| --- | --- |
| 队列重试、任务总时限、Webhook 来源和请求大小、GitLab API 等候 | Control 的生效环境文件和 systemd drop-in。字段包括 `RA_MAX_ATTEMPTS`、`RA_EXECUTOR_TIMEOUT`、`RA_ALLOWED_SOURCES`、`RA_MAX_BODY_BYTES` 和 `RA_HTTP_TIMEOUT` |
| Worker 并发、模型路由、每任务模型请求数和单次时限 | `/etc/real-agent-platform/worker.json` 的 `max_workers` 和 `backends.opencode.provider`。确认部署版本支持拟用的字段和值 |
| MR 授权、跨 fork、项目时限、计算额度、镜像、子模块和下载源 | `worker.json` 的 `projects[项目 ID]` 和全站 `compute`。项目额度须在 Runtime 上限内 |
| Runtime 容器并发、租约和资源上限 | `real-agent-runtime.service` 及其生效 drop-in 的 `ExecStart` 参数。存储额度和余量在 `--storage-policy` 指向的 JSON |
| Control、Runtime、Launcher 和 Worker 进程的资源与停止等待 | 对应 systemd unit 和 drop-in。调整 Worker 并发时同时核对 `real-agent-workers.slice` |
| 归档条目、Git 校验、Docker 单文件、终端和回复等代码限值 | 下方各节的源码。按[完整发布流程](real-agent.md)切换同一提交 |
| 模型服务、GitLab 和原生 OpenCode 的限制 | 模型提供方、GitLab 实例和固定版本 CLI 的接口及配置 |

### 只读复核

在 Server 29 的管理终端执行，需要 systemd 查询权限和相应 sudo 权限。只记录获准的字段，避免把完整环境或站点配置带到终端和仓库。

```bash
control=real-agent-control.service
runtime=real-agent-runtime.service
release=$(systemctl show "$control" -p WorkingDirectory --value)
test -n "$release" && cat "$release/RELEASE_COMMIT"
worker=$(systemd-escape --template=real-agent-worker@.service -- 468/mr-21)
for unit in "$control" "$runtime" "$worker" real-agent-workers.slice real-agent-retention.timer; do
  printf '\n%s\n' "$unit"
  systemctl show "$unit" -p WorkingDirectory -p DropInPaths -p ActiveState \
    -p UnitFileState -p CPUQuotaPerSecUSec -p MemoryMax -p TasksMax \
    -p LimitFSIZE -p RuntimeMaxUSec -p TimeoutStopUSec
done
df -h /data
```

用运行中 Control 的进程环境解析设置。下面只输出限值和计数。核对配置文件修改时间早于进程启动时间，避免把待重启的编辑当成生效值。

```bash
pid=$(systemctl show "$control" -p MainPID --value)
sudo nsenter --target "$pid" --env --setgid=983 --setuid=997 -- \
  /usr/bin/python3 -I -B - "$release" <<'PY'
import json
import sys

sys.path.insert(0, sys.argv[1])
from real_agent.config import Config

config = Config.from_env()
settings = config.worker_settings
provider = settings["backends"].get("opencode", {}).get("provider", {})
print(json.dumps({
    "task_seconds": config.executor_timeout_seconds,
    "task_attempts": config.max_attempts,
    "webhook_bytes": config.max_body_bytes,
    "gitlab_http_seconds": config.http_timeout,
    "max_workers": settings.get("max_workers", 1),
    "model": {key: provider[key] for key in ("model", "timeout", "max_calls", "limits")
              if key in provider},
    "registered_projects": len(settings["projects"]),
}, indent=2))
PY
```

通过现役 Runtime Socket 读回存储策略和进程看到的磁盘空间。实际项目的有效计算额度用该项目任务内的 `ra-compute info` 核对。

```bash
rpc_gid=$(getent group real-agent-rpc | cut -d: -f3)
sudo setpriv --reuid=997 --regid=983 --groups "$rpc_gid" \
  /usr/bin/python3 -I -B - "$release" <<'PY'
import json
import sys

sys.path.insert(0, sys.argv[1])
from real_agent.runtime_socket import RuntimeClient

client = RuntimeClient("/run/real-agent-runtime/runtime.sock")
print(json.dumps(client.call("capacity"), indent=2))
PY
```

### 变更与回退

1. 从任务阶段和实际错误定位是哪一层先拒绝。区分任务总时限、模型单次请求、Native Shell 命令、Git 或 Docker 管理调用。确认需要改变的字段及影响项目。
2. 经批准后排空受影响的任务和待确认回执，留取原配置或发布的回退依据，按[部署手册](real-agent.md)应用最小变更。提高并发和容器资源前同时核对 Worker slice、Runtime 上限与 Server 29 的共享资源。
3. 重新执行本节的读回命令。用获准的新 MR 评论和对应工具验证该项行为、资源释放和原讨论回帖。失败时按[回退说明](real-agent.md#切换期间和清理后的回退)恢复原配置或兼容发布，保留当前任务数据和历史回执。

## 模型、回复和 OpenCode 工具

| 项目 | 2026-11-22 实机值 |
| --- | --- |
| 模型和端点 | 现用 `deepseek-flash`，Control 转发到 `api.deepseek.com`。Agent 不持有上游凭据，也不能绕过已配置的模型路由 |
| 每次模型请求时限 | 30 秒，涵盖从连接到完整响应。网关缓冲 SSE，完成后统一返回 |
| 每条评论的模型请求数 | 128。重试和同一任务内的子 Agent 计入，新评论单独计数 |
| OpenCode 请求等候与重试 | 固定 1.19.5 的响应头和 SSE 空闲默认各 300 秒。识别为瞬态错误时最多再试 5 次 |
| OpenCode 上下文与模型输出 | 平台声明 32,000 / 8,192 token，网关还把上游生成请求封顶至 8,192。DeepSeek Flash 官方能力为 1,048,576 / 393,216 token |
| 模型请求和响应体 | 网关各 4 MiB。现役 Worker 到 Control 的请求帧也限 4 MiB，Worker 端通用读取限 8 MiB |
| 最终回帖 | 平台 64 KiB。CLI stdout 如超 8 MiB 保存量，现役会拒绝从截断日志提取成功回复。GitLab MR 单条 Note 接口上限为 1,000,000 字符 |
| OpenCode Shell | 固定 CLI 默认单次工具调用 120 秒，可由调用者传 `timeout` 或配置默认值。CLI 带自己的进程超时和取消逻辑 |
| OpenCode 工具回显 | 默认 2,000 行或 50 KiB，Shell 较长输出会保存完整日志路径。Read 默认 2,000 行、单行 2,000 字符、单次 50 KiB，支持 offset。Grep、Glob 各约 100 条返回。复核时未发现 Worker unit 设置 Shell 超时覆盖 |
| 上游账户 | DeepSeek 自身有模型上下文、输入格式、账户额度和限流 |

[模型网关](../agent/real_agent/opencode.py) · [Worker 适配器](../agent/real_agent/agent_backend.py) · [DeepSeek 模型能力](https://api-docs.deepseek.com/api/list-models/) · [GitLab Notes API](https://docs.gitlab.com/api/notes/) · [OpenCode 固定版本 Provider](https://github.com/anomalyco/opencode/blob/v1.19.5/packages/opencode/src/provider/provider.ts) · [重试](https://github.com/anomalyco/opencode/blob/v1.19.5/packages/opencode/src/session/retry.ts) · [Shell](https://github.com/anomalyco/opencode/blob/v1.19.5/packages/opencode/src/tool/shell.ts) · [Read](https://github.com/anomalyco/opencode/blob/v1.19.5/packages/opencode/src/tool/read.ts) · [工具输出](https://github.com/anomalyco/opencode/blob/v1.19.5/packages/opencode/src/tool/truncate.ts)


## 任务入口、上下文和发布

| 项目 | 2026-11-22 实机值 |
| --- | --- |
| 项目和 MR | 65 个项目使用目标项目 Developer 及以上角色。全部 MR，0 个项目配置 IID 白名单。另有 1 个旧发起人名单条目，启用角色模式的项目按成员权限判断。Issue 没有现役 Worker 执行入口 |
| 跨 fork | 10 个项目启用，其他 55 个拒绝跨 fork。启用后从目标项目取 GitLab MR head，核对该 MR 的固定 SHA 和基线 |
| Webhook | 校验来源和密钥，来源为生产 GitLab 或本机。用户通过 MR 评论触发。同一评论和投递去重，机器人自身评论不能触发任务 |
| 任务总时限 | Control 实读为 `0`，65 个项目均继承。Worker `RuntimeMaxSec=infinity`。Runtime 租约最大时限为 `0` |
| 任务领取与并发 | 每条评论最多领取执行 1 次，Worker 全局并发 1。配置支持 1–5，同 MR 串行。原讨论的原生会话和该 MR 的工作区各自按既定规则继续 |
| 评论输入 | Webhook 整体 JSON 最多 1,000,000 字节。Broker 对本次评论正文另设 100,000 字节上限。超过该值可出现 Webhook 已接收而任务执行拒绝 |
| GitLab API | 常规请求有效超时参数 30 秒。按需读讨论单次最多 5 秒。历史回退读 GitLab 单次最多 3 秒 |
| 讨论上下文 | 自动附最近 2 轮，每轮问题和回复各最多 4,096 字节。原生会话按讨论恢复，Agent 可主动查同一 MR 的其他讨论。讨论列表每页 10 项，首条摘要 512 字符；正文每页 4 段、每段 2,048 字符，可翻页。系统、internal、confidential notes 不进入工具输出 |
| 修改和外部操作 | Agent 可按用户指令改当前 MR 工作区，用 Shell、工具、子 Agent 自主决定步骤。宿主 GitLab 密钥由 Control 持有，Worker 无权直接发布分支、发帖或触发 CI。管理员 Draft MR 发布工具需要已核实的成功任务和回帖，只发布获准路径，需要同项目 MR、目标分支 SHA 未变、文件原已存在且模式不变。代理回帖与数据库的历史回执去重 |
| 恢复和清理 | 资源状态、基线或收尾无法核实时保护现场。日定时器禁用。MR 生命周期触发取决于 GitLab Hook 的配置和当前 MR 状态。手动清理单独审批和执行，保留未发布修改、待确认回复与复核现场 |

[入口和任务分派](../agent/real_agent/ingress.py) · [Broker](../agent/real_agent/broker.py#L418) · [讨论读取](../agent/real_agent/gitlab.py#L270) · [部署与回退](real-agent.md)

## 计算、文件和资源

| 项目 | 2026-11-22 实机值 |
| --- | --- |
| 实际项目容器额度 | 65 个项目计算配置均为 32 CPU、32 GiB、256 PID。Runtime 启动参数核实上限相同，禁用额外 swap。Runtime 只开 1 个全局计算槽，配置支持 1–5 |
| 裸 Runtime 默认 | 直接查询 `limits` 时若不传项目额度，接口返回 2 CPU、2 GiB、128 PID。Worker 使用项目合并后的配置，实际 `ra-compute info` 和容器按上一行生效 |
| 服务自身资源 | Control 0.25 CPU / 1 GiB / 64 进程线程，Runtime 守护进程 0.5 CPU / 1 GiB / 128，Worker 单实例及总 slice 均 2 CPU / 2 GiB / 128。Launcher 自身 0.25 CPU / 128 MiB / 16，最多运行 30 秒。Rootless Docker 的 `user-994.slice` 无额外 CPU、内存限值 |
| 停止与管理调用 | Control/Runtime 停止等待 90 秒，Worker 15 秒，Launcher 客户端操作 24 秒。Docker 控制操作（如 create、inspect）默认单次 15 秒。编译在单独的容器终端中运行 |
| 容器单文件和临时盘 | **单文件 1 GiB**（Docker `fsize`），`/tmp` 64 MiB，`/dev/shm` 16 MiB，文件描述符 1,024，core dump 禁用。Worker 服务自身 `LimitFSIZE=infinity` |
| 容器执行方式 | 默认 `OMP_NUM_THREADS=1`、`MAKEFLAGS=-j1`，任务可显式指定并行。镜像固定 digest，现役无额外允许的镜像和 debugger bundle。禁止触发拉取，容器公网断开，根文件系统只读。源码和已批准依赖只读，持久 `/build` 可写。当前任务结束释放容器和租约 |
| 终端与日志 | 每任务最多开 256 个终端、4 个同时活动。每条命令最多 64 个参数，单参数最多 4,096 字节，交互单次写入 4,096 字节。每次输出读回至多 64 KiB。每终端 stdout/stderr 各保存 2 MiB，截断不改退出码。Worker 诊断日志各 8 MiB；Docker daemon 的容器日志轮转 1 MiB × 1 |
| Runtime 存储 | 单任务、缓存、总量固定字节配额实际为 `null`。余量至少 1 GiB；Runtime 存储目录和共享环境等被扫描的目录各限 100,000 项，扫描拒绝可能挡住新计算。实机余量约 2.4 TiB |
| Control 存储 | Git seed、源码、归档、补丁、单任务证据及 Control 总量无平台固定字节额度。主要写入须满足真实可用空间，预留 1 GiB，入队管理还预留必要任务材料。证据仍有清单和文件数限制 |
| 本地协议 | 通用 Runtime RPC 帧 57 MiB，帧读写防挂起窗口 15 秒，单监听 Socket 并发处理数 8。Worker 一般工具 JSON 入站帧 4 MiB，客户端非模型报文限 8 MiB。旧 base64 源码交接还有 32 MiB 源码、40 MiB 归档、4,000 个文件；现役系统 Worker 不走这条旧路径 |

[容器启动参数](../agent/real_agent/local_docker.py#L211) · [计算额度和终端](../agent/real_agent/environments.py#L167) · [终端读写](../agent/real_agent/terminal.py#L19) · [磁盘检查](../agent/real_agent/storage.py#L106)

## Git、依赖和隔离

| 项目 | 2026-11-22 实机值 |
| --- | --- |
| Git 交接和核对 | 固定 MR 提交、GitLab ref 和差异基线。可信 Git 拉取、打包和证据 Git 命令每条默认 60 秒，Worker 的独立 Git 基线、索引和提交关系校验中多处单命令限 30 秒 |
| 源码条目数 | 固定基线和 v1 归档最多 8,000 个文件或 gitlink。Workspace 遍历最多 10,000 项，包含目录；Git 索引头声明最多 10,000 项，索引文件最多 8 MiB。Git packed-refs 等校验读取也有 1 MiB 阈值 |
| 源码格式和文件类型 | v1 清单最多 4 MiB。8 MiB 是补丁摘要内联阈值，完整补丁仍保存并可按块读。USTAR 归档格式对单个成员的编码上限是 8 GiB 减 1 字节，也限制路径编码；已用 Python tar header 合成值核对，未写入大文件 |
| 文件边界 | 冻结只归档普通文件和可信空 gitlink 占位目录。符号链接、硬链接、特种文件、未合并索引或无法核实的提交关系会导致拒绝。只改当前 MR、保护已有未提交成果，强推后无法安全推进时保留现场 |
| 依赖获取 | 仅 6 个项目使用 `large-review` 可以验证 gitlink；仅 2 个项目填写了子模块源映射。`large-review` 负责校验 gitlink，实际准备依赖仍需要镜像映射。依赖按固定 SHA、显式批准的 HTTPS 仓库获取，最多 16 层祖先和 256 项 |
| 授权软件下载 | 65 个项目均没有配置 `package_sources`，所以现役 `ra-compute fetch` 没有可用源。配好后只能请求批准 HTTPS 前缀内的直接响应，不跟重定向，大小按目的地可用磁盘减 1 GiB 判断。URL 2,048 字符、依赖挂载路径 1,024 字符 |
| 访问隔离 | Worker 网络隔离，只经同任务 Socket 请求模型、讨论和计算。RootFS 固定，当前 MR 源码可写，Agent home 可写，Control 通道和 build 只读挂入。无 Docker/Compute 管理 Socket、宿主凭据、其他 MR 文件。Runtime 通过私有 Rootless Docker socket 启动受控容器 |

[源码校验](../agent/real_agent/worker_source.py#L118) · [证据额度](../agent/real_agent/source_limits.py) · [依赖和授权下载](../agent/real_agent/dependencies.py#L33) · [运维手册](real-agent.md)
