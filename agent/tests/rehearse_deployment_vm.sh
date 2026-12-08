#!/usr/bin/env bash
# Boot a fresh Ubuntu guest with no network egress and exercise the real installer.
set -euo pipefail
agent=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
: "${RA_TEST_VM_IMAGE:?Path to the verified Ubuntu 24.04 minimal cloud image}"
: "${RA_TEST_VM_IMAGE_SHA256:?SHA256 of the approved VM image}"
: "${RA_TEST_OPENCODE_BIN:?Path to the locked OpenCode binary}"
printf '%s  %s\n' "$RA_TEST_VM_IMAGE_SHA256" "$RA_TEST_VM_IMAGE" | sha256sum -c -
lab=$(mktemp -d "${TMPDIR:-/tmp}/real-agent-deploy-vm.XXXXXXXX")
printf 'VM rehearsal evidence: %s\n' "$lab"
console=${RA_TEST_VM_CONSOLE:-$lab/console.log}
cleanup() {
    if [[ $console == "$lab/console.log" && -f $console ]]; then
        find "$lab" -mindepth 1 -maxdepth 1 ! -name console.log -exec rm -rf --one-file-system -- {} +
    else
        rm -rf --one-file-system -- "$lab"
    fi
}
trap cleanup EXIT
inputs=$lab/inputs
mkdir -p "$inputs"/{archives,foundation/usr/bin}
cp "$agent/tests/fixtures/deployment-vm/"{guest.sh,site.py,sample_worker_slice.py} "$inputs/"
repo=$(git -C "$agent" rev-parse --show-toplevel)
default_baseline=0597622d4afaef5b8c786099d0ddbe36ec57a32f
baseline=$(git -C "$repo" rev-parse --verify "${RA_TEST_FROM_REVISION:-$default_baseline}^{commit}")
printf '%s\n' "$baseline" > "$inputs/archives/one.sha"
git -C "$repo" archive "$baseline" deployment.toml agent/real_agent agent/tools agent/deploy > "$inputs/archives/one.tar"
if [[ -n ${RA_TEST_CANDIDATE_ARCHIVE:-} ]]; then
    cp "$RA_TEST_CANDIDATE_ARCHIVE" "$inputs/archives/two.tar"
fi
python3 "$agent/tests/fixtures/deployment-vm/archive.py" "$repo" "$inputs/archives"
archive_lock() {
    tar -xOf "$inputs/archives/$1.tar" "agent/real_agent/$2.lock.json"
}
binary_sha() {
    python3 -c 'import json,sys; print(json.load(sys.stdin)["binary_sha256"])'
}
expected=$(archive_lock two opencode | binary_sha)
printf '%s  %s\n' "$expected" "$RA_TEST_OPENCODE_BIN" | sha256sum -c -
archive_lock one opencode > "$lab/baseline-opencode.lock.json"
baseline_sha=$(binary_sha < "$lab/baseline-opencode.lock.json")
if [[ $baseline_sha != "$expected" ]]; then
    baseline_binary=${RA_TEST_BASE_OPENCODE_BIN:-}
    if [[ -z $baseline_binary ]]; then
        : "${RA_TEST_CLI_CACHE:?set RA_TEST_BASE_OPENCODE_BIN to the locked baseline binary, or configure RA_TEST_CLI_CACHE}"
        baseline_binary=$(python3 -I -B "$agent/tools/cli_assets.py" ensure opencode \
            "$lab/baseline-opencode.lock.json" "$RA_TEST_CLI_CACHE")
    fi
    printf '%s  %s\n' "$baseline_sha" "$baseline_binary" | sha256sum -c -
    cp "$baseline_binary" "$inputs/baseline-opencode"
fi
if [[ ${RA_TEST_FETCH_LOCKED_CLI:-0} == 1 ]]; then
    touch "$inputs/fetch-locked-cli"
