# 测试

在工作站验证 Agent 的行为。本地回归使用临时目录、合成仓库和模拟 GitLab。需要真实系统能力的用例通过专用夹具验证 Worker、容器和部署。

## 验证范围

| 范围 | 测试文件 |
| --- | --- |
| GitLab 请求和任务入口 | [test_gitlab.py](test_gitlab.py)、[test_events.py](test_events.py)、[test_mentions.py](test_mentions.py)、[test_ingress.py](test_ingress.py)、[test_end_to_end.py](test_end_to_end.py) |
| 项目管理和发布 | [test_project_onboarding.py](test_project_onboarding.py)、[test_publication.py](test_publication.py)、[test_publish_task.py](test_publish_task.py) |
| 调度、回执和历史状态 | [test_executor.py](test_executor.py)、[test_store.py](test_store.py)、[test_worker.py](test_worker.py)、[test_worker_lifecycle.py](test_worker_lifecycle.py) |
| 模型后端和 Worker 隔离 | [test_opencode.py](test_opencode.py)、[test_worker_provider.py](test_worker_provider.py)、[test_worker_oci.py](test_worker_oci.py)、[test_worker_systemd.py](test_worker_systemd.py) |
| Git 工作区、证据与恢复 | [test_workspace.py](test_workspace.py)、[test_workspace_safety.py](test_workspace_safety.py)、[test_gitlink_evidence.py](test_gitlink_evidence.py)、[test_evidence_recovery.py](test_evidence_recovery.py)、[test_shared_archives.py](test_shared_archives.py) |
| 计算、依赖和存储 | [test_local_runtime.py](test_local_runtime.py)、[test_compute_environments.py](test_compute_environments.py)、[test_compute_dependencies.py](test_compute_dependencies.py)、[test_compute_review.py](test_compute_review.py)、[test_storage.py](test_storage.py)、[test_remote.py](test_remote.py)、[test_rmc_highfive.py](test_rmc_highfive.py) |
| 部署、配置与兼容 | [test_site_profile.py](test_site_profile.py)、[test_deployment.py](test_deployment.py)、[test_service_layout.py](test_service_layout.py)、[test_startup.py](test_startup.py)、[test_product_config.py](test_product_config.py)、[test_data_cutover.py](test_data_cutover.py)、[test_legacy_control.py](test_legacy_control.py) |

[site_fixture.py](site_fixture.py) 从部署模板生成临时站点。测试使用独立的账号、域名与工作目录。[fixtures/](fixtures/) 保存测试输入。[gitsupport.py](gitsupport.py) 和 [support.py](support.py) 用于构造临时 Git 仓库与模拟服务。

## 本地运行

在仓库根目录执行下面的检查。

```bash
cd agent
python3 -B -m unittest -v tests.test_deployment tests.test_service_layout tests.test_site_profile
python3 -B -m unittest discover -s tests -t . -v
```

第一个命令验证发布切换、回退和服务路径。完整回归会报告需要专用 OpenCode、OCI 或 CMake 夹具的跳过项。

## GitLab CI

项目流水线使用带 `real-agent-release` 标签的专用 Linux Runner。作业由普通账号执行，运行环境提供 rootless Podman、KVM、锁定的 OpenCode、已校验的 Ubuntu 镜像和离线计算夹具。Runner 通过 Bash 登录 Shell 执行脚本。账号的 `.bash_logout` 仅在有终端时清屏，避免 CI 在初始化阶段退出。

[rehearse_deployment_vm.sh](rehearse_deployment_vm.sh) 在隔离虚拟机中演练安装、升级、健康检查失败和回退。入口参数在脚本开头，OpenCode 版本和摘要来自 [发布锁](../real_agent/opencode.lock.json)。

完整计算演练另设 `RA_TEST_COMPUTE_DIR`，其中 `engine.tgz` 与 `rootless.tgz` 为相同版本的 Docker Linux/amd64 静态包，`registry/` 放单架构 Docker v2 schema 2 镜像的 manifest 和以 SHA-256 命名的 blob。可用 `skopeo copy --format v2s2` 的 `dir:` 目标生成，然后将 `manifest.json` 更名为 `manifest`。`image` 文件写 `127.0.0.1:5000/lab/compile@sha256:<manifest 摘要>`。镜像应包含 sh、C++、CMake、Make 和 CTest。虚拟机内的 GitLab、模型与镜像服务仅供演练。加上这个输入才会执行 Docker 编译、cgroup 读回、结果保存与重试、MR 清理及回退后复算。[进程中断测试](test_compute_results.py) 另用 SIGKILL 检查批次复制中途和更名后丢失回执的恢复。
