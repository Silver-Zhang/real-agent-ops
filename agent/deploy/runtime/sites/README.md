# Runtime 站点配置

Server 29 的 [95-validation-compute.conf](server29/systemd/real-agent-runtime.service.d/95-validation-compute.conf) 覆盖 Runtime 的启动参数。当前模板使用持久构建目录，将计算容器上限设为 32 CPU、32 GiB 内存和 256 PID，并将租约时限设为 `0`。

调整计算资源时，同时核对 [Worker 站点策略](../../worker/sites/server29/worker-policy.json)。Worker 申请的计算资源受 Runtime 上限约束。 [配置参考](../../../../docs/configuration-reference.md)
