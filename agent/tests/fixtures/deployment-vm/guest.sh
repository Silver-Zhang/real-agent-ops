#!/bin/bash
set -Eeuo pipefail
export SYSTEMD_COLORS=0 SYSTEMD_PAGER=cat PYTHONUNBUFFERED=1
exec > >(tee /var/log/real-agent-rehearsal.log >/dev/ttyS0) 2>&1
finish_rehearsal() {
    result=$?
    if (( result )); then
        journalctl --no-pager -n 75 -u real-agent-control.service -u real-agent-runtime.service \
            -u real-agent-gitlab-https.service -u 'real-agent-worker@*.service' || true
        tail -n 25 "${RUNTIME_STATE:-/nonexistent}/service.log" "${CONTROL_STATE:-/nonexistent}/logs/service.log" /var/lib/ra-fixture/site.log 2>/dev/null || true
        if [[ -d /fixture/compute ]]; then
            journalctl --no-pager -n 20 _SYSTEMD_USER_UNIT=fixture-docker.service || true
        fi
        tail -n 12 "${CONTROL_STATE:-/nonexistent}"/tasks/jobs/note-*/agent.stderr.log 2>/dev/null | tail -32 || true
        find "${CONTROL_STATE:-/nonexistent}/tasks/jobs" -name state.json -exec cat {} \; 2>/dev/null | tail -c 3000 || true
        printf '\n'
    fi
    systemctl stop fixture-git.service 2>/dev/null || true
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
baseline_opencode=/opt/opencode
if [[ -f /fixture/baseline-opencode ]]; then
    baseline_opencode=/opt/baseline-opencode
    install -m 0555 /fixture/baseline-opencode "$baseline_opencode"
fi
if [[ -f /fixture/claude && ! -f /fixture/fetch-locked-cli ]]; then
    install -m 0555 /fixture/claude /opt/claude
fi
if [[ -f /fixture/baseline-claude ]]; then
    install -m 0555 /fixture/baseline-claude /opt/baseline-claude
fi
gitlab_host=$(python3 -c 'import sys;from urllib.parse import urlsplit;print(urlsplit(sys.argv[1]).hostname)' "$GITLAB_URL")
printf '%s %s\n' "${GITLAB_NETWORK%/*}" "$gitlab_host" >> /etc/hosts
openssl req -x509 -nodes -days 2 -newkey rsa:2048 -subj "/CN=$gitlab_host" \
    -addext "subjectAltName=DNS:$gitlab_host" -keyout /var/lib/ra-fixture/tls.key \
    -out /var/lib/ra-fixture/tls.crt >/dev/null 2>&1
cat /var/lib/ra-fixture/tls.crt >> "$GITLAB_CA"
git init -q -b main /var/lib/ra-fixture/repo
printf '%s\n' 'synthetic source' > /var/lib/ra-fixture/repo/README.md
cat >/var/lib/ra-fixture/repo/check.cpp <<'CPP'
extern "C" int puts(const char *);
int main() { puts("17"); }
CPP
cat >/var/lib/ra-fixture/repo/CMakeLists.txt <<'CMAKE'
cmake_minimum_required(VERSION 3.16)
project(check LANGUAGES CXX)
enable_testing()
add_executable(check check.cpp)
add_test(NAME output COMMAND check)
CMAKE
git -C /var/lib/ra-fixture/repo add README.md check.cpp CMakeLists.txt
git -C /var/lib/ra-fixture/repo -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm synthetic
git -C /var/lib/ra-fixture/repo rev-parse HEAD > /var/lib/ra-fixture/head
git clone -q --bare /var/lib/ra-fixture/repo /opt/fixture.git
git --git-dir=/opt/fixture.git update-ref refs/merge-requests/1/head "$(cat /var/lib/ra-fixture/head)"
git --git-dir=/opt/fixture.git update-ref refs/heads/topic/publish "$(cat /var/lib/ra-fixture/head)"
# Only workflow-capable candidates exercise the pair. Keep historical archive runs intact.
if tar -tf /fixture/archives/two.tar agent/real_agent/review_workflow.py >/dev/null 2>&1; then
    repo=/var/lib/ra-fixture/repo
    git -C "$repo" switch -qc topic/review
    printf '%s\n' 'Review the fixture change.' > "$repo/review.txt"
    git -C "$repo" add review.txt
    git -C "$repo" -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm 'Review pair'
    git -C "$repo" push -q /opt/fixture.git HEAD:refs/heads/topic/review
    git -C "$repo" switch -q main
    touch /var/lib/ra-fixture/review-pair
fi
chown -R "$CONTROL_UID:$CONTROL_GID" /opt/fixture.git
# A separate fixture Git service owns the remote. The Agent keeps ProtectSystem=strict.
systemd-run --unit=fixture-git --uid="$CONTROL_USER" --collect --property=TimeoutStopSec=5s \
    /usr/lib/git-core/git-daemon --listen=127.0.0.1 --port=9418 \
    --base-path=/opt --strict-paths --export-all --enable=receive-pack /opt/fixture.git

export DOCKER_SOCKET RUNTIME_UID RUNTIME_GID GITLAB_UPSTREAM GITLAB_URL CONTROL_STATE RUNTIME_STATE RUNTIME_ENVIRONMENTS
python3 -B /fixture/site.py > /var/lib/ra-fixture/site.log 2>&1 &
if [[ -d /fixture/compute ]]; then
    export RUNTIME_USER
    bash /fixture/compute.sh
fi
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
 "projects":{"496":{"path":"lab/fixture","remote":"git://127.0.0.1/fixture.git","allow_developer_members":true,"allow_issue_tasks":true}}}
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
opencode_for() {
    if [[ $1 == one ]]; then
        printf '%s\n' "$baseline_opencode"
    else
        printf '%s\n' /opt/opencode
    fi
}
run_deploy() {
    local variant=$1
    shift
    if [[ $variant != one && -f /fixture/fetch-locked-cli ]]; then
        if [[ $1 == plan ]]; then
            shift
            real-agent-deploy plan --locked-cli "$@" "$baseline_opencode"
        else
            RA_FETCH_LOCKED_CLI=1 real-agent-deploy "$@" "$baseline_opencode"
        fi
    else
        real-agent-deploy "$@" "$(opencode_for "$variant")"
    fi
}
apply() {
    file=$incoming/$1.tar
    read -r commit < "$incoming/$1.sha"
    digest=$(sha256sum "$file" | cut -d ' ' -f 1)
    run_deploy "$1" apply "$file" "$digest" "$commit" /opt/ra-base
}
check() {
    read -r expected < "$incoming/$1.sha"
    root="$RELEASES"/$expected
    test "$(systemctl show real-agent-control -p WorkingDirectory --value)" = "$root"
    test "$(systemctl show real-agent-runtime -p WorkingDirectory --value)" = "$root"
    test "$(systemctl show 'real-agent-worker@496-mr\x2d1.service' -p RootDirectory --value)" = "$root/worker-root"
    cmp "$(opencode_for "$1")" "$root/worker-root/opt/real-agent/opencode"
    cmp <(tar -xOf "$incoming/$1.tar" agent/deploy/worker/Agent.md) "$root/worker-root/opt/real-agent/share/AGENTS.md"
    cmp <(tar -xOf "$incoming/$1.tar" agent/deploy/worker/skills/gitlab-job-diagnosis/SKILL.md) \
        "$root/worker-root/opt/real-agent/share/skills/gitlab-job-diagnosis/SKILL.md"
    grep -Fq "$root/tools/git-credential-agent" "$CONFIG_DIR/gitconfig"
    models="deploy/sites/$expected_host/agent.toml"
    if [[ -f "$root/$models" ]]; then
        cmp <(tar -xOf "$incoming/$1.tar" "agent/$models") "$root/$models"
        cmp <(tail -n +2 "$root/deployment.toml") /fixture/candidate.toml
        python3 -B - "$root" "$models" <<'PYTHON'
import sys, tomllib
from pathlib import Path
root, models = map(Path, sys.argv[1:])
sys.path.insert(0, str(root))
from real_agent.site_settings import read_profile
site = read_profile(root / "deployment.toml", trusted=True)
assert site["managed_agent"]
assert site["agent"] == tomllib.loads((root / models).read_text())["agent"]
PYTHON
        echo RA_REHEARSAL_MANAGED_AGENT=ok
    elif [[ $1 == one ]]; then
        cmp "$root/deployment.toml" /fixture/deployment.toml
    else
        cmp "$root/deployment.toml" /fixture/candidate.toml
    fi
    test "$(systemctl show real-agent-runtime -p TasksMax --value)" = "$RESOURCE_RUNTIME_TASKS"
    test "$(systemctl show real-agent-runtime -p MemoryMax --value)" = "$((RESOURCE_RUNTIME_MEMORY_MIB * 1024 * 1024))"
    test "$(cat "$root/RELEASE_COMMIT")" = "$expected"
    test -S "$RUNTIME_SOCKET"
    python3 -B "$root/tools/show_config.py" | python3 -I -B -c '
import json, sys
release, socket, gitlab_socket, stage = sys.argv[1:]
raw = sys.stdin.read()
data = json.loads(raw)
assert data["profile"] == release + "/deployment.toml"
if stage == "two":
    assert data["release_commit"] == release.rsplit("/", 1)[1]
assert data["effective"]["docker_socket"] == socket
project = data["projects"]["496"]
assert project["enabled"] and project["path"] == "lab/fixture" and project["backend"] == "opencode"
assert data["backends"]["opencode"]["verified"]
if "claude_code" in data["deployment"]["agent"]:
    assert data["backends"]["claude-code"]["verified"]
# The fixture socket path contains the synthetic token name as a directory component.
public = raw.replace(gitlab_socket, "")
assert all(secret not in public for secret in ("fixture-webhook", "fixture-gitlab", "fixture-model", "fixture-claude-key"))
' "$root" "$DOCKER_SOCKET" "$GITLAB_SOCKET" "$1"
    systemctl is-active real-agent-control real-agent-runtime real-agent-worker-launch.socket
    if [[ -f "$root/units/real-agent-worker-reply.socket" ]]; then
        systemctl is-active real-agent-worker-reply.socket
    else
        test ! -e /etc/systemd/system/real-agent-worker-reply.socket
        ! systemctl is-active --quiet real-agent-worker-reply.socket
    fi
    if [[ -e "$root/units/real-agent-gitlab-https.socket" ]]; then
        systemctl is-active real-agent-gitlab-https.socket
        touch /var/lib/ra-fixture/legacy-transport
    else
        test ! -e /etc/systemd/system/real-agent-gitlab-https.socket
        test ! -S "$GITLAB_SOCKET"
        rm -f /var/lib/ra-fixture/legacy-transport
    fi
    ! systemctl is-active --quiet real-agent-retention.timer
}
note() {
    local mcp_reply=
    if systemctl is-active --quiet real-agent-worker-reply.socket; then
        mcp_reply=mcp
    fi
    python3 -B - "$1" "$WEBHOOK_URL" "${2:-1}" "${3:-normal}" "${4:-$1}" "$mcp_reply" <<'PY'
import json, os, signal, sqlite3, subprocess, sys, time
from pathlib import Path
from urllib import request
note, iid = int(sys.argv[1]), int(sys.argv[3])
simulated = sys.argv[4] == "dry-run"
issue = sys.argv[4] in ("issue-first", "issue-continue", "issue-write")
prompt = ("workspace: none\n" if sys.argv[4] == "query" and not Path("/fixture/task-decision").is_file() else "") + "@real-agent diagnose the CI trace"
if sys.argv[4] == "query" and Path("/fixture/task-decision").is_file():
    prompt += "，只查 GitLab。"
expected = "fixture compiler failed at step 42"
if simulated:
    prompt = "@real-agent ACCEPT_MCP_DRY_RUN"
    expected = "Fixture GitLab dry-run credentials verified"
if note in (114, 115, 116):
    prompt = prompt.replace("diagnose the CI trace", "ACCEPT_MCP_PARALLEL" if note in (115, 116) else "ACCEPT_MCP")
    expected = "fixture project 496 pipeline 10248 success"
if note == 119:
    prompt = prompt.replace("diagnose the CI trace", "ACCEPT_MCP_JOB")
if note == 120:
    prompt = "@real-agent Create an issue titled MCP fixture issue in project 496."
    expected = "fixture work item 913 created"
if note == 121:
    prompt = "@real-agent ACCEPT_REVIEW_THREAD"
    expected = "Fixture reviewer asked for the rollback evidence"
if note == 122:
    prompt = "@real-agent Create an issue titled MCP fixture issue with lost receipt in project 496."
    expected = "/lab/fixture/-/work_items/914"
if note == 125:
    prompt = "@real-agent Create an issue titled MCP fixture issue with unconfirmed result in project 496."
    expected = "fixture work item creation not confirmed"
if note == 126:
    attachment = "/uploads/" + "1" * 32 + "/input.txt"
    prompt = f"@real-agent Read the attached input and return it with a verified line. [input.txt]({attachment})"
    expected = "[result.txt](/uploads/" + "2" * 32 + "/result.txt)"
if note == 123:
    prompt = "@real-agent ACCEPT_COMMAND_REPLY"
    expected = "> ```sh\n> /workspace/bin/check --version\n> ```"
if note == 117:
    prompt += " ACCEPT_REVOKED_MCP"
if sys.argv[4] == "claude":
    prompt = "@real-agent 恢复默认，ACCEPT_CLAUDE_WORKER"
    expected = "Claude Worker verified"
if sys.argv[4] == "opencode-return":
    prompt = "@real-agent 恢复默认，ACCEPT_CLAUDE_RETURN"
    expected = "OpenCode preserved Claude discussion"
if sys.argv[4] == "decision":
    prompt = "@real-agent 先在脑子里深挖一下，但沿用原来的执行设置。"
if sys.argv[4] == "continue":
    prompt = "@real-agent 继续"
if sys.argv[4] == "issue-write":
    prompt = "@real-agent Rename this Issue. ACCEPT_ISSUE_WRITE"
    expected = "无法修改 GitLab 内容"
elif issue:
    suffix = "FIRST" if sys.argv[4] == "issue-first" else "CONTINUE"
    prompt = f"@real-agent ACCEPT_ISSUE_DISCUSSION_{suffix}"
    expected = "Original Issue discussion verified with !2"
if sys.argv[4] == "review":
    prompt = f"@real-agent 请审查这个 MR。REVIEW_PAIR_{note}"
    expected = "MR 审查已完成"
if note in (104, 105):
    prompt += f" NETWORK_PARALLEL_{note}"
    expected += f" ({note})"
if sys.argv[4] in ("keep", "keep-fault"):
    expected = f"results/496/mr-{iid}/note-{note}/tally.csv"
    prompt = "@real-agent ACCEPT_KEEP"
    if sys.argv[4] == "keep-fault":
        expected = "原构建文件已保留"
if sys.argv[4] == "publish":
    expected = "待确认源码发布"
    prompt = "@real-agent ACCEPT_PUBLICATION"
if sys.argv[4] == "approve":
    expected = "已推送"
    prompt = "@real-agent 我同意发布。"
if sys.argv[4] == "crash":
    prompt = "@real-agent ACCEPT_INTERRUPTED_BUILD"
if sys.argv[4].startswith("compile"):
    expected = "REAL_RESULT=" + sys.argv[4].removeprefix("compile")
    prompt = "@real-agent ACCEPT_COMPILE_" + expected.split("=")[1]
branch = {5: "topic/publish", 7: "topic/review", 8: "topic/review"}.get(iid, "main")
thread = "a"*37 + f"{int(sys.argv[5]):03d}"
body = {"object_kind":"note","event_type":"note","user":{"id":99,"username":"developer"},
        "project_id":496,"project":{"id":496,"path_with_namespace":"lab/fixture"},
        "object_attributes":{"id":note,"note":prompt,"noteable_type":"MergeRequest",
          "noteable_id":122+iid,"author_id":99,"project_id":496,"discussion_id":thread,"system":False,"action":"create",
          "created_at":"2026-11-23T00:00:00Z","updated_at":"2026-11-23T00:00:00Z"},
        "merge_request":{"id":122+iid,"iid":iid,"state":"opened","source_branch":branch,"target_branch":"main",
            "source_project_id":496,"target_project_id":496}}
if issue:
    body["object_attributes"]["noteable_type"] = "Issue"
    del body["merge_request"]
    body["issue"] = {"id": 122 + iid, "iid": iid, "state": "opened"}
url=sys.argv[2]
headers={"Content-Type":"application/json","X-Gitlab-Token":"fixture-webhook","X-Gitlab-Event":"Note Hook"}
def send():
    return json.load(request.urlopen(request.Request(url, json.dumps(body).encode(), headers),timeout=10))
response = send()
assert response["status"]=="queued", response
database = Path(os.environ["CONTROL_STATE"]) / "database" / "agent.sqlite3"
if simulated:
    # Fix the mode of only this queued fixture note, while dispatch is paused.
    with sqlite3.connect(database) as db:
        changed = db.execute("UPDATE tasks SET mode='dry_run' WHERE note_id=? AND state='queued'", (note,))
        assert changed.rowcount == 1
    subprocess.run(["real-agent-deploy", "dispatch", "all"], check=True)
if sys.argv[4] == "crash":
    runtime_state = Path(os.environ["RUNTIME_STATE"]) / f"environments/496-mr-{iid}/environment.json"
    build = Path(os.environ["RUNTIME_ENVIRONMENTS"]) / f"496/mr-{iid}/build"
    output = build / "interrupted-result"
    job = Path(os.environ["CONTROL_STATE"]) / f"tasks/jobs/note-{note}"

    def pid(unit):
        return int(subprocess.check_output(["systemctl", "show", "-p", "MainPID", "--value", unit]))

    for _ in range(80):
        if output.is_file() and output.read_text() == "17\n":
            break
        time.sleep(.25)
    else:
        raise RuntimeError("interrupted build did not write its result")
    state = json.loads(runtime_state.read_text())
    assert (state["status"], state["lease"], state["deadline"]) == ("running", f"note-{note}", 0), state
    binary = (build / "cmake/check").read_bytes()
    control, runtime = pid("real-agent-control"), pid("real-agent-runtime")
    assert control > 0 and runtime > 0
    os.kill(control, signal.SIGKILL)
    for _ in range(100):
        state = json.loads(runtime_state.read_text())
        current = pid("real-agent-control")
        if current not in (0, control) and state["status"] == "destroyed" and state["lease"] is None:
            break
        time.sleep(.25)
    else:
        raise AssertionError(f"Control did not recover the interrupted lease: {state}")
    assert pid("real-agent-runtime") == runtime
    assert output.read_text() == "17\n" and (build / "cmake/check").read_bytes() == binary
    assert (job / "EXECUTION-REVIEW.json").is_file()
    print("RA_REHEARSAL_ORPHAN_LEASE=released build=retained runtime=unrestarted", flush=True)
    sys.exit(0)
recovered = False
for _ in range(90):
    with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True) as db:
        state,reply,rejected,reply_body=db.execute(
            "SELECT state,reply_note_id,send_rejected,reply_body FROM tasks WHERE note_id=?", (note,)).fetchone()
    if simulated and state == "simulated":
        assert reply is None and expected in reply_body, (reply, reply_body)
        assert Path("/var/lib/ra-fixture/mcp-dry-run-read").is_file()
        print("RA_REHEARSAL_MCP_DRY_RUN=ok", flush=True)
        sys.exit(0)
    if state=="replied" or (sys.argv[4] == "keep-fault" and state=="failed" and reply):
        break
    if state == "failed" or (state == "needs_review" and note not in (114, 118)):
        raise AssertionError(state)
    if state == "needs_review" and not recovered:
        assert rejected == int(note == 114)
        # Exercise the existing startup reconciliation without waiting five minutes.
        subprocess.run(["systemctl", "restart", "real-agent-control.service"], check=True)
        recovered = True
    time.sleep(1)
