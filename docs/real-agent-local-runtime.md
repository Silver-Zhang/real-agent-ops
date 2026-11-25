# REAL Agent S4.4：Server 29 本地受控计算接口

> 用户已提供 S4.4 实机验收通过的事实。新增常驻服务、OpenCode 和容量管理见 [S4.5](real-agent-stage45.md)；本页保留 S4.4 阶段说明。

日期：2026-11-16（含独立审查修订）。状态：开发实现与本地测试；**未部署，待独立审查**。
Server 29 的账户、Rootless Docker 和镜像部署事实来自本轮用户提供的信息，
本轮未 SSH、未复核服务器，也未改动 `real-agent`、Slurm 或任何生产配置。
本设计优先于 S4.2 文档中尚未落地的 Server 21 远程执行设想。Server 22 不接入。

## 边界与数据流

```text
未来 Executor / OpenCode（自主决定工具、命令、分析顺序）
    ↓ 受控工具调用，不持有 socket/凭据/宿主 shell
可信 exec broker：WorkspaceManager + LocalComputeTool
    ↓ SnapshotRef 校验 → 双次读取源文件 → tar 字节 + SHA256
Unix socket /run/real-agent-compute/runtime.sock
    ↓ SO_PEERCRED 只允许 UID 995；客户端反向确认 Runtime UID 994
LocalRuntime（real-agent-runtime，UID 994）
    ↓ 私有落盘、固定资源策略、任务 ID 去重、持久化状态
DockerAdapter → /run/user/994/docker.sock → Rootless Docker
    ↓ 仅挂载 /src（只读）和当前身份的 /build（可写）
容器内 argv 自由选择编译、测试等工具；无宿主执行、无网络
```

`Executor` 仍负责自然语言任务与最终结果；`WorkspaceManager` 仍拥有权威源码；
`RemoteTask` 继续描述身份、快照、镜像、构建配置和资源。
本轮新增计算工具，不替换 Executor，不增加“检查→修复→测试”的固定 AI 流程。
`BuildSpec` 只参与兼容契约和缓存分区，Runtime 不自动运行任何 RMC 脚本。
后续 Agent 可以提交 `/usr/bin/cmake`、`/usr/bin/ctest`、`/bin/sh -c ...` 等容器内命令。
宿主 Docker 命令完全由适配器构造，调用者不能增加 Docker 参数。

## Python 接口

```python
snapshot = SourceSnapshot(**manager.snapshot(identity).as_dict())
task = plan_remote_task(
    run_id="unique-task-id", identity=identity, policy=SERVER_29,
    image=ImageRef.from_spec(STANDARD_IMAGE), build=BuildSpec(),
    limits=ResourceLimits(cpus=1, memory_mb=256, pids=32, timeout_seconds=30),
    snapshot=snapshot,
)
tool = LocalComputeTool(manager, RuntimeClient("/run/real-agent-compute/runtime.sock"))
result = tool.submit(task, ["/usr/bin/cmake", "/src"])  # cwd 固定为 /build
tool.status(task.run_id)
tool.logs(task.run_id, stream="stdout", offset=0)
tool.cancel(task.run_id)   # 可在另一连接/线程调用
```

`LocalComputeTool` 在可信 broker 中使用。调用者不能指定任意宿主源目录。
导出前核对身份存在及完整快照，双次读取确认字节稳定；实际传输的完整 tar 摘要
独立记录在 `source_sha256`。Git 元数据、忽略文件及构建产物不进入快照。
只接受普通文件，拒绝符号链接、硬链接、特殊文件、子模块目录及不安全路径。
逐层 `openat(O_NOFOLLOW)` 防止读取阶段的符号链接替换。
默认上限为 4000 文件、32 MiB 源字节、40 MiB tar；扩大前须审查，不能据此
宣称正式 RMC 项目已适配。

### Socket 协议 v1

每连接一个请求和一个响应：4 字节网络序长度 + UTF-8 JSON。最大帧 57 MiB，
接收期限 15 秒，最多 8 个连接线程，实际执行并发仍为 **1**。
不监听 TCP，不读取客户端指定的宿主路径，不通过共享目录读取请求。

