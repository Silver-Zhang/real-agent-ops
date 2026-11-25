#!/usr/bin/env bash
# Manual acceptance. Run as an administrator only on an approved disposable
# fixture location with the existing Worker account and confirmed Docker budget.
set -euo pipefail
umask 077
base=${1:?usage: docker_acl_probe.sh /data/disposable-test-parent /path/to/worker-root}
worker_root=${2:?supply approved immutable Worker root}
test "$(id -u)" = 0
test "$(findmnt -nT "$base" -o FSTYPE)" = ext4
test -d "$worker_root"
worker=real-agent-worker
runtime=real-agent-runtime
worker_id=$(id -u "$worker")
runtime_id=$(id -u "$runtime")
runtime_gid=$(id -g "$runtime")
test "$runtime_id" = 994
test "$runtime_gid" = 981
test "$worker_id" = 993
test "$(id -g "$worker")" = 979
image=registry.reallab.org.cn/thu-real/rmc/ci@sha256:8320e5859a150f13cb22d1495ccea02d9d1819aa95728c5042e52dec5e274544
name=ra-worker-acl-probe-$$
root=$(mktemp -d "$base/worker-acl-XXXXXX")
docker=(runuser -u "$runtime" -- env -i PATH=/usr/bin:/bin /usr/bin/docker --host unix:///run/user/994/docker.sock --config "$root/empty-docker")
cleanup() {
    "${docker[@]}" rm -f "$name" >/dev/null 2>&1 || true
    printf 'Retained synthetic evidence in %s\n' "$root"
}
trap cleanup EXIT
chmod 0755 "$root"
worker_home=$root/real-agent-worker
workspaces=$worker_home/workspaces
repo=$workspaces/496/mr-1/repo
other=$workspaces/496/mr-2/repo
build=$root/real-agent-runtime/environments/496/mr-1/build
install -d -o "$worker" -g 979 -m 0700 "$worker_home"
runuser -u "$worker" -- /bin/mkdir -p -m 0700 "$repo" "$other"
install -d -o "$runtime" -g "$runtime_gid" -m 0700 \
    "$root/real-agent-runtime" "$root/real-agent-runtime/environments" \
    "$root/real-agent-runtime/environments/496" "${build%/build}" "$build" "$root/empty-docker"
setfacl -m "u:$runtime_id:--x" "$worker_home" "$workspaces" "$workspaces/496" "$workspaces/496/mr-1"
setfacl -m "u:$runtime_id:rx,d:u:$runtime_id:rx,g::---,o::---,d:g::---,d:o::---" "$repo"
setfacl -m "u:$worker_id:rx,d:u:$worker_id:rx,g::---,o::---,d:g::---,d:o::---" "$build"
runuser -u "$worker" -- /bin/bash -euc '
    umask 077
    mkdir "$1/new"
    printf "%s\n" "#include <stdio.h>" "int main(void) { puts(\"worker-created\"); return 0; }" > "$1/new/source.c"
    printf other-mr > "$2/source"
' probe "$repo" "$other"
runuser -u "$runtime" -- /bin/sh -euc '
    test -r "$1/new/source.c"
    test ! -w "$1/new/source.c"
    test ! -r "$2/source"
' probe "$repo" "$other"
"${docker[@]}" image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$image" | grep -Fx "$image"
for round in 1 2; do
    "${docker[@]}" create --name "$name" --pull=never --network=none --read-only --cap-drop=ALL \
        --security-opt=no-new-privileges --cpus=1 --memory=256m --memory-swap=256m --pids-limit=32 \
        --cgroupns=private --user=0:0 --workdir=/build \
        --mount "type=bind,src=$repo,dst=/workspace,readonly" \
        --mount "type=bind,src=$build,dst=/build" --entrypoint /bin/sleep "$image" 60 >/dev/null
    "${docker[@]}" start "$name" >/dev/null
    "${docker[@]}" exec "$name" /bin/sh -euc '
        uid=$(awk "\$1 == 0 {print \$2}" /proc/self/uid_map)
        gid=$(awk "\$1 == 0 {print \$2}" /proc/self/gid_map)
        test "$uid" = "$2"; test "$gid" = "$3"
        cat /proc/self/uid_map /proc/self/gid_map
        test -r /workspace/new/source.c
        test ! -w /workspace/new/source.c
        test ! -e "$4"
        test ! -e /run/user/994/docker.sock
        export TMPDIR=/build
        if test "$1" = 1; then
            gcc -c /workspace/new/source.c -o /build/source.o
        else
            test -s /build/source.o
        fi
        gcc /build/source.o -o /build/probe
        /build/probe > /build/result
        test "$(cat /build/result)" = worker-created
    ' probe "$round" "$runtime_id" "$runtime_gid" "$other/source"
    "${docker[@]}" exec --user=1000:1000 "$name" /bin/sh -euc '
        id
        cat /proc/self/uid_map /proc/self/gid_map
        test ! -r /workspace/new/source.c
    '
    "${docker[@]}" stop --time 1 "$name" >/dev/null
    "${docker[@]}" rm "$name" >/dev/null
done
systemd-run --system --quiet --wait --collect --pipe --unit="real-agent-acl-probe-$$" \
    --property="User=$worker" --property="Group=$(id -gn "$worker")" \
    --property="RootDirectory=$worker_root" --property=ProtectSystem=strict \
    --property=PrivateNetwork=yes --property=NoNewPrivileges=yes \
    --property="BindReadOnlyPaths=$repo:/workspace $build:/build" \
    /bin/sh -euc '
        test -r /workspace/new/source.c
        test "$(cat /build/result)" = worker-created
        test ! -e "$1"
        test ! -e /run/user/994/docker.sock
        test ! -e /run/real-agent-worker-launch.sock
        test ! -e /data/real-agent-control
    ' probe "$other/source"
stat -c '%u:%g %a %n' "$repo/new/source.c" "$build/result"
getfacl -nc "$repo/new" "$build/result"
printf '%s\n' 'PASS: Rootless Docker mapping, per-MR ACL, GCC, Worker readback and cache reuse'
