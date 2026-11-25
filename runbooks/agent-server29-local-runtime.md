# Server 29 S4.4 人工联调指南（历史版本）

> 本文保留当时版本的操作记录。当前部署、验收与回退入口见[REAL Agent 运维手册](real-agent.md)。

> 用户已说明 S4.4 实机验收通过。后续新增 unit/部署以 [S4.5 指南](agent-stage45.md) 为准，
> 本页保留当时步骤，不能将当前 S4.5 模板误当成 s4.4-r1 程序模板。

2026-11-16。仅供独立代码审查通过后，用户按步骤人工执行。
本轮没有部署、没有 SSH，也没有在服务器运行以下命令。
设计与限制见 [接口说明](../docs/real-agent-local-runtime.md)。

## 0. 范围、影响与回退

- 目标：`192.168.9.29`，新的 compute Python 服务及合成 C 工程。
- 保持：现有 `real-agent`、Rootless Docker daemon、Slurm 均不重启、不修改。
- Runtime UID 994、exec broker UID 995；两个 Home 仍为 `0700`。
- 只使用用户确认的标准 digest，不拉镜像、不用 RMC、不连模型、不接入 22。
- 人工试跑：1 CPU、256 MiB、32 PID、30 秒；一次一个轻量任务。
- 此处的部署、建组、服务启动命令均是待用户执行的变更，不能由后续 Agent
  因看到本文就推定授权。先审查具体 commit、运行窗口与容量策略。
- 回退：先经计算接口取消活动任务并确认终态；停止新 compute 服务，确认
  `real-agent-*` 任务容器均已移除；保留源码、状态和日志作证据。不删除缓存、
  不重启 Docker、不改动现有控制服务。清理失败则暂停联调，不能直接放行新任务。

## 1. 管理员只读核对

先记录本次日期、目标主机、候选 commit 和操作者。候选代码应从开发分支读取，
不直接安装未审查的最新 HEAD。

```bash
hostnamectl --static
id real-agent-exec
id real-agent-runtime
stat -c '%a %U:%G %n' /data/real-agent-exec /data/real-agent-runtime
stat -c '%a %U:%G %n' /run/user/994/docker.sock
df -h /data
systemctl is-active real-agent
systemctl is-active slurmd
sudo -u real-agent-runtime env -i HOME=/data/real-agent-runtime PATH=/usr/bin:/bin \
  /usr/bin/docker --host unix:///run/user/994/docker.sock info \
  --format '{{.CgroupVersion}} {{.CgroupDriver}} {{json .SecurityOptions}}'
cat /sys/fs/cgroup/user.slice/user-994.slice/user@994.service/cgroup.controllers
```

应确认 UID、0700、rootless、cgroup v2、systemd、cpu/memory/pids 委派全部符合。
Slurm 服务名称如与现场不同，由管理员核实；不要借此修改 Slurm 配置。
失败则停在此处，记录输出与退出码；不要通过放宽 Home、授予 Docker 组或
换用 rootful Docker 绕过。

## 2. 用户明确批准后，人工准备专用通道

先确认 `real-agent-compute` 组是否已存在，存在时先审查成员，不重复创建。
下面命令为首次配置示例；不授予控制账户或模型账户 socket 权限。

```bash
getent group real-agent-compute
# 仅首次配置、组不存在且用户已批准时：
sudo groupadd --system real-agent-compute
sudo usermod -aG real-agent-compute real-agent-exec
sudo install -d -o real-agent-runtime -g real-agent-compute -m 2750 /run/real-agent-compute
sudo install -d -o real-agent-runtime -g real-agent-runtime -m 0700 /data/real-agent-runtime/compute
```

新组成员关系只对新进程生效。不要重启现有 `real-agent` 来刷新权限；
试跑使用新的 `sudo -u real-agent-exec` 进程。
`/run` 重启后消失，本轮不自动持久化创建规则；正式启用前另行审查 tmpfiles 配置。

