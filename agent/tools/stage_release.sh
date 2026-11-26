#!/usr/bin/env bash
# Stage a complete release. Activation and data migration are separate.
set -euo pipefail
umask 022
die() { echo "$*" >&2; exit 1; }
[[ $# == 5 ]] || die "usage: stage_release.sh GIT_ARCHIVE.tar SHA256 COMMIT WORKER_SYSTEM_ROOT OPENCODE_BINARY"
archive=$(realpath -e -- "$1")
digest=$2 commit=$3
base=$(realpath -e -- "$4")
binary=$(realpath -e -- "$5")
[[ $(id -u) == 0 && $commit =~ ^[0-9a-f]{40}$ && $digest =~ ^[[:xdigit:]]{64}$ ]] || die "root and full checksums required"
[[ $base != / && -d $base/usr && ! -L $base/usr && -d $base/etc && ! -L $base/etc ]] || die "supply a dedicated, approved Worker system root"
for p in "$archive" "$base" "$binary"; do
    while [[ $p != / ]]; do
        mode=$(stat -c %a -- "$p")
        [[ $(stat -c %u -- "$p") == 0 ]] && (( (8#$mode & 022) == 0 )) || die "untrusted staging input"
        p=$(dirname -- "$p")
    done
done
[[ $(sha256sum < "$archive" | cut -d ' ' -f 1) == "$digest" ]] || die "archive checksum mismatch"
[[ $(git get-tar-commit-id < "$archive") == "$commit" ]] || die "unexpected Git provenance"
root=/data/real-agent-compute
release=$root/releases/$commit
for p in /data "$root" "$root/releases"; do
    [[ $(realpath -e -- "$p") == "$p" && $(stat -c %u -- "$p") == 0 ]] || die "untrusted release parent"
    mode=$(stat -c %a -- "$p")
    (( (8#$mode & 022) == 0 )) || die "writable release parent"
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
# Publish site overrides at the established location in the release.
cp -- "$deploy/control/gitconfig" "$deploy/gitconfig.example"
site=${RA_DEPLOY_SITE:-}
if [[ -z $site ]]; then
    profiles=("$deploy/control/sites/"*/deployment.json)
    [[ ${#profiles[@]} == 1 && -f ${profiles[0]} ]] || die "select the deployment site with RA_DEPLOY_SITE"
    profile_dir=${profiles[0]%/deployment.json}
    site=${profile_dir##*/}
fi
[[ $site =~ ^[a-z0-9][a-z0-9_-]*$ && -f $deploy/control/sites/$site/deployment.json ]] || die "unknown deployment site"
install -d "$deploy/sites/$site"
for component in control worker runtime; do
    source=$deploy/$component/sites/$site
    if [[ -d $source ]]; then
        cp -R -- "$source/." "$deploy/sites/$site/"
    fi
done
for template in \
    control/real-agent-control.service \
    control/real-agent-retention.service \
    control/real-agent-retention.timer \
    runtime/real-agent-runtime.service \
    worker/real-agent-worker@.service \
    worker/real-agent-workers.slice \
    worker/real-agent-worker-launch@.service \
    worker/real-agent-worker-launch.socket; do
    unit=${template##*/}
    sed "s/RELEASE_COMMIT/$commit/g" "$deploy/$template" > "$stage/product/units/$unit"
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
elif [[ $base =~ ^/data/real-agent-compute/releases/([0-9a-f]{40})/worker-root$ ]]; then
    previous=${base%/worker-root}
    previous_commit=${BASH_REMATCH[1]}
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
printf '%s\n' 'root:x:0:0:root:/root:/usr/sbin/nologin' 'real-agent-worker:x:993:979::/home/agent:/usr/sbin/nologin' > "$guest/etc/passwd"
printf '%s\n' 'root:x:0:' 'real-agent-worker:x:979:' > "$guest/etc/group"
mkdir "$guest/opt"
bash "$stage/agent/tools/prepare.sh" rootfs "$guest" "$binary"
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
