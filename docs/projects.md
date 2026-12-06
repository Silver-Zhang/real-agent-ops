# 项目接入与配置

个人项目支持由项目负责人在 GitLab 网页自行开通。群组项目和需要指定 MR 范围的项目沿用管理员接入。

## 自助开通个人项目

打开个人项目的 **管理 → 成员 → 邀请成员**，将 `@real-agent` 直接邀请为 **Developer**。启用自助接入的站点每五分钟检查一次邀请，复用或创建评论 Webhook，并在 Control 空闲时批量登记。开通后，项目中 Developer 及以上成员可在任意 MR 评论里手动 `@real-agent`。跨 fork 的工作区授权按项目设置。

### 站点首次启用

1. 在站点 `<config_dir>/credentials/gitlab-enrollment-token` 准备独立的 GitLab 管理凭据。文件由 root 持有，权限为 `0600`。凭据要能读取和创建参与项目的 Webhook，包括私有仓库。发现项目、核对直接成员资格和读源码使用 Control 的 Agent 身份。
2. 从现役发布运行只读预览，确认当前直接邀请、站点项目限制和计划使用的 Webhook。首次预览会列出符合条件的历史邀请，启用前确认这批项目的范围。

   ```bash
   release=$(systemctl show real-agent-control.service -p WorkingDirectory --value)
   sudo python3 -I -B "$release/tools/onboard_projects.py" --discover --dry-run
   ```

3. 安装现役发布中的两个 unit，启用定时接入。unit 每次读取当前发布目录，后续升级沿用同一个定时器。

   ```bash
   sudo install -m 0644 "$release/units/real-agent-enrollment.service" \
     "$release/units/real-agent-enrollment.timer" /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now real-agent-enrollment.timer
   ```

4. 用一个新邀请的个人项目验收真实 MR 评论。用 `journalctl -u real-agent-enrollment.service` 查看接入结果。Control 忙时下一轮重试。若切换到早于自助接入的版本，定时器会跳过接入。已完成项目的撤回见[撤回项目接入](#撤回项目接入)。

## 管理员接入

1. 确认项目完整路径、要开放的 MR，以及同项目和跨 fork 的范围。确认机器人可读取该项目、核对成员权限并在原讨论回复。
2. 对需要开放**全部 MR**、允许 **Developer 及以上成员**发起任务的项目，可在 Agent 主机执行下面的接入预览。用实际项目首页地址替换示例。程序从站点 `deployment.toml` 读取 Webhook 地址，并提示从终端无回显输入具备权限的 GitLab API 凭据。

   ```bash
   release=$(systemctl show real-agent-control.service -p WorkingDirectory --value)
   gitlab=$(python3 "$release/real_agent/site_settings.py" "$release/deployment.toml" get GITLAB_URL)
   project_url="$gitlab/namespace/project"
   sudo python3 -B "$release/tools/onboard_projects.py" --dry-run "$project_url"
   ```

3. 核对预览中的项目 ID、机器人角色、评论 Hook 和源码配置。确认开放全部 MR 后，等待队列、正在执行的任务和正在发送的回复处理完毕，再将 `--dry-run` 改为 `--apply`。工具可能修改机器人权限、Webhook、项目目录和 `worker.json`。配置变化时会短暂重启 Control，旧回复的核对记录继续保留。
4. 在获准的 MR 用符合条件的账号发一条评论，确认原讨论只收到一次回复。对限制接入的项目，再核对未获准的 MR 或用户未入队。操作失败时，检查已经生效的机器人权限和 Webhook，再重新预览。工具可以复用已创建的角色和 Webhook。

仅开放指定 MR、需要单独指定跨 fork 权限或已有组级 Note Hook 时，先检查当前配置，按项目授权范围处理。批量工具会移除传入项目原有的 `merge_requests` 限制。已配置 `control.allowed_projects` 的站点须同时核对该列表。项目权限由目标项目判定，跨 fork 读取还需该项目显式授权。 [接入工具](../agent/tools/onboard_projects.py)

## 只开放指定 MR

1. 在 `worker.json` 的 `projects` 中按数字项目 ID 登记项目，将 `path` 设为项目完整路径、`remote` 设为该项目的 HTTPS 克隆地址。根据获准范围设置 `allow_developer_members` 和 `merge_requests`。若只开放 MR !12，使用 `"merge_requests": [12]`。
2. 在 Agent 主机的管理终端运行受信发布中的 `prepare.sh project`，准备该项目目录和穿越权限。用实际数字项目 ID 替换示例。

   ```bash
   release=$(systemctl show real-agent-control.service -p WorkingDirectory --value)
   sudo "$release/tools/prepare.sh" project 12345 --traversal-acl
   ```

3. 核对项目或组的 Note Hook 指向现场配置的 `/webhook/gitlab` 入口。待现有任务和回复处理完成后，在维护窗口运行 `sudo systemctl restart real-agent-control.service` 读取新配置。用一条允许的 MR 评论测试回复，再用一条范围外的测试评论确认它没有入队。

## 配置位置

| 配置 | 位置 |
| --- | --- |
| Webhook 来源、GitLab 地址、任务尝试次数 | `deployment.toml` 的 `gitlab` 和 `control` |
| 项目、MR 范围、计算镜像、依赖来源 | `<config_dir>/worker.json` 的 `projects` 条目 |
| 默认后端、模型、Worker 并发 | `deployment.toml` 的 `agent`、`resources.worker_policy` |
| 站点上的容器上限、时限与服务覆盖 | [站点模板与现场 unit](../agent/deploy/README.md) |
| 令牌、Webhook 密钥、模型凭据 | Agent 主机受限配置，示例文件只作字段参考 |

只改这次要接入的项目条目。角色授权用 `allow_developer_members`，指定 MR 用 `merge_requests` 的 IID 数组，跨 fork 用 `allow_forks`。个人项目由项目所有者确认。组级和项目级 Hook 同时存在时，逐项核对指向该入口的 Note Hook。

申请 Git 子模块或额外软件源时，登记核准的仓库、镜像及版本，用小型构建核对下载、挂载和复用。调整资源或时限前先读回实际配置，再用新任务核对生效结果。 [资源与时限](configuration-reference.md) · [Agent 运行配置与工具](agent-configuration.md)

## 撤回项目接入

通知项目成员暂停发起新任务，等待已有任务和回复完成。恢复此次接入涉及的项目登记、Webhook 和机器人权限，并检查组级 Webhook 是否仍覆盖该项目。以测试评论确认已停止入队，保留历史任务、工作区和回执。
