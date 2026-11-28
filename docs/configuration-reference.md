# 配置参考

站点部署参数集中在 [deployment.toml](../deployment.toml)。文件内注释给出每项的来源、单位和取值含义。设置非标准 Docker socket 时填写 `paths.docker_socket`。使用标准 Rootless Docker 时，只需核对 Runtime 的 UID。

| 管理任务 | 配置段 |
| --- | --- |
| 修改主机、GitLab、Webhook 地址和来源 | 顶层地址与 `gitlab` |
| 修改 Git 提交显示的作者名和邮箱 | `gitlab.git_author_name`、`gitlab.git_author_email` |
| 启用 Worker 的 GitLab MCP | `gitlab.mcp_enabled = true`，凭据路径见 [MCP 配置](agent-configuration.md#mcp) |
| 修改模型、任务接入、尝试次数或日志保留 | `agent`、`control` |
| 修改计算镜像、CPU、内存、PID、租约和存储 | `compute`、`resources.compute`、`resources.storage` |
| 修改 Worker 并发、任务时限、单次模型请求时限 | `resources.worker_policy` |
| 修改主机上的 systemd 预算 | `resources.control`、`runtime`、`worker`、`workers_slice`、`launcher`、`services` |
| 迁移服务账号或数据位置 | `accounts`、`paths`；在已有主机同步核对文件所有者 |
| 修改 Git 命令时限 | `resources.git` |
| 调整独立模拟服务的监听地址与任务默认值 | `mock` |

项目接入工具将各项目的权限、后端选择和资源覆盖写入 `paths.config_dir` 下的 `worker.json`。服务令牌保存在受限文件中，OpenCode 二进制由代码仓库的发布锁固定。调整站点参数也走一次配置发布，以新的提交号保存快照；上一发布的配置用于回退。

从含旧 Broker 配置的草稿升级时，保留现役 `resources.compute`、`resources.worker_policy` 和 `resources.storage`，把 `[legacy_control]` 更名为 `[mock]`。删除 `accounts.legacy_broker_uid`、两个旧 socket 路径、`compute.legacy_node_id`、`resources.legacy_task`、`resources.legacy_compute` 和 `legacy_sandbox`。保留 `paths.legacy_control_home`，历史任务迁移和目录保护仍使用它。

## 核对生效值

在 Agent 主机上运行下列命令，一次查看当前发布的站点参数、实际 Docker socket、授权的项目、各项目的计算预算和已安装后端的校验结果。输出为 JSON。模型、软件源与子模块的 URL 仅显示协议、主机与端口；令牌、私钥和请求头不会进入报告。

```bash
control=real-agent-control.service
release=$(systemctl show "$control" -p WorkingDirectory --value)
test -n "$release" && sudo python3 -B "$release/tools/show_config.py"
```

工具根据当前 Control 发布、启动环境和磁盘上的项目登记生成报告。手工修改登记后若尚未重新加载，项目部分显示磁盘中的新值。使用接入工具更新登记会重新加载 Control。

需要核对 systemd 实际施加的限制时，将下例的项目 ID 和 MR IID 换成正在运行的任务。

```bash
runtime=real-agent-runtime.service
worker=$(systemd-escape --path --template=real-agent-worker@.service /12345/mr-1)
systemctl show "$control" "$runtime" "$worker" real-agent-workers.slice \
  -p Id -p DropInPaths -p CPUQuotaPerSecUSec -p MemoryMax -p TasksMax \
  -p LimitFSIZE -p RuntimeMaxUSec -p TimeoutStopUSec
```

项目容器的有效配置在该项目任务内用 `ra-compute info` 查看。Control 和 Worker 使用现场配置时，记录需要核对的字段，避免复制整个环境、`worker.json` 或认证材料。变更后以新任务验证配置是否生效。

## 计算镜像、子模块和软件源

- 项目登记的 `compute` 只接受 `cpus`、`memory_mib`、`pids` 和 `image`。省略的项继承站点默认值。前三项的上限取自 `resources.compute`，镜像须匹配站点默认或允许的摘要。接入预览和应用都会校验。
- `resources.storage.task_mib` 按 MR 的 Runtime 数据目录累计，包括已有的构建文件和终端日志。申请计算时检查一次，运行期间定期采样；超额会拒绝新申请或暂停当前环境。文件保留，腾出空间后可重新申请。设为 0 关闭这项额度。
- 需要 Git 子模块的项目配置 `source_profile: "large-review"` 和 `submodule_remotes`。发布前按获准流程运行 `prepare.sh dependency-cache`，准备带 POSIX ACL 的共享缓存。Agent 用 `ra-compute prepare` 或 `ra-compute run --with-dependencies` 按固定提交加载依赖。
- 需要额外软件时，登记获准下载源。任务中用 `ra-compute sources` 查看来源，用 `ra-compute fetch URL --sha256 EXPECTED` 获取并校验具体文件。
- 首次验证先在小 MR 中读源码，再编译。核对任务记录里的镜像、依赖路径、固定提交与实际产物。继续在原讨论验证依赖和 build 的复用。

[项目接入](projects.md) · [Worker 模板](../agent/deploy/worker/worker.example.json) · [站点模板](../agent/deploy/README.md)
