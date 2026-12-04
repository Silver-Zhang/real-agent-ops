#!/usr/bin/env bash
# Stage a complete release. Activation and data migration are separate.
set -euo pipefail
umask 022
die() { echo "$*" >&2; exit 1; }
[[ $# == 5 ]] || die "usage: stage_release.sh GIT_ARCHIVE.tar SHA256 COMMIT WORKER_SYSTEM_ROOT OPENCODE_BINARY"
archive=$(realpath -e -- "$1")
digest=$2 commit=$3
base=$(realpath -e -- "$4")
binary=$5
[[ $(id -u) == 0 && $commit =~ ^[0-9a-f]{40}$ && $digest =~ ^[[:xdigit:]]{64}$ ]] || die "root and full checksums required"
[[ $base != / && -d $base/usr && ! -L $base/usr && -d $base/etc && ! -L $base/etc ]] || die "supply a dedicated, approved Worker system root"
inputs=("$archive" "$base")
if [[ ${RA_FETCH_LOCKED_CLI:-} != 1 || -e $binary || -L $binary ]]; then
    binary=$(realpath -e -- "$binary")
    inputs+=("$binary")
fi
for p in "${inputs[@]}"; do
    while [[ $p != / ]]; do
        mode=$(stat -c %a -- "$p")
        [[ $(stat -c %u -- "$p") == 0 ]] && (( (8#$mode & 022) == 0 )) || die "untrusted staging input"
        p=$(dirname -- "$p")
    done
done
[[ $(sha256sum < "$archive" | cut -d ' ' -f 1) == "$digest" ]] || die "archive checksum mismatch"
[[ $(git get-tar-commit-id < "$archive") == "$commit" ]] || die "unexpected Git provenance"
profile=${RA_SITE_PROFILE:-}
layout=$(tar -xOf "$archive" agent/real_agent/site_settings.py | python3 - "$profile" shell "$archive")
eval "$layout"
root=$RELEASE_HOME
release=$RELEASES/$commit
p=$RELEASES
[[ $(realpath -e -- "$p") == "$p" ]] || die "noncanonical release parent"
while [[ $p != / ]]; do
    [[ -d $p && $(stat -c %u -- "$p") == 0 ]] || die "untrusted release parent"
    mode=$(stat -c %a -- "$p")
    (( (8#$mode & 022) == 0 )) || die "writable release parent"
    p=$(dirname -- "$p")
done
[[ ! -e $release && ! -L $release ]] || die "release path already exists"
stage=$(mktemp -d "$root/.prepare.XXXXXXXX")
trap 'rm -rf --one-file-system -- "$stage"' EXIT
tar -xf "$archive" -C "$stage" --no-same-owner agent/real_agent agent/tools agent/deploy
install -d -m 0755 "$stage/product" "$stage/product/units" "$stage/product/worker-root/etc"
cp -R "$stage/agent/real_agent" "$stage/product/"
cp -R "$stage/agent/tools" "$stage/product/"
# Keep the installer's relative agent/{tools,deploy,real_agent} relationship.
cp -R "$stage/agent/deploy" "$stage/product/"
deploy=$stage/product/deploy
active_profile=$stage/product/deployment.toml
if [[ -f $deploy/sites/$SITE_HOSTNAME/agent.toml ]]; then
    { printf 'managed_agent = true\n'; cat -- "$PROFILE"; } > "$active_profile"
    chmod 0444 "$active_profile"
else
    install -m 0444 -- "$PROFILE" "$active_profile"
fi
render() {
    python3 "$stage/agent/real_agent/site_settings.py" "$active_profile" render "$commit" "$1"
}
render "$deploy/control/gitconfig" > "$deploy/gitconfig.example"
for template in "$deploy"/{control,worker,runtime}/*.{service,socket,timer,slice} "$deploy"/worker/systemd/*; do
    if [[ -f $template ]]; then
        render "$template" > "$stage/product/units/${template##*/}"
    elif [[ -d $template && $template == *.d ]]; then
        destination=$stage/product/units/${template##*/}
        install -d -- "$destination"
        for dropin in "$template"/*.conf; do
            render "$dropin" > "$destination/${dropin##*/}"
        done
    fi
done
guest=$stage/product/worker-root
# Use only the installed base OS and offline loader data. No old /opt payload,
# private home, debug probe, writable application state or host /etc is copied.
cp -a --reflink=auto -- "$base/usr" "$guest/usr"
for name in bin lib lib64 sbin; do
    if [[ -L $base/$name ]]; then
        target=$(readlink -- "$base/$name")
        [[ ${target#/} == "usr/$name" ]] || die "unexpected Worker system link"
        ln -s "usr/$name" "$guest/$name"
    elif [[ -d $base/$name ]]; then
        cp -a --reflink=auto -- "$base/$name" "$guest/$name"
    else
        die "missing Worker system directory $name"
    fi
done
for name in ld.so.cache alternatives; do
    if [[ -e $base/etc/$name ]]; then
        [[ ! -L $base/etc/$name ]] || die "unexpected Worker loader configuration link"
        cp -a -- "$base/etc/$name" "$guest/etc/"
    fi
done
if [[ -f $guest/usr/lib/os-release && ! -L $guest/usr/lib/os-release ]]; then
    grep -qx 'ID=ubuntu' "$guest/usr/lib/os-release" &&
        grep -Eq '^VERSION_ID="?24\.04"?$' "$guest/usr/lib/os-release" || die "unexpected Worker OS release"
    ln -s ../usr/lib/os-release "$guest/etc/os-release"
fi
# Copied OS files will run with Worker credentials. Do not import another
# account's program, a writable system path, or devices from an old RootFS.
unexpected=$(find "$guest" -xdev \( ! -uid 0 -o \( ! -type l -perm /022 \) -o \( ! -type f ! -type d ! -type l \) \) -print -quit)
[[ -z $unexpected ]] || die "Worker base contains unsafe entries"
if [[ -f $base/var/lib/dpkg/status ]]; then
    LC_ALL=C dpkg-query --admindir="$base/var/lib/dpkg" -W -f='${db:Status-Status} ${Package} ${Version} ${Architecture}\n' |
        awk '$1 == "installed" {print $2, $3, $4}' | LC_ALL=C sort > "$stage/product/WORKER_PACKAGES"
elif [[ $base == "$RELEASES/"*/worker-root ]]; then
    previous=${base%/worker-root}
    previous_commit=${previous##*/}
    [[ $previous == "$RELEASES/$previous_commit" && $previous_commit =~ ^[0-9a-f]{40}$ ]] ||
        die "invalid prior release directory"
    if [[ -e $previous/WORKER_PACKAGES || -L $previous/WORKER_PACKAGES ]]; then
        for name in RELEASE_COMMIT SHA256SUMS WORKER_PACKAGES; do
            p=$previous/$name
            [[ -f $p && ! -L $p && $(stat -c %u:%a -- "$p") == 0:444 ]] ||
                die "untrusted prior release metadata"
        done
        [[ $(cat "$previous/RELEASE_COMMIT") == "$previous_commit" ]] || die "wrong prior release identity"
        entry=$(awk '$2 == "./WORKER_PACKAGES" {print}' "$previous/SHA256SUMS")
        checksum=$(sha256sum < "$previous/WORKER_PACKAGES" | cut -d ' ' -f 1)
        [[ $entry == "$checksum  ./WORKER_PACKAGES" ]] || die "prior package inventory checksum mismatch"
        install -m 0444 -- "$previous/WORKER_PACKAGES" "$stage/product/WORKER_PACKAGES"
    fi
fi
printf '%s\n' 'root:x:0:0:root:/root:/usr/sbin/nologin' "$WORKER_USER:x:$WORKER_UID:$WORKER_GID::/home/agent:/usr/sbin/nologin" > "$guest/etc/passwd"
printf '%s\n' 'root:x:0:' "$WORKER_GROUP:x:$WORKER_GID:" > "$guest/etc/group"
mkdir "$guest/opt"
RA_SITE_PROFILE="$active_profile" bash "$stage/agent/tools/prepare.sh" rootfs "$guest" "$binary"
printf '%s\n' "$commit" > "$stage/product/RELEASE_COMMIT"
( cd "$stage/product"
  find real_agent deploy units -type f -exec chmod 0444 {} +
  find tools -type f -exec chmod go-w {} +
  find real_agent deploy units tools -type d -exec chmod 0555 {} +
  chmod 0555 . worker-root worker-root/opt/real-agent/lib/real_agent
  chmod 0444 RELEASE_COMMIT
  if [[ -f WORKER_PACKAGES ]]; then chmod 0444 WORKER_PACKAGES; fi
  find worker-root -xdev -printf '%y %m %U:%G %p %l\n' | LC_ALL=C sort > WORKER_LAYOUT
  chmod 0444 WORKER_LAYOUT
  find . -xdev -type f ! -path ./SHA256SUMS -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum > SHA256SUMS
  chmod 0444 SHA256SUMS
  sha256sum --quiet -c SHA256SUMS
)
mv -T --no-clobber -- "$stage/product" "$release"
[[ ! -d $stage/product ]] || die "release path collision"
echo "Verified release: $release"
