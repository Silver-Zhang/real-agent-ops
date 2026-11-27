# 构建 Worker 底座

首次安装或更新系统依赖时，在 Ubuntu 构建机准备 Ubuntu 24.04 amd64 根文件系统和锁定的 OpenCode 二进制。构建机需要 `mmdebstrap`、`ubuntu-keyring` 以及受信的 Ubuntu 软件源。以下命令使用已固定的 Ubuntu 签名快照，从发布锁读取 OpenCode 版本、下载地址和 SHA-256。 [OpenCode 发布锁](../agent/real_agent/opencode.lock.json)

在构建机的管理员终端，从已审查、由 root 管理的发布源码目录执行。使用另一份站点配置时，将 `RA_SITE_PROFILE` 指向 root 管理的绝对路径。

```bash
set -eu
umask 077
IFS=$'\t' read -r version url archive_sha binary_sha < <(python3 - agent/real_agent/opencode.lock.json <<'PYCODE'
import json
import sys

lock = json.load(open(sys.argv[1]))
print(lock["version"], lock["archive_url"], lock["archive_sha256"], lock["binary_sha256"], sep="\t")
PYCODE
)
release_home=$(python3 -I agent/real_agent/site_settings.py "${RA_SITE_PROFILE:-$PWD/deployment.toml}" get RELEASE_HOME)
install -d -m 0700 "$release_home/build-inputs"
input=$(mktemp -d "$release_home/build-inputs/worker-base.XXXXXXXX")
snapshot=20261118T000000Z
mirror="https://snapshot.ubuntu.com/ubuntu/$snapshot"

mmdebstrap --mode=root --variant=minbase --architectures=amd64 \
  --keyring=/usr/share/keyrings/ubuntu-archive-keyring.gpg \
  --include=bash,git,curl,python3,python3.12,findutils,grep,sed,ripgrep,libstdc++6,ca-certificates,util-linux,mount \
  noble "$input/base" "deb $mirror noble main universe" \
  "deb $mirror noble-updates main universe" "deb $mirror noble-security main universe"

curl --fail --location --proto '=https' --proto-redir '=https' \
  -o "$input/opencode.tgz" \
  "$url"
(cd "$input" && printf '%s  %s\n' \
  "$archive_sha" opencode.tgz | sha256sum -c -)
tar -xOzf "$input/opencode.tgz" opencode > "$input/opencode"
(cd "$input" && printf '%s  %s\n' \
  "$binary_sha" opencode | sha256sum -c -)
chmod 0555 "$input/opencode"
printf 'Worker base: %s\nOpenCode %s: %s\n' "$input/base" "$version" "$input/opencode"
```

将核对后的两个路径作为发布工具输入。记录快照时间、包清单、构建工具版本和二进制摘要。变更快照或二进制后，在隔离环境重新验收。

安装时，`prepare.sh rootfs` 写入平台程序、最小账号文件、运行工具和公共规则，并做离线冒烟检查。管理员在已发布的绝对目录中核对文件和权限。

```bash
sha256sum --quiet -c SHA256SUMS
find worker-root -xdev -printf '%y %m %U:%G %p %l\n' | LC_ALL=C sort | cmp - WORKER_LAYOUT
```

[部署与回退](deployment.md) · [发布暂存脚本](../agent/tools/stage_release.sh) · [Worker 准备脚本](../agent/tools/prepare.sh)