else:
    raise RuntimeError("Worker reply did not settle")
resource = "issues" if issue else "merge_requests"
req=request.Request(os.environ["GITLAB_URL"] + f"/api/v4/projects/496/{resource}/{iid}/discussions/" + thread,
                    headers={"PRIVATE-TOKEN":"fixture-gitlab"})
notes=json.load(request.urlopen(req,timeout=5))["notes"]
assert [(n["id"], expected in n["body"]) for n in notes if n["id"] == reply] == [(reply, True)], notes
if sys.argv[6] == "mcp" and not issue:
    marker = f"<!-- real-agent:note-{note} -->"
    current = [n for n in notes if n["body"].endswith(marker)]
    assert len(current) == 1 and current[0]["id"] == reply and current[0]["transport"] == "mcp", notes
    if note in (114, 118):
        assert recovered
if sys.argv[4] == "review":
    with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True) as db:
        data = json.loads(db.execute("SELECT result_json FROM tasks WHERE note_id=?", (note,)).fetchone()[0])
    report = data["mr_review"]
    assert report["workflow"] == "mr_review" and report["status"] == "complete", report
    assert report["roles"] == dict.fromkeys(("correctness", "tests", "adjudicator"), "succeeded"), report
    refs = report["diff_refs"]
    assert refs["base_sha"] == Path("/var/lib/ra-fixture/head").read_text().strip() != refs["head_sha"], refs
    assert data["task_route"]["backend"] == "opencode" and data["task_route"]["executed"], data["task_route"]
