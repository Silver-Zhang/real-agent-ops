# Worker 站点配置

本目录包含 Server 29 的 Worker 执行策略和 GitLab Job 日志读取通道。

| 文件 | 作用 |
| --- | --- |
| [worker-policy.json](server29/worker-policy.json) | 设置 Worker 并发、计算资源，以及模型请求的次数和时限。部署工具将这些字段写入现场 `worker.json` |
| [real-agent-gitlab-https.socket](server29/systemd/real-agent-gitlab-https.socket) | 在宿主机创建供 Worker 使用的 Unix socket |
| [real-agent-gitlab-https.service](server29/systemd/real-agent-gitlab-https.service) | 将 socket 流量转发到课题组 GitLab 的 HTTPS 端口 |
| [60-gitlab-https.conf](server29/systemd/real-agent-worker@.service.d/60-gitlab-https.conf) | 向 Worker 提供只读 socket、CA 和 Job 日志读取凭据 |
| [90-validation-time.conf](server29/systemd/real-agent-worker@.service.d/90-validation-time.conf) | 将 Worker 实例的 systemd 运行时限设为 `infinity` |

Worker 的公共行为和日志诊断步骤见 [Agent.md](../Agent.md) 与 [GitLab Job 日志诊断 Skill](../skills/gitlab-job-diagnosis/SKILL.md)。