程序发布根固定为 `/data/real-agent-compute/releases/s4.4-r1/`，与 runtime/exec 的可写
Home 分开。`s4.4-r1` 是此次待审查的不可覆盖版本；未来候选用新的版本目录，并同步
修改 systemd 的固定路径。禁止使用可变的 `current` 链接或直接从开发分支运行。

管理员只安装审查通过的 `agent/real_agent/`、`agent/tools/local_compute_smoke.py`，
分别放入发布根的 `real_agent/`、`tools/`。将批准的完整 commit 写入根拥有的
`RELEASE_COMMIT`，另保存逐文件 SHA256 清单并对照候选验证；不要把整个仓库、`.git`、
.env、凭据、工作区、控制数据库、登录清单或生产配置复制过去。

程序目录全部 `root:root 0555`，文件全部 `root:root 0444`，不安装字节码或软链接。
`/data`、`/data/real-agent-compute`、`releases` 等每一级祖先必须 root 拥有且不可被
exec/runtime 或其组写入，否则可通过替换父目录绕过只读文件。若现场 /data 权限
不符合，停止并交由管理员制定方案，不能在本轮顺手修改共享 /data 权限。

安装由管理员人工完成后核验（以下只读检查必须全部符合）：

```bash
namei -l /data/real-agent-compute/releases/s4.4-r1/real_agent/local_runtime.py
sudo find /data/real-agent-compute/releases/s4.4-r1 \
  \( ! -user root -o ! -group root -o -perm /0222 -o -type l \) -print
sudo -u real-agent-exec test ! -w /data/real-agent-compute/releases/s4.4-r1/real_agent/local_runtime.py
sudo -u real-agent-runtime test ! -w /data/real-agent-compute/releases/s4.4-r1/real_agent/local_runtime.py
sudo -u real-agent-exec test ! -w /data/real-agent-compute/releases
sudo -u real-agent-runtime test ! -w /data/real-agent-compute/releases
```

`find` 应无输出；结合 namei 核实整个祖先链（不能只检查一个主程序文件）。
`RELEASE_COMMIT`、哈希清单与审查候选必须一致。系统 unit 和少量 /run socket 通道可留在
标准位置；新增源码、状态、缓存、任务日志及 compute 服务日志全部在 /data。

由管理员先选定 compute 的磁盘空间/配额和保留策略；代码只有单文件上限与输入上限，
没有累计磁盘硬配额。合成代码人工联调可在观察容量的窗口内进行，正式模型接入
必须先补上磁盘隔离，不能把本次 smoke 当作安全验收。

## 3. 人工前台启动（推荐首次联调）

在 Runtime 专用终端启动 Python 服务，保持前台以便观察；不启动或修改 dockerd。
先以 UID 994 登录/切换至 Runtime 终端，再执行下面命令；重定向也必须在该终端内完成，
不能由无权读取 0700 Home 的 exec 账户代开日志文件。使用 Ubuntu 24.04 的宿主 Python，
`-B -s -P` 禁止写字节码、加载用户 site 与从不可信 cwd 导入；固定 PYTHONPATH 只指向
root 拥有的发布版本。服务入口拒绝非 UID 994。

以下示例从管理员终端运行，日志由 Runtime 的 shell 打开，程序仍在前台：

```bash
sudo -u real-agent-runtime /bin/sh -c 'umask 077; exec env -i \
  HOME=/data/real-agent-runtime PATH=/usr/bin:/bin \
  PYTHONPATH=/data/real-agent-compute/releases/s4.4-r1 \
  /usr/bin/python3 -B -s -P -m real_agent.runtime_socket \
  >>/data/real-agent-runtime/compute/service.log 2>&1'
```

另一管理员终端只读确认：

```bash
stat -c '%a %U:%G %n' /run/real-agent-compute/runtime.sock
sudo -u real-agent-exec test -r /run/real-agent-compute/runtime.sock
sudo -u real-agent-exec test ! -r /run/user/994/docker.sock
sudo -u real-agent-runtime test ! -r /data/real-agent-exec
sudo -u real-agent-exec test ! -r /data/real-agent-runtime
```