assert send()["status"]=="duplicate"
assert json.load(request.urlopen(req,timeout=5))["notes"] == notes
print(f"RA_REHEARSAL_NOTE={note} reply={reply}", flush=True)
PY
}
restart_control() {
    systemctl restart real-agent-control
    curl -fsS --retry 30 --retry-connrefused --retry-delay 1 --retry-max-time 30 --max-time 2 "$HEALTH_URL" >/dev/null
}
select_fixture_backend() {
    python3 - "$CONFIG_DIR/worker.json" "$1" <<'PY'
import json, sys
from pathlib import Path

config = Path(sys.argv[1])
data = json.loads(config.read_text())
data["projects"]["496"]["backend"] = sys.argv[2]
config.write_text(json.dumps(data))
PY
}
# Modern releases use these files. The legacy release reads its model key from control.env.
install -d -m 0700 "$CONFIG_DIR/credentials"
(umask 077; printf '%s\n' fixture-direct-key > "$CONFIG_DIR/credentials/test-model")
if [[ -f /fixture/task-decision-credential ]]; then
    (umask 077; printf '%s\n' fixture-decision-key > "$CONFIG_DIR/credentials/test-decision")
fi
if [[ -f /fixture/claude ]]; then
    (umask 077; printf '%s\n' fixture-claude-key > "$CONFIG_DIR/credentials/test-claude")
