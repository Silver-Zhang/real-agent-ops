# Stage 4.5 人工部署与联调（未执行）

> 本文保留当时版本的操作记录。当前部署、验收与回退入口见[REAL Agent 运维手册](real-agent.md)。

本轮只开发和本地测试；Server 29 的 S4.4 实机验收结果来自用户说明。
独立审查通过前不运行本指南的变更步骤。不修改 real-agent.service、系统 Docker 或 Slurm。

## 固定发布与回退

补修程序固定 `/data/real-agent-compute/releases/s4.5-r2`，保留 s4.5-r1 和 s4.4-r1，不使用 current 链接。
目录 root:root 0555、文件 root:root 0444，RELEASE_COMMIT 绑定批准的完整 SHA，逐文件校验。
用 `namei -l` 检查整个祖先链均 root 拥有且服务账户不可写，防止通过替换目录修改程序。
宿主 Python 用 -B -s -P，固定 PYTHONPATH，不加载用户 site 或 cwd，不在发布目录生成缓存。
日志、状态与缓存在 /data；仅 unit 和 /run IPC 通道留在标准位置。

## Runtime 服务与容量

模板使用 ProtectHome=tmpfs 隐藏 /home、/root、/run/user，BindReadOnlyPaths 只重新暴露
`/run/user/994/docker.sock`。RuntimeDirectory 自动重建 compute 通道，UID 994、属组 compute，
组成员仅可信 broker。该组不能访问 Runtime Home。实际 systemd mount namespace 仍须人工验证。
停止 Runtime 会取消当前容器；控制组清理只作用于 Python/CLI，不包括独立的 Rootless daemon。
重启先恢复/终止遗留容器，不重放任务。失败重启有限速，不能删状态文件来解锁。

可用 --storage-policy 指定 root 管理的 JSON：task_bytes、cache_bytes、total_bytes、
min_free_bytes、max_entries，均为正整数。默认 64 MiB/任务、512 MiB cache、2 GiB 总状态、
至少 1 GiB 余量；运行中每 5 秒监测，超过停止任务，保留现场；新任务超限拒绝。
这是应用层采样与准入控制，不能限制采样间隔内的写入，不是文件系统硬配额。
启用不可信代码前，管理员必须在独立数据文件系统/项目配额上另行落实硬限制并读回验证。

没有自动删除。停止 compute Python 服务、确认无活动/残留任务后，以 Runtime 用户运行：

```bash
/usr/bin/python3 -B -s -P -m real_agent.storage /data/real-agent-runtime/compute report
/usr/bin/python3 -B -s -P -m real_agent.storage /data/real-agent-runtime/compute plan
```

先人工审查 plan 的路径与字节，再用 `apply --approve-plan <完整plan_id>` 明确确认。
工具持有与 Runtime 相同的排他锁，活动服务存在就拒绝；计划变化拒绝执行。
只清理终态已知任务的可重建 cache/sources；tasks、救援、日志、未知缓存和审计从不自动删除。
每次执行在 maintenance 下保留 started/completed 审计，部分失败不能自动继续或抹去证据。

## 当前禁止自动执行

不接入正式 RMC、大规模源码、核数据或高负载任务；计算上限保持 2 CPU、2 GiB、128 PID、300 秒。
生产安装、真实模型授权、文件系统硬配额和跨 UID 验收必须由用户人工执行并记录。

## 程序、账号与密钥分离

先在管理员终端只读确认：

```bash
id real-agent
id real-agent-exec
id real-agent-runtime
stat -c '%a %U:%G %n' /data/real-agent-exec /data/real-agent-runtime
findmnt -T /data -o TARGET,FSTYPE,OPTIONS
systemctl is-active real-agent
systemctl is-active slurmd
```

本轮给定 exec=995/runtime=994，control UID 须实读；默认模板按 997 鉴权，若不同，只调整新增
broker 的 --control-uid，不能改旧账户或放宽为任意 UID。还要确认 /data 及发布祖先不允许这些账户写。
本机 Bubblewrap 0.9.0 已做真实测试；Server 29 的 user namespace/AppArmor 条件仍待人工验证。
若 namespace 创建失败，停止；不禁用 AppArmor、不加特权容器、不将 Socket 暴露给模型。

