# Control 站点配置

本目录保存 Server 29 的部署配置和 Control 任务总时限设置。

| 文件 | 作用 |
| --- | --- |
| [deployment.json](server29/deployment.json) | 保存主机名、站点标识、健康检查地址、Webhook 地址及需安装的站点文件清单 |
| [rmc-validation-time.env](server29/rmc-validation-time.env) | 设置 `RA_EXECUTOR_TIMEOUT=0`，本站点的 Control 不设置任务总时限 |
| [90-rmc-validation-time.conf](server29/systemd/real-agent-control.service.d/90-rmc-validation-time.conf) | 在 Server 29 的 Control 服务中加载这份环境文件 |

通用的 GitLab 连接、Webhook 和进程设置见 [Control 模板](../control.env.example)。

安装和接入项目前，将审查过的 `deployment.json` 安装到服务器的 `/etc/real-agent-platform/`。部署和项目接入工具共用该文件。
