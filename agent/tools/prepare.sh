#!/usr/bin/env bash
# Administrator-only preparation for an authorized project. Does not install
# units, change account membership, or start services.
set -euo pipefail
umask 077

fail() { printf 'Worker preparation: %s\n' "$*" >&2; exit 1; }

trusted_ancestry() {
    local dir=$1 mode
    [[ $dir == /* && $dir == "$(realpath -e -- "$dir")" ]] || fail "expected a canonical directory: $dir"
    while :; do
        [[ -d $dir && $(stat -c %u -- "$dir") == 0 ]] || fail "expected root-owned directory: $dir"
        mode=$(stat -c %a -- "$dir")
        (( (8#$mode & 022) == 0 )) || fail "directory writable by group or others: $dir"
        [[ $dir == / ]] && break
        dir=$(dirname -- "$dir")
    done
}

ensure_dir() {
    local path=$1 uid=$2 gid=$3 mode=$4
    if [[ -e $path || -L $path ]]; then
        [[ ! -L $path && -d $path && $(stat -c '%u:%g:%a' -- "$path") == "$uid:$gid:${mode#0}" ]] ||
            fail "existing directory has unexpected ownership or mode: $path"
    else
        install -d -o "$uid" -g "$gid" -m "$mode" -- "$path"
    fi
}

prepare_rootfs() {
    local root=$1 binary=$2
    local agent expected
    agent=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
    expected=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["binary_sha256"])' \
        "$agent/real_agent/opencode.lock.json")
    trusted_ancestry "$root/opt"
    [[ $root != / && $root != /data/real-agent-compute/releases/* ]] ||
        fail "use an offline staging rootfs outside the release tree"
    [[ -f $binary && $(sha256sum < "$binary" | cut -d ' ' -f 1) == "$expected" ]] ||
        fail "OpenCode checksum does not match the release lock"
    [[ ! -e $root/opt/real-agent && ! -L $root/opt/real-agent ]] || fail "existing Worker payload"
    install -d -o 0 -g 0 -m 0755 -- "$root/opt/real-agent/bin" "$root/opt/real-agent/lib/real_agent"
    local file name worker_config=$agent/deploy/worker
    for file in __init__.py worker_runner.py agent_backend.py sandbox_client.py compute_terminal.py; do
        install -o 0 -g 0 -m 0444 -- "$agent/real_agent/$file" "$root/opt/real-agent/lib/real_agent/$file"
    done
    install -d -o 0 -g 0 -m 0755 -- "$root/opt/real-agent/share/skills"
    install -o 0 -g 0 -m 0444 -- "$worker_config/Agent.md" "$root/opt/real-agent/share/AGENTS.md"
    if [[ -d $worker_config/skills ]]; then
        local unsupported
        unsupported=$(find "$worker_config/skills" ! -type d ! -type f -print -quit)
        [[ -z $unsupported ]] || fail "shared Skills must contain only directories and regular files"
        cp -R -- "$worker_config/skills/." "$root/opt/real-agent/share/skills/"
        find "$root/opt/real-agent/share/skills" -type d -exec chmod 0555 {} +
        find "$root/opt/real-agent/share/skills" -type f -perm /111 -exec chmod 0555 {} +
        find "$root/opt/real-agent/share/skills" -type f ! -perm /111 -exec chmod 0444 {} +
    fi
    install -o 0 -g 0 -m 0555 -- "$binary" "$root/opt/real-agent/opencode"
    install -o 0 -g 0 -m 0555 -- "$agent/tools/ra-compute" "$root/opt/real-agent/bin/ra-compute"
    install -o 0 -g 0 -m 0555 -- "$agent/tools/ra-discussions" "$root/opt/real-agent/bin/ra-discussions"
    install -o 0 -g 0 -m 0555 -- "$agent/tools/ra-publish" "$root/opt/real-agent/bin/ra-publish"
    install -o 0 -g 0 -m 0555 -- "$agent/tools/worker-namespace" "$root/opt/real-agent/bin/worker-namespace"
    for name in workspace control build home home/agent tmp proc dev; do
        [[ ! -L $root/$name && ( ! -e $root/$name || -d $root/$name ) ]] ||
            fail "invalid RootFS mount point: $name"
        if [[ ! -e $root/$name ]]; then
            install -d -o 0 -g 0 -m 0755 -- "$root/$name"
        fi
    done

    # Pin the backing directories systemd would otherwise create at first start.
    local mode
    for name in run sys root var; do
        if [[ -e $root/$name || -L $root/$name ]]; then
            trusted_ancestry "$root/$name"
            continue
        fi
        case "$name" in
            run|sys) mode=0555 ;;
            root) mode=0750 ;;
            var) mode=0755 ;;
        esac
        install -d -o 0 -g 0 -m "$mode" -- "$root/$name"
    done

    # Git needs /dev/null even during --version. Supply the minimum device
    # view for the offline smoke test, mirroring PrivateDevices in the unit.
    # These mounts disappear with the private namespace.
    unshare --mount --pid --fork --kill-child --propagation private /bin/bash -ec '
        root=$1
        ulimit -c 0
        mount -t proc -o nosuid,nodev,noexec,hidepid=2,subset=pid proc "$root/proc"
        mount -t tmpfs -o "nosuid,nodev,mode=0700,uid=$2,gid=$3,size=16M" tmpfs "$root/home/agent"
        mount -t tmpfs -o nosuid,nodev,mode=1777,size=16M tmpfs "$root/tmp"
        mount -t tmpfs -o nosuid,noexec,mode=0755 tmpfs "$root/dev"
        for device in null zero random urandom; do
            touch "$root/dev/$device"
            mount --bind "/dev/$device" "$root/dev/$device"
        done
        exec env -i PATH=/opt/real-agent/bin:/usr/bin:/bin HOME=/home/agent PYTHONPATH=/opt/real-agent/lib \
            /usr/sbin/chroot --userspec="$2:$3" --groups="$3" "$root" /bin/sh -ec "$4"
    ' smoke "$root" "$worker_uid" "$worker_gid" '
        cd /workspace
        /bin/bash -c "exit 0"
        git --version
        for tool in unshare mount setpriv; do test -x "/usr/bin/$tool"; done
        test "$(id -un)" = real-agent-worker
        test "$(id -gn)" = real-agent-worker
        for tool in find grep sed; do command -v "$tool"; done
        rg --version
        /usr/bin/python3 -B -s -P -c "import http.server, ssl, socket, termios, real_agent.worker_runner"
        /opt/real-agent/opencode --version
        ra-compute --help
        ra-discussions --help
        ra-publish --help
    '

}

private_worker_dir() {
    local directory=$1
    [[ -d $directory && ! -L $directory ]] || fail "unsafe Worker directory: $directory"
    local attributes
    attributes=$(stat -c '%u:%g:%a' -- "$directory")
    [[ $attributes == 993:979:700 || $attributes == 993:979:710 ]] ||
        fail "expected a private Worker directory: $directory"
}

check_traversal_dir() {
    local path=$1 acl
    private_worker_dir "$path"
    acl=$(getfacl -cpn -- "$path" | sed '/^$/d' | LC_ALL=C sort)
    [[ $acl == $'group::---\nother::---\nuser::rwx' ||
       $acl == $'group::---\nmask::--x\nother::---\nuser:994:--x\nuser::rwx' ||
       $acl == $'group::---\nmask::--x\nother::---\nuser:994:--x\nuser:997:--x\nuser::rwx' ]] ||
        fail "existing ancestor ACL requires review: $path"
}

check_unshared_entries() (
    shopt -s dotglob nullglob
    local parent=$1 allowed=$2 path owner mode
    for path in "$parent"/*; do
        [[ $path == "$allowed" ]] && continue
        [[ ! -L $path && ( -f $path || -d $path ) ]] || fail "unexpected unshared entry: $path"
        read -r owner mode < <(stat -c '%u %a' -- "$path")
        [[ $owner == 0 || $owner == 993 ]] || fail "unexpected owner on unshared entry: $path"
        if (( (8#$mode & 077) != 0 )); then
            # Already-authorized project/MR parents expose only named traversal.
            [[ $parent != "$worker_home" && -d $path && $mode == 710 ]] ||
                fail "unshared entry would become reachable: $path"
            check_traversal_dir "$path"
        fi
    done
)

# This helper runs after setpriv has dropped every supplementary group.
# Existing project contents are never recursively modified.
if [[ ${1-} == enroll-owner ]]; then
    [[ $# == 3 && $3 =~ ^[1-9][0-9]{0,14}$ ]] || fail "invalid project"
    case $2 in
    worker)
        [[ $(id -u):$(id -g) == 993:979 ]] || fail "Worker credentials required"
        worker_home=/data/real-agent-worker
        workspaces=$worker_home/workspaces
        check_traversal_dir "$worker_home"
        for parent in "$workspaces" "$workspaces/$3"; do
            if [[ ! -e $parent && ! -L $parent ]]; then mkdir -m 0700 -- "$parent"; fi
            check_traversal_dir "$parent"
        done
        check_unshared_entries "$worker_home" "$workspaces"
        check_unshared_entries "$workspaces" "$workspaces/$3"
        check_unshared_entries "$workspaces/$3" ""
        setfacl -m u:997:--x,u:994:--x,g::---,o::---,m::--x -- "$worker_home" "$workspaces" "$workspaces/$3"
        ;;
    runtime)
        [[ $(id -u):$(id -g) == 994:981 ]] || fail "Runtime credentials required"
        parent=/data/real-agent-runtime
        ensure_dir "$parent" 994 981 0700
        for name in runtime-state environments "environments/$3"; do
            ensure_dir "$parent/$name" 994 981 0700
        done
        ;;
    control)
        [[ $(id -u):$(id -g) == 997:983 ]] || fail "Control credentials required"
        parent=/data/real-agent-control
        ensure_dir "$parent" 997 983 0700
        for name in state state/database state/logs state/channels "state/channels/$3"; do
            ensure_dir "$parent/$name" 997 983 0700
        done
        ;;
    *) fail "unknown owner" ;;
    esac
    exit 0
fi

[[ $(id -u) == 0 ]] || fail "run under an approved administrator account"
[[ $(id -u real-agent-control) == 997 && $(id -g real-agent-control) == 983 &&
    $(getent group real-agent-control | cut -d : -f 3) == 983 ]] || fail "expected real-agent-control 997:983"
[[ $(id -u real-agent-runtime) == 994 && $(id -g real-agent-runtime) == 981 &&
    $(getent group real-agent-runtime | cut -d : -f 3) == 981 ]] || fail "expected real-agent-runtime 994:981"
worker_uid=$(id -u real-agent-worker)
worker_gid=$(id -g real-agent-worker)
[[ $worker_uid == 993 && $worker_gid == 979 &&
    $(getent group real-agent-worker | cut -d : -f 3) == "$worker_gid" ]] || fail "expected a separate Worker"

case ${1-} in
    rootfs) [[ $# == 3 ]] || fail "usage: prepare.sh rootfs STAGED_ROOTFS VERIFIED_OPENCODE"
            prepare_rootfs "$2" "$3" ;;
    dependency-cache)
        [[ $# == 1 ]] || fail "usage: prepare.sh dependency-cache"
        trusted_ancestry /data/real-agent-compute
        cache=/data/real-agent-compute/dependencies
        if [[ ! -e $cache && ! -L $cache ]]; then
            mkdir -m 0700 -- "$cache"
            # A named Runtime UID also works for the rootless daemon without supplementary groups.
            setfacl --set 'u::rwx,u:994:r-x,g::---,m::r-x,o::---' -- "$cache"
            setfacl -d --set 'u::rwx,u:994:r-x,g::---,m::r-x,o::---' -- "$cache"
            chown 997:983 -- "$cache"
        fi
        [[ -d $cache && ! -L $cache && $(stat -c '%u:%g:%a' -- "$cache") == 997:983:750 ]] ||
            fail "unexpected dependency cache"
        acl=$(getfacl -cpn -- "$cache" | sed '/^$/d' | LC_ALL=C sort)
        [[ $acl == $'default:group::---\ndefault:mask::r-x\ndefault:other::---\ndefault:user:994:r-x\ndefault:user::rwx\ngroup::---\nmask::r-x\nother::---\nuser:994:r-x\nuser::rwx' ]] ||
            fail "unexpected dependency cache ACL"
        ;;
    project)
        [[ $# == 3 && $2 =~ ^[1-9][0-9]{0,14}$ && $3 == --traversal-acl ]] ||
            fail "usage: prepare.sh project PROJECT_ID --traversal-acl"
        trusted_ancestry /data
        ensure_dir /data/real-agent-control 997 983 0700
        rpc_gid=$(getent group real-agent-rpc | cut -d : -f 3)
        [[ $rpc_gid =~ ^[0-9]+$ && $(getent group real-agent-workspace | cut -d : -f 3) == 978 ]] ||
            fail "unexpected service groups"
        for gid in $(id -G real-agent-worker); do
            [[ $gid != 0 && $gid != 983 && $gid != "$rpc_gid" ]] || fail "unsafe Worker groups"
        done
        script=$(realpath -e -- "${BASH_SOURCE[0]}")
        for role in worker runtime control; do
            user=real-agent-$role
            /usr/bin/env -i PATH=/usr/bin:/bin /usr/bin/setpriv --no-new-privs \
                --reuid="$(id -u "$user")" --regid="$(id -g "$user")" --clear-groups \
                /bin/bash "$script" enroll-owner "$role" "$2"
        done ;;
    *) fail "expected rootfs, dependency-cache or project" ;;
esac
