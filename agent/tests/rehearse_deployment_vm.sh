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
lab=$(mktemp -d "${TMPDIR:-/tmp}/real-agent-deploy-vm.XXXXXXXX")
printf 'VM rehearsal evidence: %s\n' "$lab"
inputs=$lab/inputs
mkdir -p "$inputs"/{archives,foundation/usr/bin}
cp "$agent/tests/fixtures/deployment-vm/"{guest.sh,site.py,sample_worker_slice.py} "$inputs/"
python3 "$agent/tests/site_fixture.py" "$inputs/deployment.toml"
if [[ -n ${RA_TEST_COMPUTE_DIR:-} ]]; then
    mkdir "$inputs/compute"
    cp -r "$RA_TEST_COMPUTE_DIR"/{engine.tgz,rootless.tgz,registry,image} "$inputs/compute/"
    cp "$agent/tests/fixtures/deployment-vm/compute.sh" "$inputs/"
    PYTHONPATH="$agent/tests" python3 - "$inputs/deployment.toml" "$inputs/compute/image" <<'PYTHON'
from pathlib import Path
import sys, tomllib
from site_fixture import write_profile
profile, image = map(Path, sys.argv[1:])
site = tomllib.loads(profile.read_text())
site["compute"]["image"] = image.read_text().strip()
site["resources"]["compute"].update(cpus=1, memory_mib=512, pids=96)
site["resources"]["storage"]["task_mib"] = 128
write_profile(profile, site)
PYTHON
fi
PYTHONPATH="$agent/tests" python3 - "$inputs/deployment.toml" "$inputs/candidate.toml" <<'PYMODEL'
import os, sys, tomllib
from pathlib import Path
from site_fixture import write_profile
old, new = map(Path, sys.argv[1:])
site = tomllib.loads(old.read_text())
site["agent"]["opencode"]["credential"] = "test-model"
if os.environ.get("RA_TEST_GITLAB_MCP") == "1":
    site["gitlab"]["mcp_enabled"] = True
write_profile(new, site)
PYMODEL
guest_hostname=$(python3 -c 'import sys,tomllib;print(tomllib.load(open(sys.argv[1],"rb"))["hostname"])' "$inputs/deployment.toml")
cp "$RA_TEST_OPENCODE_BIN" "$inputs/opencode"
repo=$(git -C "$agent" rev-parse --show-toplevel)
baseline=${RA_TEST_FROM_REVISION:-fe9e662171f81f68d11eaab03c8be51a9c43a077}
git -C "$repo" rev-parse --verify "$baseline^{commit}" > "$inputs/archives/one.sha"
git -C "$repo" archive "$baseline" deployment.toml agent/real_agent agent/tools agent/deploy > "$inputs/archives/one.tar"
# Uncommitted candidates are identified only within this disposable rehearsal.
python3 "$agent/tests/fixtures/deployment-vm/archive.py" "$repo" "$inputs/archives"
# Copy only the few programs absent in the minimal cloud image from the Noble Runner.
# Shared libraries already present in the guest take precedence.
for program in git curl openssl rg getfacl setfacl newuidmap newgidmap; do
    file=$(command -v "$program")
    cp -L -- "$file" "$inputs/foundation/usr/bin/$program"
    while read -r lib; do
        [[ $lib == /usr/* || $lib == /lib/* ]] || continue
        install -D -m 0644 -- "$lib" "$inputs/foundation$(realpath -- "$lib")"
    done < <(ldd "$file" | awk '$2=="=>" && $3~/^\// {print $3}')
done
mkdir -p "$inputs/foundation/usr/lib"
cp -a /usr/lib/git-core "$inputs/foundation/usr/lib/"
truncate -s 768M "$lab/input.ext4"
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
qemu-img resize -q "$lab/guest.qcow2" 12G
timeout 600s qemu-system-x86_64 -accel kvm -machine q35 -cpu host -smp 2 -m 2456 \
    -nographic -monitor none -no-reboot -nic user,restrict=on,model=virtio-net-pci \
    -drive "file=$lab/guest.qcow2,if=virtio,format=qcow2" \
    -drive "file=$lab/seed.img,if=virtio,format=raw,readonly=on" \
    -drive "file=$lab/input.ext4,if=virtio,format=raw,readonly=on" </dev/null > "$lab/console.log" 2>&1
tr -d '\r' < "$lab/console.log" | grep -E '^RA_(REHEARSAL|KEEP)' || true
if ! grep -q '^RA_REHEARSAL_RESULT=0' "$lab/console.log"; then
    tr -d '\r' < "$lab/console.log" | sed -n '/OpenSSL 3\./,/RA_REHEARSAL_RESULT/p' | tail -65 >&2
    exit 1
fi
