#!/usr/bin/env bash
# Manual acceptance. Run as an administrator only on an approved disposable
# fixture location with the existing Worker account and confirmed Docker budget.
set -euo pipefail
umask 077
base=${1:?usage: docker_acl_probe.sh /path/to/disposable-test-parent /path/to/worker-root}
worker_root=${2:?supply approved immutable Worker root}
test "$(id -u)" = 0
test "$(findmnt -nT "$base" -o FSTYPE)" = ext4
test -d "$worker_root"
agent=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
layout=$(python3 "$agent/real_agent/site_settings.py" "${RA_SITE_PROFILE:-}" shell)
eval "$layout"
worker=$WORKER_USER
runtime=$RUNTIME_USER
worker_id=$WORKER_UID
runtime_id=$RUNTIME_UID
runtime_gid=$RUNTIME_GID
test "$(id -u "$runtime"):$(id -g "$runtime")" = "$runtime_id:$runtime_gid"
test "$(id -u "$worker"):$(id -g "$worker")" = "$worker_id:$WORKER_GID"
image=$IMAGE
name=ra-worker-acl-probe-$$
root=$(mktemp -d "$base/worker-acl-XXXXXX")
docker=(runuser -u "$runtime" -- env -i PATH=/usr/bin:/bin /usr/bin/docker --host "unix://$DOCKER_SOCKET" --config "$root/empty-docker")
cleanup() {
    "${docker[@]}" rm -f "$name" >/dev/null 2>&1 || true
    printf 'Retained synthetic evidence in %s\n' "$root"
}
trap cleanup EXIT
chmod 0755 "$root"
worker_home=$root/worker
workspaces=$worker_home/workspaces
project=$workspaces/1
repo=$project/mr-1/repo
other=$project/mr-2/repo
runtime_home=$root/runtime
runtime_project=$runtime_home/environments/1
build=$runtime_project/mr-1/build
install -d -o "$worker" -g "$WORKER_GID" -m 0700 "$worker_home"
runuser -u "$worker" -- /bin/mkdir -p -m 0700 "$repo" "$other"
install -d -o "$runtime" -g "$runtime_gid" -m 0700 \
    "$runtime_home" "$runtime_home/environments" \
    "$runtime_project" "${build%/build}" "$build" "$root/empty-docker"
setfacl -m "u:$runtime_id:--x" "$worker_home" "$workspaces" "$project" "${repo%/repo}"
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
# Tiny fixture budget for the two GCC invocations. Run twice to verify build reuse.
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
        test ! -e "$5"
        export TMPDIR=/build
        if test "$1" = 1; then
            gcc -c /workspace/new/source.c -o /build/source.o
        else
            test -s /build/source.o
        fi
        gcc /build/source.o -o /build/probe
        /build/probe > /build/result
        test "$(cat /build/result)" = worker-created
    ' probe "$round" "$runtime_id" "$runtime_gid" "$other/source" "$DOCKER_SOCKET"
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
        test ! -e "$2"
        test ! -e "$3"
        test ! -e "$4"
    ' probe "$other/source" "$DOCKER_SOCKET" "$LAUNCHER_SOCKET" "$CONTROL_HOME"
stat -c '%u:%g %a %n' "$repo/new/source.c" "$build/result"
getfacl -nc "$repo/new" "$build/result"
printf '%s\n' 'PASS: Rootless Docker mapping, per-MR ACL, GCC, Worker readback and cache reuse'
