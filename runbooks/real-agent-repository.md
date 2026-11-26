# REAL Agent 从源码到 Server 29

## 导入范围

以 Server 29 读回的 `0599cab90f50ed83120a95a386cf18e685974bdd` 为原始应用基线。发布工具从 `agent/real_agent/`、`agent/tools/`、`agent/deploy/` 生成不可写的版本化制品。部署使用制品所对应的新仓库完整提交 SHA。

新仓库首批导入 `.gitlab-ci.yml`、根目录 `AGENTS.md`、完整 `agent/`、本手册和以下现有文件。保留相对路径以运行既有回归。

- `runbooks/real-agent.md`、`runbooks/real-agent-limits.md`、`runbooks/rmc-441-mr1-dependencies.json`
- `runbooks/agent-stage45.md`、`runbooks/agent-server29-local-runtime.md`、`docs/real-agent-local-runtime.md`

源码中供既有回归使用的兼容代码及 fixture 随首批导入。四份历史 unit 已按原 Git 对象逐字节保存为夹具，新仓库可独立运行原比对。手册引用的 `onboard_projects.py`、`publish_task.py` 及配套测试也随首批导入，可由运维者按需单独执行。原 GitLab 主站维护、密钥、数据库、业务工作区和历史备份留在原位置。

## 脱敏现场盘点

| 对象 | 服务器读回 | 候选管理方式 |
| --- | --- | --- |
| Control 和 Runtime | 同一基线，Control 任务期限为 0，Runtime 租约上限为 0 | 发布 unit 加 `agent/deploy/sites/server29/` 覆盖文件。Control 通过已有站点 EnvironmentFile 覆盖旧的 300 秒基础值 |
| Worker | 2 CPU、2 GiB、128 PID，进程和单文件上限无限，私有网络 | 原 Worker 模板和站点时限覆盖 |
| 构建容器 | 32 CPU、32768 MiB、256 PID，Runtime 默认并发 1，无单独 storage-policy | Runtime 的版本化命令行覆盖 |
| Agent 调度及模型 | OpenCode，Worker 并发 1，网关每任务调用上限和单请求时间均为 0 | `worker-policy.json` 只管理这几个数字，保留项目登记、后端/模型及外部凭据路径 |
| GitLab 日志 | 仅将 TLS 数据转发到 GitLab 443，Worker 从受控 socket 自己查日志 | 站点 socket/service、Worker 凭据和 socket 的挂载，以及版本化公共 Skill |
| 项目和清理 | 65 个项目，2 个配有子模块来源，清理定时器禁用 | 延用现有 `worker.json` 的项目登记及现有 timer 的启用状态 |

初次切换前审阅现场 Runtime 时限 drop-in 和项目登记。候选切换只更新清单内的站点文件、Worker 配置中的受管数值和后端程序路径，同时将 Git 凭据助手路径渲染到本次发布。现有 Control 环境文件、Worker GitLab header 文件、模型凭据、TLS 验证材料及已登记项目配置使用现场已有值。备份和测试记录不进入发布归档。

## 合并门槛

在 REAL GitLab 上保护默认分支，`Allowed to push and merge` 设为 `No one`，由维护者经 MR 合并。在 Settings → Merge requests → Merge checks 优选 `Pipelines must succeed`，保持跳过的流水线不能算成功。MR 运行 `validate`、`test`、`release-smoke`，默认分支运行同一组检查后生成 `agent.tar`、`RELEASE_COMMIT` 和 `SHA256SUMS`。

- 现有 RMC Job 记录确认 Runner 55 使用 Docker 执行器接收 `serial` 作业，另有 Linux Docker 的 `mpi`、`mpi_omp` 和 Windows Shell Runner。`validate` 和 `release-archive` 使用带 `real-agent-linux` 标签的 Linux Docker Runner。通用 `serial` 标签也可能命中 Shell Runner。新仓库创建后核对镜像和包源是否可用。
- `test` 和 `release-smoke` 使用带 `real-agent-release` 标签、以普通用户运行的专用 Ubuntu 24.04 Shell Runner。准备 systemd 255、Bubblewrap、rootless Podman/cgroup v2、Git、Python 3.12、curl、OpenSSL、ripgrep、ACL、编译和调试工具，以及 QEMU/KVM（Runner 用户可读写 `/dev/kvm`）、`e2fsprogs`、`dosfstools` 和 `mtools`。容器内实测默认隔离会限制内核命名空间和所有权测试，完整测试在具备原生能力的宿主运行。在 Runner 上固定 `RA_TEST_VM_IMAGE`、`RA_TEST_VM_IMAGE_SHA256` 和 `RA_TEST_OPENCODE_BIN`，分别指定批准的 Ubuntu 24.04 云镜像、摘要和 OpenCode 1.19.5 路径。作业使用临时 OCI 存储和隔离虚拟机，验证原生 Worker、首次部署、升级、失败恢复及回退。虚拟机使用本地合成 GitLab 和模型响应。
- 目前用机器人身份读取项目 Runner 配置返回 403。现有 Runner 的 rootless Podman 和 systemd 隔离能力尚未实测。首个 MR 前使用可销毁的测试 Runner 跑通 `release-smoke`，将缺环境或验证失败视为阻塞。业务 CI 与 Server 29 生产机不承担该发布演练。
- 将固定 RMC/HighFive Git 对象和历史 CMake 兼容检查保留为有对应 fixture 时执行的扩展回归。普通 MR 的隔离验收以合成代码完成，**在真实项目发起任务、模型调用和 Docker 联调是独立的上线验收**。

