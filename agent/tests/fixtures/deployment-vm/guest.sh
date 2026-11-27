#!/bin/bash
set -Eeuo pipefail
export SYSTEMD_COLORS=0 SYSTEMD_PAGER=cat PYTHONUNBUFFERED=1
exec > >(tee /var/log/real-agent-rehearsal.log >/dev/ttyS0) 2>&1
finish_rehearsal() {
    result=$?
    if (( result )); then
        journalctl --no-pager -n 75 -u real-agent-control.service -u real-agent-runtime.service \
            -u real-agent-gitlab-https.service -u 'real-agent-worker@*.service' || true
        tail -25 "${CONTROL_STATE:-/nonexistent}/logs/service.log" /var/lib/ra-fixture/site.log 2>/dev/null || true
        find "${CONTROL_STATE:-/nonexistent}/tasks/jobs" -name state.json -exec cat {} \; 2>/dev/null | tail -c 3000 || true
    fi
    echo "RA_REHEARSAL_RESULT=$result"
    systemctl poweroff
}
trap finish_rehearsal EXIT
trap 'echo "RA_REHEARSAL_FAILURE_LINE=$LINENO"' ERR
profile=/run/ra-fixture-deployment.toml
install -m 0644 /fixture/deployment.toml "$profile"
tar -xOf /fixture/archives/one.tar agent/real_agent/site_settings.py > /usr/local/sbin/site_settings.py
chmod 0555 /usr/local/sbin/site_settings.py
layout=$(python3 /usr/local/sbin/site_settings.py "$profile" shell)
eval "$layout"
export RA_SITE_PROFILE="$CONFIG_DIR/deployment.toml"
expected_host=$(hostname -s)
test "$expected_host" = "$(python3 -c 'import tomllib;print(tomllib.load(open("/fixture/deployment.toml","rb"))["hostname"])')"
test ! -e "$RELEASES"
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
for role in CONTROL RUNTIME WORKER; do
    user=${role}_USER group=${role}_GROUP uid=${role}_UID gid=${role}_GID home_path=${role}_HOME
    groupadd -g "${!gid}" "${!group}"
    useradd -M -u "${!uid}" -g "${!gid}" -d "${!home_path}" -s /usr/sbin/nologin "${!user}"
done
groupadd -g "$RPC_GID" "$RPC_GROUP"
groupadd -g "$WORKSPACE_GID" "$WORKSPACE_GROUP"
install -d -m 0755 "$RELEASE_HOME/incoming" /opt/ra-base/etc
install -d -m 0700 -o "$WORKER_UID" -g "$WORKER_GID" "$WORKER_HOME"
install -d -m 0700 -o "$RUNTIME_UID" -g "$RUNTIME_GID" "$RUNTIME_HOME" "${DOCKER_SOCKET%/*}"
install -d -m 0750 -o root -g "$CONTROL_GID" "$CONFIG_DIR"
install -d -m 0700 "${GITLAB_HEADER%/*}" /var/lib/ra-fixture
install -m 0640 -g "$CONTROL_GID" "$profile" "$RA_SITE_PROFILE"
cp -a /usr /opt/ra-base/
cp -a /bin /sbin /lib /lib64 /opt/ra-base/
cp -a /etc/ld.so.cache /opt/ra-base/etc/
install -m 0555 /fixture/opencode /opt/opencode
gitlab_host=$(python3 -c 'import sys;from urllib.parse import urlsplit;print(urlsplit(sys.argv[1]).hostname)' "$GITLAB_URL")
printf '%s %s\n' "${GITLAB_NETWORK%/*}" "$gitlab_host" >> /etc/hosts
openssl req -x509 -nodes -days 2 -newkey rsa:2048 -subj "/CN=$gitlab_host" \
    -addext "subjectAltName=DNS:$gitlab_host" -keyout /var/lib/ra-fixture/tls.key \
    -out /var/lib/ra-fixture/tls.crt >/dev/null 2>&1
cat /var/lib/ra-fixture/tls.crt >> "$GITLAB_CA"
git init -q -b main /var/lib/ra-fixture/repo
printf '%s\n' 'synthetic source' > /var/lib/ra-fixture/repo/README.md
git -C /var/lib/ra-fixture/repo -c user.name=Fixture -c user.email=fixture@example.invalid add README.md
git -C /var/lib/ra-fixture/repo -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm synthetic
git -C /var/lib/ra-fixture/repo rev-parse HEAD > /var/lib/ra-fixture/head
git clone -q --bare /var/lib/ra-fixture/repo /opt/fixture.git
chown -R "$CONTROL_UID:$CONTROL_GID" /opt/fixture.git
export DOCKER_SOCKET RUNTIME_UID RUNTIME_GID GITLAB_UPSTREAM GITLAB_URL CONTROL_STATE
python3 -B /fixture/site.py > /var/lib/ra-fixture/site.log 2>&1 &
for _ in {1..30}; do
    [[ -S "$DOCKER_SOCKET" ]] && break
    sleep .2
