# 测试

在工作站验证 Agent 的行为。本地回归使用临时目录、合成仓库和模拟 GitLab。需要真实系统能力的用例通过专用夹具验证 Worker、容器和部署。

## 验证范围

| 范围 | 测试文件 |
| --- | --- |
| GitLab 请求和任务入口 | [test_gitlab.py](test_gitlab.py)、[test_events.py](test_events.py)、[test_mentions.py](test_mentions.py)、[test_ingress.py](test_ingress.py)、[test_end_to_end.py](test_end_to_end.py) |
| 项目管理和发布 | [test_project_onboarding.py](test_project_onboarding.py)、[test_publication.py](test_publication.py)、[test_publish_task.py](test_publish_task.py) |
| 调度、回执和历史状态 | [test_executor.py](test_executor.py)、[test_store.py](test_store.py)、[test_worker.py](test_worker.py)、[test_worker_lifecycle.py](test_worker_lifecycle.py) |
| 模型后端和 Worker 隔离 | [test_opencode.py](test_opencode.py)、[test_worker_provider.py](test_worker_provider.py)、[test_model_profiles.py](test_model_profiles.py)、[test_claude_native.py](test_claude_native.py)、[test_worker_oci.py](test_worker_oci.py)、[test_worker_systemd.py](test_worker_systemd.py) |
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

## 判断模型评测

从 `agent/` 运行以下命令可查看固定合成样本及标签。校准集用于调整模型提示，留出集评估最终行为。

```bash
python3 -B -m tests.evaluate_jev --split calibration
python3 -B -m tests.evaluate_jev --split holdout
```

在隔离环境中配置模型连接并把 `CREDENTIALS_DIRECTORY` 指向含有 `task-decision-key` 的私有目录后，可通过 `--live-site /path/to/test-site.toml` 运行同一语义分流。此模式会向配置的服务发送合成评论，记录结果、错误和 P95。被忽略的未点名评论只在本地计数。切换测试站点的 `[agent.jev]` 可复测 Jev。协议夹具的结果用于验证调用和错误处理，模型对语言的判断质量以真实留出集评测为准。

Jev 的在线评测只测执行配置选择。使用支持任务分类的其他判断模型时，评测仍包括原工作流样本。

## 原生模型后端

设置 `RA_TEST_OPENCODE_BIN` 为符合 [OpenCode 发布锁](../real_agent/opencode.lock.json) 的二进制绝对路径，可运行 `tests.test_worker_provider` 验证 provider 请求协议、模型、推理强度和凭据选择。Claude Code 的原生用例使用 [Claude Code 发布锁](../real_agent/claude.lock.json) 中的二进制和回环网络。例如，从 `agent/` 运行以下命令并将路径换成已校验的二进制。

```bash
RA_TEST_CLAUDE_BIN=/absolute/path/to/claude RA_TEST_CLAUDE_TIMINGS=1 \
  bwrap --unshare-net --ro-bind / / --dev /dev --proc /proc --tmpfs /tmp \
  python3 -B -m unittest -v tests.test_claude_native
```

用例核对流式终态、Markdown、文件工具、原生续接、MCP 读写与鉴权错误。计时模式输出首次模型请求、CLI 总耗时和可用的峰值 RSS。受控模型服务走回环网络，测量用于比较 CLI 开销。

## GitLab CI

Server 29 的专用 CI VM 上，MR 使用 `real-agent-release`，默认分支使用 `real-agent-protected-release`。两个 Runner 分属独立的普通系统账号，各自使用独立 HOME 和工作目录。默认分支的 Runner 在 GitLab 标记为受保护，只接带标签的作业。作业共用一个 GitLab `resource_group`，避免占满同一台 VM。