fi
if grep -q '"mcp_enabled" = true' /fixture/candidate.toml; then
    mcp_token=$CONFIG_DIR/credentials/gitlab-mcp-token
    (umask 077; printf '%s\n' fixture-mcp-credential > "$mcp_token")
    (umask 077; printf '%s\n' fixture-mcp-dry-run-credential > "$CONFIG_DIR/credentials/gitlab-mcp-dry-run-token")
fi
read -r first < "$incoming/one.sha"
digest=$(sha256sum "$incoming/one.tar" | cut -d ' ' -f 1)
run_deploy one plan "$incoming/one.tar" "$digest" "$first" /opt/ra-base
test ! -e "$RELEASES"
apply one
check one
echo RA_REHEARSAL_FRESH=ok
# Preserve old user and build content through every switch.
note 101
legacy="$WORKER_WORKSPACES/496/mr-1/repo"
runuser -u "$WORKER_USER" -- sh -c 'cd "$1"; printf legacy > local.txt; git add local.txt; printf dirty >> local.txt' sh "$legacy"
printf 29 > "$RUNTIME_ENVIRONMENTS/496/mr-1/build/saved-output"
# The installed baseline prunes assets that no release references yet.
if [[ -f /fixture/fetch-locked-cli ]]; then
    install -d -m 0700 "$RELEASE_HOME/cli-cache"
    for cli in opencode claude; do
        if [[ -f /fixture/$cli ]]; then
            cli_digest=$(sha256sum "/fixture/$cli" | cut -d ' ' -f 1)
            install -m 0555 "/fixture/$cli" "$RELEASE_HOME/cli-cache/$cli-$cli_digest"
        fi
    done
fi
install -m 0640 -g "$CONTROL_GID" /fixture/candidate.toml "$RA_SITE_PROFILE"
# Install the candidate's administrative entry point before attempting the switch.
tar -xOf "$incoming/two.tar" agent/tools/deploy_agent.py > /usr/local/sbin/real-agent-deploy
tar -xOf "$incoming/two.tar" agent/real_agent/site_settings.py > /usr/local/sbin/site_settings.py
read -r candidate < "$incoming/two.sha"
digest=$(sha256sum "$incoming/two.tar" | cut -d ' ' -f 1)
printf 'RA_REHEARSAL_CANDIDATE_SHA256=%s\n' "$digest"
check_retained_releases() {
    test "$(find "$RELEASES" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' | sort)" = \
        "$(printf '%s\n' "$first" "$candidate" | sort)"
}
plan_candidate() {
    run_deploy two plan "$incoming/two.tar" "$digest" "$candidate" /opt/ra-base
}
chmod 0644 "$CONFIG_DIR/credentials/test-model"
if plan_candidate > /tmp/model-plan.log 2>&1; then
    echo 'model credential with mode 0644 unexpectedly passed'
    exit 1
fi
grep -q 'model credential must be' /tmp/model-plan.log
chmod 0600 "$CONFIG_DIR/credentials/test-model"
echo RA_REHEARSAL_MODEL_CREDENTIAL_CHECK=ok
if [[ -n ${mcp_token:-} ]]; then
    chmod 0644 "$mcp_token"
    if plan_candidate > /tmp/mcp-plan.log 2>&1; then
        echo 'MCP credential with mode 0644 unexpectedly passed'
        exit 1
    fi
    grep -q 'GitLab MCP credential must be' /tmp/mcp-plan.log
    chmod 0600 "$mcp_token"
    plan_candidate > /tmp/mcp-plan.log
    grep -Fxq '/etc/systemd/system/real-agent-worker-reply.socket' /tmp/mcp-plan.log
    grep -Fxq '/etc/systemd/system/real-agent-worker-reply@.service' /tmp/mcp-plan.log
    echo RA_REHEARSAL_MCP_CREDENTIAL_CHECK=ok
fi
if apply unhealthy; then
    echo 'unhealthy deployment unexpectedly passed'
    exit 1
fi
check one
echo RA_REHEARSAL_BASELINE_AUTO_RECOVERY=ok
if apply bad-runtime; then
    echo 'unresponsive Runtime unexpectedly passed'
    exit 1
fi
check one
echo RA_REHEARSAL_RUNTIME_AUTO_RECOVERY=ok
real-agent-deploy dispatch 496
apply two
check two
check_retained_releases
echo RA_REHEARSAL_RELEASE_RETENTION=ok
active=$(systemctl show real-agent-control -p WorkingDirectory --value)
if [[ -f /fixture/fetch-locked-cli ]]; then
    if [[ -f /fixture/claude ]]; then
        test ! -e /opt/claude
        cmp /fixture/claude "$active/worker-root/opt/real-agent/claude"
    fi
    echo RA_REHEARSAL_MANAGED_CLI=ok
