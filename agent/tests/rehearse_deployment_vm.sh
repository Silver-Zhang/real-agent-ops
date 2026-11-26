#!/usr/bin/env bash
# Boot a fresh Ubuntu guest with no network egress and exercise the real installer.
set -euo pipefail
agent=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
: "${RA_TEST_VM_IMAGE:?Path to the verified Ubuntu 24.04 minimal cloud image}"
: "${RA_TEST_VM_IMAGE_SHA256:?SHA256 of the approved VM image}"
: "${RA_TEST_OPENCODE_BIN:?Path to the locked OpenCode binary}"
expected=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["binary_sha256"])' \
    "$agent/real_agent/opencode.lock.json")
printf '%s  %s\n' "$RA_TEST_VM_IMAGE_SHA256" "$RA_TEST_VM_IMAGE" \
    "$expected" "$RA_TEST_OPENCODE_BIN" | sha256sum -c -
if [[ -n ${RA_DEPLOY_SITE:-} ]]; then
    [[ $RA_DEPLOY_SITE =~ ^[a-z0-9][a-z0-9_-]*$ ]]
    profile="$agent/deploy/control/sites/$RA_DEPLOY_SITE/deployment.json"
else
    profiles=("$agent/deploy/control/sites/"*/deployment.json)
    [[ ${#profiles[@]} == 1 && -f ${profiles[0]} ]] || { echo 'Select a site with RA_DEPLOY_SITE'; exit 1; }
    profile=${profiles[0]}
fi
guest_hostname=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["hostname"])' "$profile")
lab=$(mktemp -d /tmp/real-agent-deploy-vm.XXXXXXXX)
printf 'VM rehearsal evidence: %s\n' "$lab"
inputs=$lab/inputs
mkdir -p "$inputs"/{archives,foundation/usr/bin} "$lab/source/agent"
cp "$agent/tests/fixtures/deployment-vm/"{guest.sh,site.py} "$inputs/"
cp "$profile" "$inputs/deployment.json"
cp "$RA_TEST_OPENCODE_BIN" "$inputs/opencode"
cp -R "$agent/"{real_agent,deploy,tools} "$lab/source/agent/"
git -C "$lab/source" init -q --object-format=sha1
git -C "$lab/source" config user.name 'REAL Agent fixture'
git -C "$lab/source" config user.email fixture@example.invalid
for version in one two unhealthy; do
    printf '\nDeployment rehearsal %s.\n' "$version" >> "$lab/source/agent/deploy/worker/Agent.md"
    printf '\nRelease fixture revision %s.\n' "$version" >> "$lab/source/agent/deploy/worker/skills/gitlab-job-diagnosis/SKILL.md"
    if [[ $version == unhealthy ]]; then
        sed -i 's|^ExecStart=.*|ExecStart=/usr/bin/sleep infinity|' \
            "$lab/source/agent/deploy/control/real-agent-control.service"
    fi
    git -C "$lab/source" add agent
    git -C "$lab/source" commit -qm "$version"
    git -C "$lab/source" rev-parse HEAD > "$inputs/archives/$version.sha"
    git -C "$lab/source" archive HEAD agent > "$inputs/archives/$version.tar"
done
# Copy only the few programs absent in the minimal cloud image from the Noble Runner.
# Shared libraries already present in the guest take precedence.
for program in git curl openssl rg getfacl setfacl; do
    file=$(command -v "$program")
    cp -L -- "$file" "$inputs/foundation/usr/bin/$program"
    while read -r lib; do
        [[ $lib == /usr/* || $lib == /lib/* ]] || continue
        install -D -m 0644 -- "$lib" "$inputs/foundation$(realpath -- "$lib")"
    done < <(ldd "$file" | awk '$2=="=>" && $3~/^\// {print $3}')
done
mkdir -p "$inputs/foundation/usr/lib"
cp -a /usr/lib/git-core "$inputs/foundation/usr/lib/"
truncate -s 512M "$lab/input.ext4"
mkfs.ext4 -q -d "$inputs" "$lab/input.ext4"
truncate -s 4M "$lab/seed.img"
mkfs.vfat -n CIDATA "$lab/seed.img" >/dev/null
printf 'instance-id: real-agent-deployment-rehearsal\nlocal-hostname: %s\n' "$guest_hostname" > "$lab/meta-data"
cat > "$lab/user-data" <<'YAML'
#cloud-config
preserve_hostname: false
bootcmd:
  - [systemctl, mask, --runtime, snapd.seeded.service, snapd.service, serial-getty@ttyS0.service]
runcmd:
  - [mkdir, -p, /fixture]
  - [mount, -o, ro, /dev/vdc, /fixture]
  - [bash, /fixture/guest.sh]
YAML
mcopy -i "$lab/seed.img" "$lab/meta-data" "$lab/user-data" ::
qemu-img create -q -f qcow2 -F qcow2 -b "$(realpath "$RA_TEST_VM_IMAGE")" "$lab/guest.qcow2"
qemu-img resize -q "$lab/guest.qcow2" 8G
timeout 300s qemu-system-x86_64 -accel kvm -machine q35 -cpu host -smp 2 -m 1536 \
    -nographic -monitor none -no-reboot -nic user,restrict=on,model=virtio-net-pci \
    -drive "file=$lab/guest.qcow2,if=virtio,format=qcow2" \
    -drive "file=$lab/seed.img,if=virtio,format=raw,readonly=on" \
    -drive "file=$lab/input.ext4,if=virtio,format=raw,readonly=on" > "$lab/console.log" 2>&1
tr -d '\r' < "$lab/console.log" | grep '^RA_REHEARSAL' || true
if ! grep -q '^RA_REHEARSAL_RESULT=0' "$lab/console.log"; then
    tr -d '\r' < "$lab/console.log" | sed -n '/OpenSSL 3\./,/RA_REHEARSAL_RESULT/p' | tail -65 >&2
    exit 1
fi
