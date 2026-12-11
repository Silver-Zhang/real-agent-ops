#!/usr/bin/env bash
# Administrator-only preparation for an authorized project. Does not install
# units, change account membership, or start services.
set -euo pipefail
umask 077

fail() { printf 'Worker preparation: %s\n' "$*" >&2; exit 1; }

agent=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
profile=${RA_SITE_PROFILE:-}
# Project enrollment drops to each service UID. At that boundary the release
# carries the public, read-only copy; the root-only bootstrap profile stays private.
if [[ -f $agent/RELEASE_COMMIT ]]; then
    profile=$agent/deployment.toml
fi
layout=$(python3 "$agent/real_agent/site_settings.py" "$profile" shell)
eval "$layout"

acl_text() { printf '%s\n' "$@" | LC_ALL=C sort; }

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

resolve_cli() {
    local tool=$1 cache=$2 seed=$3 mode
    local preferred=()
    if [[ -e $seed || -L $seed ]]; then
        trusted_ancestry "$(dirname -- "$seed")"
        [[ -f $seed && ! -L $seed && $(stat -c %u -- "$seed") == 0 ]] || fail "untrusted CLI input: $seed"
        mode=$(stat -c %a -- "$seed")
        (( (8#$mode & 022) == 0 )) || fail "writable CLI input: $seed"
        preferred=(--prefer "$seed")
    fi
    python3 -I -B "$agent/tools/cli_assets.py" ensure "$tool" \
        "$agent/real_agent/$tool.lock.json" "$cache" "${preferred[@]}"
}

prepare_rootfs() {
    local root=$1 binary=$2 claude=$CLAUDE_BINARY
    local expected
    trusted_ancestry "$root/opt"
    [[ $root != / && $root != "$RELEASES/"* ]] ||
        fail "use an offline staging rootfs outside the release tree"
    [[ ! -e $root/opt/real-agent && ! -L $root/opt/real-agent ]] || fail "existing Worker payload"
    if [[ ${RA_FETCH_LOCKED_CLI:-} == 1 ]]; then
        local cache=$RELEASE_HOME/cli-cache
        trusted_ancestry "$RELEASE_HOME"
        ensure_dir "$cache" 0 0 0700
        binary=$(resolve_cli opencode "$cache" "$binary")
        if [[ -n $claude ]]; then
            claude=$(resolve_cli claude "$cache" "$claude")
        fi
    fi
    expected=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["binary_sha256"])' \
        "$agent/real_agent/opencode.lock.json")
    [[ -f $binary && $(sha256sum < "$binary" | cut -d ' ' -f 1) == "$expected" ]] ||
        fail "OpenCode checksum does not match the release lock"
    install -d -o 0 -g 0 -m 0755 -- "$root/opt/real-agent/bin" "$root/opt/real-agent/lib/real_agent"
    local file name worker_config=$agent/deploy/worker
    for file in __init__.py worker_runner.py auto_selector.py workflows.py review_workflow.py review_roles.py review_evidence.py agent_backend.py claude_backend.py sandbox_client.py compute_terminal.py gitlab.py worker_reply.py attachments.py; do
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
    if [[ -n $claude ]]; then
        trusted_ancestry "$(dirname -- "$claude")"
        expected=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["binary_sha256"])' \
            "$agent/real_agent/claude.lock.json")
        [[ -f $claude && ! -L $claude && $(stat -c %u -- "$claude") == 0 \
            && $(sha256sum < "$claude" | cut -d ' ' -f 1) == "$expected" ]] || \
            fail "Claude Code binary does not match the release lock"
        install -o 0 -g 0 -m 0555 -- "$claude" "$root/opt/real-agent/claude"
    fi
    install -o 0 -g 0 -m 0555 -- "$agent/tools/ra-attachment" "$root/opt/real-agent/bin/ra-attachment"
    install -o 0 -g 0 -m 0555 -- "$agent/tools/ra-compute" "$root/opt/real-agent/bin/ra-compute"
    install -o 0 -g 0 -m 0555 -- "$agent/tools/ra-publish" "$root/opt/real-agent/bin/ra-publish"
    install -o 0 -g 0 -m 0555 -- "$agent/tools/ra-hub" "$root/opt/real-agent/bin/ra-hub"
    install -o 0 -g 0 -m 0555 -- "$agent/tools/worker-namespace" "$root/opt/real-agent/bin/worker-namespace"
    for name in workspace control build home home/agent tmp proc dev; do
        [[ ! -L $root/$name && ( ! -e $root/$name || -d $root/$name ) ]] ||
            fail "invalid RootFS mount point: $name"
        if [[ ! -e $root/$name ]]; then
            install -d -o 0 -g 0 -m 0755 -- "$root/$name"
        fi
    done

    # Pin the read-only host bind destinations before systemd first uses the release.
    for name in etc etc/ssl etc/ssl/certs; do
        if [[ ! -e $root/$name ]]; then
            install -d -o 0 -g 0 -m 0755 -- "$root/$name"
        fi
        trusted_ancestry "$root/$name"
    done
    for name in etc/hosts etc/resolv.conf etc/ssl/certs/ca-certificates.crt; do
        [[ ! -L $root/$name && ( ! -e $root/$name || -f $root/$name ) ]] ||
            fail "invalid RootFS mount point: $name"
        if [[ ! -e $root/$name ]]; then
            install -o 0 -g 0 -m 0444 -- /dev/null "$root/$name"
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
            EXPECTED_USER="$5" EXPECTED_GROUP="$6" \
            /usr/sbin/chroot --userspec="$2:$3" --groups="$3" "$root" /bin/sh -ec "$4"
    ' smoke "$root" "$WORKER_UID" "$WORKER_GID" '
        cd /workspace
        /bin/bash -c "exit 0"
        git --version
        for tool in unshare mount setpriv; do test -x "/usr/bin/$tool"; done
        test "$(id -un)" = "$EXPECTED_USER"
        test "$(id -gn)" = "$EXPECTED_GROUP"
        for tool in find grep sed; do command -v "$tool"; done
        rg --version
        /usr/bin/python3 -B -s -P -c "import http.server, ssl, socket, termios, real_agent.worker_runner"
        /opt/real-agent/opencode --version
        if test -x /opt/real-agent/claude; then /opt/real-agent/claude --version; fi
        ra-attachment --help
        ra-compute --help
        ra-publish --help
    ' "$WORKER_USER" "$WORKER_GROUP"

}

private_worker_dir() {
    local directory=$1
    [[ -d $directory && ! -L $directory ]] || fail "unsafe Worker directory: $directory"
    local attributes
    attributes=$(stat -c '%u:%g:%a' -- "$directory")
    [[ $attributes == $WORKER_UID:$WORKER_GID:700 || $attributes == $WORKER_UID:$WORKER_GID:710 ]] ||
        fail "expected a private Worker directory: $directory"
}

check_traversal_dir() {
    local path=$1 acl
    private_worker_dir "$path"
    acl=$(getfacl -cpn -- "$path" | sed '/^$/d' | LC_ALL=C sort)
    [[ $acl == "$(acl_text group::--- other::--- user::rwx)" ||
       $acl == "$(acl_text group::--- mask::--x other::--- "user:$RUNTIME_UID:--x" user::rwx)" ||
       $acl == "$(acl_text group::--- mask::--x other::--- "user:$RUNTIME_UID:--x" "user:$CONTROL_UID:--x" user::rwx)" ]] ||
        fail "existing ancestor ACL requires review: $path"
}

check_unshared_entries() (
    shopt -s dotglob nullglob
    local parent=$1 allowed=$2 path owner mode
    for path in "$parent"/*; do
        [[ $path == "$allowed" ]] && continue
        if [[ $parent == "$worker_home" && $path == "$worker_home/cache" && ! -L $path &&
              $(stat -c '%u:%a' -- "$path") == 0:711 ]]; then continue; fi
        [[ ! -L $path && ( -f $path || -d $path ) ]] || fail "unexpected unshared entry: $path"
        read -r owner mode < <(stat -c '%u %a' -- "$path")
        [[ $owner == 0 || $owner == "$WORKER_UID" ]] || fail "unexpected owner on unshared entry: $path"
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
        [[ $(id -u):$(id -g) == $WORKER_UID:$WORKER_GID ]] || fail "Worker credentials required"
        worker_home=$WORKER_HOME
        workspaces=$WORKER_WORKSPACES
        acl_paths=("$workspaces" "$workspaces/$3")
        if [[ $(stat -c '%u:%a' -- "$worker_home") == 0:1770 && ! -L $worker_home ]]; then
            [[ $(getfacl -cpn -- "$worker_home" | sed '/^$/d' | sort) == "$(acl_text user::rwx \
                "user:$WORKER_UID:rwx" "user:$CONTROL_UID:--x" "user:$RUNTIME_UID:--x" group::--- mask::rwx other::---)" ]] ||
                fail "unexpected Worker home ACL"
        else
            check_traversal_dir "$worker_home"
            acl_paths+=("$worker_home")
        fi
        for parent in "$workspaces" "$workspaces/$3"; do
            if [[ ! -e $parent && ! -L $parent ]]; then mkdir -m 0700 -- "$parent"; fi
            check_traversal_dir "$parent"
        done
        check_unshared_entries "$worker_home" "$workspaces"
        check_unshared_entries "$workspaces" "$workspaces/$3"
        check_unshared_entries "$workspaces/$3" ""
        setfacl -m "u:$CONTROL_UID:--x,u:$RUNTIME_UID:--x,g::---,o::---,m::--x" -- "${acl_paths[@]}"
        ;;
    runtime)
        [[ $(id -u):$(id -g) == $RUNTIME_UID:$RUNTIME_GID ]] || fail "Runtime credentials required"
        parent=$RUNTIME_HOME
        ensure_dir "$parent" "$RUNTIME_UID" "$RUNTIME_GID" 0700
        for name in runtime-state environments "environments/$3"; do
            ensure_dir "$parent/$name" "$RUNTIME_UID" "$RUNTIME_GID" 0700
        done
        ;;
    control)
        [[ $(id -u):$(id -g) == $CONTROL_UID:$CONTROL_GID ]] || fail "Control credentials required"
        parent=$CONTROL_HOME
        ensure_dir "$parent" "$CONTROL_UID" "$CONTROL_GID" 0700
        for name in state state/database state/logs state/channels "state/channels/$3"; do
            ensure_dir "$parent/$name" "$CONTROL_UID" "$CONTROL_GID" 0700
        done
        ;;
    *) fail "unknown owner" ;;
    esac
    exit 0
fi

[[ $(id -u) == 0 ]] || fail "run under an approved administrator account"
for role in CONTROL RUNTIME WORKER; do
    user=${role}_USER group=${role}_GROUP uid=${role}_UID gid=${role}_GID
    [[ $(id -u "${!user}") == "${!uid}" && $(id -g "${!user}") == "${!gid}" &&
       $(getent group "${!group}" | cut -d : -f 3) == "${!gid}" ]] ||
        fail "account does not match profile: ${!user}"
done

[[ $(getent group "$RPC_GROUP" | cut -d : -f 3) == "$RPC_GID" &&
   $(getent group "$WORKSPACE_GROUP" | cut -d : -f 3) == "$WORKSPACE_GID" ]] ||
    fail "unexpected service groups"

case ${1-} in
    rootfs) [[ $# == 3 ]] || fail "usage: prepare.sh rootfs STAGED_ROOTFS VERIFIED_OPENCODE"
            prepare_rootfs "$2" "$3" ;;
    dependency-cache)
        [[ $# == 1 ]] || fail "usage: prepare.sh dependency-cache"
        trusted_ancestry "$RELEASE_HOME"
        cache=$DEPENDENCIES
        if [[ ! -e $cache && ! -L $cache ]]; then
            mkdir -m 0700 -- "$cache"
            # A named Runtime UID also works for the rootless daemon without supplementary groups.
            setfacl --set "u::rwx,u:$RUNTIME_UID:r-x,g::---,m::r-x,o::---" -- "$cache"
            setfacl -d --set "u::rwx,u:$RUNTIME_UID:r-x,g::---,m::r-x,o::---" -- "$cache"
            chown "$CONTROL_UID:$CONTROL_GID" -- "$cache"
        fi
        [[ -d $cache && ! -L $cache && $(stat -c '%u:%g:%a' -- "$cache") == $CONTROL_UID:$CONTROL_GID:750 ]] ||
            fail "unexpected dependency cache"
        acl=$(getfacl -cpn -- "$cache" | sed '/^$/d' | LC_ALL=C sort)
        [[ $acl == "$(acl_text default:group::--- default:mask::r-x default:other::--- \
                "default:user:$RUNTIME_UID:r-x" default:user::rwx group::--- mask::r-x other::--- \
                "user:$RUNTIME_UID:r-x" user::rwx)" ]] ||
            fail "unexpected dependency cache ACL"
        ;;
    project)
        [[ $# == 3 && $2 =~ ^[1-9][0-9]{0,14}$ && $3 == --traversal-acl ]] ||
            fail "usage: prepare.sh project PROJECT_ID --traversal-acl"
        for home in "$CONTROL_HOME" "$RUNTIME_HOME" "$WORKER_HOME"; do
            trusted_ancestry "$(dirname -- "$home")"
        done
        ensure_dir "$CONTROL_HOME" "$CONTROL_UID" "$CONTROL_GID" 0700
        for gid in $(id -G "$WORKER_USER"); do
            [[ $gid != 0 && $gid != "$CONTROL_GID" && $gid != "$RPC_GID" ]] || fail "unsafe Worker groups"
        done
        script=$(realpath -e -- "${BASH_SOURCE[0]}")
        for role in worker runtime control; do
            uid=${role^^}_UID gid=${role^^}_GID
            /usr/bin/env -i PATH=/usr/bin:/bin RA_SITE_PROFILE="$PROFILE" /usr/bin/setpriv --no-new-privs \
                --reuid="${!uid}" --regid="${!gid}" --clear-groups \
                /bin/bash "$script" enroll-owner "$role" "$2"
        done ;;
    *) fail "expected rootfs, dependency-cache or project" ;;
esac
