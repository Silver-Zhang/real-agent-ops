# 日常运维

以原评论链接和发送时间为起点，按评论 ID 核对 GitLab 投递、Agent 任务和回复。

## 排查一条评论没有回复

1. **检查投递。** 在项目或组的 Webhook 中找到对应的 Note Hook，查看状态码和响应正文。`ignored` 表示事件未入队，按 `reason` 检查项目、MR 或发起人权限。投递失败时先检查 Agent 主机的服务状态。 [服务检查](#检查服务状态)
2. **查询任务。** 响应为 `queued` 或 `duplicate` 时，在 Agent 主机执行下方查询。用原评论链接中 `#note_<ID>` 的数字替换示例 ID。
3. **核对回复。** 根据 `reply_note_id` 在原讨论定位回帖。字段为空时，按任务状态检查执行日志或发送记录。

```bash
note_id=12345
release=$(systemctl show real-agent-control.service -p WorkingDirectory --value)
state=$(python3 "$release/real_agent/site_settings.py" "$release/deployment.toml" get CONTROL_STATE)
sudo python3 -I -B - "$note_id" "$state" <<'PY'
import sqlite3
import sys
from contextlib import closing

from pathlib import Path

uri = (Path(sys.argv[2]) / "database/agent.sqlite3").as_uri() + "?mode=ro"
with closing(sqlite3.connect(uri, uri=True)) as db:
    row = db.execute(
        """SELECT note_id, project_path, noteable_iid, state, attempts,
                  reply_note_id, send_target IS NOT NULL, updated_at
           FROM tasks WHERE note_id = ?""",
        (int(sys.argv[1]),),
    ).fetchone()

if row is None:
    print("No matching task")
else:
    print("note_id, project, MR, state, attempts, reply_note_id, has_send_target, updated_at")
    print(*row, sep=" | ")
PY
```

| 任务状态 | 检查步骤 |
| --- | --- |
| 没有任务 | 查看原始 Webhook 响应，核对接入范围和原评论 ID |
| `queued` | 看 Control 队列和服务日志，核对该 MR 是否还有前一任务占用工作区 |
| `running` | 看该任务的 Worker 日志和执行阶段，涉及编译时再查 Runtime |
| `sending`，或有发送目标且无回执 | 在原讨论查本任务标记，确认 GitLab 是否已收到回复，再判断如何处理 |
| `needs_review`、`failed` | 保留日志、证据和工作区，先定位具体失败阶段，再决定如何恢复 |
| `replied`、`simulated` | 前者查回复 ID，后者查现场是否启用了 dry-run |

旧任务的复核记录用于排查。回复缺回执时，服务按原评论核对投递，同一 MR 的新任务可以继续接单。启动前仍会核对工作区占用和源码来源。如果旧检出缺少核验记录，只有确认源码、暂存区和本地提交与 GitLab 当前版本相符后，才会复用检出并开始新会话。

GitLab 会检查回帖原文的行首斜线。命中检查的正文会以 Markdown 引用块发送，里面的命令可照常复制。MCP 回帖失败时，查看 `real-agent-worker-reply@*.service` 的日志。GitLab 明确以快捷操作拒绝回帖时，任务保留正文和待复核记录，结束该次发送。结果未知的回帖继续按原讨论核对回执。

## 检查服务状态

在 Agent 主机执行。三个基础单元应显示 `active`，健康接口应返回 HTTP 200 和 `"status":"ok"`。Worker 实例随任务启动，队列空闲时可以没有活动实例。

```bash
systemctl is-active real-agent-control.service real-agent-runtime.service real-agent-worker-launch.socket
release=$(systemctl show real-agent-control.service -p WorkingDirectory --value)
health_url=$(python3 "$release/real_agent/site_settings.py" "$release/deployment.toml" get HEALTH_URL)
curl --fail --silent --show-error --max-time 5 "$health_url"
sudo journalctl -u real-agent-control.service -u real-agent-runtime.service --since '30 minutes ago' --no-pager
```

健康接口能确认 Control 响应和队列计数。Control 的应用日志在 `<control_home>/state/logs/service.log`。验收实际回复时，在批准的测试 MR 发一条新评论并查原讨论。[发布验收](deployment.md#验收)

## 查询任务日志

任务目录是 `<control_home>/state/tasks/jobs/note-<ID>/`。查看 `agent.stderr.log` 中的错误，再用 `state.json` 核对执行阶段与发布版本。模型输出见 `agent.stdout.log`。共享日志时仅摘录相关的脱敏内容。

| 问题 | 检查位置 |
| --- | --- |
| 源码基线或工作区冲突 | 任务的基线提交、证据和恢复引用，核对当前 MR 的源提交 |
| Docker、镜像和构建失败 | Runtime 的日志和该 MR 的 `logs/`，再按项目检查 `ra-compute info` |
| 调用超时或容量不足 | 看最先报错的组件，再核对它的实际配置。 [配置参考](configuration-reference.md) |
| 收到回复但没找到提交 | 对照回复、GitLab 源分支和任务中的 `PUBLICATION-REVIEW.json` |

## 清理与恢复

磁盘空间不足时，分别检查构建目录、缓存和任务日志的占用。清理前与项目负责人核对使用情况。MR 打开期间保留未发送回复和未提交改动。

重启、切换发布或回退前，排空 Worker 和 Runtime 租约，并核对待发送回复。继续使用当前任务库和回执。 [部署与回退](deployment.md)

### MR 与发布的留存

GitLab 确认 MR 合并或关闭后，Agent 取消在途任务，确认执行进程停止后自动清理本机检出、OpenCode 会话、执行日志和 `build/`。本机未提交的改动和未推送的提交也随检出删除。历史任务的待复核状态留在任务库，未确认的回复停止重送。Control 保留评论 ID、已确认的回复 ID、发布回执和已交付结果的路径。GitLab 讨论里的提问和回复可继续查阅。日常定时任务补查遗漏事件。

已结束的 MR 可以继续接受新评论，Agent 直接通过 GitLab 工具回答。定期巡检跳过有排队、运行或正在发送回复的 MR，下次巡检再回收临时材料。

启用 `real-agent-retention.timer` 后，systemd 按站点的 `control.retention_calendar` 运行巡检。上线前用不带项目参数的 `--dry-run` 核对全站范围。

手动触发同一次全站巡检可执行 `sudo systemctl start real-agent-retention.service`。执行结果写入 `journalctl -u real-agent-retention.service`。

需要长期保留的文件，由 Agent 在计算结束时一次选齐，例如 `ra-compute keep run/tally.csv report.pdf`。管理员可在 `<runtime_home>/results/<项目>/mr-<iid>/note-<评论 ID>/` 按文件名取回。整个批次写完后才对外可见，重复保存同一批次会返回原路径。该目录由 Runtime 账号管理，独立于 MR 清理和构建缓存回收。大文件保存时需为原件和交付副本同时预留空间。

以下命令在当前发布目录以 Control 账号运行，使用该站点的 `RA_SITE_PROFILE`。将项目和 MR 编号换成实际值。

```bash
python3 -m real_agent.retention --dry-run --project 98 --mr 889
python3 -m real_agent.retention --retry-keep --project 98 --mr 889
```

结果保存完成后即可回收原文件。保存中断时 Runtime 保留选中的文件并在启动时重试。也可排除磁盘空间或权限问题后执行 `--retry-keep`，成功时返回路径并更新原任务回执。

独立检出和旧任务的源码证据随兼容版保留。共享对象仍有 MR 使用时保持原 pack。最后一个工作区释放后解除这份 pack 的保护，Git 可按正常维护周期重打包。为兼容回退保留的基线引用继续有效。

### 历史发布清理

部署成功后自动清理 `<release_home>/releases/` 内清单有效、无引用的历史发布。现役版、登记回退点、Worker 底座、已有 Runtime 容器和在用进程引用的发布目录继续保留。出现中断检查点时先完成恢复，再清理。

首次清理或重试时，使用自动部署实际传入的 Worker 底座。对其他仍在使用的发布或构建输入可重复传 `--keep`。下例使用 [部署预览](deployment.md#预览变更) 中的路径。第一条命令只列出处理范围，第二条执行清理。

```bash
sudo real-agent-deploy prune "$base" --keep "$opencode"
sudo real-agent-deploy prune "$base" --keep "$opencode" --apply
```

同一次清理按仍保留发布的锁文件核对 `<release_home>/cli-cache`，回收无引用的旧二进制。显式指定的部署输入也纳入保留范围。

超过一天且没有进程或挂载占用的受管暂存目录由下次部署回收。SSH 接收目录在接收方完成切换后补扫。工作区、构建、计算结果和共享 Git 对象按各自流程处理。
