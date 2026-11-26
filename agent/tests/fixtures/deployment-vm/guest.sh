#!/bin/bash
set -Eeuo pipefail
export SYSTEMD_COLORS=0 SYSTEMD_PAGER=cat PYTHONUNBUFFERED=1
exec > >(tee /var/log/real-agent-rehearsal.log >/dev/ttyS0) 2>&1
finish_rehearsal() {
    result=$?
    if (( result )); then
        journalctl --no-pager -n 75 -u real-agent-control.service -u real-agent-runtime.service \
            -u real-agent-gitlab-https.service -u 'real-agent-worker@*.service' || true
        tail -25 /data/real-agent-control/state/logs/service.log /var/lib/ra-fixture/site.log 2>/dev/null || true
        find /data/real-agent-control/state/tasks/jobs -name state.json -exec cat {} \; 2>/dev/null | tail -c 3000 || true
    fi
    echo "RA_REHEARSAL_RESULT=$result"
    systemctl poweroff
}
trap finish_rehearsal EXIT
trap 'echo "RA_REHEARSAL_FAILURE_LINE=$LINENO"' ERR
read -r expected_host agent_address agent_port < <(python3 - /fixture/deployment.json <<'PY'
import json
import sys
from urllib.parse import urlsplit

site = json.load(open(sys.argv[1]))
endpoint = urlsplit(site["health_url"])
print(site["hostname"], endpoint.hostname, endpoint.port)
PY
)
test "$(hostname -s)" = "$expected_host"
test ! -e /data/real-agent-compute/releases
# Commands copied only as test OS prerequisites from a Noble Runner.
cp -R --update=none --no-preserve=ownership /fixture/foundation/usr/. /usr/
ldconfig
for tool in git curl openssl rg getfacl setfacl; do
    if [[ ! -x /usr/bin/$tool ]]; then
        install -m 0755 "/fixture/foundation/usr/bin/$tool" "/usr/bin/$tool"
    fi
done
[[ -e /usr/bin/git-upload-pack ]] || ln -s git /usr/bin/git-upload-pack
for tool in git curl rg getfacl setfacl; do
    "$tool" --version >/dev/null
done
openssl version
# The disposable cloud image reserves 997 for timesyncd.
systemctl stop systemd-timesyncd.service
for triple in worker:993:979 runtime:994:981 control:997:983; do
    IFS=: read -r role uid gid <<< "$triple"
    other=$(getent passwd "$uid" | cut -d : -f 1 || true)
    if [[ -n $other ]]; then usermod -u "$((uid-100))" "$other"; fi
    groupadd -g "$gid" "real-agent-$role"
    useradd -M -u "$uid" -g "$gid" -d "/data/real-agent-$role" -s /usr/sbin/nologin "real-agent-$role"
done
groupadd -g 977 real-agent-rpc
groupadd -g 978 real-agent-workspace
install -d -m 0755 /data /data/real-agent-compute /data/real-agent-compute/incoming /opt/ra-base/etc
install -d -m 0700 -o 993 -g 979 /data/real-agent-worker
install -d -m 0700 -o 994 -g 981 /data/real-agent-runtime /run/user/994
install -d -m 0750 -o root -g 983 /etc/real-agent-platform
install -d -m 0700 /etc/real-agent-ci /var/lib/ra-fixture
cp -a /usr /opt/ra-base/
cp -a /bin /sbin /lib /lib64 /opt/ra-base/
cp -a /etc/ld.so.cache /opt/ra-base/etc/
install -m 0555 /fixture/opencode /opt/opencode
ip addr add "$agent_address/32" dev lo
ip addr add 192.168.9.74/32 dev lo
printf '%s\n' '192.168.9.74 gitlab.reallab.org.cn' >> /etc/hosts
openssl req -x509 -nodes -days 2 -newkey rsa:2048 -subj /CN=gitlab.reallab.org.cn \
    -addext 'subjectAltName=DNS:gitlab.reallab.org.cn' -keyout /var/lib/ra-fixture/tls.key \
    -out /var/lib/ra-fixture/tls.crt >/dev/null 2>&1