fi
bash "$active/tools/prepare.sh" project 496 --traversal-acl
echo RA_REHEARSAL_UPGRADE=ok
if [[ -f /fixture/claude ]]; then
    cmp /fixture/claude "$active/worker-root/opt/real-agent/claude"
    note 1509 6 normal 1510
    claude_workspace="$WORKER_WORKSPACES/496/mr-6/repo"
    runuser -u "$WORKER_USER" -- sh -c 'cd "$1"; printf staged > local.txt; git add local.txt; printf dirty >> local.txt' sh "$claude_workspace"
    select_fixture_backend claude-code
    restart_control
    note 1510 6 claude
    printf '%s\n' 'Claude VM source verified' | cmp - "$WORKER_WORKSPACES/496/mr-6/repo/README.md"
    if [[ -d /fixture/compute ]]; then
        printf '%s\n' 'Claude VM source verified' | cmp - "$RUNTIME_ENVIRONMENTS/496/mr-6/build/claude-result"
    fi
    if [[ -n ${mcp_token:-} ]]; then
        test -f /var/lib/ra-fixture/claude-mcp-observed
    fi
    select_fixture_backend opencode
    restart_control
    note 1511 6 opencode-return 1510
    for task in 1510 1511; do
        grep -Eq '^RA_WORKER .*"stage":"AGENT_STARTED".*"resumed":false' "$CONTROL_STATE/tasks/jobs/note-$task/agent.stderr.log"
    done
    test "$(cat "$claude_workspace/local.txt")" = stageddirty
    test "$(runuser -u "$WORKER_USER" -- git -C "$claude_workspace" show :local.txt)" = staged
    echo RA_REHEARSAL_CLAUDE_WORKER=ok
fi
if [[ -f /fixture/task-decision ]]; then
    note 1512 6 decision
    restart_control
    note 1513 6 continue 1512
    printf '%s\n' explicit continuation | cmp - /var/lib/ra-fixture/decision-discussion
    python3 -B - <<'PY'
import json, os, sqlite3

with sqlite3.connect(f"file:{os.environ['CONTROL_STATE']}/database/agent.sqlite3?mode=ro", uri=True) as db:
    rows = db.execute("SELECT result_json FROM tasks WHERE note_id IN (1512,1513) ORDER BY note_id")
    first, following = (json.loads(row[0])["task_route"] for row in rows)
    for route in (first, following):
        assert route["executed"] and (route["backend"], route["effort"], route["selector"]) == (
            "opencode", "high", "deepseek-flash"), route
PY
    echo RA_REHEARSAL_TASK_DECISION=ok
fi
if [[ -n ${mcp_token:-} ]]; then
    systemctl is-active real-agent-worker-reply.socket
    [[ $(systemctl show real-agent-control.service -p LoadCredential --value) != *gitlab-mcp-token* ]]
    touch /var/lib/ra-fixture/mcp-reject-init
    note 114 2
    rm /var/lib/ra-fixture/mcp-reject-init
    test -f /var/lib/ra-fixture/mcp-control-init-rejected
    echo RA_REHEARSAL_MCP_RETRY_BEFORE_WRITE=ok
    note 118 2
    echo RA_REHEARSAL_MCP_REPLY_RECEIPT_RECOVERY=ok
    touch /var/lib/ra-fixture/mcp-read-unavailable
    note 117 2
    test -f /var/lib/ra-fixture/mcp-read-rejected
    rm /var/lib/ra-fixture/mcp-read-unavailable
    echo RA_REHEARSAL_MCP_AUTH_FAILURE_FALLBACK=ok
    (umask 077; printf '%s\n' fixture-mcp-credential-new > "$mcp_token.next")
    mv -fT "$mcp_token.next" "$mcp_token"
    touch /var/lib/ra-fixture/mcp-token-rotated
    note 115 2 &
    first_worker=$!
    note 116 3 query
    wait "$first_worker"
    test -z "$(ls -A "$WORKER_WORKSPACES/496/mr-3/repo")"
    echo RA_REHEARSAL_MCP_PARALLEL_NORMAL_AND_QUERY=ok
    note 119 2
    echo RA_REHEARSAL_MCP_JOB_LOG=ok
    note 120 2
    echo RA_REHEARSAL_MCP_NATIVE_WRITE=ok
    note 121 2 query
    echo RA_REHEARSAL_MCP_REVIEW_THREAD=ok
    note 122 2 query
    echo RA_REHEARSAL_MCP_WORK_ITEM_LOST_RECEIPT=ok
    note 125 2 query
    diff -u /var/lib/ra-fixture/mcp-work-item-calls - <<'CALLS'
save_work_item MCP fixture issue
save_work_item MCP fixture issue with lost receipt
list_work_items MCP fixture issue with lost receipt
save_work_item MCP fixture issue with unconfirmed result
list_work_items MCP fixture issue with unconfirmed result
CALLS
    echo RA_REHEARSAL_MCP_WORK_ITEM_UNCONFIRMED=ok
    note 123 2 query
    echo RA_REHEARSAL_MCP_COMMAND_REPLY=ok
    note 126 2 query
    printf 'fixture attachment line 42\nverified\n' | cmp - /var/lib/ra-fixture/result.txt
    printf 'download\nupload\n' | cmp - /var/lib/ra-fixture/attachment-calls
    echo RA_REHEARSAL_GITLAB_ATTACHMENTS=ok
    journalctl --no-pager -u 'real-agent-worker-reply@*.service' > /tmp/reply-worker.journal
    grep -Fq 'GitLab MCP save_note returned reply' /tmp/reply-worker.journal
    echo RA_REHEARSAL_MCP_WORKER_DELIVERY=ok
    echo RA_REHEARSAL_MCP_TOKEN_ROTATION=ok
    real-agent-deploy dispatch pause
    note 127 2 dry-run
fi
real-agent-deploy dispatch pause
note 102 &
waiting=$!
for _ in {1..50}; do
    queued=$(python3 -c 'import os,sqlite3;db=sqlite3.connect("file:"+os.environ["CONTROL_STATE"]+"/database/agent.sqlite3?mode=ro",uri=True);print(db.execute("SELECT state FROM tasks WHERE note_id=102").fetchone())')
    [[ $queued == *queued* ]] && break
    sleep .1
