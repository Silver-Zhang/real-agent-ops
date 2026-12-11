# GitLab Issue 和 MR 的 REAL Agent 面板

GitLab 负责页面、登录身份、讨论权限、原生 Markdown 渲染和项目附件。MR 右侧入口打开当前 MR 的讨论列表。打开一个讨论后，按时间显示当前账号可见的首评和全部回复，包括未提及 Agent 的普通回复。同一讨论可以有多轮 Agent 执行。Agent 主动公开的阶段性消息也会按时间显示在会话中。用户使用 MR 原生评论框回复，显式提及 Agent 后由现有评论 Webhook 接单。

同一讨论采用群聊布局。当前账号的头像和短消息靠右，其他成员与 Agent 靠左。长文、表格和图片使用完整正文宽度。

Server 29 的 Control 负责任务状态、暂停、恢复、停止和安全重试。面板按讨论读取留存的执行记录。每轮允许公开的执行阶段、失败类别、测试计数和模型配置都可展开查看。GitLab 确认回帖后，执行详情挂到对应回帖下。

每轮接收至多 24 条阶段性消息，已显示的消息随执行记录留存。执行节点的滚动历史独立保留最近 24 条。

排队中的轮次可以立即暂停。执行中请求暂停后，界面显示正在暂停，直到达到安全保存点。已经启动的 CLI 会先结束当前执行。Control 保存可投递结果并确认暂停。恢复后直接继续投递，沿用原任务和回执。尚未到达保存点就异常中断的任务进入待复核。

Issue 详情通过 GitLab 的 Work Item 页面打开同一个侧栏。切换 Issue 时重新绑定当前项目与编号。Issue 进度使用独立的服务端地址，展示当前账号可读的讨论及结构化阶段。

## 构建

在隔离环境检出 [发布底座配置](release/base.json) 锁定的官方源码提交，准备该版本要求的 Ruby、Node 和 GitLab 开发依赖，从 REAL Agent 仓库执行：

```sh
bash gitlab_integration/apply.sh --check /path/to/gitlab-source
bash gitlab_integration/apply.sh /path/to/gitlab-source
```

补丁改动 MR 路由、页面模板、共享 Vue 入口和原评论的打开讨论按钮。新增文件放在 `overlay/`。同一候选可以重复应用。更新 GitLab 或面板候选时，使用新建源码目录重新检查路由、挂载点和原生 Notes 服务。

在隔离 GitLab 源码目录运行上游测试与正式构建命令：

```sh
bundle exec rspec spec/requests/projects/merge_requests/real_agent_spec.rb spec/services/real_agent/progress_bridge_spec.rb
yarn jest spec/frontend/real_agent
RAILS_ENV=production NODE_ENV=production bundle exec rake gitlab:assets:compile
```

正式交付需把 Rails 源码和编译产物纳入同一 GitLab 构建，并在隔离实例按完整候选验收。现役容器中的单文件和前端资源无法用于回溯完整构建。部署与回退应选择完整的、同版本的 GitLab 构建。

## Server 74 手动触发发布

在最新通过的受保护 `main` 流水线中，确认 29 的 `deploy-production` 成功，再点击 `release-gitlab-web` 启动独立的 74 发布流水线。Runner #58 从固定的 GitLab 源码和同版 Omnibus 基础镜像构建，运行前端测试，在独立容器验收 Rails 路由和 MR 前端资源，再把同一份镜像传给 74。镜像、构建目录和依赖下载放在作业的临时目录，作业结束清理，中断遗留目录由下一次发布清理。

版本、源码提交及镜像清单和配置摘要统一维护在 `release/base.json`。改动版本配置、补丁、补丁检查脚本或覆盖文件的 MR 会运行 `gitlab-web-patch-check`，核对官方提交并检查补丁能否应用。前端编译和容器就绪检查仍在正式换版前执行。

首次开通需要站点管理员完成一次受限连接和预检：

