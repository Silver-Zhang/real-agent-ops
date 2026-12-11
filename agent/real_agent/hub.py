"""Personal project conversations on the Control queue."""

from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
from pathlib import Path
import re
import time
from uuid import UUID

from .deployment import SETTINGS
from .gitlab import GitLabError
from .issue_development import CLAUSES, DRAFT_REQUEST, HYPOTHETICAL, QUALIFIED, active_request, explicit_draft
from .progress import ProgressError
from .store import HUB_NOTE_ID_BASE, utc_now


HUB = "Hub"
CONTACTS = ("hub", "sub", "agent")
GRANTS = ("draft", "issue_create", "issue_update")
ISSUE_ACTIONS = {
    "issue_create": re.compile(
        r"^\s*(?:请\s*|please\s+)?(?:(?:创建|新建)(?:一个|个)?\s*Issue\b|开(?:一个|个)\s*Issue\b)"
        r"(?=\s*(?:[.:：]|$|用于|记录|标题(?:为|是)|并))|"
        r"^\s*(?:please\s+)?(?:(?:create (?:a |an )?)|(?:open (?:a |an )))"
        r"(?:new )?issue\b(?=\s*(?:[.:]|$|(?:for|about|titled|named|with)\b))", re.I),
    "issue_update": re.compile(r"^\s*(?:请\s*|please\s+)?(?:(?:更新|修改)\s*(?:Issue\s*)?#\d+\b|(?:update|edit) (?:issue )?#\d+\b)", re.I),
}
DRAFT_DESTINATION = re.compile(r"^\s*(?:[.:：]|$|并|到|至|向|进行|合入|合并到|"
                               r"(?:against|for|from|in|into|named|targeting|titled|to|with)\b)", re.I)


def valid_id(value):
    return type(value) is int and 0 < value < 2**53


def discussion_id(conversation_id):
    return f"{conversation_id:040x}"


def project_for(config, project_id):
    projects = (config.worker_settings or {}).get("projects", {})
    project = projects.get(str(project_id), {})
    path = project.get("path")
    if (config.executor_name != "worker" or project.get("allow_hub_tasks") is not True
            or not path or not config.project_allowed(path, project_id)):
        raise ProgressError(404, "not_found")
    return project


@contextmanager
def admission_open():
    gate = Path(SETTINGS["CONFIG_DIR"]) / "hub-admission.lock"
    try:
        stream = gate.open("rb")
    except FileNotFoundError:
        yield
        return
    with stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ProgressError(503, "hub_temporarily_paused") from exc
        yield