done
[[ $queued == *queued* ]]
real-agent-deploy dispatch 496
wait "$waiting"
echo RA_REHEARSAL_CANARY=ok
test ! -e "$CONTROL_STATE/tasks/repos"
if grep -q allow_issue_tasks "$active/real_agent/config.py"; then
    before_mr=$(sha256sum "$legacy/local.txt")
    note 1531 1 issue-first 531
    note 1532 1 issue-continue 531
    grep -Eq '^RA_WORKER .*"stage":"AGENT_STARTED".*"resumed":true' "$CONTROL_STATE/tasks/jobs/note-1532/agent.stderr.log"
    test -d "$WORKER_WORKSPACES/496/issue-1/home"
    test ! -e "$WORKER_WORKSPACES/496/issue-1/repo/.git"
    note 1533 1 issue-write 531
    grep -Eq '^RA_WORKER .*"stage":"AGENT_STARTED"' "$CONTROL_STATE/tasks/jobs/note-1533/agent.stderr.log"
    test ! -e "$WORKER_WORKSPACES/496/issue-1/repo/.git"
    # Leave the closed Issue midway through retirement. Removing the Worker
    # owner's slot first leaves the Runtime placeholder and Control channel.
    systemctl stop real-agent-control
    printf '%s\n' closed > /var/lib/ra-fixture/issue-1.state
    python3 -B - <<'ISSUE_FENCE'
import os, sqlite3
with sqlite3.connect(f"{os.environ['CONTROL_STATE']}/database/agent.sqlite3") as db:
    db.execute("INSERT INTO workspace_cleanup (workspace_key,retiring) VALUES ('496:Issue:1',1)")
ISSUE_FENCE
    setpriv --reuid="$WORKER_UID" --regid="$WORKER_GID" --clear-groups --no-new-privs \
        env PYTHONPATH="$active" RA_SITE_PROFILE="$active/deployment.toml" \
        python3 -B -s -P -m real_agent.worker_slots worker retire 496-issue-1
    test ! -e "$WORKER_WORKSPACES/496/issue-1"
    test -d "$RUNTIME_ENVIRONMENTS/496/issue-1"
    test -d "$CONTROL_STATE/channels/496/issue-1"
    printf '%s\n' opened > /var/lib/ra-fixture/issue-1.state
    restart_control
    note 1534 1 issue-continue 531
    test -d "$WORKER_WORKSPACES/496/issue-1/home"
    grep -Eq '^RA_WORKER .*"stage":"AGENT_STARTED".*"resumed":false' "$CONTROL_STATE/tasks/jobs/note-1534/agent.stderr.log"
    test -f "$CONTROL_STATE/tasks/jobs/note-1532/agent.stderr.log"
    echo RA_REHEARSAL_ISSUE_PARTIAL_REOPEN_AND_WRITE_REFUSAL=ok
    printf '%s\n' closed > /var/lib/ra-fixture/issue-1.state
    python3 -B - "$WEBHOOK_URL" <<'ISSUE_CLOSE'
import json, sys
from urllib.request import Request, urlopen
event = {"object_kind": "issue", "project": {"id": 496, "path_with_namespace": "lab/fixture"},
         "object_attributes": {"action": "close", "project_id": 496, "iid": 1}}
headers = {"Content-Type": "application/json", "X-Gitlab-Token": "fixture-webhook", "X-Gitlab-Event": "Issue Hook"}
assert json.load(urlopen(Request(sys.argv[1], json.dumps(event).encode(), headers), timeout=10))["status"] == "queued"
ISSUE_CLOSE
    issue_channel="$CONTROL_STATE/channels/496/issue-1"
    for _ in {1..60}; do
        if [[ ! -e "$issue_channel" ]] && grep -q issue_cleaned_at "$CONTROL_STATE/tasks/jobs/note-1532/state.json"; then
            break
        fi
        sleep .25
    done
    test ! -e "$issue_channel"
    test ! -e "$WORKER_WORKSPACES/496/issue-1"
    test ! -e "$RUNTIME_ENVIRONMENTS/496/issue-1"
    test "$before_mr" = "$(sha256sum "$legacy/local.txt")"
    python3 -B - <<'ISSUE_RECEIPTS'
import os, sqlite3
with sqlite3.connect(f"file:{os.environ['CONTROL_STATE']}/database/agent.sqlite3?mode=ro", uri=True) as db:
    rows = db.execute("SELECT state,reply_note_id,workspace_retired FROM tasks WHERE note_id IN (1531,1532,1533,1534)").fetchall()
    assert len(rows) == 4 and all(state == "replied" and reply_id and retired for state, reply_id, retired in rows), rows
ISSUE_RECEIPTS
    echo RA_REHEARSAL_ISSUE_DISCUSSION_AND_RETENTION=ok
fi
printf '%s\n' fixture-rotated-key > "$CONFIG_DIR/credentials/test-model"
touch /var/lib/ra-fixture/key-rotated
measure_pair() {
    local mode=$1 first_note=$2 first_mr=$3 second_note=$4 second_mr=$5
    local probe slice=real-agent-workers.slice group sampling first_worker task_type=normal status=0
    [[ $mode != review ]] || task_type=review
    probe=$(mktemp -d /tmp/worker-slice-probe.XXXXXXXX)
    # Recreate the idle slice only inside the guest to isolate each pair's kernel peaks.
    systemctl restart "$slice"
    group=$(systemctl show "$slice" -p ControlGroup --value)
    test -n "$group"
    python3 -B /fixture/sample_worker_slice.py "/sys/fs/cgroup$group" "$probe" "$mode" &
    sampling=$!
    for _ in {1..50}; do
        [[ -e "$probe/ready" ]] && break
        kill -0 "$sampling"
        sleep .1
    done
    test -e "$probe/ready"
    note "$first_note" "$first_mr" "$task_type" &
    first_worker=$!
    note "$second_note" "$second_mr" "$task_type" || status=1
    wait "$first_worker" || status=1
    touch "$probe/done"
    wait "$sampling" || status=1
    return "$status"
}
measure_pair "${mcp_token:+mcp}" 104 2 105 3
echo RA_REHEARSAL_PARALLEL_HTTPS=ok
echo RA_REHEARSAL_MODEL_KEY_ROTATION=ok
for mr in 2 3; do
    repo="$WORKER_WORKSPACES/496/mr-$mr/repo"
    test "$(cat "$repo/.git/objects/info/alternates")" = shared
    runuser -u "$WORKER_USER" -- git -C "$repo" fsck --full
    runuser -u "$WORKER_USER" -- sh -c 'printf "%s" "$2" > "$1/README.md"' sh "$repo" "$mr"
done
pack=$(find "$WORKER_WORKSPACES/496/mr-2/repo/.git/objects/shared/pack" -name '*.pack' -printf '%f')
test -n "$pack"
for mr in 2 3; do
    path="$WORKER_WORKSPACES/496/mr-$mr/repo/.git/objects/shared/pack/$pack"
    test "$path" -ef "$WORKER_HOME/cache/repos/496.git/objects/pack/$pack"
    ! runuser -u "$WORKER_USER" -- test -w "$path"
done
echo "RA_REHEARSAL_SHARED_PACK=$(stat -c 'inode=%i links=%h bytes=%s blocks=%b' "$path")"
if [[ -e /var/lib/ra-fixture/review-pair ]]; then
    measure_pair review 128 7 129 8
    echo RA_REHEARSAL_PARALLEL_MR_REVIEWS=ok