只有经过用户批准的变更窗口才创建/补充新组：

- real-agent-compute：Runtime unit 的 primary group；可信 exec 是成员，control 不是成员。
- real-agent-broker：Broker unit 的 primary group；control 是成员，Runtime 不是成员。
- exec unit 的 supplementary groups 包含 real-agent-exec（读私有配置）和 real-agent-compute。

/Run 通道由新增 unit 的 RuntimeDirectory 创建，禁止手工 chmod Home。新进程才获得新组成员关系。
用 namei 检查 Socket 全路径，结合实际 RPC 鉴权，不能把 test -r 当作验收。

管理员把已审查的离线代码包放在独立 staging，绑定批准完整 SHA；不复制原有 .env、用户 Home、
GitLab 数据、SSH 材料、数据库或整个工作区。安装目录不可覆盖，文件校验后才启动：

```bash
set -eu
s45_candidate=REPLACE_WITH_APPROVED_FULL_40_HEX_SHA
s45_stage=/data/real-agent-staging/$s45_candidate
s45_release=/data/real-agent-compute/releases/s4.5-r2
# 先人工确认 candidate/staging 内容和 SHA256 清单；不能使用未审查 HEAD。
test ! -e "$s45_release"
test -d "$s45_stage/agent/real_agent"
sudo install -d -o root -g root -m 0555 "$s45_release/real_agent" "$s45_release/tools"
for s45_file in "$s45_stage"/agent/real_agent/*.py; do
  sudo install -o root -g root -m 0444 "$s45_file" "$s45_release/real_agent/"
done
sudo install -o root -g root -m 0444 "$s45_stage/agent/tools/local_compute_smoke.py" "$s45_release/tools/"
# verified-opencode 必须是官方固定版本、核对摘要后的解压产物。
sudo install -o root -g root -m 0555 "$s45_stage/verified-opencode/opencode" "$s45_release/tools/opencode"
printf '%s\n' "$s45_candidate" | sudo tee "$s45_release/RELEASE_COMMIT" >/dev/null
sudo chmod 0444 "$s45_release/RELEASE_COMMIT"
namei -l "$s45_release/real_agent/broker.py"
sudo find "$s45_release" \( ! -user root -o ! -group root -o -perm /0222 -o -type l \) -print
sha256sum "$s45_release/tools/opencode"
```

目录 root:root 0555；Python/JSON 文本 root:root 0444；**原生 OpenCode 必须 0555 可执行**。
不安装 __pycache__。find 必须无输出；逐文件哈希必须匹配批准包，RootConfig/binary/program
的祖先链还会由 Broker 启动检查。只读程序不意味着用户可以替换其可写父目录。

固定 OpenCode v1.19.5，官方下载地址：
https://github.com/anomalyco/opencode/releases/download/v1.19.5/opencode-linux-x64-baseline.tar.gz

```text
压缩包 SHA256 = 17c200fd4b2289954cc01552559f9b6d03ec157b2ddfb5eb54144f491656333d
二进制 SHA256 = 7df4e4136301f16589b0f30bf91a61380fca5f8ef22dd36570f5ebe1d4ec802c
```

不运行远程安装脚本，不修改 /usr/bin/opencode 或个人 OpenCode 配置。新版本必须另行审查和回归，
不自动更新。实际 CLI/config 依据见 [S4.5 设计](../docs/real-agent-stage45.md)。

## 文件系统硬配额前置条件

应用限额不是硬配额。正式模型/不可信任务接入前，由管理员先选择独立文件系统或项目 quota，
分别约束可写 cache、任务 scratch、Git mirrors 和审计/救援；审计应有保留余量，不得让 cache
突发写满后连状态都无法落盘。确认实际 filesystem/项目剩余量，而不是仅看 df 或 disk_usage。
本指南不授权对共享 /data 重格式化、重挂载或修改 Slurm 所在文件系统。
没有确认硬配额时只能做管理员观察下的受控合成测试，不能声称已实现完整磁盘隔离。
容量不足的正确处理是拒绝新任务、停服务后审查 GC 计划或另行申请容量，不能删除救援/审计记录。

