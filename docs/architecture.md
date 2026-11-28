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

评论第一行写 `workspace: none`，可要求 Agent 只查 GitLab。例如在下一行写 `@real-agent 请检查这个 Job 的日志`。此模式给工具临时的空工作目录，保留任务日志和讨论回复。涉及上次未提交的修改时，用普通评论进入原 MR 工作区。

需要推送时，在评论首行写 `publish-source: ["src/check.cpp"]`，或用 `publish-draft: ["src/check.cpp"]` 请求独立 Draft MR。下一行 @ Agent 说明工作要求。Worker 管理进程校验授权文件、当前 Developer 权限和 MR 源分支，以已确认的提交为基线推送，再读回远端 SHA。失去确认时保留发布记录供复核。

[部署与回退](deployment.md) · [日常运维](operations.md) · [项目接入](projects.md)