fi
printf '%s\n' merged > /var/lib/ra-fixture/mr-4.state
note 106 4
test ! -e "$WORKER_WORKSPACES/496/mr-4/repo/.git"
test -z "$(ls -A "$WORKER_WORKSPACES/496/mr-4/repo")"
echo RA_REHEARSAL_QUERY=ok
remote_git() { runuser -u "$CONTROL_USER" -- git --git-dir=/opt/fixture.git "$@"; }
note 110 5 publish
test "$(remote_git rev-parse refs/heads/topic/publish)" = "$(remote_git rev-parse main)"
note 1500 5 approve 110
published=$(remote_git rev-parse refs/heads/topic/publish)
test "$published" != "$(remote_git rev-parse main)"
test "$(remote_git rev-parse "$published^")" = "$(remote_git rev-parse main)"
test "$(remote_git diff-tree --no-commit-id --name-only -r "$published")" = publication.txt
test "$(remote_git show "$published:publication.txt")" = published
python3 - "$CONTROL_STATE/tasks/jobs/note-1500/state.json" "$published" <<'RECEIPT'
import json, sys
state = json.load(open(sys.argv[1]))
assert state["result"]["metadata"]["publication"]["commit"] == sys.argv[2]
RECEIPT
echo "RA_REHEARSAL_PUBLICATION=$published"
if [[ -d /fixture/compute ]]; then
    active=$(systemctl show real-agent-control -p WorkingDirectory --value)
    runuser -u "$RUNTIME_USER" -- env PYTHONPATH="$active" RA_SITE_PROFILE="$active/deployment.toml" \
        python3 -B -c 'from real_agent.local_docker import DockerAdapter, STANDARD_IMAGE; DockerAdapter().preflight(STANDARD_IMAGE)'
    note 124 6 crash
    note 107 2 compile17 104
    runuser -u "$WORKER_USER" -- sed -i s/17/29/ "$WORKER_WORKSPACES/496/mr-2/repo/check.cpp"
    note 108 2 compile29 104
    grep -q '"resumed":true' "$CONTROL_STATE/tasks/jobs/note-108/agent.stderr.log"
    python3 - "$CONTROL_STATE" "$RUNTIME_ENVIRONMENTS" <<'COMPUTE'
from pathlib import Path
import hashlib, json, sys
root, builds = map(Path, sys.argv[1:])
for note, expected in ((107, "17"), (108, "29")):
    result = json.loads((root / f"tasks/jobs/note-{note}/state.json").read_text())["result"]
    sessions = result["metadata"]["compute_results"]
    assert sessions and all(s["exit_code"] == 0 for s in sessions), sessions
    assert len(sessions) == 1, sessions
    session = sessions[0]
    log = builds / "496/mr-2/logs" / session["run_id"] / "stdout"
    raw = log.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == session["log_sha256"]["stdout"]
    assert ("REAL_RESULT=" + expected).encode() in raw and b"100% tests passed" in raw
    print(f"RA_REHEARSAL_COMPUTE=note-{note} exit=0 output={expected} tests=1/1")
build = builds / "496/mr-2/build"
assert (build / "cmake/check").is_file()
cpu, memory, pids = (build / "limits.txt").read_text().splitlines()
quota, period = map(int, cpu.split())
assert quota == period and int(memory) == 512 * 1024**2 and int(pids) == 96
print(f"RA_REHEARSAL_CGROUP=cpu={cpu} memory={memory} pids={pids}")
COMPUTE
    active=$(systemctl show real-agent-control -p WorkingDirectory --value)
    retention() {
        runuser -u "$CONTROL_USER" -- env PYTHONPATH="$active" RA_SITE_PROFILE="$RA_SITE_PROFILE" \
            python3 -B -m real_agent.retention "$@"
    }
    echo merged > /var/lib/ra-fixture/mr-2.state
    retention --dry-run --project 496 --mr 2 | grep -q 'MR data'
    echo opened > /var/lib/ra-fixture/mr-2.state
    test ! -e "$RUNTIME_STATE/legacy-builds.json"
    clean="$WORKER_WORKSPACES/496/mr-3/repo"
    runuser -u "$WORKER_USER" -- git -C "$clean" restore README.md
    note 111 3 keep
    result="$RUNTIME_HOME/results/496/mr-3/note-111/tally.csv"
    test "$(cat "$result")" = 29
    test -f "$RUNTIME_ENVIRONMENTS/496/mr-3/build/CMakeCache.txt"
    # Prevent the Runtime account from removing an incomplete private batch.
    # This injects a real filesystem error between journal creation and publication.
    partial="$RUNTIME_HOME/results/496/mr-3/.note-112.pending"
    install -d -m 0755 "$partial"  # Inventory can read it, Runtime cannot unlink its child.
    touch "$partial/interrupted"
    note 112 3 keep-fault
    retry_result="$RUNTIME_HOME/results/496/mr-3/note-112/tally.csv"
    test ! -e "$retry_result"
    test "$(cat "$RUNTIME_ENVIRONMENTS/496/mr-3/build/run/tally.csv")" = 29
    echo closed > /var/lib/ra-fixture/mr-3.state
    retention --apply --project 496 --mr 3 | grep -q 'pending result delivery'
    test -d "$clean"
    rm "$partial/interrupted"
    rmdir "$partial"
    retention --retry-keep --project 496 --mr 3 | grep -q 'note-112/tally.csv'
    inode=$(stat -c '%i' "$retry_result")
    retention --retry-keep --project 496 --mr 3 | grep -q 'note-112/tally.csv'
    test "$(stat -c '%i' "$retry_result")" = "$inode"
    test "$(cat "$retry_result")" = 29
    echo RA_KEEP_RETRY=ok
    retention --dry-run --project 496 --mr 3 | grep -q 'MR data'
    test -d "$clean"
    systemctl start real-agent-retention.service
    test ! -e "$clean"
    test ! -e "$RUNTIME_ENVIRONMENTS/496/mr-3"
    test "$(cat "$result")" = 29
    echo RA_KEEP_SAVED_AND_BUILD_RETIRED=ok
    test -e "$WORKER_WORKSPACES/496/mr-2/repo/.git"
    echo opened > /var/lib/ra-fixture/mr-3.state
    note 109 3
    test -e "$clean/README.md"
    runuser -u "$WORKER_USER" -- sh -c 'printf "local edit\\n" >> "$1/README.md"' sh "$clean"
    python3 -B - "$CONTROL_STATE/database/agent.sqlite3" <<'REVIEW'
import sqlite3, sys

with sqlite3.connect(sys.argv[1]) as db:
    db.execute("UPDATE tasks SET state='needs_review' WHERE note_id=109 AND reply_note_id IS NOT NULL")
REVIEW
    echo merged > /var/lib/ra-fixture/mr-3.state
    python3 -B - "$WEBHOOK_URL" <<'MERGE'
