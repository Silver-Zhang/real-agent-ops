#!/bin/bash
# Inside the disposable guest. Install the supplied offline engine after staging the Worker OS.
set -euo pipefail
for archive in engine rootless; do
    tar -xf "/fixture/compute/$archive.tgz" -C /usr/bin --strip-components=1 --wildcards '*/*'
done
for tool in newuidmap newgidmap; do chmod 4755 "/usr/bin/$tool"; done
for map in subuid subgid; do
    grep -q "^$RUNTIME_USER:" "/etc/$map" || echo "$RUNTIME_USER:200000:65536" >> "/etc/$map"
done
# Rootless Docker cannot administer host AppArmor profiles. Give only the
# fixture Runtime user's manager an empty view of securityfs.
dropin=/etc/systemd/system/user@"$RUNTIME_UID".service.d
mkdir -p "$dropin"
printf '[Service]\nDelegate=yes\nTemporaryFileSystem=/sys/kernel/security:ro\n' > "$dropin/fixture.conf"
mkdir -p /etc/systemd/user
cat >/etc/systemd/user/fixture-docker.service <<'UNIT'
[Service]
Type=notify
NotifyAccess=all
Delegate=yes
ExecStart=/usr/bin/rootlesskit --state-dir=%t/dockerd-rootless --net=host --copy-up=/etc --copy-up=/run --propagation=rslave /usr/bin/dockerd --storage-driver=overlay2 --iptables=false --ip6tables=false --bridge=none --ip-forward=false --ip-masq=false
UNIT
systemctl daemon-reload
loginctl enable-linger "$RUNTIME_USER"
systemctl start "user@$RUNTIME_UID.service"
userctl() { runuser -u "$RUNTIME_USER" -- env XDG_RUNTIME_DIR="/run/user/$RUNTIME_UID" systemctl --user "$@"; }
userctl start fixture-docker || { journalctl --no-pager -n 40 _SYSTEMD_USER_UNIT=fixture-docker.service; exit 1; }
runuser -u "$RUNTIME_USER" -- docker -H "unix://$DOCKER_SOCKET" pull "$(cat /fixture/compute/image)"
runuser -u "$RUNTIME_USER" -- docker -H "unix://$DOCKER_SOCKET" run --rm --network=none \
    --cpus=1 --memory=512m --pids-limit=96 "$(cat /fixture/compute/image)" \
    /bin/sh -ec 'cmake --version; printf "%s\n" "int main() { return 0; }" >/tmp/check.cpp; c++ /tmp/check.cpp -o /tmp/check; /tmp/check'
