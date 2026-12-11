# 服务与文件

Control 接收 GitLab 事件，检查项目和发起人，按评论 ID 登记任务。它负责排队、取消和向原讨论发出最终回复。受信任的 Worker 管理进程负责 Git、计算请求，并把公开的模型参数写入只读任务文件。它与 Control 共用 systemd 单元和服务预算。实际运行 Agent 的进程使用独立账号、RootFS 和任务专用 socket。systemd 在 Worker 启动时交付凭据。OpenCode 使用宿主机网络直连模型，Worker 按站点 URL 和 CA 通过 HTTPS 读取 GitLab。Runtime 计算容器继续使用独立的网络策略。

下图的目录名由站点 `deployment.toml` 推导。

```text
<control_home>/state/
  database/agent.sqlite3             任务、讨论和回执
  tasks/jobs/note-<id>/              执行记录、日志、补丁和兼容旧版的源码证据
  channels/<项目>/mr-<iid>/          启动请求、任务 socket、工作区基线
<worker_home>/
  cache/repos/<项目>.git/            已核实的 Git 历史及共享对象包
  workspaces/<项目>/mr-<iid>/
    repo/                            可编辑的检出、私有索引及本地提交
    home/                            Agent 原生会话
<runtime_home>/environments/<项目>/mr-<iid>/
  build/                             MR 打开期间复用的构建目录
  logs/                              计算输出及退出状态
<runtime_home>/results/<项目>/mr-<iid>/
  note-<评论 ID>/<文件名>             显式交付的结果，MR 清理后保留
<release_home>/
  releases/<提交>/                   程序、Worker RootFS、公共指令和 Skills
  dependencies/                      已获准的构建依赖
  deployment/                        当前切换检查点与上一可用版
```

新建 MR 工作区只链接已授权提交可达的对象。两个 MR 可以读取同一份历史，各自编辑、暂存和提交。Worker 账号对共享对象文件只有读权限。Runtime 只读挂载该 MR 的源码，可写挂载其 build。早期发布创建的独立检出继续使用原来的 Git 布局。在配置了独立文件系统的工作区，种子包提供兼容检出。

已合并或关闭的 MR 可以继续提问。Agent 使用 GitLab 工具查询，且不会检出旧源分支。仍打开的 MR 保留核验后的工作区，供后续改动和计算使用。

Issue 评论任务共用任务库和 `tasks/jobs/note-<id>/`，使用 `channels/<项目>/issue-<iid>/` 交接请求、`workspaces/<项目>/issue-<iid>/home/` 保存原生会话。同号 MR 使用自己的 `mr-<iid>` 目录。Issue 只读任务沿用 Worker 单元的挂载占位目录，执行时无需 Git 检出或计算租约。

需要发布改动时，用普通评论说明目标。Agent 在原讨论列出需要确认的文件、基线和目标。在同一讨论里确认后，平台校验发起人的权限、确认时的源分支和已冻结的补丁，再推送并回读远端 SHA。

[部署与回退](deployment.md) · [日常运维](operations.md) · [项目接入](projects.md)