cat /var/lib/ra-fixture/tls.crt >> /etc/ssl/certs/ca-certificates.crt
git init -q -b main /var/lib/ra-fixture/repo
printf '%s\n' 'synthetic source' > /var/lib/ra-fixture/repo/README.md
git -C /var/lib/ra-fixture/repo -c user.name=Fixture -c user.email=fixture@example.invalid add README.md
git -C /var/lib/ra-fixture/repo -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm synthetic
git -C /var/lib/ra-fixture/repo rev-parse HEAD > /var/lib/ra-fixture/head
git clone -q --bare /var/lib/ra-fixture/repo /opt/fixture.git
chown -R 997:983 /opt/fixture.git
python3 -B /fixture/site.py > /var/lib/ra-fixture/site.log 2>&1 &
for _ in {1..30}; do
    [[ -S /run/user/994/docker.sock ]] && break
    sleep .2
done
test -S /run/user/994/docker.sock
cat > /etc/real-agent-platform/control.env <<'ENV'
RA_WEBHOOK_SECRET=fixture-webhook
RA_GITLAB_BASE_URL=https://gitlab.reallab.org.cn
RA_GITLAB_TOKEN=fixture-gitlab
RA_BOT_USER_ID=111
RA_ALLOWED_AUTHOR_IDS=99
RA_ALLOWED_SOURCES=127.0.0.1/32
RA_DB_PATH=/data/real-agent-control/state/database/agent.sqlite3
RA_LISTEN_HOST=0.0.0.0
RA_EXECUTOR=worker
RA_WORKER_CONFIG=/etc/real-agent-platform/worker.json
RA_EXECUTOR_TIMEOUT=300
RA_MAX_ATTEMPTS=1
RA_DRY_RUN=false
HOME=/data/real-agent-control/state
GIT_CONFIG_GLOBAL=/etc/real-agent-platform/gitconfig
GIT_TERMINAL_PROMPT=0
ENV
printf 'RA_LISTEN_PORT=%s\n' "$agent_port" >> /etc/real-agent-platform/control.env
install -m 0640 /fixture/deployment.json /etc/real-agent-platform/deployment.json
cat > /etc/real-agent-platform/worker.json <<'JSON'
{
 "root":"/data/real-agent-control/state/tasks",
 "max_workers":1,
 "worker":{"workspaces":"/data/real-agent-worker/workspaces","uid":993},
 "backend":"opencode",
 "backends":{"opencode":{"binary":"RELEASE_COMMIT","provider":{
    "endpoint":"https://gitlab.reallab.org.cn","model":"fixture","api_key":"fixture-model"}}},
 "projects":{"496":{"path":"lab/fixture","remote":"/opt/fixture.git","allow_developer_members":true}}
}
JSON
chmod 0600 /etc/real-agent-platform/control.env
chown root:983 /etc/real-agent-platform/worker.json
chmod 0640 /etc/real-agent-platform/worker.json
printf '%s\n' 'PRIVATE-TOKEN: fixture-gitlab' > /etc/real-agent-ci/gitlab-api-header
chmod 0600 /etc/real-agent-ci/gitlab-api-header
cp /fixture/archives/* /data/real-agent-compute/incoming/
tar -xOf /fixture/archives/one.tar agent/tools/deploy_agent.py > /usr/local/sbin/real-agent-deploy
chmod 0555 /usr/local/sbin/real-agent-deploy
incoming=/data/real-agent-compute/incoming
apply() {
    file=$incoming/$1.tar
    read -r commit < "$incoming/$1.sha"
    digest=$(sha256sum "$file" | cut -d ' ' -f 1)
    real-agent-deploy apply "$file" "$digest" "$commit" /opt/ra-base /opt/opencode
}
check() {
    read -r expected < "$incoming/$1.sha"
    root=/data/real-agent-compute/releases/$expected
    test "$(systemctl show real-agent-control -p WorkingDirectory --value)" = "$root"
    test "$(systemctl show real-agent-runtime -p WorkingDirectory --value)" = "$root"
    test "$(systemctl show 'real-agent-worker@496-mr\x2d1.service' -p RootDirectory --value)" = "$root/worker-root"
    cmp <(tar -xOf "$incoming/$1.tar" agent/deploy/worker/Agent.md) "$root/worker-root/opt/real-agent/share/AGENTS.md"
    cmp <(tar -xOf "$incoming/$1.tar" agent/deploy/worker/skills/gitlab-job-diagnosis/SKILL.md) \
        "$root/worker-root/opt/real-agent/share/skills/gitlab-job-diagnosis/SKILL.md"
    grep -Fq "$root/tools/git-credential-agent" /etc/real-agent-platform/gitconfig
    runtime=$(systemctl show real-agent-runtime -p ExecStart --value)
    for flag in --compute-cpus=32 --compute-memory-mib=32768 --compute-pids=256 --max-lease-seconds=0; do
        grep -Fq -- "$flag" <<< "$runtime"
    done
    test "$(cat "$root/RELEASE_COMMIT")" = "$expected"
    test -S /run/real-agent-runtime/runtime.sock
    systemctl is-active real-agent-control real-agent-runtime real-agent-worker-launch.socket real-agent-gitlab-https.socket
    ! systemctl is-active --quiet real-agent-retention.timer
}
note() {
    python3 -B - "$1" "$agent_port" <<'PY'
import json, re, sqlite3, sys, time
from urllib import request
note = int(sys.argv[1])
thread = "a"*37 + f"{note:03d}"
body = {"object_kind":"note","event_type":"note","user":{"id":99,"username":"developer"},
        "project_id":496,"project":{"id":496,"path_with_namespace":"lab/fixture"},
        "object_attributes":{"id":note,"note":"@real-agent diagnose the CI trace","noteable_type":"MergeRequest",
          "noteable_id":123,"author_id":99,"project_id":496,"discussion_id":thread,"system":False,"action":"create",
          "created_at":"2026-11-23T00:00:00Z","updated_at":"2026-11-23T00:00:00Z"},
        "merge_request":{"id":123,"iid":1,"state":"opened","source_branch":"main","target_branch":"main",
            "source_project_id":496,"target_project_id":496}}
url=f"http://127.0.0.1:{int(sys.argv[2])}/webhook/gitlab"
headers={"Content-Type":"application/json","X-Gitlab-Token":"fixture-webhook","X-Gitlab-Event":"Note Hook"}
def send():
    return json.load(request.urlopen(request.Request(url, json.dumps(body).encode(), headers),timeout=10))
response = send()
assert response["status"]=="queued", response
for _ in range(90):
    with sqlite3.connect("file:/data/real-agent-control/state/database/agent.sqlite3?mode=ro",uri=True) as db:
        state,reply=db.execute("SELECT state,reply_note_id FROM tasks WHERE note_id=?",(note,)).fetchone()
    if state=="replied":
        break
    if state in ("failed","needs_review"):
        raise AssertionError(state)
    time.sleep(1)
else:
    raise RuntimeError("Worker reply did not settle")
req=request.Request("https://gitlab.reallab.org.cn/api/v4/projects/496/merge_requests/1/discussions/"+thread,
                    headers={"PRIVATE-TOKEN":"fixture-gitlab"})
notes=json.load(request.urlopen(req,timeout=5))["notes"]
assert len(notes)==1 and notes[0]["id"]==reply and "fixture compiler failed at step 42" in notes[0]["body"], notes
assert send()["status"]=="duplicate"
print(f"RA_REHEARSAL_NOTE={note} reply={reply}")
PY
}
read -r first < "$incoming/one.sha"
digest=$(sha256sum "$incoming/one.tar" | cut -d ' ' -f 1)
real-agent-deploy plan "$incoming/one.tar" "$digest" "$first" /opt/ra-base /opt/opencode
test ! -e /data/real-agent-compute/releases
apply one
check one
echo RA_REHEARSAL_FRESH=ok
note 101
apply two
check two
echo RA_REHEARSAL_UPGRADE=ok
note 102
if apply unhealthy; then
    echo 'unhealthy deployment unexpectedly passed'
    exit 1
fi
check two
echo RA_REHEARSAL_AUTO_RECOVERY=ok
real-agent-deploy rollback
check one
note 103
python3 -B - <<'PY'
import sqlite3

with sqlite3.connect("file:/data/real-agent-control/state/database/agent.sqlite3?mode=ro", uri=True) as db:
    assert db.execute("SELECT note_id, reply_note_id FROM tasks ORDER BY note_id").fetchall() == [
        (101, 100), (102, 101), (103, 102)]
PY
echo RA_REHEARSAL_ROLLBACK=ok
