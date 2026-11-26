# 脚本索引

## 管理员工具

| 脚本 | 在哪里运行 | 用途 |
| --- | --- | --- |
| [deploy_agent.py](deploy_agent.py) | 部署主机，安装为 `real-agent-deploy` | 预览、应用和回退经过审查的完整发布 |
| [stage_release.sh](stage_release.sh) | 部署主机，由部署工具调用 | 校验归档，生成发布目录、Worker RootFS 和 systemd 单元 |
| [prepare.sh](prepare.sh) | 部署主机或隔离构建环境 | `rootfs` 安装 Worker 组件，`project` 准备项目目录和 ACL，`dependency-cache` 准备共享依赖缓存 |
| [onboard_projects.py](onboard_projects.py) | 部署主机，管理员终端 | 预览或接入 GitLab 项目，配置角色、Webhook 和 Worker 登记 |
| [publish_task.py](publish_task.py) | 部署主机，管理员终端 | 根据一条已核实的任务和指定文件创建独立的 Draft MR |
| [share_archives.py](share_archives.py) | 部署主机，Control 数据所有者 | 校验任务源码归档，应用时以硬链接合并字节相同的归档 |
| [migrate_control.py](migrate_control.py) | 旧版迁移窗口，由相应数据所有者执行 | 用 `--host` 指定已批准主机，检查、迁移或回退旧状态目录 |
| [import_task_history.py](import_task_history.py) | 旧版迁移窗口 | 从已退役的 mock 数据库导入历史任务终态和回复回执 |

## Worker 命令与服务入口

| 脚本 | 调用者 | 用途 |
| --- | --- | --- |
| [ra-compute](ra-compute) | Agent | 通过任务通道使用已批准的计算容器、依赖和构建目录 |
| [ra-discussions](ra-discussions) | Agent | 查询当前 MR 的讨论 |
| [ra-publish](ra-publish) | Agent | 向 Control 申请发布当前任务的指定文件 |
| [worker-namespace](worker-namespace) | systemd | 设置 Worker 命名空间并启动 Runner |
| [git-credential-agent](git-credential-agent) | Control 进程中的 Git | 按登记的精确 HTTPS 远端提供读取凭据 |

## 测试与验收工具

| 脚本 | 在哪里运行 | 用途 |
| --- | --- | --- |
| [oci_fixture.sh](oci_fixture.sh) | 隔离测试机或专用 Runner | 为回归测试创建本地合成 OCI 镜像与独立存储 |
| [acl_oci_fixture.sh](acl_oci_fixture.sh) | 隔离测试机 | 使用合成身份和 ext4 ACL 验证多账户权限 |
| [docker_acl_probe.sh](docker_acl_probe.sh) | 经批准的专用临时目录 | 人工检查 Docker 挂载和 ACL |
| [local_compute_smoke.py](local_compute_smoke.py) | 旧计算链路的隔离验收环境 | 用合成工程验证本地计算和 CMake 参数兼容性 |

## 命名和目录建议

已安装的 Worker 命令统一采用 `ra-<动作>`。内部 Python 和 Shell 脚本使用小写下划线名称，写清操作和对象。下列脚本适合在整理执行入口时优先调整。

| 当前名称 | 建议 | 原因 |
| --- | --- | --- |
| `prepare.sh` | `prepare_agent.sh` | 保留三个子命令，在调用处写明 `rootfs`、`project` 或 `dependency-cache` |
| `publish_task.py` | `publish_task_draft_mr.py` | 明确该工具发布到独立的 Draft MR |
| `migrate_control.py` | `migrate_legacy_state.py` | 该工具同时处理 Control 与 Runtime 的旧状态 |
| `share_archives.py` | `deduplicate_task_archives.py` | 明确作用是合并重复归档 |

改名时同步检查管理员手册、调用脚本、CI 归档和 systemd 路径。

[部署与回退](../../docs/deployment.md) · [Agent 运行配置与工具](../../docs/agent-configuration.md)