done
test -S "$DOCKER_SOCKET"
cat > "$CONFIG_DIR/control.env" <<'ENV'
RA_WEBHOOK_SECRET=fixture-webhook
RA_GITLAB_TOKEN=fixture-gitlab
RA_MODEL_API_KEY=fixture-model
ENV
cat > "$CONFIG_DIR/worker.json" <<'JSON'
{"backend":"opencode","backends":{"opencode":{"binary":"RELEASE_MANAGED"}},
"projects":{"496":{"path":"lab/fixture","remote":"/opt/fixture.git","allow_developer_members":true}}}
JSON
chmod 0600 "$CONFIG_DIR/control.env"
chown "root:$CONTROL_GID" "$CONFIG_DIR/worker.json"
chmod 0640 "$CONFIG_DIR/worker.json"
printf '%s\n' 'PRIVATE-TOKEN: fixture-gitlab' > "$GITLAB_HEADER"
chmod 0600 "$GITLAB_HEADER"
cp /fixture/archives/* "$RELEASE_HOME/incoming"/
tar -xOf /fixture/archives/one.tar agent/tools/deploy_agent.py > /usr/local/sbin/real-agent-deploy
chmod 0555 /usr/local/sbin/real-agent-deploy
incoming="$RELEASE_HOME/incoming"
apply() {
    file=$incoming/$1.tar
    read -r commit < "$incoming/$1.sha"
    digest=$(sha256sum "$file" | cut -d ' ' -f 1)
    real-agent-deploy apply "$file" "$digest" "$commit" /opt/ra-base /opt/opencode
}
check() {
    read -r expected < "$incoming/$1.sha"
    root="$RELEASES"/$expected
    test "$(systemctl show real-agent-control -p WorkingDirectory --value)" = "$root"
    test "$(systemctl show real-agent-runtime -p WorkingDirectory --value)" = "$root"
    test "$(systemctl show 'real-agent-worker@496-mr\x2d1.service' -p RootDirectory --value)" = "$root/worker-root"
    cmp <(tar -xOf "$incoming/$1.tar" agent/deploy/worker/Agent.md) "$root/worker-root/opt/real-agent/share/AGENTS.md"
    cmp <(tar -xOf "$incoming/$1.tar" agent/deploy/worker/skills/gitlab-job-diagnosis/SKILL.md) \
        "$root/worker-root/opt/real-agent/share/skills/gitlab-job-diagnosis/SKILL.md"
    grep -Fq "$root/tools/git-credential-agent" "$CONFIG_DIR/gitconfig"
    cmp "$root/deployment.toml" "$RA_SITE_PROFILE"
    test "$(systemctl show real-agent-runtime -p TasksMax --value)" = "$RESOURCE_RUNTIME_TASKS"
    test "$(systemctl show real-agent-runtime -p MemoryMax --value)" = "$((RESOURCE_RUNTIME_MEMORY_MIB * 1024 * 1024))"
    test "$(cat "$root/RELEASE_COMMIT")" = "$expected"
    test -S "$RUNTIME_SOCKET"
    python3 -B "$root/tools/show_config.py" | python3 -I -B -c '
import json, sys
release, socket, gitlab_socket = sys.argv[1:]
raw = sys.stdin.read()
data = json.loads(raw)
assert data["profile"] == release + "/deployment.toml"
assert data["effective"]["docker_socket"] == socket
project = data["projects"]["496"]
assert project["enabled"] and project["path"] == "lab/fixture" and project["backend"] == "opencode"
assert data["backends"]["opencode"]["verified"]
# The fixture socket path contains the synthetic token name as a directory component.
public = raw.replace(gitlab_socket, "")
assert all(secret not in public for secret in ("fixture-webhook", "fixture-gitlab", "fixture-model"))
' "$root" "$DOCKER_SOCKET" "$GITLAB_SOCKET"
    systemctl is-active real-agent-control real-agent-runtime real-agent-worker-launch.socket real-agent-gitlab-https.socket
    ! systemctl is-active --quiet real-agent-retention.timer
}
note() {
    python3 -B - "$1" "$WEBHOOK_URL" <<'PY'
import json, os, sqlite3, sys, time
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
url=sys.argv[2]
headers={"Content-Type":"application/json","X-Gitlab-Token":"fixture-webhook","X-Gitlab-Event":"Note Hook"}
def send():
    return json.load(request.urlopen(request.Request(url, json.dumps(body).encode(), headers),timeout=10))
response = send()
assert response["status"]=="queued", response
for _ in range(90):
    with sqlite3.connect(f"file:{os.environ['CONTROL_STATE']}/database/agent.sqlite3?mode=ro",uri=True) as db:
        state,reply=db.execute("SELECT state,reply_note_id FROM tasks WHERE note_id=?",(note,)).fetchone()
    if state=="replied":
        break
    if state in ("failed","needs_review"):
        raise AssertionError(state)
    time.sleep(1)
else:
    raise RuntimeError("Worker reply did not settle")
req=request.Request(os.environ["GITLAB_URL"] + "/api/v4/projects/496/merge_requests/1/discussions/" + thread,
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
test ! -e "$RELEASES"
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
import os, sqlite3

with sqlite3.connect(f"file:{os.environ['CONTROL_STATE']}/database/agent.sqlite3?mode=ro", uri=True) as db:
    assert db.execute("SELECT note_id, reply_note_id FROM tasks ORDER BY note_id").fetchall() == [
        (101, 100), (102, 101), (103, 102)]
PY
echo RA_REHEARSAL_ROLLBACK=ok