1. 确认项目主分支只通过 MR 合入，Runner #58 只执行受保护且带匹配标签的作业。将新 SSH 别名 `real-gitlab-production` 写入 Runner 的 `~/.ssh/real-gitlab-web-deploy.conf`，固定 74 的主机密钥及独立的部署身份。使用非交互认证并禁用转发。
2. 在 74 上由管理员安装固定路径、root 所有的 `deploy.py`、同目录的 `base.json` 和站点 JSON。SSH 公钥强制进入接收入口。空命令从标准输入接收发布数据，`check` 验证现役和站点设置。两种命令经 `sudo -n` 调用，sudoers 固定完整路径和参数。发布账号不授予交互 Shell 或 Docker 套接字权限。
3. 站点 JSON 包含 `state_dir`、`project_dir`、`project`、`service`、`compose_files`、`readiness_url`、`web_url` 和 `health_timeout_seconds`。路径使用绝对路径。若就绪接口仅从容器内可访问，设置 `readiness_in_container` 为 `true`，并使用容器回环地址的 `/-/readiness?all=1`。发布状态放在 root 专用的持久化目录。管理员先用 `python3 -I -B <deploy.py> <site.json> check` 核对当前镜像、就绪检查与 Compose 定位。
4. 配置受保护的项目变量 `RA_GITLAB_WEB_DEPLOY=1`，环境范围设为 `*`。GitLab 用该变量在创建 `main` 流水线时提供手动入口。修改发布接收端时，由管理员更新 74 上的固定脚本，保持 CI 与接收端协议一致。
5. 在 Runner VM 的 `/var/cache/real-gitlab-web`（或 `RA_GITLAB_WEB_BASE_DIR`）预置经过校验的官方 `linux/amd64` 底座。管理员从 74 按 `base.json` 锁定的官方清单摘要导出镜像，核验清单、配置和层摘要后，保存为 `<清单摘要的十六进制部分>.tar`，旁边的 `.tar.sha256` 文件只写归档 SHA-256。两份文件由管理员管理，发布用户只读。每个作业校验归档、导入到独立 Podman 存储并核对镜像配置摘要，随后离线打包镜像。GitLab 源码、Node 和 Yarn 仍沿用现有来源。

74 在启动新镜像前校验归档摘要、镜像 ID、提交标识和官方基础镜像层。发布只替换现有 Compose 服务的镜像引用，沿用配置、日志和业务数据挂载。容器换版及回退各有一次重新启动，期间会短暂影响 Web 请求。新镜像通过容器健康检查和 GitLab 就绪检查后，登记它为现役，上一个版本为回退点。失败时恢复此前现役，已登记的回退点继续保留。进程被强制终止时，管理员可用同一命令加 `recover`，也可由下一次发布先恢复。

主机重启时，现有容器按原 Compose 服务的重启策略恢复。如果管理员以后从 Compose 重建服务，将 `state_dir/release.compose.json` 作为最后一个 Compose 文件加载，继续使用已登记的网页镜像。

成功后清理此流程管理的旧提交镜像，只保留现役和一个回退点。镜像仍共享官方基础层。清理范围只包含 `localhost/real-gitlab-web:<提交>` 和发布状态目录内的临时传输文件。若镜像在写入发布记录前已导入，可以执行 `recover` 清理多余镜像。升级 GitLab 时先按平台维护流程验收新官方版本并登记新基线，再同步仓库里的 `base.json` 到 74，给 Runner 预置新底座。

## 连接设置

GitLab Rails 进程读取两个环境变量：

- `REAL_AGENT_PROGRESS_URL` 是 29 侧专用 HTTPS 入口的 origin，如 `https://agent-progress.example.test:9443`。证书使用 Rails 信任的 CA。隔离环境也支持 `http://127.0.0.1:<端口>` 或 IPv6 回环。
- `REAL_AGENT_PROGRESS_KEY_FILE` 指向 Rails 可读的受限权限文件。内容是一把专用密钥，和 Server 29 Control 的 `RA_PROGRESS_KEY` 一致，使用 32–128 位 ASCII 字母数字。

将这两个变量和 `ENABLE_RSPACK=true` 合并到站点的 `gitlab_rails['env']`，让 Puma 选用定制前端的资源清单。Omnibus 运行服务时会清理镜像层的环境变量。密钥文件使用受限挂载，只让 Rails 运行身份读取。按现有 GitLab 变更流程应用环境设置。发布演练同时验证登录页实际引用 Rspack 运行时。 [GitLab Omnibus 环境变量](https://docs.gitlab.com/omnibus/settings/environment-variables/)

服务间 HTTPS 入口代理 `GET /progress/mr` 及 `POST /progress/mr/stop`、`POST /progress/mr/pause`、`POST /progress/mr/resume`、`POST /progress/mr/retry` 到 Control。把来源限制在 GitLab 一侧，并按 Control 的 `allowed_sources` 配置传输路径。浏览器访问 GitLab 同源路由，使用当前用户的登录会话。变量缺失时 MR 页面隐藏入口。

## 验收

在隔离 MR 里使用起单人、另一个项目成员和无权查看的用户。验证普通与行内讨论的列表、完整顺序、原生回复和跨 MR 隔离。加入长 Markdown、表格、图片和普通附件，检查当前用户的读写权限。原样发送普通回复，再从 MR 原评论框发送含显式提及的追问，核对接单与重复 Webhook。

核对展开每一轮的事件与回执，刷新后仍能定位原轮次。用超过一页的轮次验证最早留存的执行过程。分别验证有权用户暂停、恢复、停止和重试以及越权拒绝。暂停达到可恢复位置后继续同一轮。失败时核对面板公开原因和 Control 的重试判定，并确认已登记的回执和外部写入在续跑后仍只有一份。
