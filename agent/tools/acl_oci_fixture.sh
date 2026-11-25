#!/usr/bin/env bash
# Simulated service identities using real host subordinate IDs and real ext4 ACLs.
# Args: isolated local OCI store from oci_fixture.sh. No host users are created.
set -euo pipefail
root=${1:?specify isolated OCI fixture root}
scratch=$(mktemp -d /tmp/ra-worker-acl-XXXXXX)
findmnt -nT "$scratch" -o FSTYPE
chmod 0755 "$scratch"
name=ra-worker-acl-$$
oci=(podman --root "$root/store" --runroot "$root/run")
cleanup() {
    "${oci[@]}" rm -f "$name" >/dev/null 2>&1 || true
    podman unshare rm -rf -- "$scratch"
}
trap cleanup EXIT
mkdir "$scratch/allowed" "$scratch/denied" "$scratch/build"
chmod 0700 "$scratch/allowed" "$scratch/denied" "$scratch/build"
podman unshare bash -euc '
    root=$1
    chown 1:1 "$root/allowed" "$root/denied"
    chmod 2750 "$root/allowed"
    setpriv --reuid=1 --regid=1 --clear-groups         setfacl -m u:0:rx,d:u:0:rx "$root/allowed"
    setfacl -m u:1:rx,d:u:1:rx "$root/build"
    setpriv --reuid=1 --regid=1 --clear-groups bash -euc "
        umask 027
        mkdir \"\$1/allowed/new\"
        printf worker-owned > \"\$1/allowed/new/source\"
        printf denied > \"\$1/denied/source\"
    " probe "$root"
' acl "$scratch"
test "$(cat "$scratch/allowed/new/source")" = worker-owned
test ! -w "$scratch/allowed/new/source"
test ! -r "$scratch/denied/source"
stat -c '%u:%g %n' "$scratch/allowed/new/source"
getfacl -nc "$scratch/allowed/new" "$scratch/build"
for round in 1 2; do
    "${oci[@]}" create --pull=never --network=none --cap-drop=all --read-only --name "$name"         --volume /usr:/usr:ro --volume "$scratch/allowed:/workspace:ro" --volume "$scratch/build:/build"         ra-worker-synthetic:local /bin/sh -euc '
            cat /proc/self/uid_map /proc/self/gid_map
            test "$(cat /workspace/new/source)" = worker-owned
            test ! -w /workspace/new/source
            test ! -e /denied/source
            if test "$1" = 2; then test "$(cat /build/product)" = output; fi
            umask 027
            printf output > /build/product
        ' acl "$round" >/dev/null
    "${oci[@]}" start --attach "$name"
    "${oci[@]}" rm "$name" >/dev/null
done
test "$(cat "$scratch/build/product")" = output
podman unshare setpriv --reuid=1 --regid=1 --clear-groups     /bin/sh -euc 'test "$(cat "$1/build/product")" = output' worker "$scratch"
stat -c '%u:%g %n' "$scratch/build/product"
printf '%s\n' 'PASS: mapped ACL inheritance, denied sibling, read-only bind, retained output and recreation'
