# 部署与回退

在 Agent 部署主机使用已审查的完整提交安装或升级 Agent。首次安装需先准备账号、配置和 Worker 底座。升级现有服务可从发布包开始。 [准备发布包](#准备发布包)

## 版本标识

以 Git 的完整提交号标识 REAL Agent 版本。同一个提交写入 CI 产物的 `RELEASE_COMMIT`、宿主发布目录名和运行中的配置报告。功能分支提交、合并后 `main` 的提交、Server 29 现役提交分别核对。Agent 回帖中的 MR 基线提交标识该轮使用的业务源码。

MR 任务面板需要同时具备 Control 端桥接功能和锁定版本的 GitLab 原生页面集成。Server 29 继续沿用 Agent 发布流程。GitLab 页面集成作为单独的 GitLab 构建，在隔离实例验证后部署。 [GitLab 面板构建与回退](../gitlab_integration/README.md)

从 Agent 主机读取运行版本和已安装的后端。

```bash
release=$(systemctl show real-agent-control.service -p WorkingDirectory --value)
sudo python3 -B "$release/tools/show_config.py"
```

报告中的 `release_commit` 是当前 Control 发布提交，`backends` 显示 CLI 的锁定版本与摘要。旧版可通过 `cat "$release/RELEASE_COMMIT"` 核对发布提交。CLI 升级更改对应锁文件，以同一候选归档验收和切换。站点配置一并随发布生成快照，准备好模型配置和凭据后再首次暂存该提交。 [后端版本锁与配置](agent-configuration.md#升级-cli-和增加后端)

### Server 29 模型配置

使用 [Server 29 模型配置](../agent/deploy/sites/server29/agent.toml) 管理默认 CLI、供应商、可选模型、默认强度和判断模型。按现有 MR 流程发布。Server 29 上的 `/etc/real-agent-platform/deployment.toml` 继续提供账号、目录、网络和资源设置，其旧 `[agent]` 供旧发布和旧版工具兼容。受管发布以归档中的整段 `[agent]` 为准。其他站点没有对应配置文件时，沿用各自的宿主配置。

预检使用目标归档的模型配置，核对宿主 `credentials/` 中的文件及权限。部署把站点模型配置原样装入发布目录，校验内容与归档一致，输出 SHA-256。运行中的 Control 从同一版本读取它。回退会恢复所选发布的配置，保留现役和回退版引用的凭据文件。启用这套流程前，从候选归档同步宿主的 `real-agent-deploy` 和 `site_settings.py`，然后走现有预检。[宿主工具与预览](#预览变更)

核对 Server 29 实际安装的文件摘要。

```bash
release=$(systemctl show real-agent-control.service -p WorkingDirectory --value)
sha256sum "$release/deploy/sites/server29/agent.toml"
```

## Server 29 自动发布

项目的 `main` 仅通过 MR 更新，并要求流水线成功。默认分支的受保护 Runner 通过回归和演练后，把同一流水线的 `release-archive` 交给 `deploy-production`。部署作业和 CI VM 上的测试串行执行。

管理员把 `agent/tools/deploy_from_ci.py` 安装为宿主的 `/usr/local/sbin/real-agent-ci-deploy`，由 root 管理。Runner 的发布账号使用独立 SSH 密钥和已核验的宿主公钥，在 `~/.ssh/real-agent-deploy.conf` 中配置 `real-agent-production`。管理员在宿主为该密钥设置固定命令和 `restrict`，并只允许专用账号用 `sudo` 运行这条固定命令。固定参数依次为项目的 HTTPS Git 地址、已校验的 Worker 底座和独立存放的 OpenCode 二进制。

首次验收从发布账号发送 `plan`、完整提交号、归档 SHA-256、空行，再追加 `agent.tar` 原始内容。预检只读取现役状态，允许正式部署按锁下载的 CLI 尚未安装。正式作业以 `apply` 和短期 CI 作业令牌替换动作与空行。宿主使用令牌从 GitLab 核对当前 `main` 和归档内容，执行原有预检和切换。宿主有在途任务时限时等待。切换失败的恢复、健康和回执检查沿用部署工具。

宿主部署工具或固定底座有变更时，管理员在合并前从已审查的候选核对并更新这些输入，保留能启动当前版本的配置。如果发布作业因宿主工具不一致而停止，更新输入后核对 `main`，再重试对应提交的流水线。发布链接和运行版本可在 GitLab 的 production 环境记录中核对。

切换通过健康和回执检查、登记回退点后，部署工具在同一把锁内清理旧发布。日常保留现役和登记回退版本。仍被进程、挂载、Runtime 或部署输入使用的版本继续保留。引用无法核对时，本次清理跳过，已切换版本继续服务。 [预览或重试清理](operations.md#历史发布清理)

## 定期检查 CLI 版本

在项目的「构建 → 流水线计划」中为受保护的默认分支添加每周一次的计划。该计划由受保护 Runner 执行版本检查。有更新时，同一 CLI 和版本只创建一个 MR。关闭该 MR 可跳过这个版本，等后续版本发布。

为 `cli-updates` 环境配置受保护、遮蔽的 `RA_CLI_UPDATE_TOKEN`。使用本项目 Developer 角色、`api` 范围的项目访问令牌，供检查作业创建分支提交和 MR。维护者按项目规则合并。计划所有者需有目标保护分支的合并权限。 [GitLab 定时流水线](https://docs.gitlab.com/ci/pipelines/schedules/) · [项目访问令牌](https://docs.gitlab.com/user/project/settings/project_access_tokens/)

检查作业从官方 npm 注册表读取 OpenCode 和 Claude Code 的 `latest`，只接受正式版本号和高于当前锁的版本。它核对发布件完整性，提取 Linux x64 的单个可执行文件并计算 SHA-256。有更新才走正常 MR 回归和演练。正式发布时，宿主在验证当前 `main` 和归档后，按同一锁文件把二进制准备到 root 管理的 `<release_home>/cli-cache`，再安装到新发布目录。既有发布保留自己的可执行文件，回退时可以直接使用。

启用前可从受保护 Runner 环境运行一次只读检查。它访问上游，输出版本差异并在指定缓存里准备候选。

```bash
python3 -B agent/tools/update_cli.py --dry-run --cache /path/to/cli-cache
```

## 首次安装

1. 按站点 `deployment.toml` 核对 Control、Worker、Runtime 的用户、组及 UID/GID，并检查 RPC、Workspace 组。Runtime 账号应能使用自己的 Rootless Docker。已有数据或旧服务的主机先识别这些数据的所有者和消费者。 [账户、服务和路径](architecture.md)
2. 部署工具默认从 `/etc/real-agent-platform/deployment.toml` 引导，使用自定义位置时请为部署命令显式指定 `RA_SITE_PROFILE`。该文件及其父目录由 root 管理。在站点配置的 `paths.config_dir` 中（`root:<Control 组> 0750`），按模板创建 `control.env`（`root:root 0600`）和 `worker.json`（`root:<Control 组> 0640`）。备妥现场的 GitLab、模型、Webhook 和 TLS 所需材料。已有部署升级时，将 GitLab 地址、Bot 用户名、来源限制、监听和路径迁入站点配置。旧 `worker.json` 中的 `root`、`worker` 字段可在核对与站点配置一致后删去。首次联调可将 `control.dry_run` 设为 `true`。正式接单前核对模型地址、模型名、授权项目和回复模式。 [站点部署配置](../deployment.toml) · [Control 模板](../agent/deploy/control/control.env.example) · [Worker 模板](../agent/deploy/worker/worker.example.json)
3. 构建并校验 Ubuntu 24.04 Worker 底座和固定 OpenCode 二进制。从同一提交将 `agent/tools/deploy_agent.py` 安装为 `/usr/local/sbin/real-agent-deploy`，将 `agent/real_agent/site_settings.py` 安装为同目录的 `site_settings.py`，两个文件均由 root 管理。已有主机同样需要准备部署配置，再用预览确认脚本能识别现役发布。 [构建 Worker 底座](build-worker-rootfs.md) · [部署工具](../agent/tools/deploy_agent.py)
4. 按下节准备归档，执行预览和切换。服务通过验收后，再接入获准项目。 [项目接入](projects.md)

原先使用 JSON 或环境变量的主机，先将实际授权范围、模拟模式、模型端点和限额逐项核对到 TOML。历史授权列表与新配置同时存在且不一致时，Control 会拒绝启动。升级前按 `agent.opencode.credential` 在 `<paths.config_dir>/credentials/` 备好模型密钥。保留原版本所需的认证材料供回退。旧 `provider_max_calls = 0` 可直接升级，使用过非零次数上限的站点需先确认取消该上限并移除该项。[模型与密钥](agent-configuration.md#管理模型与密钥)

部署预览会核对已配置后端的模型凭据，并检查 Claude Code 二进制路径。启用 GitLab MCP 时，还会检查站点专用的细粒度令牌，并列出发布包中的回帖 socket 和服务。验收选用已知项目中的一条流水线，确认 Agent 通过官方 MCP 读到 GitLab 返回的状态。 [GitLab MCP 配置](agent-configuration.md#mcp)

## 准备发布包

如果 GitLab 已经生成发布包，先核对项目、流水线和完整提交号，再下载 `agent.tar`、`RELEASE_COMMIT` 和 `SHA256SUMS`。在可信工作站从同一提交生成归档，核对其 SHA-256 与下载包一致。隔离演练也可直接使用该归档。在仓库根目录执行，先将 `APPROVED_SHA` 换成完整提交号。

```bash
set -eu
commit=APPROVED_SHA
test "$(git rev-parse --verify "$commit^{commit}")" = "$commit"
bundle=$(mktemp -d)
git archive --format=tar --output="$bundle/agent.tar" "$commit" \
  deployment.toml agent/real_agent agent/tools agent/deploy
printf '%s\n' "$commit" > "$bundle/RELEASE_COMMIT"
(cd "$bundle" && sha256sum agent.tar > SHA256SUMS)
printf '%s\n' "$bundle"
```

正式部署时，把确认过的归档、清单和发布标记放到 Agent 部署主机上 root 管理的接收目录。在执行预览前，检查接收目录和底座的所有者。

## 预览变更

在 Agent 部署主机的同一个管理终端执行下面的命令。将 `APPROVED_SHA` 换成已审查的完整提交号。将 `base` 和 `opencode` 改为实际的底座及已校验的 CLI 路径。部署工具从 `deployment.toml` 读取目标主机、站点、目录和健康检查地址。维护第二套环境时，在每次 `sudo` 调用中显式传入同一份配置，例如 `sudo RA_SITE_PROFILE=/etc/lab-agent/deployment.toml real-agent-deploy plan …`。查询下方 `RELEASE_HOME` 时，将空字符串换成该文件的绝对路径。

```bash
approved_sha=APPROVED_SHA
release_home=$(sudo python3 -I /usr/local/sbin/site_settings.py "" get RELEASE_HOME)
input="$release_home/incoming/$approved_sha"
base="$release_home/build-inputs/noble-rootfs"
opencode=/absolute/path/to/verified-opencode
sha=$(sudo cat "$input/RELEASE_COMMIT")
digest=$(sudo awk '$2 == "agent.tar" { print $1 }' "$input/SHA256SUMS")
test "$sha" = "$approved_sha" &&
  cmp <(sudo tar -xOf "$input/agent.tar" agent/tools/deploy_agent.py) <(sudo cat /usr/local/sbin/real-agent-deploy) &&
  cmp <(sudo tar -xOf "$input/agent.tar" agent/real_agent/site_settings.py) <(sudo cat /usr/local/sbin/site_settings.py) &&
  sudo real-agent-deploy plan "$input/agent.tar" "$digest" "$sha" "$base" "$opencode"
```

若 `cmp` 发现宿主工具与候选归档不同，先更新两个管理工具，再重新预览。 `plan` 应显示当前版本、目标版本和受管文件路径。将这些路径与现场 drop-in 和配置核对后再批准切换。当前工具在 `apply` 阶段才构建、校验 Worker RootFS 并验证 unit。正式目录形如 `<release_home>/releases/RELEASE_COMMIT/worker-root`，其中 `RELEASE_COMMIT` 由完整提交号替换。

从 `0599cab` 首次升级时，旧 Runtime 的 `90-rmc-validation-time.conf` 和 `95-validation-compute.conf` 都重设了启动命令。部署工具按文件名和 SHA-256 比对已知覆盖配置，一起保存并移走两份文件，回退时按原路径、内容、所有者和权限恢复。遇到未识别的现场修改，先对照旧服务的实际启动参数与目标站点配置，保留现场文件。目标版本的资源配置在 `deployment.toml` 中。

五份摘要均按旧版运行主机核对。Runtime 的 `95` 还引用 `/etc/real-agent-runtime-storage.json`。首次切换前，将旧策略的各项预算与 `resources.storage` 比对，并保留该 JSON 供回退。 [旧版文件校验清单](../agent/deploy/migrations/0599cab90f50ed83120a95a386cf18e685974bdd.json)

## 从 fe9e6621 升级

使用候选包中的 `deploy_agent.py` 及对应的 `site_settings.py` 安装运维入口。切换前确认旧项目缓存和 Worker 主目录在同一文件系统。升级工具在服务停止后将任务目录里的 `repos` 原地移动到 `<worker_home>/cache/repos`，保留原有对象及基线引用。Worker 主目录由 root 持有，sticky bit 和命名 ACL 保留账号访问权并保护缓存。原始 ACL 保存在部署目录中。回退会移回同一份缓存并还原 ACL。

停止接单后，工具用 SQLite 在线备份接口保存一致的数据库副本。正常回退继续使用当前任务库，保留候选版本已经发出的回复。候选服务启动失败时，检查恢复后的版本、未提交文件、构建和原讨论回执，再决定是否恢复接单。

## 切换

维护开始前通知项目成员暂停发起任务。保持 Control 运行，等待已有任务及回复处理完成。记录当前提交和拟修改的配置。确认 Worker、计算租约和清理进程均已结束后，沿用上节参数执行。

```bash
sudo real-agent-deploy apply "$input/agent.tar" "$digest" "$sha" "$base" "$opencode"
```

若工具报告任务或租约未结束，定位占用的任务，等待处理完成后再执行。文件校验失败时，重新检查发布包和底座。切换涉及 systemd 服务、站点文件和 `worker.json` 的受管字段。每个暂存发布绑定当时的站点配置。如果同一提交已经按另一份配置暂存，部署会拒绝复用该目录。项目登记与已有任务、工作区和回执需要跨版本继续使用。数据格式有变化时，先验证目标与回退版本能读取现场数据。

分项目验收时，可在切换前用候选管理工具执行 `sudo real-agent-deploy dispatch <项目ID>`。新版只领取该项目的任务，其他评论照常入队。`dispatch pause` 暂停领取，已开始的任务继续运行，`dispatch all` 恢复正常调度。这个临时选择位于站点配置目录的 `dispatch-project`，只允许管理员更改。`fe9e6621` 不识别此选择。首次切换与回退到该版本时应安排接单空档，核对 GitLab 投递记录，并按原评论 ID 补投遗漏事件。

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
- 启用 Issue 派单时，在专用测试项目核对 quick action、原讨论回帖和权限隔离。 [Issue 第一阶段验收清单](issue-phase1-acceptance.md#真实-gitlab-测试项目验收)
- 验收 MCP 时，让 Agent 查询已知流水线，从任务的 `agent.stdout.log` 核对 `gitlab_get_pipeline` 和返回状态。在 `real-agent-worker-reply@*.service` 的日志核对 `save_note` 返回的回复 ID，确认它与任务回执和原讨论一致。发布站点需允许不同 MR 并行时，核对 `resources.worker_policy.max_workers` 至少为 2。
- 验收 MCP 写入时，在获准的测试项目用自然语言 [指定操作和目标](agent-configuration.md#mcp)。核对 Worker 的工具结果、GitLab 目标对象和讨论中的任务回执。重送同一个 Webhook 事件后，检查对象和回帖均只有一份。
- 记录切换前后版本、验证用的 MR 和回复 ID。确认历史回执可查后恢复日常接单。

## 回退

通知项目成员暂停发起任务。等待 Worker 和计算任务结束，并在 GitLab 原讨论核对尚无回执的回复。如果工具已记录上一版或保留了中断检查点，在 Agent 部署主机执行下面的命令。

```bash
sudo real-agent-deploy rollback
```

正常回退读取 `<release_home>/deployment/previous/`。切换中断时优先使用 `pending/`。单独核对恢复到的提交，再按同一验收流程查服务和新评论。过程中继续使用当前任务库、回复回执、工作区和 build。已交付的 `results/` 独立保留。有结果正在保存时，先完成重试再切换。

项目已选用 Claude Code 时，回退前核对目标发布支持的 Worker 后端。如果目标旧版只支持 OpenCode，工具会在停止服务前给出目标提交和需要处理的项目。把提示项目在 `worker.json` 中的 `backend` 恢复为目标版本支持的值，再重试回退。保留其他项目登记，回退后按恢复到的提交检查服务和任务回执。

若回退点已清理，先在隔离环境验证候选旧版能读取当前数据库与证据，再按完整发布流程恢复兼容版本。旧 SQLite 副本可能缺少新增回执，直接覆盖会造成状态回退或重复回复。