fi
if [[ -n ${RA_TEST_CLAUDE_BIN:-} ]]; then
    expected=$(archive_lock two claude | binary_sha)
    printf '%s  %s\n' "$expected" "$RA_TEST_CLAUDE_BIN" | sha256sum -c -
    cp "$RA_TEST_CLAUDE_BIN" "$inputs/claude"
    cp "$agent/tests/fixtures/claude_provider.py" "$inputs/"
    if archive_lock one claude > "$lab/baseline-claude.lock.json" 2>/dev/null; then
        baseline_sha=$(binary_sha < "$lab/baseline-claude.lock.json")
        baseline_binary=$RA_TEST_CLAUDE_BIN
        if [[ $baseline_sha != "$expected" ]]; then
            : "${RA_TEST_CLI_CACHE:?configure RA_TEST_CLI_CACHE for the baseline Claude Code binary}"
            baseline_binary=$(python3 -I -B "$agent/tools/cli_assets.py" ensure claude \
                "$lab/baseline-claude.lock.json" "$RA_TEST_CLI_CACHE")
        fi
        printf '%s  %s\n' "$baseline_sha" "$baseline_binary" | sha256sum -c -
        cp "$baseline_binary" "$inputs/baseline-claude"
    fi
fi
tar -xOf "$inputs/archives/one.tar" agent/deploy/worker/real-agent-worker@.service > "$lab/baseline-worker.service"
legacy_model=0
if ! grep -Fq '@MODEL_CREDENTIAL@' "$lab/baseline-worker.service"; then
    legacy_model=1
fi
if [[ -n ${RA_TEST_COMPUTE_DIR:-} ]]; then
    mkdir "$inputs/compute"
    cp -r "$RA_TEST_COMPUTE_DIR"/{engine.tgz,rootless.tgz,registry,image} "$inputs/compute/"
    cp "$agent/tests/fixtures/deployment-vm/compute.sh" "$inputs/"
fi
PYTHONPATH="$agent/tests" python3 - "$inputs" "$legacy_model" <<'PYTHON'
import os, sys, tarfile
from pathlib import Path
from site_fixture import fixture_site, write_profile

inputs = Path(sys.argv[1])


def configure_fixture_decision(opencode, release):
    with tarfile.open(inputs / "archives" / f"{release}.tar") as archive:
        control = archive.extractfile("agent/deploy/control/real-agent-control.service").read()
    if b"@DECISION_CREDENTIAL@" not in control:
        return False
    opencode.update(auto_selector_profile="decision", profiles={
        "decision": {"model": "deepseek-flash", "credential": "test-decision"},
    })
    return True


site = fixture_site()
site["resources"]["worker_policy"]["max_workers"] = 2
site["agent"]["opencode"]["credential"] = "test-model"
site["gitlab"]["mcp_enabled"] = os.environ.get("RA_TEST_GITLAB_MCP") == "1"
if site["gitlab"]["mcp_enabled"]:
    site["gitlab"]["mcp_dry_run_enabled"] = True
image = inputs / "compute/image"
if image.is_file():
    site["compute"]["image"] = image.read_text().strip()
    site["resources"]["compute"].update(cpus=1, memory_mib=512, pids=96)
    site["resources"]["storage"]["task_mib"] = 128
if (inputs / "claude").is_file():
    site["agent"]["claude_code"] = {
        "binary": "/opt/claude", "credential": "test-claude",
        "endpoint": site["gitlab"]["url"], "model": "claude-sonnet-4-6", "output_tokens": 2048,
    }
candidate_decision = configure_fixture_decision(site["agent"]["opencode"], "two")
if candidate_decision:
    (inputs / "task-decision").touch()
write_profile(inputs / "candidate.toml", site)

# Rebuild the baseline profile before configuring its own decision model.
opencode = site["agent"]["opencode"]
site["agent"]["opencode"] = {
    key: opencode[key] for key in ("endpoint", "model", "context_tokens", "output_tokens", "credential")
}
if configure_fixture_decision(site["agent"]["opencode"], "one") or candidate_decision:
    (inputs / "task-decision-credential").touch()