socket 应为 `0660 runtime:real-agent-compute`，后三条拒绝测试应成功。
`test -r` 只证明文件权限，不是 RPC 验收。必须再以 exec 新进程调用 status：

```bash
sudo -u real-agent-exec env -i HOME=/data/real-agent-exec PATH=/usr/bin:/bin \
  PYTHONPATH=/data/real-agent-compute/releases/s4.4-r1 \
  /usr/bin/python3 -B -s -P -c 'from real_agent.runtime_socket import RuntimeClient; c=RuntimeClient("/run/real-agent-compute/runtime.sock"); print(c.call("status", run_id="smoke-existing-id"))'
```

首次尚无任务时，“unknown task”的通用拒绝不是成功的连通验收；以第 4 节实际成功
smoke 返回的 run_id 替换示例，再运行并匹配 fingerprint/终态。客户端每连接确认
服务端 UID 994；服务端通过 SO_PEERCRED 确认 UID 995。错误 UID 的拒绝已由本地
真实 socket 回归覆盖，实机不临时放宽目录权限来制造访问。

服务若提示已有 socket，不直接删除：先核查是否另有服务/进程持有它。
若确认为上次崩溃遗留，再由用户批准后仅移除该 socket；不得删除 compute 状态根。
状态根的 flock 必须保留，不能为绕过“busy”改成另一个 root。

## 4. 使用合成工程端到端试跑

将仓库中的 `agent/tools/local_compute_smoke.py` 作为审查候选的一部分只读安装到
`/data/real-agent-compute/releases/s4.4-r1/tools/local_compute_smoke.py`，不要临时拼接正式 RMC 路径。
人工创建 exec 的专用 scratch 父目录（仍保持 0700），再以 exec 身份运行：

```bash
sudo -u real-agent-exec mkdir -m 0700 /data/real-agent-exec/s44-smoke
sudo -u real-agent-exec env -i HOME=/data/real-agent-exec PATH=/usr/bin:/bin \
  PYTHONPATH=/data/real-agent-compute/releases/s4.4-r1 \
  /usr/bin/python3 -B -s -P /data/real-agent-compute/releases/s4.4-r1/tools/local_compute_smoke.py \
  --work-root /data/real-agent-exec/s44-smoke
```

该程序只创建临时合成 Git 仓库；不用 GitLab，不接入模型。它提交两次相同源码
的 CMake/ctest 命令和一次只读 cgroup 数值查询，每次新任务 ID。
这是 smoke 脚本自身的固定验证步骤，不是 Agent 的任务工作流。
构建命令为 `cd /build && cmake /src && cmake --build . --parallel 1 && ctest --output-on-failure`。
已按 CMake/CTest 3.12.4 审查参数；不要替换成新版本专用的配置或测试目录参数。
`--parallel 1` 在 CMake 3.12 已支持。实机先记录镜像内 cmake/ctest 的 --version，
版本假设来自用户给定的 ci:v0.5，不通过升级镜像绕过。

核对结果：

1. 两次编译/测试成功，退出码 0，cache_key 相同，第二次没有再次编译未变源文件；
   可对照输出的 `/build/smoke` mtime。任务 ID 与 fingerprint 分别记录。
2. cgroup 输出对应 1 CPU quota、268435456 内存字节、32 PID；若数值不符就停止。
3. exec 证据目录中的 JSON 和 Runtime 的任务状态一致；Runtime 源码不包含 `.git`。
4. 容器结束后被移除，`real-agent`、Rootless Docker daemon 和 Slurm 仍正常。

保留脚本打印的证据路径。不得为了“重试”删除 state.json 或修改已绑定的任务 ID；
新尝试使用新 ID。重启服务后，用已有 run_id 查询日志与结果，不应再次运行。

## 5. 低负载负例与控制验证