class Hub:
    def __init__(self, store, config, gitlab, progress):
        self.store, self.config, self.gitlab, self.progress = store, config, gitlab, progress

    def project(self, actor_id, project_id, *, deadline=None):
        project = project_for(self.config, project_id)
        if self.gitlab is None:
            raise ProgressError(503, "hub_unavailable")
        try:
            allowed = self.gitlab.project_member_has_role(project_id, actor_id, deadline=deadline or time.monotonic() + 3)
        except (GitLabError, OSError, TimeoutError) as exc:
            raise ProgressError(503, "membership_unavailable") from exc
        if not allowed:
            raise ProgressError(404, "not_found")
        return project

    def owned(self, actor_id, conversation_id):
        if not valid_id(conversation_id):
            raise ProgressError(400, "invalid_conversation")
        with closing(self.store._connect()) as conn:
            row = conn.execute("SELECT * FROM hub_conversations WHERE owner_id=? AND id=?",
                               (actor_id, conversation_id)).fetchone()
        if row is None:
            raise ProgressError(404, "not_found")
        return dict(row)

    def list(self, actor_id, project_id=None, *, before=None):
        deadline = time.monotonic() + 3
        projects = []
        keys = (str(project_id),) if project_id is not None else (self.config.worker_settings or {}).get("projects", {})
        for key in keys:
            pid = int(key)
            try:
                project = self.project(actor_id, pid, deadline=deadline)
            except ProgressError as exc:
                if project_id is not None or exc.status != 404:
                    raise
            else:
                projects.append({"id": pid, "path": project["path"]})
        with closing(self.store._connect()) as conn:
            attached = conn.execute("""SELECT id, project_id, contact, title, updated_at FROM hub_conversations
                WHERE owner_id=? AND project_id IN (SELECT value FROM json_each(?))
                AND id < ? ORDER BY id DESC LIMIT 51""",
                (actor_id, json.dumps([project["id"] for project in projects]), before or 2**53)).fetchall()
        return {"projects": projects, "conversations": [dict(row) for row in attached[:50]],
                "next_before_conversation_id": attached[49]["id"] if len(attached) > 50 else None}

    def send(self, actor_id, username, fields):
        required = {"project_id", "conversation_id", "contact", "body", "request_id"}
        if not isinstance(fields, dict) or not required <= fields.keys() <= required | {"grants", "attachments"}:
            raise ProgressError(400, "invalid_request")
        pid, conversation_id = fields["project_id"], fields["conversation_id"]
        contact, body, request_id = fields["contact"], fields["body"], fields["request_id"]
        if not valid_id(pid) or contact not in CONTACTS or not isinstance(body, str) or not body.strip():
            raise ProgressError(400, "invalid_message")
        if len(body.encode()) > 24_000 or not isinstance(request_id, str) or len(request_id) != 36:
            raise ProgressError(400, "invalid_message")
        grants = fields.get("grants", [])
        if not isinstance(grants, list) or len(grants) > len(GRANTS) or any(grant not in GRANTS for grant in grants):
            raise ProgressError(400, "invalid_grants")
        attachments = fields.get("attachments", [])
        if (not isinstance(attachments, list) or len(attachments) > 3 or any(
                not isinstance(item, dict) or item.keys() != {"name", "text"}
                or not isinstance(item["name"], str) or not 0 < len(item["name"]) <= 180
                or not isinstance(item["text"], str) for item in attachments)
                or sum(len(item["text"].encode()) for item in attachments) > 12_000):
            raise ProgressError(400, "invalid_attachments")
        active = active_request(body)
        clauses = [sentence for part in CLAUSES.split(active) for sentence in re.split(r"(?<=\.)\s+", part)]
        if "draft" not in grants and explicit_draft(body) and any(
            (match := DRAFT_REQUEST.search(clause)) and DRAFT_DESTINATION.match(clause[match.end():]) for clause in clauses
        ):
            grants = [*grants, "draft"]
        if not HYPOTHETICAL.search(active) and not re.search(r"如果|\bif\b", active, re.I):
            grants = [*grants, *(grant for grant, pattern in ISSUE_ACTIONS.items() if grant not in grants and
                                any(pattern.search(sentence) and not QUALIFIED.search(sentence) for sentence in clauses))]
        try:
            if str(UUID(request_id)) != request_id:
                raise ValueError
        except ValueError as exc:
            raise ProgressError(400, "invalid_request_id") from exc
        project = self.project(actor_id, pid)
        if conversation_id is not None:
            conversation = self.owned(actor_id, conversation_id)
            if conversation["project_id"] != pid or conversation["contact"] != contact:
                raise ProgressError(404, "not_found")
        digest = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
        now = utc_now()
        with admission_open(), closing(self.store._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            previous = conn.execute("SELECT * FROM hub_requests WHERE owner_id=? AND request_id=?",
                                    (actor_id, request_id)).fetchone()
            if previous is not None:
                if previous["request_sha256"] != digest:
                    raise ProgressError(409, "request_already_used")
                return {"conversation_id": previous["conversation_id"], "note_id": HUB_NOTE_ID_BASE + previous["id"]}
            if conversation_id is None:
                title = " ".join(body.split())[:100]
                conversation_id = conn.execute("""INSERT INTO hub_conversations
                    (owner_id, project_id, contact, title, created_at, updated_at) VALUES (?,?,?,?,?,?)""",
                    (actor_id, pid, contact, title, now, now)).lastrowid
            request = conn.execute("""INSERT INTO hub_requests
                (owner_id, request_id, conversation_id, request_sha256, grants, attachments) VALUES (?,?,?,?,?,?)""",
                (actor_id, request_id, conversation_id, digest, json.dumps(grants), json.dumps(attachments)))
            note = HUB_NOTE_ID_BASE + request.lastrowid
            discussion = discussion_id(conversation_id)
            scope = f"{pid}:{HUB}:{conversation_id}"
            inserted = self.store.insert_queued(conn, note, pid, project["path"], HUB, conversation_id, discussion,
                                                actor_id, username, contact, body, self.mode, f"{scope}:{discussion}",
                                                scope, None, now)
            if note >= 10**15 or not inserted:
                raise ProgressError(503, "hub_unavailable")
            conn.execute("UPDATE hub_conversations SET updated_at=? WHERE id=?", (now, conversation_id))
        return {"conversation_id": conversation_id, "note_id": note}

    @property
    def mode(self):
        return "dry_run" if getattr(self.config, "dry_run", False) else "live"

    def read(self, actor_id, conversation_id, *, before=None, tracked=None):
        conversation = self.owned(actor_id, conversation_id)
        pid = conversation["project_id"]
        project = self.project(actor_id, pid)
        result = self.progress.read(pid, conversation_id, discussion_id(conversation_id), before, noteable_type=HUB,
                                    note_ids=tracked)
        result["conversation"] = {**conversation, "project_path": project["path"]}
        for turn in result["tasks"]:
            task = self.store.get_task(turn["note_id"])
            if task is None or task.author_id != actor_id:
                raise ProgressError(404, "not_found")
            request = self.store.hub_request(task.note_id, actor_id)
            marker = rf"\n\n<!-- real-agent:note-{task.note_id}(?:-retry-[1-9][0-9]*)? -->\Z"
            reply = re.sub(marker, "", task.reply_body) if task.reply_body and task.mode == "live" else task.reply_body
            turn.update(message=task.body, reply=reply,
                        attachments=[item["name"] for item in request["attachments"]] if request else [])
            result_fields = json.loads(task.result_json or "{}")
            outputs = []
            if (mr := result_fields.get("publication", {})).get("status") == "published":
                outputs.append({"kind": "mr", "iid": mr["mr_iid"], "commit": mr["commit"]})
            if issue := (request or {}).get("issue_receipt") or result_fields.get("hub_issue"):
                outputs.append({"kind": "issue", "iid": issue["iid"]})
            turn["outputs"] = outputs
            if request and "draft" in request["grants"] and turn["state"] in ("replied", "failed", "needs_review"):
                turn["draft_delivery"] = "published" if any(item["kind"] == "mr" for item in outputs) else "unconfirmed"
            if (request and {"issue_create", "issue_update"}.intersection(request["grants"])
                    and turn["state"] in ("replied", "failed", "needs_review")):
                turn["issue_delivery"] = "confirmed" if any(item["kind"] == "issue" for item in outputs) else "unconfirmed"
            turn["artifacts"] = result_fields.get("kept_results", [])
            turn["checks"] = [{"run_id": item.get("run_id"), "status": item.get("status"), "exit_code": item.get("exit_code")}
                              for item in result_fields.get("compute_results", [])]
        return result

    def act(self, actor_id, fields):
        if not isinstance(fields, dict):
            raise ProgressError(400, "invalid_action")
        action = fields.get("action")
        if action not in self.progress.actions:
            raise ProgressError(400, "invalid_action")
        expected = {"action", "conversation_id", "note_id"}
        if action == "retry":
            expected.add("expected_attempt")
        if fields.keys() != expected or not all(valid_id(fields[key]) for key in expected - {"action"}):
            raise ProgressError(400, "invalid_action")
        conversation = self.owned(actor_id, fields["conversation_id"])
        pid = conversation["project_id"]
        self.project(actor_id, pid)
        attempt = {"expected_attempt": fields["expected_attempt"]} if action == "retry" else {}
        target = {"project_id": pid, "iid": conversation["id"], "note_id": fields["note_id"],
                  "actor_id": actor_id, "noteable_type": HUB, **attempt}
        if action in ("resume", "retry"):
            with admission_open():
                return self.progress.act(action, **target)
        return self.progress.act(action, **target)

    def related(self, actor_id, fields):
        if (fields.keys() != {"project_id", "iid", "kind"} or not valid_id(fields["project_id"])
                or not valid_id(fields["iid"]) or fields["kind"] not in ("issue", "mr")):
            raise ProgressError(400, "invalid_subject")
        project_id, iid, kind = fields["project_id"], fields["iid"], fields["kind"]
        self.project(actor_id, project_id)
        with closing(self.store._connect()) as conn:
            rows = conn.execute("""SELECT DISTINCT c.id, c.title, c.updated_at FROM hub_conversations c
                JOIN tasks t ON t.project_id=c.project_id AND t.noteable_iid=c.id AND t.noteable_type='Hub'
                JOIN hub_requests r ON r.id=t.note_id-? AND r.conversation_id=c.id AND r.owner_id=c.owner_id
                WHERE c.owner_id=? AND c.project_id=? AND t.author_id=c.owner_id AND (
                    (?='mr' AND json_extract(t.result_json, '$.publication.status')='published'
                        AND json_extract(t.result_json, '$.publication.mr_iid')=?)
                    OR (?='issue' AND coalesce(json_extract(r.issue_receipt, '$.status'),
                        json_extract(t.result_json, '$.hub_issue.status'))='confirmed'
                        AND coalesce(json_extract(r.issue_receipt, '$.iid'),json_extract(t.result_json, '$.hub_issue.iid'))=?))
                ORDER BY c.updated_at DESC, c.id DESC LIMIT 10""", (HUB_NOTE_ID_BASE, actor_id, project_id, kind, iid, kind, iid))
            return {"conversations": [dict(row) for row in rows]}
