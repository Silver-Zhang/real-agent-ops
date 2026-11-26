# 配置参考

出现超时时，先从日志区分任务总时限、模型请求时限和计算租约，再核对对应配置。

| 要核对什么 | 配置项或检查入口 |
| --- | --- |
| 任务时限、尝试次数 | Control 的 `RA_EXECUTOR_TIMEOUT`、`RA_MAX_ATTEMPTS` 和项目设置 |
| Webhook 和 GitLab 请求 | Control 的 `RA_ALLOWED_SOURCES`、`RA_MAX_BODY_BYTES`、`RA_HTTP_TIMEOUT` |
| 并发 | `worker.json` 的 `max_workers`、Runtime 的 `--max-environments`、systemd 的 Worker slice |
| 计算容器 | `worker.json` 的 `compute` 和项目覆盖、Runtime 启动参数中的 CPU、内存与 PID 上限 |
| 模型调用 | `backends.opencode.provider` 的 `max_calls`、`timeout`、`limits`，以及上游模型服务自身的额度 |
| 计算租约和存储 | Runtime 的 `--max-lease-seconds` 和 `--storage-policy`。存储策略可配置任务、缓存、总量和条目预算 |
| Worker 进程 | `real-agent-worker@.service`、`real-agent-workers.slice` 和实例的 systemd 覆盖 |

站点模板中的值用于准备发布，实际值取决于现役版本与现场配置。站点发布目前在 `worker-policy.json` 和 Runtime 的 systemd 覆盖中分别声明计算上限。两处都要核对。无固定时限或额度的字段仍可能受其他层约束，例如上游限流、磁盘余量和 GitLab 评论长度。

## 核对生效值

在 Server 29 的管理终端运行。先核对生效发布和 systemd 属性。需要查看特定 Worker 时，用真实项目 ID 和 MR IID 替换示例路径。

```bash
control=real-agent-control.service
runtime=real-agent-runtime.service
release=$(systemctl show "$control" -p WorkingDirectory --value)
test -n "$release" && cat "$release/RELEASE_COMMIT"

worker=$(systemd-escape --path --template=real-agent-worker@.service /12345/mr-1)
systemctl show "$control" "$runtime" "$worker" real-agent-workers.slice \
  -p Id -p DropInPaths -p CPUQuotaPerSecUSec -p MemoryMax -p TasksMax \
  -p LimitFSIZE -p RuntimeMaxUSec -p TimeoutStopUSec
df -h /data
```

项目容器的有效配置在该项目任务内用 `ra-compute info` 查看。Control 和 Worker 使用现场配置时，记录需要核对的字段，避免复制整个环境、`worker.json` 或认证材料。变更后以新任务验证配置是否生效。

## 计算镜像、子模块和软件源

- 在项目配置登记获准的计算镜像。涉及复现时，固定镜像摘要。
- 需要 Git 子模块的项目配置 `source_profile: "large-review"` 和 `submodule_remotes`。发布前按获准流程运行 `prepare.sh dependency-cache`，准备带 POSIX ACL 的共享缓存。Agent 用 `ra-compute prepare` 或 `ra-compute run --with-dependencies` 按固定提交加载依赖。
- 需要额外软件时，登记获准下载源。任务中用 `ra-compute sources` 查看来源，用 `ra-compute fetch URL --sha256 EXPECTED` 获取并校验具体文件。
- 首次验证先在小 MR 中读源码，再编译。核对任务记录里的镜像、依赖路径、固定提交与实际产物。继续在原讨论验证依赖和 build 的复用。

[项目接入](projects.md) · [Worker 模板](../agent/deploy/worker/worker.example.json) · [站点模板](../agent/deploy/README.md) · [RMC 固定依赖样例](../agent/tests/fixtures/rmc-441-mr1-dependencies.json)
