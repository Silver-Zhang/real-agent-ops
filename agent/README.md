# 源码和本地测试

| 目录 | 内容 |
| --- | --- |
| [real_agent/](real_agent/README.md) | Python 源码，按请求处理、Worker、Runtime 和维护职责索引 |
| [tools/](tools/README.md) | 管理员命令、Worker 命令和测试脚本 |
| [deploy/](deploy/README.md) | 服务模板、Agent 指令、Skills 和站点配置 |
| [tests/](tests/README.md) | 本地回归与发布验收 |

使用和运维文档见 [仓库首页](../README.md)。

Issue 开发的冻结范围与完成判据见 [Issue 发起开发与交付 MR 的功能清单](../docs/issue-development-goals.md)。

## 本地测试

从仓库根目录运行下面的检查。

```bash
cd agent
python3 -B -m unittest -v tests.test_deployment tests.test_service_layout
python3 -B -m unittest discover -s tests -t . -v
```

部署相关变更先运行对应两个测试模块。完整回归使用 `discover`，并核对跳过项。涉及 OpenCode、rootless Podman、特定 CMake 版本或 Git 对象的用例，需要准备对应夹具。

## 发布验收

隔离验收覆盖首次安装、升级、切换失败恢复和回退。演练入口与 CI 依赖见 [隔离虚拟机脚本](tests/rehearse_deployment_vm.sh) 和 [流水线配置](../.gitlab-ci.yml)。

正式验收在获准的 GitLab 测试 MR 核对评论投递、回帖及计算结果。记录使用的完整发布提交、覆盖范围和未运行的检查。 [部署验收](../docs/deployment.md#验收) · [脚本索引](tools/README.md)
