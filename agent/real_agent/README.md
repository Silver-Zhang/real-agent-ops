# REAL Agent 源码

本目录是 Python 包。排查一条任务时，先读 [ingress.py](ingress.py) 确认事件如何入队，再读 [worker.py](worker.py) 查看任务如何执行和回帖。服务和数据目录见 [系统架构](../../docs/architecture.md)。

## 接单、调度与回复

| 文件 | 作用 |
| --- | --- |
| [__init__.py](__init__.py) | Python 包入口 |
| [__main__.py](__main__.py) | `python -m real_agent` 的启动入口，装配服务和执行器 |
| [config.py](config.py) | 读取环境变量和项目授权配置 |
| [httpd.py](httpd.py) | 提供 Webhook 和健康接口 |
| [events.py](events.py) | 解析 GitLab 评论事件 |
| [mentions.py](mentions.py) | 识别评论中的 Agent 提及 |
| [ingress.py](ingress.py) | 校验来源、事件和权限，登记或去重任务 |
| [gitlab.py](gitlab.py) | 封装 GitLab API，包括成员、MR 和讨论 |
| [store.py](store.py) | 用 SQLite 保存任务、会话与回复回执 |
| [worker.py](worker.py) | 处理任务队列，向原讨论发送结果 |
| [control_worker.py](control_worker.py) | 核验派单权限、MR 基线及 Worker 配置 |
| [worker_host.py](worker_host.py) | 运行受信任的 Worker 管理进程，接收 Control 的派单和取消请求 |
| [broker.py](broker.py) | Worker 侧的任务执行、持久记录及中断恢复 |
| [executor.py](executor.py) | 定义执行器接口、结果和错误类型 |
| [publication.py](publication.py) | 核验授权、补丁和源提交，再发布改动 |

## Worker 与工作区

| 文件 | 作用 |
| --- | --- |
| [deployment.py](deployment.py) | 定义服务账号、工作区路径及目录检查 |
| [workspace.py](workspace.py) | 管理 Git 工作区、基线和历史状态 |
| [worker_slots.py](worker_slots.py) | 按服务账号创建 MR 目录和访问权限 |
| [worker_objects.py](worker_objects.py) | 为 MR 安装只读的 Git 历史对象包 |
| [worker_baseline.py](worker_baseline.py) | 校验 MR 提交并向 Worker 提供初始源码 |
| [worker_launch.py](worker_launch.py) | 通过受限入口启动或停止指定 Worker 单元 |
| [worker_execution.py](worker_execution.py) | 启动隔离的 Agent 进程，校验任务的计算和发布请求 |
| [worker_runner.py](worker_runner.py) | 在 Worker 中同步源码、调用后端并汇报执行结果 |
| [agent_backend.py](agent_backend.py) | 构造 OpenCode 或文本后端的启动配置并解析输出 |
| [task_routing.py](task_routing.py)、[auto_selector.py](auto_selector.py) | 判断模型读取当前评论和讨论选型，Control 校验决策后调度 Worker |
| [workflows.py](workflows.py)、[review_workflow.py](review_workflow.py) | 登记固定流程，在同一个 Worker 内执行 MR 审核与裁决 |
| [review_delivery.py](review_delivery.py) | 按核验过的差异位置投递行内意见，记录回执后汇总回原讨论 |
| [sandbox_client.py](sandbox_client.py) | Worker 的任务通道客户端 |
| [worker_source.py](worker_source.py) | 从 Worker 工作区核验并采集源码与 Git 状态 |

## Runtime 与构建

| 文件 | 作用 |
| --- | --- |
| [compute_terminal.py](compute_terminal.py)、[compute_results.py](compute_results.py) | `ra-compute` 命令与结果保存 |
| [dependencies.py](dependencies.py) | 准备固定的 Git 子模块和获准软件包 |
| [runtime_socket.py](runtime_socket.py) | 提供 Runtime 的本地 socket 服务和客户端 |
| [local_runtime.py](local_runtime.py) | 管理 Runtime 状态目录、所有者锁及历史计算任务恢复 |
| [environments.py](environments.py) | 管理计算环境、容器租约和持久构建目录 |
| [local_docker.py](local_docker.py) | 将计算操作转换为 Runtime 账号下的 Docker 命令 |
| [terminal.py](terminal.py) | 管理计算终端、输入和输出 |
| [storage.py](storage.py) | 检查可用空间、存储预算和准入限制 |
| [remote.py](remote.py) | 定义本地 Runtime 共用的镜像、构建和资源描述，以及远程执行约定 |

## 证据、维护与兼容代码

| 文件 | 作用 |
| --- | --- |
| [evidence.py](evidence.py) | 归档、核验任务结束时的源码和补丁 |
| [handoff.py](handoff.py) | 校验和交接源码归档 |
| [source_limits.py](source_limits.py) | 校验源码档位和证据大小边界 |
| [retention.py](retention.py) | 核对已结束的 MR，判断何时可回收任务数据 |
| [retention_files.py](retention_files.py) | 提供安全的目录操作和服务日志轮换 |
| [opencode.lock.json](opencode.lock.json) | 固定 OpenCode 版本、归档来源和 SHA-256 |
| [opencode.py](opencode.py) | 读取发布锁中的 OpenCode 版本和二进制校验值 |
| [job_tools.py](job_tools.py) | 在重启时核对历史任务的编辑记录 |

管理员命令与测试脚本见 [tools/README.md](../tools/README.md)。
