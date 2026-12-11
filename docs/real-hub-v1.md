# Real Hub V1

开发分支为 `feature/real-hub-v1`，起点为 `71a79e9b48c4f1b7d47deff946fb8e9f0a0ce73e`。

## 使用

1. 登录 GitLab，从 Your work 或项目侧栏打开 **Real Hub**。全局入口位于 `/-/real-hub`，项目入口预选当前项目。
2. 选择 Real Hub、Real Sub 或项目 Real Agent，直接给出目标。可提供 GitLab 对象链接或随消息附上最多三个文本文件，合计 12,000 字节。Hub 和 Sub 可按需调用原生 CLI 的子 Agent 读取源码、核对交付，主执行会话负责修改和发布。
3. 在同一会话追加要求，当前轮执行期间可以继续提交。新一轮在当前轮结清后接单。侧栏可打开旧会话，重新登录后仍可通过会话链接打开自己的历史。
4. 需要修改 GitLab 时，发送消息前勾选这轮允许的操作。可授权创建 Issue、更新消息中指定的 Issue 或创建 Draft MR。Agent 按自然语言目标分析、编辑、测试和计算，并在当前授权内自动完成交付。Control 核对项目权限与交付回执，结果区显示已确认的 Issue、Draft MR 和计算状态。
5. 从原有 Issue 或 MR 的 Real Agent 侧栏进入 Hub，可以继续同一条 GitLab 讨论。私人会话生成的 Issue 或 MR 在其侧栏向会话发起人提供返回会话的链接。共享讨论遵循 GitLab 的可见规则，私人消息、附件以及 Worker 上下文留在会话中。

## 隔离运行与验证

- 复用已部署的 Control、Worker、Runtime、GitLab Rails 登录和进度桥。用当前提交构建 Agent 归档和锁定版本的 GitLab Rails/前端补丁。 [Agent 部署](deployment.md) · [GitLab 构建与代理路径](../gitlab_integration/README.md)
- 在隔离 Agent 站点的 Worker 配置中给验收项目增加 `allow_hub_tasks: true`。起单人需要当前项目 Developer 权限。Draft MR 使用项目登记的 `issue_fork_project_id`，指向机器人名下的直接 fork。Issue/MR 评论使用原有 Webhook 和项目准入。
- 登录隔离 GitLab 后打开 `/-/real-hub`，使用第二个项目成员和独立的无权限账户核对隔离。验证停止、符合安全条件的重试、Control 重启后的状态和原会话续问。
- 从仓库根目录运行 `cd agent && python3 -B -m unittest discover -v`。GitLab 固定源码中运行 `node ./node_modules/jest/bin/jest.js --runInBand --ci spec/frontend/real_agent`，并构建 Rspack 前端。
- Control 的旧版回退沿用线上数据库。回退到未提供 Hub 的版本前先结清已接收的 Hub 任务，以免旧 Worker 读取这些任务。Hub 私有执行日志位于任务根目录的 `hub-jobs`，与 Issue/MR 执行日志独立。重新启用 Hub 后继续使用保留的数据。
- 从未记录显式授权的预览版升级时，保留会话和已确认的交付回执，旧任务以无写入授权恢复。继续交付时可在原会话发一条带授权的追加消息。
- 如果 Runtime 已恢复计算结果而 Hub 回执缺失，可由 Control 服务账号在当前版本目录运行 `python3 -B -m real_agent.retention --project <项目ID> --hub <会话ID> --retry-keep`，将已保存的结果登记回对应任务。

## 验收记录

独立验收记录应包括准确候选 SHA、GitLab 实例与账户角色、实际 RMC 文件或算例版本、Worker 结果、GitLab 对象和分支回读、恢复测试与最终独立审查结论。