两个账号都使用 rootless Podman、KVM、已校验的 Ubuntu 镜像及离线计算夹具。CI 在已有的合成 OCI 夹具中以 `--network=none` 运行 Claude 原生测试，容器内只有回环网络。CI 按锁文件准备 OpenCode 和 Claude Code，二进制缓存于各账号的 `$HOME/.cache/real-agent-ci/cli`。如已设置 `RA_TEST_OPENCODE_BIN` 或 `RA_TEST_CLAUDE_BIN`，其摘要匹配时直接复用。Runner 通过 Bash 登录 Shell 执行脚本，`.bash_logout` 仅在有终端时清屏。

作业上传产物后由 Runner 清理检出目录。回归复用已校验的共享 CLI，缺失时下载到当次临时目录，周检也使用当次临时目录。演练成功后，Runner 保留本次配置、目标分支基线及固定演练基线所需的 CLI 缓存。后续作业还会补扫超过一天且已停止使用的 CI 临时目录。

回归作业检查脚本与配置语法，并运行完整测试和独立回环环境中的 Claude 原生测试。产品代码、部署配置、流水线或演练输入发生变化的 MR 在回归通过后执行演练，纯文档和普通单测改动的 MR 只跑回归。默认分支的提交流水线运行回归和演练，通过后才发布同一份提交归档。默认分支的定时流水线只运行 CLI 版本检查。演练产物配置为保留 7 天，正式 CI 归档配置为保留 90 天，GitLab 的最新产物保留策略仍适用。 [定期检查 CLI](../../docs/deployment.md#定期检查-cli-版本)

Runner 使用持久化 Shell executor。GitLab 项目的 Developer 可运行普通 MR 作业，受保护的默认分支作业使用不同账号。生产凭据和部署接收目录留在现役环境，VM 只使用 CI 所需的合成夹具。

[rehearse_deployment_vm.sh](rehearse_deployment_vm.sh) 用隔离虚拟机验证安装、升级、故障恢复和回退。默认升级基线为 Server 29 验收过的 `0597622`，使用 `RA_TEST_FROM_REVISION=fe9e662` 可重测旧凭据和缓存迁移。CI 传入从同一提交生成的 `RA_TEST_CANDIDATE_ARCHIVE`，本地可用工作区内容生成候选。基线与候选的 OpenCode 按各自归档中的锁文件核对。摘要不同时，本地可用 `RA_TEST_BASE_OPENCODE_BIN` 指定旧二进制，CI 按旧锁准备。结束时回收来宾磁盘和临时输入，控制台日志可通过 `RA_TEST_VM_CONSOLE` 指定位置。失败时 CI 作业显示日志尾部，并上传完整日志。

GitLab 的发布演练要求通过 Claude Worker 场景。本地演练设置 `RA_TEST_CLAUDE_BIN` 可启用同一场景。演练使用合成的 Anthropic Messages 服务和 GitLab MCP，验证源码操作、回帖和站点切换。完整计算夹具也启用 Claude 的计算结果检查。

CMake 3.12.4 和 RMC/HighFive 两项需要专项夹具。修改旧工具链时，向 `tests.test_compute_review` 提供官方校验的 `RA_TEST_CMAKE312_BIN`。修改 RMC 加载、嵌套依赖或其挂载时，另外提供本地 RMC Git 对象和隔离 OCI 存储，运行 `tests.test_rmc_highfive`。

完整计算演练另设 `RA_TEST_COMPUTE_DIR`，其中 `engine.tgz` 与 `rootless.tgz` 为相同版本的 Docker Linux/amd64 静态包，`registry/` 放单架构 Docker v2 schema 2 镜像的 manifest 和以 SHA-256 命名的 blob。可用 `skopeo copy --format v2s2` 的 `dir:` 目标生成，然后将 `manifest.json` 更名为 `manifest`。`image` 文件写 `127.0.0.1:5000/lab/compile@sha256:<manifest 摘要>`。镜像应包含 sh、C++、CMake、Make 和 CTest。虚拟机内的 GitLab、模型与镜像服务仅供演练。加上这个输入才会执行 Docker 编译、cgroup 读回、结果保存与重试、MR 清理及回退后复算。[进程中断测试](test_compute_results.py) 另用 SIGKILL 检查批次复制中途和更名后丢失回执的恢复。
