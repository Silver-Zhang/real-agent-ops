# REAL Agent 部署与维护

服务维护者使用本手册。项目使用方法、讨论和后端配置见[产品说明](../agent/README.md)。

## 发布来源和配置

使用经审查的完整 Git 提交。安装器核对 Git archive 的嵌入提交号和独立 SHA256，再生成同一代的 Control、Runtime、Launcher、Worker RootFS 与六个 unit。安装路径为 `/data/real-agent-compute/releases/<完整提交>`。模板中的 `RELEASE_COMMIT` 由程序替换。验收时分别核对 `RELEASE_COMMIT` 文件、`SHA256SUMS`、服务实际 WorkingDirectory、Worker 实际 RootDirectory 以及 Git 远端的提交号。保留用于重建基础 RootFS 的操作系统版本和 OpenCode 固定二进制摘要。

1. 构建机运行 `git archive --format=tar --output=agent.tar "$commit" agent`，再运行 `sha256sum agent.tar`。只将已校验的归档和来自相同提交的 `agent/tools/stage_release.sh` 放入 root 独占的输入目录。核实输入文件及所有祖先的所有权。
2. 管理员运行 `stage_release.sh agent.tar "$sha256" "$commit" "$approved_worker_system_root" "$verified_opencode"`。Worker 基础系统需 Ubuntu 24.04、Python 3.12、Git、Bash 及各自动态依赖。发布仅选择其系统文件，重新生成 Worker 的平台程序、账号文件和工具，通过 `prepare.sh rootfs` 执行离线 chroot 冒烟。工作区、现有 Agent 会话、业务凭据不属于发布输入。实际 RootDirectory 形如 `/data/real-agent-compute/releases/RELEASE_COMMIT/worker-root`，其中占位符须替换为完整提交号。
3. 生效配置统一位于 root 管理的 `/etc/real-agent-platform`。从 `deploy/control/control.env.example` 准备 `control.env`（root:root 0600），从 `deploy/worker/worker.example.json` 准备 `worker.json`（root:real-agent-control 0640），配置目录为 root:real-agent-control 0750。Git credential helper 来自该提交，只对配置内的精确 HTTPS 远端和本次已核实的源 fork URL 供给读取凭据。`gitconfig` 使用 `deploy/control/gitconfig` 并替换发布提交。不要将私有配置复制到发布仓库或 Worker RootFS。
4. 初次切换需保全活跃队列、发送记录和工作区，通过所有者身份核对旧 bare origin 与每个项目的映射。部署前另外核对 997:983（Control）、993:979（Worker）、994:981（Runtime）、977（RPC）以及 978（Workspace）。迁移组名时保留原 GID。停用旧消费者期间，记录等待投递的真实 GitLab 事件，完毕核对 GitLab delivery 和 SQLite。所有制品均须在原磁盘上完成核对再启用。
5. 把发布中 `units/` 的文件安装到 `/etc/systemd/system`。先核对现有 drop-in，归档旧 Worker 实例的单文件上限覆盖。运行 `systemd-analyze verify`、`systemctl daemon-reload`，启动并启用 `real-agent-worker-launch.socket`、`real-agent-runtime.service` 和 `real-agent-control.service`。Worker 实例由 Control 按任务启动。
6. 对已纳管项目，以管理员运行 `prepare.sh project PROJECT_ID --traversal-acl` 一次。检查叶子 ACL、目录身份，确认 Worker 不属于 RPC 组。Webhook 订阅 Note Hook，URL 与旧入口一致时沿用原 18081 地址和共享 secret。

### 按 GitLab 成员角色开放项目

在 root 管理的 `worker.json` 项目条目中设置 `"allow_developer_members": true`。该项目的 MR 任务使用 GitLab 当前的 Developer 或以上角色发起。成员权限在入队和执行前分别核对。省略 `merge_requests` 会开放该项目的全部 MR。试点可继续按 MR IID 缩小范围，未开启成员授权的项目继续使用 `RA_ALLOWED_AUTHOR_IDS`。若 `RA_ALLOWED_PROJECTS` 已配置，同步加入新项目 ID 或完整路径。

