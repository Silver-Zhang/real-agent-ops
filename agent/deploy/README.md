# 部署模板

服务的站点参数与资源预算见仓库根目录的 [deployment.toml](../../deployment.toml)。发布时根据选定的配置生成 systemd 单元，生效版本在发布目录内保存同名快照。

| 目录 | 用途 |
| --- | --- |
| [control](control/) | 接收 Webhook、任务调度、日志保留、Git 凭据配置 |
| [worker](worker/) | Worker 启动器、隔离单元、GitLab TLS 代理、公共指令和 Skills |
| [runtime](runtime/) | Rootless Docker 计算服务单元 |
| [migrations](migrations/) | 以旧发布提交号命名的文件校验清单，供首次迁移现场配置时核对 |

[部署与回退](../../docs/deployment.md)
