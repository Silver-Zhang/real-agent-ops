# 测试

在工作站验证 Agent 的行为。本地回归使用临时目录、合成仓库和模拟 GitLab。需要真实系统能力的用例通过专用夹具验证 Worker、容器和部署。

## 验证范围

| 范围 | 测试文件 |
| --- | --- |
| GitLab 请求和任务入口 | [test_gitlab.py](test_gitlab.py)、[test_events.py](test_events.py)、[test_mentions.py](test_mentions.py)、[test_ingress.py](test_ingress.py)、[test_end_to_end.py](test_end_to_end.py) |
| 项目管理和发布 | [test_project_onboarding.py](test_project_onboarding.py)、[test_publication.py](test_publication.py)、[test_publish_task.py](test_publish_task.py) |
| 调度、回执和历史状态 | [test_executor.py](test_executor.py)、[test_store.py](test_store.py)、[test_worker.py](test_worker.py)、[test_worker_lifecycle.py](test_worker_lifecycle.py) |
| 模型后端和 Worker 隔离 | [test_opencode.py](test_opencode.py)、[test_worker_provider.py](test_worker_provider.py)、[test_sandbox.py](test_sandbox.py)、[test_worker_oci.py](test_worker_oci.py)、[test_worker_systemd.py](test_worker_systemd.py) |
| Git 工作区、证据与恢复 | [test_workspace.py](test_workspace.py)、[test_workspace_safety.py](test_workspace_safety.py)、[test_gitlink_evidence.py](test_gitlink_evidence.py)、[test_evidence_recovery.py](test_evidence_recovery.py)、[test_shared_archives.py](test_shared_archives.py) |
| 计算、依赖和存储 | [test_local_runtime.py](test_local_runtime.py)、[test_compute_environments.py](test_compute_environments.py)、[test_compute_dependencies.py](test_compute_dependencies.py)、[test_compute_review.py](test_compute_review.py)、[test_storage.py](test_storage.py)、[test_remote.py](test_remote.py)、[test_rmc_highfive.py](test_rmc_highfive.py) |
| 部署、配置与兼容 | [test_deployment.py](test_deployment.py)、[test_service_layout.py](test_service_layout.py)、[test_startup.py](test_startup.py)、[test_product_config.py](test_product_config.py)、[test_data_cutover.py](test_data_cutover.py)、[test_legacy_control.py](test_legacy_control.py) |

`stage45` 是早期开发阶段的编号。现在用 `test_legacy_control.py` 描述旧接单链路的兼容检查，用 `test_evidence_recovery.py` 描述源码证据和中断恢复检查。对应的旧服务测试数据在 [fixtures/legacy-deploy/](fixtures/legacy-deploy/)。

[fixtures/](fixtures/) 保存测试输入。[gitsupport.py](gitsupport.py) 和 [support.py](support.py) 用于构造临时 Git 仓库与模拟服务。

## 本地运行

在仓库根目录执行下面的检查。

```bash
cd agent
python3 -B -m unittest -v tests.test_deployment tests.test_service_layout
python3 -B -m unittest discover -s tests -t . -v
```

第一个命令验证发布切换、回退和服务路径。完整回归会报告需要专用 OpenCode、OCI 或 CMake 夹具的跳过项。

[rehearse_deployment_vm.sh](rehearse_deployment_vm.sh) 在隔离虚拟机中演练安装、升级、健康检查失败和回退。入口参数在脚本开头，OpenCode 版本和摘要来自 [发布锁](../real_agent/opencode.lock.json)。
