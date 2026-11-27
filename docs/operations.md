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

磁盘空间不足时，分别检查构建目录、缓存和任务日志的占用。清理前与项目负责人核对使用情况。保留未发送回复、未提交改动及归属不明的任务目录。

重启、切换发布或回退前，排空 Worker 和 Runtime 租约，并核对待发送回复。继续使用当前任务库和回执。 [部署与回退](deployment.md)

### MR 与发布的留存

发布切换与历史发布清理分开安排。常态保留当前版和上一可用版。先核对 `deployment/previous`、`pending`、在用进程、后续构建引用的 Worker RootFS 及运维归档中的保留记录。独立检出和旧任务的源码证据随兼容版保留。共享对象仍有 MR 使用时保持原 pack。最后一个工作区释放后解除这份 pack 的保护，Git 可按正常维护周期重打包。为兼容回退保留的基线引用继续有效。