## 安装新增服务（用户人工执行）

先保留并确认 S4.4 活动任务终态，停止旧的 compute Python 进程；不停止 Rootless Docker daemon。
只安装/更新新增 real-agent-compute、real-agent-broker、real-agent-pilot，原有 real-agent.service
文件和运行进程都保持不变。新的 Runtime 必须先升级，因为 Broker 需要持久 fence RPC。

1. Runtime 状态沿用 /data/real-agent-runtime/compute；Broker 根 /data/real-agent-exec/broker；
   pilot 根 /data/real-agent-pilot。分别由 994、995、control 拥有且 0700，不能互开 Home 权限。
2. /etc/real-agent-exec/broker.json 从 broker.example.json 复制至私有配置：root:real-agent-exec 0640。
   整个父目录 root 拥有且不可组写。项目 ID/path/remote 三者填真实**测试项目**，绝不放 RMC。
3. 批准的模型 HTTPS endpoint、model 和 key 只在该私有 Broker 配置内。当前只接 OpenAI-compatible
   Chat Completions，外部真实模型的授权、费用、网络与效果需人工确认；不读取或复用个人 OpenCode auth。
   模型只看到本地别名和无特权 dummy key。不要将真实 key 放进 prompt、URL、终端参数或仓库。
4. 为可信 exec 配置仅能读该测试项目的 Git 凭据/helper 或专用只读 deploy key，固定主机信任且
   GIT_TERMINAL_PROMPT=0；不要内嵌 URL Token。模型的 .git/SSH/Home 均不可见。
5. /etc/real-agent-pilot/agent.env 从 pilot.env.example 复制，root:real-agent 0640。使用独立试点机器人/
   测试项目凭据，按实际 bot username/user ID 配置；不要复用或展示生产 PAT。允许作者仅人工测试账户。
6. unit 文件需核对本地路径、组、UID、资源与配额后由管理员安装，先 systemd-analyze verify，
   再只启动新增 compute、broker，最后 pilot。daemon-reload 不等于部署验收。

新增服务的日志均在其 /data 根的 service.log；只读导出脱敏摘要，不能 cat 私有配置。
Broker 入口检查实际 cgroup v2：CPU≤2、memory≤2 GiB、pids≤128；无限或缺失则拒绝。
控制服务、Broker/模型、Runtime Python 与计算容器是各自预算，**不是整机共用 2 CPU**。
共享 Slurm 环境应按 [预算表](../docs/real-agent-stage45.md) 审核合计开销；本轮不改 Slurm/Docker 预算。

## Runtime 与隔离层人工验收

从新进程分别核对：

```bash
stat -c '%a %U:%G %n' /run/real-agent-compute /run/real-agent-compute/runtime.sock
stat -c '%a %U:%G %n' /run/real-agent-broker /run/real-agent-broker/broker.sock
sudo -u real-agent-exec test ! -r /run/user/994/docker.sock
sudo -u real-agent-runtime test ! -r /data/real-agent-exec
sudo -u real-agent-exec test ! -r /data/real-agent-runtime
sudo -u real-agent-exec test ! -w /data/real-agent-compute/releases/s4.5-r2/real_agent/broker.py
sudo -u real-agent-runtime test ! -w /data/real-agent-compute/releases/s4.5-r2/real_agent/local_runtime.py
systemctl show real-agent-compute -p MainPID -p ActiveState -p MemoryMax -p CPUQuotaPerSecUSec -p TasksMax
systemctl show real-agent-broker -p MainPID -p ActiveState -p MemoryMax -p CPUQuotaPerSecUSec -p TasksMax
```