| 操作 | 请求字段 | 响应 |
|---|---|---|
| `submit` | `request` | 新任务等待完成；相同活动 ID 返回当前状态 |
| `status` | `run_id` | 持久化任务状态 |
| `cancel` | `run_id` | 是否接受取消；接受后须继续查询终态 |
| `logs` | `run_id`, `stream`, `offset` | 文本、下次字节 offset、保留策略 |

`submit.request` 包含 `version=1`、`task=RemoteTask.as_dict()`、容器内 `argv`、
`cache_epoch`、base64 编码 `archive` 与 `source_sha256`。
Runtime 重建 RemoteTask 并校验；镜像 `reference` 等派生字段使用重建值。
`RemoteTask.workspace` 保留旧契约的逻辑节点路由，必须由节点策略和身份推导；
实际存储使用下文 compute 布局，调用者不能用该字段指定真实 bind mount。
源快照完整性由可信 broker 证明，Runtime 再验证传输摘要与逐个 tar 成员。
Runtime 本身不能从 GitLab 证明 MR SHA；不应绕过 broker 将 socket 交给模型。

结果包含 `run_id/status/exit_code/oom_killed/duration_ms/run_key/fingerprint/`
`source_sha256/cache_key/snapshot/error/diagnostics`（准备失败时部分描述字段不存在）。
`run_key` 保留旧契约含义；**实际命令身份看完整 fingerprint**，它包含 argv、
资源、镜像、构建配置、源摘要和 cache_epoch。created_at 不参与重复请求判定。
状态为 preparing、running、succeeded、failed、timed_out、canceled、interrupted；
另有 cleanup_blocked，表示容器消失尚未证实，禁止继续接纳任务。
该状态额外保留 execution_status，区分清理前的取消、超时或执行失败。
未知任务、ID 冲突、资源违规和忙碌请求会被拒绝，绝不假报成功。

## 身份与权限交接

两个 Home 都保持 `0700`：

| 主体 | 允许访问 | 不应访问 |
|---|---|---|
| `real-agent` 控制服务 | 现有控制状态与 GitLab 凭据 | Docker socket、Runtime 管理接口 |
| exec 可信 broker（995） | 自己的 Workspace、外部 compute socket | Runtime Home、Docker socket |
| Runtime（994） | 自己的 compute 状态与 Docker socket | exec Home、控制服务凭据 |
| 未来 OpenCode 沙箱 | 当前代码和工具结果 | compute socket、Docker socket、GitLab Token、SSH、其他 Workspace |

外部 socket 目录建议管理员预建为 `real-agent-runtime:real-agent-compute 2750`，
组成员只含可信 exec broker；socket 为 `0660`。目录不可组写。
可信程序固定发布在 `/data/real-agent-compute/releases/s4.4-r1/`，所有程序目录
root:root 0555、文件 0444，祖先链不可被服务账户替换，不使用 current 链接。
完整批准 SHA 写入 RELEASE_COMMIT 并对照逐文件哈希；exec/runtime 均不能修改程序。
宿主 Python 使用 `-B -s -P` 与固定 PYTHONPATH，避免用户 site/cwd 导入与字节码写入。
Runtime 的状态为 `/data/real-agent-runtime/compute 0700`，不放宽任何 Home。
任务日志及 service.log 均在该 /data 状态根；系统 unit 与 /run socket 是少量配置/通道例外。
组权限负责可达性，SO_PEERCRED 再校验 UID。

**UID 995 本身不是 OpenCode 隔离边界。** 后续若 OpenCode 也以 UID 995 运行，
必须先用独立进程/挂载/网络边界隐藏 socket、broker 状态、Git 元数据和其他工作区，
并阻止离开沙箱。此处没有实现或认证 OpenCode 沙箱；不能把模型直接运行在
拥有 socket 的宿主 shell 中。现有 Worker 默认仍为 mock，未自动接入本工具。

## Docker 与资源策略

唯一允许镜像：

```text
registry.reallab.org.cn/thu-real/rmc/ci@sha256:8320e5859a150f13cb22d1495ccea02d9d1819aa95728c5042e52dec5e274544
```