1. **课题组项目**。由组负责人确认 `thu-real` 和子组的接入清单，给机器人配置读取仓库、查询项目成员和回复 MR 所需的权限，然后按清单登记项目并准备目录。Group Webhook 可用时，由组 Owner 配置一次评论事件，随后核对各项目是否还有指向同一入口的 Hook。Group Webhook 不可用时，按项目接入并读回配置。[GitLab 16.11 Group Webhook](https://gitlab.com/gitlab-org/gitlab/-/blob/v16.11.10-ee/doc/user/project/integrations/webhooks.md#group-webhooks)
2. **个人项目**。项目所有者决定开通哪个项目，并为该项目授予机器人必要的 GitLab 权限。维护者收到项目完整路径后登记项目，预制目录并与所有者协调配置该项目的评论 Hook。现有共享 Webhook 密钥由维护者保管。已共享给机器人的个人项目仍需由所有者确认开通。
3. **首批验证**。在一个组内项目和一个由所有者开通的个人项目，分别用 Developer 或以上账号确认任务入队并在原讨论只回复一次，再用低于 Developer 的账号确认未入队。组内测试覆盖继承角色。跨 fork 使用目标项目的成员权限和 GitLab 发布的 MR 提交。回退时停止该项目的新接单，排空任务后恢复原授权和 Hook 配置，保留任务与回复回执。[GitLab 16.11 有效项目成员接口](https://gitlab.com/gitlab-org/gitlab/-/blob/v16.11.10-ee/doc/api/members.md#get-a-member-of-a-group-or-project-including-inherited-and-invited-members)

#### 按项目链接批量接入

项目所有者确认开通范围后，在 Server 29 的管理终端从受信发布运行 `tools/onboard_projects.py`。可以一次传多个项目首页链接。每个传入项目均开放全部 MR，采用 Developer 及以上的发起权限。脚本根据 GitLab 返回的项目 ID 和命名空间区分个人项目、组项目和子组项目。

```bash
release=$(systemctl show real-agent-control.service -p WorkingDirectory --value)
sudo python3 -B "$release/tools/onboard_projects.py" \
  https://gitlab.reallab.org.cn/zhangjunxiao/rmc-coverage-improve \
  https://gitlab.reallab.org.cn/zhangjunxiao/RMC
```

默认预览项目、所属命名空间类型、机器人角色、评论 Hook 和源码配置。终端无回显输入具备这些项目 Owner 或 Maintainer 权限的 GitLab `api` 操作凭据。现役机器人的凭据和 Webhook 密钥仅在 Server 29 内使用。

核对预览后，在同一命令加 `--apply`。脚本保留已有 Developer 及以上角色，必要时补 Developer，使用机器人身份核对仓库读取，准备项目目录，并复用或创建唯一的 Agent 评论 Hook。新登记项目启用目标仓库的跨 fork MR 读取。默认分支有 `.gitmodules` 时使用 `large-review`，编译所需的依赖来源配置按项目办理。已有项目的资源、镜像、依赖和跨 fork 设置沿用原值。开放全部 MR 时会移除已有的 `merge_requests` 范围。若部署另有 `RA_ALLOWED_PROJECTS`，先把选中项目加入这份明确限制。

配置有变化时，脚本在队列无活动任务及未确认发送的情况下备份 `worker.json` 并短暂切换 Control。中途失败后可重新预览并重跑，已经创建的角色和 Hook 会复用。遇到重复或停用的既有 Agent Hook 时先核对 GitLab 现场。启用后用一条真实的 `@real-agent` 评论核对入队和原讨论唯一回帖。

#### 授权 Agent 发布

所有已接入项目的同项目 MR 均可使用发布工具，沿用项目现有的接单范围和成员授权。用户用普通的 `@real-agent` 评论要求验证后推送，Agent 判断发布意图，含糊时在原讨论确认。Agent 自拟提交说明，用 `ra-publish` 选定文件并更新当前 MR 源分支。只有用户要求独立 Draft MR 时使用 `--draft`，其目标仍为当前 MR 的源分支。Control 核对当前 Developer 权限、MR 状态和源 SHA，从冻结补丁推送，原讨论回帖显示真实 SHA 或失败原因。出现未知远端结果时，核对任务记录、`PUBLICATION-REVIEW.json` 和 GitLab 分支再处置。升级时可移除旧试点的 `publish_merge_requests`。

`tools/publish_task.py` 是 Server 29 的管理员工具。以项目 ID、MR IID、已回复的任务 note ID 和用户同意发布的文件路径为输入。默认只打印拟发布的提交范围。确认后加 `--apply`，工具使用 Control 身份把已核验的文件更新写入独立的 `real-agent/note-<ID>` 分支，再向原 MR 的源分支创建一条 Draft MR。重复运行核对并复用已有提交和 Draft MR。先核对目标分支是否推进，项目成员在 GitLab 审阅和合并。此入口适用于同项目 MR 中对现有普通文件的更新。

### 已有数据的切换顺序

已有部署先运行 `migrate_control.py check control` 和 `migrate_control.py check runtime`，分别使用两个数据所有者身份。确认原状态根存在，新状态根未占用，旧接收器与试点没有在途任务或待确认投递。暂停旧接收器、Pilot、Compute 和 Launcher 后，按相同顺序运行 `apply control`、`apply runtime`，再登记项目。迁移使用同一文件系统内的改名，核实旧 Git worktree 注册、数据所有权、历史 v1 和任务回执。先登记项目会占用目标状态路径。临时恢复点仅保存本次切换替换的 unit 与 drop-in，旧配置保留至验收完成。

### 独立重建 Worker 系统底座

在装有 `mmdebstrap` 与 `ubuntu-keyring` 的 Ubuntu 构建机，以管理员在新的 root 私有工作目录内执行。固定快照时间、发行版和包选择；更新依赖时选择新的快照并重新验收。下面的例子使用 2026-11-18 的 Ubuntu 签名快照。构建机需要访问 Ubuntu 和 OpenCode 的发布源，服务启动及每项目接入只使用已安装的发布。

```bash
set -eu
umask 077
install -d -m 0700 /data/real-agent-compute/build-inputs
input=$(mktemp -d /data/real-agent-compute/build-inputs/worker-base.XXXXXXXX)
snapshot=20261118T000000Z
mirror="https://snapshot.ubuntu.com/ubuntu/$snapshot"
mmdebstrap --mode=root --variant=minbase --architectures=amd64 \
    --keyring=/usr/share/keyrings/ubuntu-archive-keyring.gpg \
    --include=bash,git,curl,python3,python3.12,findutils,grep,sed,ripgrep,libstdc++6,ca-certificates,util-linux,mount \
    noble "$input/base" "deb $mirror noble main universe" \
    "deb $mirror noble-updates main universe" "deb $mirror noble-security main universe"

curl --fail --location --proto '=https' --proto-redir '=https' \
    -o "$input/opencode.tgz" \
    https://github.com/anomalyco/opencode/releases/download/v1.19.5/opencode-linux-x64-baseline.tar.gz
(cd "$input" && printf '%s  %s\n' \
    17c200fd4b2289954cc01552559f9b6d03ec157b2ddfb5eb54144f491656333d opencode.tgz | sha256sum -c -)
tar -xOzf "$input/opencode.tgz" opencode > "$input/opencode"
(cd "$input" && printf '%s  %s\n' \
    7df4e4136301f16589b0f30bf91a61380fca5f8ef22dd36570f5ebe1d4ec802c opencode | sha256sum -c -)
chmod 0555 "$input/opencode"
```

用上节的 Git 归档、`$input/base` 和 `$input/opencode` 运行安装器。它只选取系统程序、加载器及 alternatives，另行生成最小账户文件。旧 MR、仓库、凭据和旧安装路径均无需参与重建。记录输入快照时间、构建机 `mmdebstrap --version`、Git SHA 和签名归档来源。包含 dpkg 状态的底座会在发布中留下已安装包名、版本和架构的 `WORKER_PACKAGES`。不同日期的底座即使都属于 Ubuntu 24.04，也须重新验证工具和沙箱行为。

发布后进入该提交的绝对发布目录，运行以下只读检查。第一条核对程序和系统文件字节，第二条独立核对 RootFS 目录、权限、所有者和符号链接目标。新任务在 `jobs/note-<ID>/state.json` 中记载 `agent_commit`，其值来自与安装目录名一致的可信发布标记；MR 源码基线另存于同一任务的 `request.baseline.head_sha`。

```bash
sha256sum --quiet -c SHA256SUMS
find worker-root -xdev -printf '%y %m %U:%G %p %l\n' | LC_ALL=C sort | cmp - WORKER_LAYOUT
```

## 生效服务和数据

| 入口 | 身份、数据与边界 |
|---|---|
| `real-agent-control.service` | UID 997。接收 GitLab 评论、操作 `/data/real-agent-control/state/database/agent.sqlite3`，校验 bare Git 源与任务结果。任务位于 `state/tasks`，通道位于 `state/channels/<项目>/mr-<IID>`，日志位于 `state/logs/service.log` |
| `real-agent-worker-launch.socket`、`real-agent-worker-launch@.service` | 只接受 Control UID 和固定 MR 操作；监听 `/run/real-agent-worker-launch.sock`。请求不能携带宿主命令、路径或 unit 属性 |
| `real-agent-worker@.service`、`real-agent-workers.slice` | UID 993。挂入当前 MR 的 repo 为可写 `/workspace`、私有 home 为 `/home/agent`，通道和 build 分别只读绑定到 `/control`、`/build`。独立网络和 RootDirectory。停止时检查 Job、MainPID、固定实例 cgroup |
| `real-agent-runtime.service` | UID 994。Control 经 `/run/real-agent-runtime/runtime.sock` 请求计算。访问已有 Rootless Docker，持有 `/data/real-agent-runtime/runtime-state`，将同一 Worker repo 只读绑定和 `/data/real-agent-runtime/environments/<项目>/mr-<IID>/build` 可写绑定给临时容器。租约结束释放容器，保留 build |
| 证据与历史 | Control 的 `tasks/repos` 固定 Git 基线；`tasks/jobs/note-*/` 保存执行、最终输出和兼容 v1 的 tar、patch、JSON。逐项验证后，相同 tar 可共享只读 inode。旧审查记录、未确认编辑、业务工作区与原生会话各自保留 |

Runtime 使用管理员允许的镜像 digest。项目可以在 JSON 中覆盖默认后端和 `compute.image`。新镜像还需加入 Runtime 的 `--allow-image` 且预先安装并验证。默认每容器 2 CPU、2 GiB、128 PID，每任务 300 秒。Worker 的 systemd 单文件上限为 `infinity`。源码证据按文件数、体积和 patch 大小管理。大源码、RMC 核数据挂载、高负载并行计算需要独立验收。

### MR 清理

任务成功、失败、取消或超时后释放该任务的进程和计算容器。MR 仍开放时保留源码、build、Agent 会话、任务和证据，评论可以继续使用这些数据。GitLab 确认 MR 已关闭或合并后，统一回收该目标项目和 MR 的本地数据。旧 `worker.json` 的 `retention` 天数配置可以移除，公共应用日志仍按 UTC 日轮转并保留 14 天。

在**目标项目**的既有 Webhook 上同时勾选 **Comments** 和 **Merge request events**，保留原 URL、令牌与来源校验。关闭、合并和重开事件只通知 Control 重查 GitLab 当前状态，跨 fork 仍按目标项目 ID 和 MR IID 处理。[GitLab Webhook 事件](https://docs.gitlab.com/user/project/integrations/webhook_events/#merge-request-events)

手动命令从当前正式发布目录运行。默认预览，省略项目参数时仅对账已纳管 MR。预计空间按已分配文件块计算，共享归档和 SQLite 页可能使实际释放量不同。

```sh
release=/data/real-agent-compute/releases/RELEASE_COMMIT
sudo -u real-agent-control env PYTHONPATH="$release" python3 -B -s -P -m real_agent.retention --dry-run
sudo -u real-agent-control env PYTHONPATH="$release" python3 -B -s -P -m real_agent.retention --project 496 --mr 2
sudo -u real-agent-control env PYTHONPATH="$release" python3 -B -s -P -m real_agent.retention --apply --project 496 --mr 2
```

- 执行时暂停同 MR 领取，终结旧排队任务并取消活动任务。确认 Worker、计算租约和交接结束后才删除。未提交或未推送成果、待确认回复、待复核现场以及无法确认归属的容器会保留并给出原因。GitLab 查询失败时跳过尚未开始的清理。
- 删除前重查状态。若已重开，解除暂停并保留旧工作区。进入删除阶段后，即使收到重开事件，也先完成旧工作区回收再放行。中途失败可用同一命令重试。完成后保留原评论身份、任务终态和回复位置，旧投递继续去重。新评论按当前源提交初始化工作区和会话。
- 开放 MR 的源码被移除且原 Control 通道仍可核对，或整个 MR 槽位均已移除时，下一条普通评论可从 GitLab 当前提交重建。Control 先确认没有活动 Worker、计算租约、交接或待确认发送，旧任务和回复回执继续保留。仅丢失 build 或 Agent home 时，只修复缺失目录。原生会话丢失时，该讨论开启新会话并使用仍可取得的原讨论上下文。
- 空闲时修改源码后，Agent 在新任务中会收到提示，区分已有修改与本轮编辑。历史归档损坏或丢失只影响该归档的读取；需要继续工作时，Control 根据可信基线、现有源码和 Git 索引重新核对。待复核任务、未确认交接和无法确认归属的数据仍需要人工检查。
- MR 清理覆盖本 MR 的 Worker repo/home、Runtime build 和会话记录、Control 通道和详细任务材料。共享 bare Git、依赖缓存、镜像、正式发布以及 GitLab 上的代码和评论保留。
- 首次启用放在部署收尾。先核对预览，再启用 MR 事件并执行 `sudo systemctl start real-agent-retention.service` 检查结果。验收后启用 `sudo systemctl enable --now real-agent-retention.timer`，这个每日对账复用同一入口补做漏投事件。若需回退，停用定时器与 MR 事件并等待正在进行的清理结束。已有清理记录时，应切到兼容清理标记和已回收工作区的发布，保留 SQLite 和回执。

### 跨 fork 与并发候选的部署检查

1. 对获准接收评论的目标项目启用 `allow_forks: true`。Control 核对目标项目、MR IID、差异版本，从目标项目的 Git 远端获取 `refs/merge-requests/<IID>/head` 并核对固定提交和差异基线。机器人在目标项目需要读取仓库、查询成员和回帖权限。跨 fork 相对依赖 URL 以本次取代码的目标远端解析，依赖仍须命中项目已授权的映射和固定提交。[GitLab MR 引用](https://gitlab.com/gitlab-org/gitlab/-/blob/v16.11.10-ee/doc/user/project/merge_requests/merge_request_troubleshooting.md#check-out-merge-requests-locally-through-the-head-ref)
2. 按完整提交重建和验证发布。经校验的现役 Ubuntu 底座可以复用，预制脚本检查 `unshare`、`mount` 和 `setpriv`。Worker unit 通过 systemd 255 的 `!` 前缀执行固定的 root 启动程序，RootDirectory、挂载、cgroup 和 capability 上限仍由 unit 建立。启动程序核对网络仅有 loopback，建立 PID 命名空间和只读 PID procfs，然后在读取任务输入前降为 Worker UID 993/GID 979，清空附加组和 capabilities。现役 AppArmor 策略和内核配置可继续使用。
   - 在隔离环境核对 Runner 的 UID/GID、capability 字段、私有 PID 视图和 `NoNewPrivs=1`，确认 CLI 正常启动、额外用户命名空间被拒绝。再并发启动两个同 UID Worker，核对文件、任务 Socket、进程、信号和取消隔离。若任一项失败，保留旧发布并调查。
3. `worker.json` 的 `max_workers` 与 Runtime 的 `--max-environments` 分别配置，均为正整数，默认 1。Runtime 的 `--compute-cpus`、`--compute-memory-mib` 和 `--compute-pids` 设定管理员批准的单容器上限。要给特定项目增加额度，在 `projects[项目ID].compute` 设置 `cpus`、`memory_mib` 或 `pids`，数值须在 Runtime 上限内。未指定的字段沿用默认值，管理员降低上限时也会相应收紧。用 `ra-compute info` 核对有效值。提高并发前同时核对 Worker unit 和 Worker slice 的 CPU、内存及 PID 预算，按实测峰值确定总预算，并为 Rootless Docker 容器另行预留共享主机资源。
4. 默认部署使用 `RA_EXECUTOR_TIMEOUT=0`、Runtime 的 `--max-lease-seconds=0` 和 Worker 的 `RuntimeMaxSec=infinity`。项目可设置正数 `timeout_seconds`。设定有限时限时，从领取任务开始计时，依赖准备和等待计算名额都占用时间，计算租约受剩余时间约束。若三层均配置有限时限，Runtime 必须容纳项目时限，Worker unit 至少比 Control 的任务时限多 30 秒用于收尾。
5. 核对已有的环境文件、项目配置和 unit drop-in，其中的正数仍生效。依次确认 Control 任务时限、Worker 进程时限和 Runtime 租约上限。`ra-compute info` 在无截止时间时返回 `seconds_remaining: null`。模型请求、计算资源和任务取消仍独立配置。
6. 复用阶段 A 的发布清单与 Webhook 对账，保全回执、会话和 `/build`。跨 fork 证据按任务记录的取源码方式核对缓存。旧记录使用源项目缓存，新记录使用目标项目缓存。产生新格式的任务后，使用支持两种记录的兼容发布回退。版本推进失败时依据 `WORKSPACE-REVIEW.json` 核对前后 SHA 并保留 `refs/real-agent/advance/` 下的恢复引用。不要用旧数据库覆盖现库。

`worker.json` 的 `backends.opencode.provider` 选择管理员认可的端点和模型。将 `max_calls` 和 `timeout` 设为 `0`，分别关闭平台的每任务模型请求次数和每次模型请求总时限。安装升级时同步检查旧的正数配置。使用正数次数时，同一任务的重试和子 Agent 共用计数，新评论独立计数。

`provider.limits` 描述模型的实际 `context` 和 `output` 能力，单位是 token。DeepSeek Flash 的对应值为 1,048,576 和 393,216，更换模型时按其官方能力填写。Worker 将这些值交给 OpenCode，网关转发生成参数。OpenCode 的超时和 HTTP 瞬态故障仍走其原有的退避重试，管理员取消任务时网关关闭未完成请求。[DeepSeek 模型能力](https://api-docs.deepseek.com/api/list-models/)

模型请求和响应使用任务 Socket 的模型帧，取消此前平台固定的大小门槛。Worker 从完整 CLI 输出提取回帖，诊断日志仍可按原额度截断。GitLab 的单条评论长度和部署进程可用内存实际约束可处理的内容。[GitLab 评论接口](https://docs.gitlab.com/api/notes/)

### 首次导入较大 Git 历史

所有系统 Worker 项目按可用磁盘空间导入 Git seed、冻结源码和保存补丁。Control 准入和主要写入步骤预留 1 GiB 磁盘空间。源码总量、归档、清单、累计补丁及单任务证据没有固定的字节或条目额度。v1 归档用 PAX 扩展表示 USTAR 无法编码的成员。`source_profile: "large-review"` 用于校验未初始化的 gitlink，容量规则对各档位一致。每次完整的证据采集和校验在 Control 内串行，MR 的 Worker 与计算并发按现有配置调度。

超过 8 MiB 的 `changes.patch` 仍完整写入并校验。证据摘要返回 `patch_member`，完整补丁通过 `artifact` 的 `member` 和 `offset` 分块读取。空间不足时保留已有任务、回执和现场。磁盘余量检查是应用层检查，实际写入仍受文件系统可用容量约束。

其他大小限制按数据路径分别管理。

| 数据 | 限制 |
| --- | --- |
| 系统 Worker 的 Control 数据目录 | 准入时检查实际剩余磁盘，保留至少 1 GiB |
| Runtime build 和运行材料 | root 管理的 `--storage-policy` 可把 `task_bytes`、`cache_bytes`、`total_bytes` 和 `max_entries` 设为 JSON `null` 以取消相应额度。系统 Worker 的共享 Runtime 未指定存储策略时只检查实际磁盘余量。显式策略中的数值仍生效 |
| `ra-compute fetch` 软件下载 | 按下载开始时的实际可用空间，保留 1 GiB |
| 日志与回复 | Worker stdout、stderr 各归档 8 MiB 诊断预览。计算终端按 Runtime 的剩余磁盘余量保存输出，回帖正文从完整的本轮输出提取并由 GitLab 接口接收 |
| Webhook 与进程间消息 | Webhook 默认 1,000,000 字节，Worker 消息和模型接口另有限制 |
| 旧版 base64 源码交接 | 源码 32 MiB、归档 40 MiB，沿用现有 RPC 容量 |

Worker 模板统一使用 `LimitFSIZE=infinity`。从旧版迁移时归档实例的 `50-git-seed-limit.conf`，重载 systemd，以 `systemctl show` 核对普通实例和原有覆盖实例的 `LimitFSIZE`、`LimitFSIZESoft` 均为 `infinity`。Git 初始化阶段仍使用固定提交。若导入失败，从 Worker 日志的 `failed_stage=baseline` 和 Git 错误定位原因。

## 核对结果与恢复

- 新项目先用小型 MR 做纯阅读、同讨论修改代码并编译，再发普通跟进并检查 build 标记与实际产物。每一步同时记录 GitLab 原回复 ID、SQLite 状态、Worker/CLI 退出状态和证据校验。对运行中的产品容器使用 Runtime 身份检查容器名称、镜像 ID、只读/可写挂载、资源上限与清理情况。独立启动的验证容器只能作为工具检查。
- 查询任务用 SQLite 只读连接。按 note ID 核对 `state, reply_note_id, send_target`，对照实际 GitLab discussion 和任务目录。诊断查看 Control 和 Runtime 私有日志、任务中的 Worker 输出和 `environment.json`；对外只分享脱敏信息。原项目基线改变、来源无法核对、上次任务证据不全时先核对历史与现有修改；保留 review marker。
- 检查 RootFS 和 RPC 权限，可用 `bash agent/tools/oci_fixture.sh` 建立本地隔离 Podman fixture，设置 `RA_TEST_OCI_ROOT`、`RA_TEST_OPENCODE_BIN` 后运行 Agent 单测。Server 29 另有 `docker_acl_probe.sh`，需要专用合成目录。完整项目验收沿正常 GitLab 路径执行。
- 停机窗口使用 Control 身份运行 `PYTHONPATH="$release" python3 "$release/tools/share_archives.py" "$task_root"`，检查通过再追加 `--apply`。结果逐 note 核验 v1 范围、裸库对象与可恢复性。历史 mock 库可用 `import_task_history.py SOURCE DESTINATION` 预检再 `--apply`；原有已投递回执作为终态导入，原库保留供审计。
- 清理以实际消费者、历史可恢复性、独有提交与未提交修改为依据。先逐项目核实，再清理可证明被替代的路径。备份、工作树和现场临时材料的实际处置结果由下方现场记录给出。

### 切换期间和清理后的回退

先暂停接收新任务，等待在途 Worker、Runtime 租约和回复发送收尾。以只读连接核对当前 SQLite，按 note ID 对照项目、讨论、状态和 `reply_note_id`。遇到 `sending` 或有 `send_target` 且无回执的 `needs_review`，先按原讨论中的任务标记核实发送结果。保留当前数据库、证据、真实 repo/home 和 build；已回复的任务继续沿用原回执。

- **切换期间，临时材料仍在。** 在原有服务已停、状态目录与迁移标记通过预检的前提下，使用本次留存的配置、unit 和旧发布。若需撤回状态目录迁移，由相应所有者执行 `migrate_control.py rollback control` 和 `rollback runtime`，移动的是包含新增任务和回复记录的当前状态目录。确认旧消费者可读取该库并正确识别已发送和待复核记录后，才恢复单一接收器。
- **验收清理完成后。** 从 Git 选定与当前数据库、v1 证据及正式目录兼容的已审查提交，按「发布来源和配置」重建完整发布。旧版本若缺少现用 schema、回复去重或 RootFS 布局支持，应从已知可用提交补兼容改动后重新构建。在隔离的当前数据库副本上核对历史任务、原讨论和回复 ID，并试读旧 v1 证据。核验新发布摘要、六个 unit 与现役配置，确认兼容后，将服务指向重建发布并继续使用当前业务数据。保留已有发送回执，禁止用切换前的数据库覆盖现库或重放旧评论。最后用一条获准的新评论验证原讨论只有一个回复，并复核历史回执保持原值。

## Server 29 实机交付记录（2026-11-20）

授权项目为 `zhangjunxiao/real-agent-lab`（496）。小型 C++/CMake 验收 MR !2 的源项目和目标项目都是 496，源提交为 `3309bd2e895f7b90db40d262961dc568c146c365`。Agent 应用提交 `71ee8d465a74420b325bbec07c990c8092f89949` 完成以下验收；随后仅补齐安装时的 systemd 空挂载目录。运行版本由服务的 WorkingDirectory、发布根的 RELEASE_COMMIT 和新任务的 agent_commit 核对。[验收 MR](https://gitlab.reallab.org.cn/zhangjunxiao/real-agent-lab/-/merge_requests/2)

| 评论 → 原讨论回复 | 已观察到的行为 |
|---|---|
| 51419 → [51420](https://gitlab.reallab.org.cn/zhangjunxiao/real-agent-lab/-/merge_requests/2#note_51420) | OpenCode 1.19.5 经 Control 转发到配置的 deepseek-flash，读取源码并答出 17，计算记录为零。 |
| 51421 → [51422](https://gitlab.reallab.org.cn/zhangjunxiao/real-agent-lab/-/merge_requests/2#note_51422) | 在原讨论普通追问，修改 helper.cpp 并通过实际 Runtime 编译、运行及 CTest，输出 23，build 留下“青竹”标记。 |
| 51423 → [51424](https://gitlab.reallab.org.cn/zhangjunxiao/real-agent-lab/-/merge_requests/2#note_51424) | 只改 main.cpp，使用原 build；编译日志只出现一个对象，helper.cpp.o 的 inode、纳秒修改时间和摘要三者一致。输出 29，CTest 通过。两个计算容器分别在任务结束时释放。 |
| 51425 → [51426](https://gitlab.reallab.org.cn/zhangjunxiao/real-agent-lab/-/merge_requests/2#note_51426) | 未登记后端被拒，原讨论收到失败回复，历史证据来自 MR 基线，工作区指针仍为 51423。 |
| 51427 → [51428](https://gitlab.reallab.org.cn/zhangjunxiao/real-agent-lab/-/merge_requests/2#note_51428) | 移出旧依赖、重启后，新讨论能读取同一 MR 的代码并推得 29。新会话未收到原讨论上下文，模型误把 Git 提交当成先前的检查代号。 |
| 51429 → [51430](https://gitlab.reallab.org.cn/zhangjunxiao/real-agent-lab/-/merge_requests/2#note_51430) | 点原线程内的「回复」，Control 和 Worker 恢复了与前三轮相同的原生会话，模型答出“青竹”，未申请计算。 |

实机保留了 11 条迁移前任务及 5 条已有发送回执。旧 Control checkout 无独有提交、未提交或忽略文件，已移除；保留 bare 基线、历史登记、真实 Worker repo/home、Runtime build、v1 证据和 note 51339 的独立复核材料。五份相同的旧归档已逐任务复核并恢复试读，共享只读 inode，原任务路径可用。历史 mock、Pilot、旧 Runtime 入口、旧混合发布、临时回退区、已使用的 staging/incoming、补丁包及与合成测试逐项匹配的服务器临时数据库均已清理。

本轮只授权项目 496。跨项目隔离及未登记文本后端的行为有本地用例，真实第二项目、Claude Code、Codex CLI 与正式 RMC 构建仍待验收。机器人回写触发 self_authored 过滤已在实机观察；相同 Webhook 的重复投递由本地回归覆盖，管理员未在 GitLab 重新投递验收请求。


### 第二项目 RMC 同项目 MR 验收（2026-11-20）

Server 29 实际运行提交为 `6e3520b092b13a2b8cfc367169168dd001f84881`。通过 WorkingDirectory、RELEASE_COMMIT、8,247 个发布文件的清单和新任务中的 agent_commit 复核。交付分支为 `refactor/agent-single-workspace`。固定 OpenCode 1.19.5 关闭后台文件监视，沿用现有搜索工具和按讨论选取的会话。Control 重启恢复时，已耗尽尝试次数的 live 任务走已有的终态通知和回执核对流程。应用提交的完整本地回归为 516 项通过、0 项跳过。

项目 441 的授权范围仅为 `zhangjunxiao/RMC!1`。此 Draft MR 在个人 fork 内比较 `agent-test` 与固定父提交分支 `agent-review-base-23157e1c`。被审查提交为 `a71ff92d40c33b1b5d3669feb3752804d27aa35e`，目标为 `23157e1c3517b52856a8e0980b3479cbab0b4e5d`。项目启用 Note Hook，机器人已恢复 Developer 权限。项目 496 沿用已有配置。两个项目共用 Control、Worker 模板、Runtime 和 OpenCode；各自的 repo、build、任务与会话已按实际路径、inode 和 note 回执核对。[RMC 审查讨论](https://gitlab.reallab.org.cn/zhangjunxiao/RMC/-/merge_requests/1#note_51442)

| 人类评论 → 机器人回执 | 实际结果 |
|---|---|
| 441 !1，51434 → 51435 | 首次生成 seed 时 Git 按宿主 128 个可见 CPU 建线程，Control 的 64 个任务名额耗尽。未启动 Worker。相同提交在相同资源预算下，默认打包返回 1，单线程返回 0。补丁将 Control 打包与首次 Worker 导入限定为一个 Git 打包线程。停接单复核后，原四个文件保存在 `tasks/operator-archive/51434-manual-prelaunch/note-51434`，原回执保留。原 note 上的事后基线证据有明确来源标识 |
| 496 !2，51436 → 51437 | 安全锁生效期间如实回报失败，两条历史失败任务均保留终态 |
| 441 !1，51438 → 51440 | 产品 Runtime 在原 build 运行三组 CMake 配置，返回 1；最终配置日志指出 HighFive 子模块缺失。该任务用完 32 次成功模型请求，发送失败通知，计算日志和完整 Worker 源码证据已保留 |
| 441 !1，51442 → 51443 | Runtime 在 `/build/libmesh-review` 执行 `python3 gen_options_check.py`，调用仓库的 `gen_options_from_environ`，退出 0。默认产生 `-Dmpi=off -Dlibmesh=off`，显式传入 `libmesh=on` 后产生 `-Dmpi=off -Dlibmesh=on`。源码依据为 `scripts/ci/util.py` 第 438–441 行的兼容性检查和第 453–462 行的后续覆盖 |
| 441 !1，51444 → 51445 | 同一讨论的普通追问命中同一原生会话，记录中的历史 note 为 51442。Runtime 执行 `cat /build/libmesh-review/options_check/summary.json`，退出 0。从原 build 读回两组实际值，回复建议将兼容性检查移到最终选项合并之后 |
| 496 !2，51439 → 51441 | 与 441 共用一个执行名额，排队后在自己的讨论回复 `helper.cpp:1` 返回 23，未申请计算。原有源码摘要保持一致 |

RMC 两条成功任务都验证了 2,260 个普通文件、11 个未初始化 gitlink、相同的源码归档和空 patch。产品计算容器挂载同一 repo 为只读、同一 build 为可写，实测 2 CPU、2 GiB、128 PID。选项测试的结果为 `/build/libmesh-review/options_check/summary.json`，SHA256 为 `b45083761b13e0f87eb78a818432375bc36f7dba9f7cde7591861368e5781897`。RMC 业务源码、分支指针和上游 MR 均未因审查而修改。

完整 RMC 编译及核数据计算仍需相应依赖。本轮业务基线未推进；已存在的槽位遇到新 SHA 会拒绝，保留当前成果。真实重复 Webhook 投递经用户选择跳过。首轮成功回复含额外阶段摘要，结论和原始 Runtime 输出已独立核对。验收后，已清理被替代的 `eab0b2f`、`3b006f7` 完整发布和两份上传包。服务器只保留现役发布，业务数据、审查原件、会话、build 和回执均保留；只读检查无待确认发送。后续回退按上方「切换期间和清理后的回退」从兼容提交重建。[原讨论追问与答复](https://gitlab.reallab.org.cn/zhangjunxiao/RMC/-/merge_requests/1#note_51445) · [项目 496 回执](https://gitlab.reallab.org.cn/zhangjunxiao/real-agent-lab/-/merge_requests/2#note_51441)


### 按需准备 Git 子模块

本节用于包含 `real_agent/dependencies.py` 的候选发布。项目可在现有 `worker.json` 条目上启用 `source_profile: "large-review"` 和 `submodule_remotes`。后者把固定提交的 `.gitmodules` 仓库地址映射到获准访问的同站 HTTPS Git 仓库。普通审查、列出终端和启动服务均不会下载子模块。Agent 请求 `ra-compute prepare` 或 `--with-dependencies` 时，Control 才读取受控 bare 库中的 gitlink，按精确 SHA 单线程浅抓取对象，递归解析嵌套 gitlink。一个版本发布后，后续任务直接复用。镜像、Worker 的 Git 索引、源码证据和 MR build 沿用原路径。

1. 在完整发布切换前，由管理员运行候选版本的 `tools/prepare.sh dependency-cache`。它只准备 `/data/real-agent-compute/dependencies`。Control 是唯一写入者，Runtime 的数字 UID 994 通过命名 ACL 读取；Worker 无宿主机访问权。该目录需要支持 POSIX ACL。Control 模板为它增加一项可选的可写目录。已有目录的所有权、权限或 ACL 不符时脚本停止，需人工核实。服务切换按本手册原有流程。
2. 按项目批准来源。项目 441 的 RMC !1 使用[固定提交的完整依赖清单](rmc-441-mr1-dependencies.json)。已从 `a71ff92d40c33b1b5d3669feb3752804d27aa35e` 递归核对 11 个顶层和 7 个嵌套 gitlink，并用本地 Control 代码从内部 HTTPS 镜像实际取回全部固定提交。HighFive 下的 git-cmake-format 采用 RMC CI 指定的内部镜像。核对目标 MR 的当前 SHA 与清单一致后，从交付仓库根目录运行以下命令，仅将输出的两个字段合入 `worker.json` 现有的 `projects["441"]` 条目。若 MR 已推进，须按新提交重新核对来源和固定版本。

   ```sh
   pins=runbooks/rmc-441-mr1-dependencies.json
   jq '{source_profile: "large-review", submodule_remotes:
        (.submodules | map({key: .source, value: .repository}) | from_entries)}' "$pins"
   ```

3. Control 按项目、获准仓库和提交缓存源码树，临时 Git 数据不进入挂载。Runtime 只读挂载该次任务列出的树，核对挂载来源、路径和目录身份。Worker 看到的 gitlink 仍是空占位。任务目录 `compute-dependencies.json` 记录主提交、镜像、依赖仓库、SHA 和挂载对应关系。下载中断时已完整发布的依赖仍可复用，未发布的临时目录不作为可用版本。停用时移除该项目的映射，再按常规发布流程切换，保留历史任务证据和 build。
4. 实机验收先发只读评论，核对没有计算容器、下载或新缓存。首次编译从 `ra-compute` 调用项目工具，保存实际 CMake 参数、退出码、生成的目标与资源峰值。再次在原讨论运行增量编译，检查依赖没有再取、既有对象未被重编、当前 MR 的 `/build` 相同。RMC 的 `build_rmc.py` 默认清空指定构建目录，首次使用时应指定 `BUILD_DIR=/build/<本次配置>`、`MAKE_PROCS=1`；相同配置后续直接使用已有 CMake 构建目录。标准脚本要求有效的 `RMC_DATA_PATH`，涉及核数据的任务还需另行授权数据来源。保持原有禁网和资源上限；依赖准备计入当前任务截止时间。

   RMC !1 的编译验收应使用 `ra-compute run --with-dependencies`。在新 build 子目录中确认顶层 CMake 配置退出 0，并按生成的项目规则编译 MR 新增的 `src/Mesh/UnstructuredMesh/IsoParaTransform.cpp`，留存实际编译命令、退出码和对象文件。只读视图中，Git 可以将 HighFive 标为未初始化；RMC 要求顶层 `submodule sync` 成功，单库 `update --init` 的失败会产生警告。以下命令在持有清单和该次真实任务证据的机器上执行，`actual` 指向该任务的 `compute-dependencies.json`。它同时核对基线、镜像及每个路径的来源、镜像仓库和 SHA。容量巡检在首次准备前后用 `df -h /data/real-agent-compute` 查看可用空间，缓存创建后用 `du -sh /data/real-agent-compute/dependencies/441` 记录项目占用。

   ```sh
   jq -en --slurpfile want "$pins" --slurpfile got "$actual" '
     $got[0] as $a | $want[0] as $e |
     $a.baseline == $e.baseline and
     $a.image == "registry.reallab.org.cn/thu-real/rmc/ci@sha256:8320e5859a150f13cb22d1495ccea02d9d1819aa95728c5042e52dec5e274544" and
     $a.submodules == $e.submodules'
   ```

   本地离线回归使用 `RA_TEST_RMC_REPO` 指向含固定 HighFive 及其嵌套 Git 对象的 RMC 检出，另设 `RA_TEST_OCI_ROOT` 和 `RA_TEST_CMAKE312_BIN`。从 `agent/` 运行 `python3 -B -m unittest -v tests.test_compute_dependencies tests.test_rmc_highfive`。真实加载脚本在本地 rootless Podman 夹具中配置、编译和运行一个写 HDF5 文件的小程序；Server 29 的 Docker、Control 身份和 RMC 顶层工程由上述实机步骤验证。

### Agent 自行补充工具和库

同一项目条目可以单独配置 `package_sources`，值为管理员批准的 HTTPS 目录前缀数组，每个前缀以 `/` 结尾。登记支持直接 GET、使用系统信任证书且无需请求凭据的软件镜像目录。Control 使用 Ubuntu 24.04 自带的 `/usr/bin/curl` 流式下载，按实际可用空间确定下载额度，禁止跟随重定向。来源、版本和安装方式由 Agent 在授权范围内选择。

Worker 运行 `ra-compute sources` 可以查询该项目的来源。需要额外文件时，运行 `ra-compute fetch URL --sha256 EXPECTED`，从标准输出获取该文件在计算容器内的只读路径。例如，Agent 可以对 wheel 调用 `ra-compute run python3 -m pip install --no-index --no-deps --target /build/python "$artifact"`，也可以对源码包自行选择解包、配置、编译命令。依赖的其他包可从相同授权范围获取。无已知 SHA 时，首次下载记录实际 SHA256，同一 MR 后续使用同一 URL 默认复用首次取得的版本。需要新版本时使用版本化 URL 或显式给出新的 SHA。任务中的 `compute-packages.json` 记录 URL、SHA 和使用路径。

包目录按项目、MR 和软件源授权范围隔离，容器中显示为 `/ra-packages`。下载可发生在计算容器启动前或运行期间，容器看到的文件只在校验完成后出现。普通 `ra-compute run COMMAND` 直接使用已有镜像和 build。如果开始后发现需要固定子模块，运行 `ra-compute run --with-dependencies COMMAND`，待正在执行的命令结束后可重开同一任务的计算环境。`/build` 继续使用原目录。验收时用同一包做两次带 SHA 的下载，核对源站请求数只增加一次、在同一运行中容器可见、其他 MR 不可见，再在 Runtime 中实际使用该包。