在 compute 的实际 mount namespace 内确认只有 /run/user/994/docker.sock 可见，其余 /run/user
及 Home 不暴露；根据 MainPID 由管理员只读 nsenter 查询，不通过扩大 ProtectHome 范围绕过失败。
先运行 S4.4 的合成 local_compute_smoke.py（使用新 release 的固定 PYTHONPATH），记录实际
Socket、缓存、cgroup 与停止/恢复结果，再接 Broker。禁止把旧 mock Docker 回归写成此处实机验收。

在同一版本/同一服务权限环境运行真实沙箱回归或等价受控探针：宿主合成 sentinel、其他 MR、
两级服务 Socket、Broker 程序、环境中合成凭据均不可读；源码视图不可写；只有 MCP 能改当前源码；
ptrace/setns/unshare 拒绝；取消后 fork/setsid 后代不再运行。源码导出期间写工具必须等待同一锁。
若任何一项失败，不启用真实模型，不靠 permission/prompt 声明安全。

## GitLab 测试项目端到端验收

保持 RA_DRY_RUN=true 首先验证接单、基线和私有结果，确认后由用户明确批准仅将**新 pilot**
切换为 live；不改原 real-agent 服务或生产 RMC webhook。测试项目开启 Note Hook，目标是
http://192.168.9.29:18081/webhook/gitlab，Secret 与 pilot 私有 env 对应。仅允许 Server 74 来源和
测试项目/人工作者；继承的内网 HTTP 不是 TLS 保护，不能把新端口开放到其他不可信网络。
若需 TLS/防火墙变更，另行制定授权方案，本轮不直接修改。

从测试 MR 或 Issue 用自然语言 @实际试点 bot，例如“修正这个合成函数的返回值，并说明你怎样验证”。
不要求用户提供 shell 命令；由 OpenCode 自主分析、决定编辑和计算。记录：

- webhook note/discussion ID、API 确认的基线与源码快照；重复 webhook 不重复执行/回复。
- 当前 MR 的代码修改、preimage/rescue、audit、冻结 changes.patch 和运行日志；原项目未自动 push。
- 自主计算的真实镜像/命令/限制/source_sha256/退出码；未调用计算时不能声称测试通过。
- 不同 MR/Issue 的源码、上下文、缓存和结果不混用；同 MR 的下一条任务看到已保留修改。
- 取消（含接纳前竞态）、AI/容器超时、服务重启、模型拒绝、权限拒绝、容量不足和清理失败。
  清理不明必须阻止新任务，控制/发送结果不明进入 needs_review，不自动重放 AI 或回复。
- 重启后读取已有状态/CLI 日志/冻结补丁，不重新运行已完成或中断 note；检查原 real-agent 与 Slurm 正常。

管理 RPC 可由 control 身份用 RuntimeClient(expected_uid=995).call 调用 status/logs/artifact/cancel/fence，
参数 note_id 必须为正整数；模型没有该管理通道。artifact 包含指定 note 结束时的完整源码
source.tar、evidence.json 清单及 changes.patch；包含该 MR 已累积的未提交修改。
归档为原始字节依据，每个文件和已删除的 HEAD 文件均有 SHA256。补丁使用隔离 Git Index
覆盖新增/修改/删除/二进制，不写真实 Index。默认返回清单与 UTF-8 补丁预览；用
artifact(note_id, member="source.tar"|"changes.patch"|"evidence.json", offset=...) 每页取
64 KiB data_base64，直到空页；按 evidence 中的 SHA256 校验，不能将预览作为原始字节。
读取、重复交付与启动恢复均校验冻结内容；后续 note 不改变已有证据。日志每页 64 KiB。
MR 有本地 WIP/提交而上游基线变更时会保守拒绝；需要人工选择保留、同步或救援，不能自动 reset。

## 停止、回退及证据

先取消活动 note，确认两级终态和无残留容器，再停止新 pilot、Broker、compute；原服务均不动。
停止使用 control-group 清理 Python/CLI，bwrap 的 die-with-parent 终止模型 namespace 后代；
Rootless daemon 不在该控制组。若 Stop 超时，保留状态、日志和 rescue，不能删记录来解锁。
下一次启动 Broker 会先 fence 遗留 compute ID，未确认终态就拒绝启动；源回滚不明须先人工审查。

