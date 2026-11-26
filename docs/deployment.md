# 部署与回退

在 Server 29 使用已审查的完整提交安装或升级 Agent。首次安装需先准备账号、配置和 Worker 底座。升级现有服务可从发布包开始。 [准备发布包](#准备发布包)

## 首次安装

1. 在 Server 29 核对 `real-agent-control`（997:983）、`real-agent-worker`（993:979）、`real-agent-runtime`（994:981）及 RPC、Workspace 组。Runtime 账号应能使用自己的 Rootless Docker。已有数据或旧服务的主机先识别这些数据的所有者和消费者。 [账户、服务和路径](architecture.md)
2. 准备 `/etc/real-agent-platform`，权限为 `root:real-agent-control 0750`。将经审查的站点部署配置安装为 `/etc/real-agent-platform/deployment.json`，由 root 管理。按模板创建 `control.env`（`root:root 0600`）和 `worker.json`（`root:real-agent-control 0640`）。备妥现场的 GitLab、模型、Webhook 和 TLS 所需材料。正式接单前核对 `RA_DRY_RUN=false`。 [站点部署配置](../agent/deploy/control/sites/README.md) · [Control 模板](../agent/deploy/control/control.env.example) · [Worker 模板](../agent/deploy/worker/worker.example.json)
3. 构建并校验 Ubuntu 24.04 Worker 底座和固定 OpenCode 二进制。从审查过的提交把 `deploy_agent.py` 安装为 root 管理的 `/usr/local/sbin/real-agent-deploy`。已有主机同样需要准备部署配置，再用预览确认脚本能识别现役发布。 [构建 Worker 底座](build-worker-rootfs.md) · [部署工具](../agent/tools/deploy_agent.py)
4. 按下节准备归档，执行预览和切换。服务通过验收后，再接入获准项目。 [项目接入](projects.md)

## 准备发布包

如果 GitLab 已经生成发布包，先核对项目、流水线和完整提交号，再下载 `agent.tar`、`RELEASE_COMMIT` 和 `SHA256SUMS`。隔离演练也可从提交生成相同结构的归档。在工作站的仓库根目录执行，先将 `APPROVED_SHA` 换成完整提交号。

```bash
set -eu
commit=APPROVED_SHA
test "$(git rev-parse --verify "$commit^{commit}")" = "$commit"
bundle=$(mktemp -d)
git archive --format=tar --output="$bundle/agent.tar" "$commit" \
  agent/real_agent agent/tools agent/deploy
printf '%s\n' "$commit" > "$bundle/RELEASE_COMMIT"
(cd "$bundle" && sha256sum agent.tar > SHA256SUMS)
printf '%s\n' "$bundle"
```

正式部署时，把确认过的归档、清单和发布标记放到 Server 29 上 root 管理的接收目录。在执行预览前，检查接收目录和底座的所有者。

## 预览变更

在 Server 29 的同一个管理终端执行下面的命令。将 `APPROVED_SHA` 换成已审查的完整提交号。将 `base` 和 `opencode` 改为实际的底座及已校验的 CLI 路径。部署工具从 `deployment.json` 读取目标主机、站点和健康检查地址。

```bash
approved_sha=APPROVED_SHA
input="/data/real-agent-compute/incoming/$approved_sha"
base=/data/real-agent-compute/build-inputs/noble-rootfs
opencode=/absolute/path/to/verified-opencode
sha=$(sudo cat "$input/RELEASE_COMMIT")
digest=$(sudo awk '$2 == "agent.tar" { print $1 }' "$input/SHA256SUMS")
test "$sha" = "$approved_sha" &&
  sudo real-agent-deploy plan "$input/agent.tar" "$digest" "$sha" "$base" "$opencode"
```

`plan` 应显示当前版本、目标版本和受管文件路径。将这些路径与现场 drop-in 和配置核对后再批准切换。当前工具在 `apply` 阶段才构建、校验 Worker RootFS 并验证 unit。正式目录形如 `/data/real-agent-compute/releases/RELEASE_COMMIT/worker-root`，其中 `RELEASE_COMMIT` 由完整提交号替换。

## 切换

维护开始前通知项目成员暂停发起任务。保持 Control 运行，等待已有任务及回复处理完成。记录当前提交和拟修改的配置。确认 Worker、计算租约和清理进程均已结束后，沿用上节参数执行。

```bash
sudo real-agent-deploy apply "$input/agent.tar" "$digest" "$sha" "$base" "$opencode"
```

若工具报告任务或租约未结束，定位占用的任务，等待处理完成后再执行。文件校验失败时，重新检查发布包和底座。切换涉及 systemd 服务、站点文件和 `worker.json` 的受管字段。项目登记与已有任务、工作区和回执需要跨版本继续使用。数据格式有变化时，先验证目标与回退版本能读取现场数据。

## 验收

先从实际运行的服务取发布路径，再检查标记和文件摘要。

```bash
control=$(systemctl show real-agent-control.service -p WorkingDirectory --value)
runtime=$(systemctl show real-agent-runtime.service -p WorkingDirectory --value)
test -n "$control" && test "$control" = "$runtime" &&
  (cd "$control" && test "$(cat RELEASE_COMMIT)" = "$sha" && sudo sha256sum -c --quiet SHA256SUMS)
```

- 核对基础服务和健康接口。运行任务时，确认该 Worker 的 `RootDirectory` 指向同一发布下的 `worker-root`。 [服务检查](operations.md#检查服务状态)
- 在获准的 MR 发一条新评论，确认入队、执行、回复 ID 与原讨论一致。按变更范围验证 Job 日志读取、同一讨论追问和构建。需要检查去重时，重送同一事件，核对回执未增加。
- 记录切换前后版本、验证用的 MR 和回复 ID。确认历史回执可查后恢复日常接单。

## 回退

通知项目成员暂停发起任务。等待 Worker 和计算任务结束，并在 GitLab 原讨论核对尚无回执的回复。如果工具已记录上一版或保留了中断检查点，在 Server 29 执行下面的命令。

```bash
sudo real-agent-deploy rollback
```

正常回退读取 `/data/real-agent-compute/deployment/previous/`。切换中断时优先使用 `pending/`。单独核对恢复到的提交，再按同一验收流程查服务和新评论。过程中继续使用当前任务库、回复回执、工作区和 build。

若回退点已清理，先在隔离环境验证候选旧版能读取当前数据库与证据，再按完整发布流程恢复兼容版本。旧 SQLite 副本可能缺少新增回执，直接覆盖会造成状态回退或重复回复。
