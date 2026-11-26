# 部署配置

各组件目录保存通用的服务模板。组件下的 `sites/<站点>/` 保存仅用于该站点的配置和 systemd 覆盖。目前的站点是 Server 29。

| 组件 | 通用配置 | Server 29 覆盖 |
| --- | --- | --- |
| [Control](control/) | 服务和清理定时器、环境示例、Git 配置 | [Control 站点配置](control/sites/README.md) |
| [Worker](worker/) | 服务、启动器、[Agent.md](worker/Agent.md)、[公共 Skills](worker/skills/) 和配置示例 | [Worker 站点配置](worker/sites/README.md) |
| [Runtime](runtime/) | Runtime 服务模板 | [Runtime 站点配置](runtime/sites/README.md) |

首次安装时参考 `control.env.example` 和 `worker.example.json` 准备现场配置。发布脚本生成 systemd 单元，并将站点文件汇总到制品的 `deploy/sites/server29/`。管理员在发布前核对拟生效的覆盖和现场值。 [部署与回退](../../docs/deployment.md)