回退时不删除/改写 /data 状态，不覆盖 s4.4-r1，不降级数据库。先停 Broker/pilot；如需回到
S4.4 compute，仅将新 compute unit 的程序 WorkingDirectory/PYTHONPATH/ReadOnlyPaths 指回
保留的 s4.4-r1，继续保留已修复的 ProtectHome=tmpfs + 单 Socket bind 与 /run 创建机制。
S4.5 Broker 在旧 Runtime 上不能运行。取消 tombstone 属于终态，旧 Runtime 不会重放它。
未完成目录和救援只读保留；缓存清理仍需独立精确计划与用户确认。

每次实际部署另建 OPS 记录：批准 SHA、逐文件/二进制哈希、账号/权限、硬配额读回、时间线、
原始命令/退出码、脱敏日志、模型网关与费用授权、scope、取消/恢复和旧服务状态。
完成后由用户确认，再决定是否同步 CURRENT_STATE；本轮开发记录不冒充实机部署结果。

## S4.5-r2 数据完整性与失败恢复验收

补修不改变以上资源上限。三个模板仅更新固定 release 路径，继续 root 拥有只读部署；
不要覆盖 r1。先用合成仓库验证新增文件、修改、删除、二进制及连续两条 note：
归档逐文件校验、补丁可还原、真实 Workspace Index 的字节与 mtime 不变；重启仍读取旧 note。
证据为完整源码 ≤32 MiB/4000 文件、归档 ≤40 MiB、补丁/清单各 ≤1 MiB，任务证据合计
≤128 MiB；超限、写入失败、不完整快照均失败并 needs_review，源码/救援/日志保留。

edit-intent 记录 transaction、before/after SHA256、preimage 路径；complete 审计落盘后才完成。
启动逐条扫描 audit.jsonl 的未闭合事务：验证 preimage，当前字节精确等于 before 或 after 时
仅追加 recovered-before/applied，不修改源码，新 note 重新导出 view。遇到未知字节、损坏/
截断审计、未确认临时文件或旧版未闭合意图，保留证据并写 WORKSPACE-REVIEW，阻止启动。

EXECUTION-REVIEW/BROKER-REVIEW 是副作用开始前持久写入的未确认标记；清理阶段分别尝试
停止沙箱、fence 计算、关闭模型网关与 JobServer、确认终态、fsync 日志，任何阶段异常均
锁定 cleanup_blocked，取消阶段异常同样通过 CLEANUP-REVIEW 锁定。不得把重启当作清理成功。
证据异常写 EVIDENCE-REVIEW；发送端仅接受有已确认冻结证据的成功结果。启动发现这些标记
或 cleanup_blocked 即拒绝服务，不自动重放任务或删除标记。

人工恢复须先停新 pilot/Broker，确认沙箱和 Runtime 任务都已终止，离线保护完整 job、
Workspace、rescue、audit、日志及其哈希，逐项确定源码与计算的实际结果。不能通过删审计/
删标记直接解锁；本轮未提供自动解除审查工具，恢复决策和后续修复必须另行审查与授权。
旧 r1 成功记录没有完整冻结清单，r2 不从后来源码补造旧 note 证据，也不重新交付旧成功。
若旧根存在这类记录或未确认标记，启动会拒绝。管理员可在保全旧根与 WIP、记录迁移决定后，
批准一个全新的私有测试根，并同步修改新增 unit 的 ReadWritePaths/日志和 broker.json.root；
不得丢弃或覆盖旧 Workspace。回退 r1 只能离线诊断旧数据，不能恢复 AI 接单而重新引入已知缺陷。

最后再做故障注入：四个编辑中断点、证据落盘/限额失败、沙箱停止、JobServer 关闭、计算
fence、日志持久化失败；每次确认失败结果无成功正文，当前进程和重启后均不接纳新任务。
实际外部模型、Server 29 跨 UID/systemd 和硬配额仍待独立审查后人工验收，本轮未执行。
