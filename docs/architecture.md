# 系统架构

Control 接收 GitLab 评论，登记任务并启动 Worker。Worker 在该 MR 的工作区执行。编译和测试由 Runtime 容器处理。任务结束后，Control 回复原讨论并记录回复 ID。

```mermaid
flowchart LR
    G["GitLab MR 讨论"] -->|"Note Hook"| C["Control · 接单、调度、回执"]
    C -->|"启动任务"| W["Worker · 读写该 MR 源码"]
    W -->|"申请计算"| C
    C -->|"计算请求"| R["Runtime · Rootless Docker"]
    R -->|"只读源码，读写 build"| B["该 MR 的计算目录"]
    C -->|"回复原讨论"| G
```

## 服务和数据

以下是正式发布布局。用 systemd 实际属性与任务的 `agent_commit` 核对现役版本。工作区和构建目录按项目 ID 与 MR IID 定位。

| 组件 | 入口和数据 |
| --- | --- |
| Control（997:983） | `real-agent-control.service`。在 `/data/real-agent-control/state/` 管理 SQLite 任务库、Git 基线、日志、任务证据及回复回执 |
| Worker 启动器 | `real-agent-worker-launch.socket`。通过 `/run/real-agent-worker-launch.sock` 接收 Control 指定的 Worker 实例请求 |
| Worker（993:979） | `real-agent-worker@.service`。在独立 RootFS 和网络中运行，在 `/data/real-agent-worker/workspaces/<项目>/mr-<IID>/` 保留 repo 和 home |
| Runtime（994:981） | `real-agent-runtime.service`。通过 `/run/real-agent-runtime/runtime.sock` 接受计算请求。在 `/data/real-agent-runtime/environments/<项目>/mr-<IID>/` 保留 build 和日志 |
| 完整发布 | `/data/real-agent-compute/releases/<完整提交>/`。root 管理同一版本的 Control、Runtime 程序和 Worker RootFS |

## 任务与权限

- **任务按评论去重。** Control 校验 Webhook 来源、项目和成员权限。GitLab 已确认的回复用 `reply_note_id` 记录。无法确认回复结果时，保留发送记录和现场供核对。
- **工作区按 MR 隔离。** Worker 可写源码与 home。Runtime 容器只读同一源码，写入自己的 build。计算租约结束后释放容器，保留构建目录供该 MR 复用。
- **源码固定到 GitLab 核实的提交。** 源分支推进时，已有本地修改先留下恢复引用。证据不全或发生冲突时，维护者可用任务记录和 Git 引用复核。
- **模型和发布通过 Control。** Worker 经任务 socket 使用已配置的后端。推送前由 Control 核对用户授权、目标分支和基线提交。

[日常运维](operations.md) · [项目接入与配置](projects.md) · [源码入口](../agent/README.md)