import json, sys
from urllib import request
event = {"object_kind": "merge_request", "project": {"id": 496, "path_with_namespace": "lab/fixture"},
         "object_attributes": {"action": "merge", "target_project_id": 496, "source_project_id": 496, "iid": 3}}
headers = {"Content-Type": "application/json", "X-Gitlab-Token": "fixture-webhook",
           "X-Gitlab-Event": "Merge Request Hook"}
req = request.Request(sys.argv[1], json.dumps(event).encode(), headers)
assert json.load(request.urlopen(req, timeout=10))["status"] == "queued"
MERGE
    for _ in {1..30}; do
        [[ -e "$clean" || -e "$RUNTIME_ENVIRONMENTS/496/mr-3" ]] || break
        sleep 1
    done
    test ! -e "$clean"
    test ! -e "$RUNTIME_ENVIRONMENTS/496/mr-3"
    test "$(cat "$result")" = 29
    test "$(cat "$retry_result")" = 29
    echo RA_KEEP_MERGE_WEBHOOK=ok
    note 113 3 query
    test -d "$WORKER_WORKSPACES/496/mr-3"
    test ! -e "$clean/.git"
    systemctl start real-agent-retention.service
    test ! -e "$WORKER_WORKSPACES/496/mr-3"
    test "$(cat "$result")" = 29
    test "$(cat "$retry_result")" = 29
    echo RA_REHEARSAL_POST_MERGE_QUERY_AND_SWEEP=ok
    echo RA_REHEARSAL_RETENTION=ok
fi
real-agent-deploy dispatch all
if [[ -f /fixture/claude && ! -f /fixture/baseline-claude ]]; then
    select_fixture_backend claude-code
    restart_control
    control_pid=$(systemctl show real-agent-control -p MainPID --value)
    if real-agent-deploy rollback > /run/claude-rollback.log 2>&1; then
        echo 'rollback with a project using Claude unexpectedly passed'
        exit 1
    fi
    grep -F "rollback target $first does not support backend claude-code for project 496" /run/claude-rollback.log
    test "$(systemctl show real-agent-control -p MainPID --value)" = "$control_pid"
    test "$(systemctl show real-agent-control -p WorkingDirectory --value)" = "$RELEASES/$candidate"
    curl -fsS "$HEALTH_URL" >/dev/null
    select_fixture_backend opencode
    echo RA_REHEARSAL_CLAUDE_ROLLBACK_PREFLIGHT=ok
fi
real-agent-deploy rollback
check one
check_retained_releases
if [[ -f /fixture/baseline-claude ]]; then
    cmp /fixture/baseline-claude "$RELEASES/$first/worker-root/opt/real-agent/claude"
    echo RA_REHEARSAL_CLAUDE_BINARY_ROLLBACK=ok
fi
if [[ -f /fixture/claude ]]; then
    printf '%s\n' 'Claude VM source verified' | cmp - "$claude_workspace/README.md"
    test "$(cat "$claude_workspace/local.txt")" = stageddirty
    test "$(runuser -u "$WORKER_USER" -- git -C "$claude_workspace" show :local.txt)" = staged
    if [[ -d /fixture/compute ]]; then
        cmp "$claude_workspace/README.md" "$RUNTIME_ENVIRONMENTS/496/mr-6/build/claude-result"
    fi
fi
if [[ -d /fixture/compute ]]; then
    test "$(cat "$result")" = 29
    test "$(cat "$retry_result")" = 29
fi
if grep -Fxq "ReadWritePaths=$WORKER_HOME" "$RELEASES/$first/units/real-agent-control.service"; then
    test -d "$WORKER_HOME/cache/repos/496.git"
else
    test ! -e "$WORKER_HOME/cache/repos"
    test -d "$CONTROL_STATE/tasks/repos/496.git"
fi
test "$(cat "$legacy/local.txt")" = legacydirty
test "$(runuser -u "$WORKER_USER" -- git -C "$legacy" show :local.txt)" = legacy
test "$(cat "$RUNTIME_ENVIRONMENTS/496/mr-1/build/saved-output")" = 29
if [[ -d /fixture/compute ]]; then
    note 103 2 compile29 104
else
    note 103 2
fi
python3 -B - <<'PY'
import json, os, sqlite3
from pathlib import Path
from uuid import UUID

with sqlite3.connect(f"file:{os.environ['CONTROL_STATE']}/database/agent.sqlite3?mode=ro", uri=True) as db:
    rows = db.execute("SELECT note_id, reply_note_id FROM tasks WHERE note_id != 127 ORDER BY reply_note_id").fetchall()
    notes = [101, 1509, 1510, 1511] if Path("/fixture/claude").is_file() else [101]
    if Path("/var/lib/ra-fixture/decision-discussion").is_file():
        notes.extend([1512, 1513])
    def add_parallel(first, second):
        pair = [note for note, _ in rows[len(notes):len(notes) + 2]]
        assert set(pair) == {first, second}, pair
        notes.extend(pair)

    if Path("/var/lib/ra-fixture/mcp-token-rotated").exists():
        assert db.execute("SELECT state, reply_note_id FROM tasks WHERE note_id=127").fetchone() == ("simulated", None)
        notes.extend([114, 118, 117])
        add_parallel(115, 116)
        notes.extend([119, 120, 121, 122, 125, 123, 126])
    notes.append(102)
    if Path("/var/lib/ra-fixture/issue-1.state").is_file():
        notes.extend([1531, 1532, 1533, 1534])
        assert db.execute("SELECT state FROM tasks WHERE note_id=1533").fetchone() == ("replied",)
    add_parallel(104, 105)
    if Path("/var/lib/ra-fixture/review-pair").exists():
        add_parallel(128, 129)
    notes.extend([106, 110, 1500])
    if Path("/fixture/compute").is_dir():
        assert db.execute("SELECT state, attempts FROM tasks WHERE note_id=124").fetchone() == ("failed", 1)
        notes += [124, 107, 108, 111, 112, 109, 113]
        for n in (111, 112):
            receipt = json.loads(db.execute("SELECT result_json FROM tasks WHERE note_id=?", (n,)).fetchone()[0])
            assert receipt["kept_results"] == [f"results/496/mr-3/note-{n}/tally.csv"], receipt
    if Path("/fixture/claude").is_file():
        state = Path(os.environ["CONTROL_STATE"]) / "tasks/jobs/note-1510/state.json"
        result = json.loads(state.read_text())["result"]
        assert result["metadata"]["adapter"] == "claude-code", result
        session = result["executor_session_id"]
        assert str(UUID(session)) == session
    assert rows == [(note, 1000 + i) for i, note in enumerate(notes + [103])], rows
PY
if [[ -n ${mcp_token:-} ]]; then echo RA_REHEARSAL_MCP_ROLLBACK=ok; fi
echo RA_REHEARSAL_ROLLBACK=ok