必须本地已有且 `RepoDigests` 匹配；禁止自动拉取、浮动 tag、镜像声明的匿名卷。
Rootless、cgroup v2、systemd driver 以及 cpu/memory/pids 委派每次都检查；
create 后再次检查 Docker HostConfig 中 CPU、内存、swap、PID、网络和只读限制。
Rootless 资源限制的前提参照 [Docker 官方说明](https://docs.docker.com/engine/security/rootless/tips/#limiting-resources)，
参数参照 [docker container run](https://docs.docker.com/reference/cli/docker/container/run/)。

硬上限：**2 CPU、2048 MiB、128 PID、300 秒、全局并发 1**。
不允许 NaN、Infinity、布尔值冒充数值；内存与 PID 必须为整数。
启用 memory-swap=memory、cap-drop ALL、no-new-privileges、read-only rootfs、
network none、init、无 healthcheck/重启策略、64 MiB /tmp、16 MiB shm、
core=0、单文件 1 GiB 上限。容器 root 仅映射 Rootless Runtime 身份，
没有宿主 root 权限。只有 `/src` 与 `/build` 两个 bind mount。
Docker CLI 使用明确的 socket、独立空配置路径和最小环境，不继承服务 Token 等环境。

截止时间包括准备耗时，每次启动前和执行轮询检查；超时/取消杀容器并确认移除。
默认 inspect 间隔 1 秒，日志间隔 5 秒，终态/失败再读一次；未变化日志不重写/fsync。
取消 Event 可立即打断等待，不因 1 秒轮询引入固定取消延迟。
create/start/inspect/logs 异常均进入停止、尾日志取证、remove/消失确认；单步诊断失败
不跳过最后清理。结果 diagnostics 仅含固定阶段、异常类、Docker 操作、分类、退出码/errno，
不保存或透传原始 daemon stderr/argv；正常容器输出仍是所属 Workspace 的尾日志，
不承诺过滤任意程序主动输出的敏感内容，因此不得向容器注入凭据。
清理失败保留 cleanup_blocked；恢复失败拒绝启动。Socket 只清理自己绑定且 inode 匹配的路径，
绑定失败不删除已有监听 Socket；CLI 拒绝非 UID 994。
Docker 控制调用最多 15 秒，日志读取也有 15 秒限期，因此超时/取消有控制调用延迟，
不是精确的实时抢占保证。清理失败时不释放可用执行能力，须人工处理后重启恢复。
模板的 MemoryMax 只限制 Python Runtime，**不限制 Docker daemon 下的容器**。
不修改 Slurm；共享节点的 I/O、公平调度和最终配额须在实机接入前由管理员确认。

## 持久化与增量编译

```text
/data/real-agent-runtime/compute/
  owner.lock                    # flock：禁止两个 Runtime 同时持有此根
  tasks/<run_id>/state.json      # 原子替换 + fsync
  tasks/<run_id>/{stdout,stderr}.log
  tasks/<run_id>/src/            # 当次已验证源码证据
  sources/<cache-key>/           # 稳定源目录；未变文件保留 mtime
  cache/<cache-key>/             # 持久化 /build
```

缓存按项目、MR/Issue、镜像、build mode/parallel、MPI/OMP 与显式 epoch 分区，
**不按 HEAD 分区**，使修改后仍能增量编译；源代码摘要则逐任务记录。
命令负责自身构建系统的依赖判定，不兼容的构建配置用新的 cache_epoch。
缓存不是可信结果或正确性证明；复用产物仅供同一 Workspace 后续任务使用。
稳定源树只读，构建缓存可写，Runtime 不把构建内容作为宿主可执行程序运行。

任务 ID 永久绑定输入；相同 ID 不重跑，改变命令/限制/源码后必须新 ID。
不同 ID 忙碌时明确拒绝，不在内存中排队。若调用连接断开，已接纳任务继续运行，
通过 status/cancel 恢复管理；重复 submit 不再启动第二个容器。
状态在 create 前持久化；重启将未完成任务停止、收集尾日志、移除并标记 interrupted，
不自动重放。无法确认容器不存在时，Runtime 启动失败。

日志只保留每流最多 1 MiB 尾部，Docker json-file 同样设置旋转。
单条超长日志仍可能超过 Docker 旋转阈值，因此适配器读取时另作内存尾部裁剪。
分页每次最多 64 KiB；运行中的尾部可能移动，offset 不代表完整追加日志流，
应定期从 0 刷新。完成后的尾日志与状态可重启恢复。

## S4.2 数据保护修复

1. Workspace 丢失、分支尚在：ensure 拒绝重建且不删分支；archive 从 bare ref
   计算独有提交，默认拒绝；显式 force 的救援可将独有提交打包后验证。
2. bundle create/verify、补丁或文件复制、校验与 fsync 任一步失败，都不进入
   worktree remove/branch delete。保存 staged.patch、uncommitted.patch、非忽略未跟踪文件、
   bundle 与 VERIFIED.json；归档前再次核对摘要、身份和现场。
3. MR SHA 必须等于当前源分支 tip；复用时也核对来源与已记录 base。
   过期基线直接拒绝，先重新确认元数据，已有 Workspace 的升级通过显式 sync。
4. 未跟踪扫描不再漏掉换行文件；无法安全 hash/读大小则 incomplete，Git 扫描失败则报错。
   不完整快照禁止进入计算接口。

`archive(force=True, rescue=False)` 与 `purge(force=True)` 仍保留原有明确破坏性语义；
调用者必须另获用户授权。被 Git 忽略的构建产物不包含在 rescue 中。
Workspace 修改者必须与 broker 的导出/归档串行；双重观察不能替代恶意同 UID
并发写入的进程隔离。后续 OpenCode 集成须补齐这一边界。

## 测试与未覆盖范围

自动化：真实临时 Git 仓库、独立 clone 恢复 bundle、临时文件与真实 Unix socket；
Docker 生命周期与 OOM/PID 结果使用模拟适配器，合成 C 编译使用本地系统 cc。
这些测试不证明 Docker cgroup 实机生效、账户间实际可达性或生产部署验收。
人工入口见 [Server 29 联调指南](../runbooks/agent-server29-local-runtime.md)。

尚未覆盖：正式 RMC、真实 OpenCode、GDB（用户说明镜像缺少）、Server 22/21 计算、
跨服务器 SSH、GitLab MR 元数据源接入、自动产物回传与缓存 GC。
没有总磁盘硬配额；单文件上限无法约束海量小文件/累计缓存。启用不可信模型前，
必须另配专用文件系统/项目配额及运维容量策略，本接口不能自行替代管理员磁盘隔离。
只有一个固定状态根时才保证全局单并发；不能启动多个不同根的服务绕过。


### CMake/CTest 3.12.4 与正式 RMC 边界

人工 smoke 使用 `cd /build && cmake /src && cmake --build . --parallel 1 && ctest --output-on-failure`。
同时修复了配置命令的版本问题：-S/-B 是 [3.13 新增](https://cmake.org/cmake/help/v3.13/release/3.13.html)，
CTest 测试目录选项是 [3.20 新增](https://cmake.org/cmake/help/v3.20/release/3.20.html)。
保留的 build/parallel 与 output-on-failure 参数按 [3.12.4 手册](https://cmake.org/cmake/help/v3.12/manual/cmake.1.html) 核对。
当前硬上限不变；正式 RMC 的大源码/多文件扩展、核数据只读挂载与版本验证、缓存容量规划、
累计磁盘硬配额和后续 OpenCode 沙箱全部待完成，当前 API 不接受额外数据盘挂载。

离线版本回归可用 Kitware [官方 3.12.4 二进制](https://cmake.org/files/v3.12/cmake-3.12.4-Linux-x86_64.tar.gz)，
先对照 [官方 SHA256 清单](https://cmake.org/files/v3.12/cmake-3.12.4-SHA-256.txt) 校验，再设置
`RA_TEST_CMAKE312_BIN=/verified/path/bin` 运行 Agent 全量测试。默认测试不下载软件，
未设置该环境变量时明确 skip 此一项；其余参数审查和 Docker 失败回归照常运行。
该回归实际执行合成工程的两次配置/构建/CTest 和一次非法 C 编译；不接触 Docker 或正式 RMC。