## 一键部署与回退

以下是以后获准首次上线时的操作。部署入口为 `agent/tools/deploy_agent.py`，首次由管理员从审查后的源码安装为 root 拥有的 `/usr/local/sbin/real-agent-deploy`。运维用户目录可克隆并更新仓库，以 GitLab 默认分支通过的制品为交接。管理员核对制品所在流水线及完整 SHA 后，将归档放进 root 专用的接收目录。运维员可写的工作树用来审阅和形成制品，特权入口只接收 root 管理的归档、Ubuntu 底座和已固定摘要的 OpenCode。

在部署主机将经审查的站点配置安装到 `/etc/real-agent-platform/deployment.json`。Server 29 的配置位于 `agent/deploy/control/sites/server29/deployment.json`。

新主机先按[现有账户和目录契约](real-agent.md)准备三账户、共享组、Rootless Docker、TLS 信任和计算镜像。使用同一手册的「独立重建 Worker 系统底座」构建 `noble-rootfs`，下载并核对固定的 OpenCode 1.19.5，分别置于以下 `build-inputs` 路径。按发布中的 `control.env.example` 和 `worker.example.json` 准备 `/etc/real-agent-platform/` 中的现场文件，并填写经批准的项目登记及依赖镜像来源。Control 令牌、Webhook 密钥、模型凭据和 Worker GitLab 认证头仍按现场约定安装，正式接单前确认 `RA_DRY_RUN=false`。已有安装沿用这些现场文件。全新安装可从空的 Agent 发布目录开始。

```bash
input=/data/real-agent-compute/incoming/REPLACE_WITH_APPROVED_SHA
sha=$(cat "$input/RELEASE_COMMIT")
digest=$(awk '$2 == "agent.tar" { print $1 }' "$input/SHA256SUMS")
base=/data/real-agent-compute/build-inputs/noble-rootfs
opencode=/data/real-agent-compute/build-inputs/opencode-1.19.5
sudo real-agent-deploy plan "$input/agent.tar" "$digest" "$sha" "$base" "$opencode"
sudo real-agent-deploy apply "$input/agent.tar" "$digest" "$sha" "$base" "$opencode"
```

`plan` 核对归档与 Git SHA、现役版本并列出将变更的文件。`apply` 先离线生成和校验 `/data/real-agent-compute/releases/<SHA>/`。首次部署根据现场项目清单准备目录并启用服务。已有安装遇到排队中的任务、未确认发送或活动计算租约时暂停切换。切换使用现有服务顺序，并读回版本、存活服务、健康码及既有回执。维护窗口内关注 GitLab 的投递记录，恢复接单后按原事件补投失败请求并检查去重。

```bash
sudo real-agent-deploy rollback
```

回退使用 `/data/real-agent-compute/deployment/` 中记录的上一套单位配置和受管数值。激活失败时恢复旧配置，进程突然退出时可用同一命令恢复保留的切换检查点。保留切换前的完整 release 目录直到新版本验收完成。源码、会话、SQLite、build 和回执目录跨发布保留。此入口针对可共用现有数据格式的版本，数据库不兼容变更需单独审查和制定回退方案。

## AGENTS.md 和 Skills

运行时公共指令来自 `agent/deploy/worker/Agent.md`，构建后为 Worker 中的 `/opt/real-agent/share/AGENTS.md`。公共 Skills 是 `agent/deploy/worker/skills/<名称>/SKILL.md` 及其普通附属文件，发布时安装到同一 RootFS 的 `/opt/real-agent/share/skills/`，归入版本校验清单。项目自身的指令继续从 `/workspace/AGENTS.md` 和 `/workspace/.opencode/skills/` 加载。

首个公共 Skill 用于 GitLab CI 日志诊断，接替现场的独立 OpenCode 指令覆盖。Worker 继续使用标准 `curl` 及当前站点 TLS 通道。切换和回退时公共指令、Skills 与 Agent 程序使用同一版本。
