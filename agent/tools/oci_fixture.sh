#!/usr/bin/env bash
# Create a synthetic OCI image in an isolated local store using installed tools.
# No registry, production image, software installation or service changes.
set -euo pipefail
umask 022
scratch=$(mktemp -d "${TMPDIR:-/tmp}/ra-oci.XXXXXXXX")
cleanup_on_failure() {
    local result=$?
    if (( result != 0 )); then
        rm -rf -- "$scratch" || podman unshare rm -rf -- "$scratch"
    fi
}
trap cleanup_on_failure EXIT
mkdir -p "$scratch/root/etc" "$scratch/root/usr"
for pair in bin:usr/bin sbin:usr/sbin lib:usr/lib lib64:usr/lib64; do
    ln -s "${pair#*:}" "$scratch/root/${pair%%:*}"
done
printf 'root:x:0:0:root:/tmp:/bin/bash\n' > "$scratch/root/etc/passwd"
printf 'root:x:0:\n' > "$scratch/root/etc/group"
tar --owner=0 --group=0 -C "$scratch/root" -cf "$scratch/root.tar" .
podman --root "$scratch/store" --runroot "$scratch/run" import "$scratch/root.tar" ra-worker-synthetic:local >&2
printf '%s\n' "$scratch"