site["gitlab"].pop("mcp_dry_run_enabled", None)
if (inputs / "baseline-claude").is_file():
    site["agent"]["claude_code"]["binary"] = "/opt/baseline-claude"
else:
    site["agent"].pop("claude_code", None)
if sys.argv[2] == "1":
    del site["agent"]["opencode"]["credential"]
    del site["gitlab"]["mcp_enabled"]
    site["resources"]["worker_policy"]["provider_max_calls"] = 0
write_profile(inputs / "deployment.toml", site)
PYTHON
guest_hostname=$(python3 -c 'import sys,tomllib;print(tomllib.load(open(sys.argv[1],"rb"))["hostname"])' "$inputs/deployment.toml")
cp "$RA_TEST_OPENCODE_BIN" "$inputs/opencode"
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
input_size=768M
if [[ -f "$inputs/claude" ]]; then input_size=1152M; fi
truncate -s "$input_size" "$lab/input.ext4"
for baseline_binary in "$inputs"/baseline-{opencode,claude}; do
    if [[ -f "$baseline_binary" ]]; then
        truncate -s "+$(stat -c %s "$baseline_binary")" "$lab/input.ext4"
    fi
done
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
qemu_status=0
timeout 1h qemu-system-x86_64 -accel kvm -machine q35 -cpu host -smp 2 -m 2456 \
    -nographic -monitor none -no-reboot -nic user,restrict=on,model=virtio-net-pci \
    -drive "file=$lab/guest.qcow2,if=virtio,format=qcow2" \
    -drive "file=$lab/seed.img,if=virtio,format=raw,readonly=on" \
    -drive "file=$lab/input.ext4,if=virtio,format=raw,readonly=on" </dev/null > "$console" 2>&1 || qemu_status=$?
tr -d '\r' < "$console" | grep -E '^RA_(REHEARSAL|KEEP)' || true
if (( qemu_status != 0 )) || ! grep -Eq '^RA_REHEARSAL_RESULT=0[[:space:]]*$' "$console"; then
    printf 'Deployment rehearsal failed (QEMU exit %s)\n' "$qemu_status" >&2
    tail -n 120 "$console" | tr -d '\r' >&2
    exit "$((qemu_status == 0 ? 1 : qemu_status))"
fi

prune_cli_cache() {
    local revision dir tool lock
    local -a keep=(--lock-dir "$agent/real_agent" --keep "$RA_TEST_OPENCODE_BIN")
    if [[ -n ${RA_TEST_CLAUDE_BIN:-} ]]; then
        keep+=(--keep "$RA_TEST_CLAUDE_BIN")
    fi
    for revision in "$baseline" "$default_baseline" "${RA_TEST_CLI_RETAIN_REF:-}"; do
        [[ -n $revision ]] || continue
        dir=$(mktemp -d "$lab/locks.XXXXXXXX") || return
        for tool in opencode claude; do
            lock="agent/real_agent/$tool.lock.json"
            if [[ $tool == claude ]] && ! git -C "$repo" cat-file -e "$revision:$lock" 2>/dev/null; then
                continue
            fi
            git -C "$repo" show "$revision:$lock" > "$dir/$tool.lock.json" || return
        done
        keep+=(--lock-dir "$dir")
    done
    python3 -I -B "$agent/tools/cli_assets.py" prune-scratch "$RA_TEST_CLI_CACHE" cli --apply &&
        python3 -I -B "$agent/tools/cli_assets.py" prune "$RA_TEST_CLI_CACHE" "${keep[@]}" --apply
}

if [[ ${RA_TEST_PRUNE_CLI_CACHE:-0} == 1 ]]; then
    prune_cli_cache || printf 'Runner CLI cache cleanup requires review\n' >&2
fi
