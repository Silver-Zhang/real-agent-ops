# REAL Agent

REAL Agent 是课题组 GitLab 代码仓库的工程协作助手。它帮助成员理解、审查和修改代码，并运行构建和测试。部署主机、GitLab 地址和服务预算统一写在仓库根目录。[部署配置](deployment.toml)

## 快速开始

目前可在已接入项目的合并请求中通过评论发起任务。Agent 将结果回复到原讨论。

> @real-agent 请检查本次改动是否处理了空输入，并运行相关测试。

在原讨论中回复可以继续追问。[使用指南](docs/usage.md)

## 运维文档

| 任务 | 文档 |
| --- | --- |
| 核对站点参数、资源上限和各项目的实际配置 | [配置参考](docs/configuration-reference.md) |
| 检查服务状态，排查评论未回复 | [日常运维](docs/operations.md) |
| 接入项目，配置成员权限和计算环境 | [项目接入与配置](docs/projects.md) |
| 修改公共指令、后端配置或 Skills | [Agent 运行配置与工具](docs/agent-configuration.md) |
| 安装、升级、验收和回退 | [部署与回退](docs/deployment.md) |
| 查询服务分工、数据目录与权限 | [系统架构](docs/architecture.md) |
| 查找脚本用途、调用者和执行位置 | [脚本索引](agent/tools/README.md) |

[开发与本地测试](agent/README.md) · [GitLab 主站运维](https://gitlab.reallab.org.cn/zhangjunxiao/gitlab-ops)