以下均在合成工程上，通过 Python API `LocalComputeTool` 提交；每个独立任务新 ID。
不在 Slurm 节点运行 fork bomb、内存压力或正式算例。

| 场景 | 人工验证方式 | 应有结果 |
|---|---|---|
| 编译失败 | 将合成 `main.c` 改成非法 C，重新 snapshot 后提交 cc/cmake | failed，非零退出码，日志可查 |
| 参数超限 | 请求 cpus=3 / memory=2049 / pids=129 | 启动前拒绝 |
| 无效镜像 | 换 digest 或 tag | 启动前拒绝，不拉镜像 |
| 恶意路径/快照 | 尝试 source_dir=/etc；提交旧 snapshot；创建符号链接 | 拒绝，不能读取宿主其他文件 |
| 重复 ID | 同请求重复 submit；再以同 ID 改命令 | 原结果/活动状态；改输入拒绝 |
| 单并发 | 第一个任务 `/bin/sleep 10` 时，另一线程提交不同 ID | 第二个被拒绝 |
| 取消 | 第一任务 sleep 时，另一连接 cancel 同 ID 后轮询 | canceled，容器不存在，随后可接纳新任务 |
| 超时 | timeout=1 秒，容器 `/bin/sleep 5` | timed_out，容器不存在；允许 Docker 控制调用延迟 |
| 日志恢复 | 终态后重启新 compute Python 服务，status/logs 查询同 ID | 原结果、尾日志可读，不重放 |
| 崩溃恢复 | 仅在用户另行批准后中断新 compute Python 进程 | 遗留容器先停止取日志、移除，任务 interrupted |
| 权限拒绝 | 不在 allowlist 的新进程连接 socket（可达时） | SO_PEERCRED 拒绝，不创建任务 |

OOM/PID 耗尽在本轮自动化中使用模拟适配器；不把读取 cgroup 数值写成压力验证。
真实 OOM/PID 行为应放到独立批准的隔离窗口验证，不以本指南为授权。
故意断开 Docker 或制造清理故障也需要单独授权，不能干扰现有 Rootless daemon。

## 6. 可选服务化与后续条件

默认 inspect 每 1 秒最多一次，周期日志每 5 秒最多一次；终态或失败时另取一次尾日志。
容器控制失败结果的 diagnostics 记录阶段、异常类、Docker 操作/类别/退出码或 errno，
不包含原始 daemon stderr、命令、源文件内容或凭据。日志失败不会跳过 remove 与消失确认；
remove 失败保持 cleanup_blocked，重启恢复失败则服务不能接单。不得删状态文件解锁。

首次联调完成、结果经用户检查后，才考虑 `agent/deploy/real-agent-compute.service.example`。
它是**未安装模板**，需核对路径、组、/run 目录重建、日志保留与磁盘配额后人工安装。
不设置自动重启，不覆盖 `real-agent.service`。确认控制进程预算与容器预算分别有效。

将候选 SHA、安装文件哈希、命令/退出码、时间线、资源读回、日志、已确认事实和
未覆盖项保存到新的 OPS 记录。实机验证完成前，不改 CURRENT_STATE 声称部署通过。
OpenCode 集成还需要独立审查：模型沙箱必须无法访问两个 socket、控制凭据、
Git 元数据、其他 Workspace，且导出期间工作区写入必须串行。本接口不直接启用模型。


## 7. 当前容量边界（不放宽）

本轮硬上限仍是 2 CPU、2048 MiB、128 PID、300 秒，源码最多 4000 文件/32 MiB。
只验证轻量合成工程，不代表正式 RMC 就绪。真实 RMC 的大源码、多文件支持、核数据
只读挂载白名单及版本校验、构建缓存容量与保留策略、文件系统/项目磁盘硬配额均待完成。
当前只挂载 /src 与 /build，不能把 RMC_DATA、其他用户 Home 或任意宿主路径塞入请求。
后续 OpenCode 进程/挂载/网络沙箱和工作区写入串行仍是独立前置工作；本轮不接入模型。
