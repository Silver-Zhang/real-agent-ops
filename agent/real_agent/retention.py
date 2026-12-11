"""Reconcile ended workspaces through the existing service owners."""
import argparse
from contextlib import closing
from datetime import date, timedelta
import json
import logging
from pathlib import Path
import subprocess
import threading

from . import evidence, worker_objects
from .config import issue_tasks_enabled
from .deployment import SITE, SETTINGS, CONTROL_STATE, ENV_KEY, ISSUE_SLOT, control_uid, worker_path
from .local_runtime import _write_json
from .retention_files import rotate_service_log, slot_files
from .runtime_socket import RuntimeClient, RuntimeServer
from .store import ACTIVE_STATES, MR_CLEANUP_COMPLETE as CLEANED, RETAINED_RESULT_SQL, utc_now
from .workspace import MergeRequestBaseline, WorkspaceIdentity

SOCKET = Path(SETTINGS["RETENTION_SOCKET"])
SERVICE_LOG_DAYS = SITE["control"]["service_log_days"]
# The SQLite guard blocks claims until a slot whose retirement has started
# is fully removed. Open Issues keep their remaining task materials.
REQUESTED, DRAINING, RETIRING = -1, 0, 1
FAILURES = (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError)
LOGGER = logging.getLogger(__name__)


class Retention:
    def __init__(self, store, manager, launcher, gitlab, *, control_state=Path(CONTROL_STATE), projects=None):
        self.store, self.manager, self.launcher, self.gitlab = store, manager, launcher, gitlab
        self.control_state, self.projects = Path(control_state), projects
        self.lock = threading.Lock()
        self.events = threading.Condition()
        self.pending = set()
        self.stopping = False

    def runtime(self, action, **kwargs):
        return self.manager.client.call("retention", action=action, **kwargs)

    def scopes(self, project, mr, issue):
        enrolled = {int(pid): settings for pid, settings in self.manager.projects.items()
                    if self.projects is None or pid in self.projects or settings["path"] in self.projects}
        if project is not None and project not in enrolled:
            raise ValueError("project is not enrolled")

        def allowed(pid, kind, iid):
            settings = enrolled.get(pid)
            if settings is None or project not in (None, pid):
                return False
            if kind == "Issue":
                return issue_tasks_enabled(settings) and mr is None and issue in (None, iid)
            return (issue is None and mr in (None, iid)
                    and (settings.get("merge_requests") is None or iid in settings["merge_requests"]))

        with closing(self.store._connect()) as db:
            known = {tuple(row) for row in db.execute(
                "SELECT DISTINCT project_id,noteable_type,noteable_iid FROM tasks "
                "WHERE noteable_type IN ('MergeRequest','Issue')")}
        inventory = self.runtime("inventory") if issue is None else {"keys": []}
        disk = {}
        for key in inventory["keys"]:
            if ENV_KEY.fullmatch(key):
                pid, kind, iid, *_ = key.split("-")
                if kind == "hub":
                    continue
                scope = (int(pid), "Issue" if kind == "issue" else "MergeRequest", int(iid))
                known.add(scope)
                disk.setdefault(scope, set()).add(key)
        for pid, settings in enrolled.items():
            if (project not in (None, pid) or mr is not None or not issue_tasks_enabled(settings)):
                continue
            try:
                slots = self.launcher.activation.call("inventory", key=str(pid))["slots"]
            except FAILURES as exc:
                inventory.setdefault("issue_inventory_errors", {})[pid] = type(exc).__name__
                continue
            for slot in slots:
                match = ISSUE_SLOT.fullmatch(slot)
                if not match:
                    raise ValueError("invalid Issue slot in owner inventory")
                scope = (pid, "Issue", int(match[1]))
                known.add(scope)
                disk.setdefault(scope, set()).add(f"{pid}-{slot}")
        for kind, iid in (("MergeRequest", mr), ("Issue", issue)):
            if iid is not None:
                if not allowed(project, kind, iid):
                    raise ValueError(f"{kind} is outside the enrolled scope")
                known.add((project, kind, iid))
        return [WorkspaceIdentity(*scope) for scope in sorted(known) if allowed(*scope)], inventory, disk

    def notify(self, project, iid, kind="MergeRequest"):
        with self.events:
            self.pending.add(WorkspaceIdentity(project, kind, iid))
            self.events.notify()

    def settled(self, task):
        if task.noteable_type == "Issue" or self.store.mr_cleanup_pending(task.workspace_key):
            self.notify(task.project_id, task.noteable_iid, task.noteable_type)

    def watch(self):
        with closing(self.store._connect()) as db:
            resume = db.execute("SELECT workspace_key FROM workspace_cleanup WHERE retiring<>?", (CLEANED,)).fetchall()
        for row in resume:
            identity = WorkspaceIdentity.from_key(row["workspace_key"])
            self.notify(identity.project_id, identity.iid, identity.noteable_type)
        while True:
            with self.events:
                self.events.wait_for(lambda: self.pending or self.stopping)
                if self.stopping:
                    return
                identity = self.pending.pop()
            target = "issue" if identity.noteable_type == "Issue" else "mr"
            try:
                report = self.run(project=identity.project_id, apply=True, **{target: identity.iid})
                LOGGER.info("Workspace cleanup %s", report["items"])
            except FAILURES as exc:
                LOGGER.warning("Workspace cleanup %s could not run (%s)", identity.key, type(exc).__name__)

    def phase(self, workspace):
        with closing(self.store._connect()) as db:
            row = db.execute("SELECT retiring FROM workspace_cleanup WHERE workspace_key=?", (workspace,)).fetchone()
        return row["retiring"] if row else None

    def clear(self, workspace, *, opened=False):
        with closing(self.store._connect()) as db:
            db.execute("DELETE FROM workspace_cleanup WHERE workspace_key=? AND (retiring=? OR (? AND retiring<>?))",
                       (workspace, REQUESTED, opened, RETIRING))

    def rows(self, workspace):
        with closing(self.store._connect()) as db:
            return db.execute("SELECT * FROM tasks WHERE workspace_key=? "
                              "AND (workspace_retired=0 OR materials_expired_at IS NULL) ORDER BY note_id",
                              (workspace,)).fetchall()

    def drain(self, workspace, observed, phase):
        with closing(self.store._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT INTO workspace_cleanup (workspace_key,retiring) VALUES (?,?)
                          ON CONFLICT(workspace_key) DO UPDATE SET retiring=excluded.retiring""", (workspace, phase))
            db.execute("""UPDATE tasks SET state='failed',
                          last_error=CASE WHEN state='paused' THEN 'MR ended while task was paused'
                                          ELSE 'MR ended before execution' END,
                          finished_at=?, updated_at=? WHERE workspace_key=?
                          AND state IN ('queued','paused') AND created_at<=?""",
                       (observed, observed, workspace, observed))
            db.commit()

    def finish(self, workspace, stamp, *, slots_only=False):
        with closing(self.store._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            if not slots_only:
                # A partially delivered inline review no longer needs its checkout.
                # Its immutable outbox must survive until GitLab confirms the summary.
                pending = ("state='needs_review' AND send_target IS NOT NULL AND "
                           "coalesce(json_type(result_json,'$.review_delivery')='object',0)")
                db.execute(f"""UPDATE tasks SET workspace_retired=1, materials_expired_at=coalesce(materials_expired_at,?),
                               body='' WHERE workspace_key=? AND {pending}""", (stamp, workspace))
                db.execute(f"""UPDATE tasks SET workspace_retired=1, materials_expired_at=COALESCE(materials_expired_at, ?),
                              body='', reply_body=NULL, send_target=NULL, send_rejected=0,
                              last_error=CASE WHEN state='needs_review' THEN last_error END,
                              result_json={RETAINED_RESULT_SQL}
                              WHERE workspace_key=? AND state IN ('replied','simulated','failed','needs_review','canceled')
                              AND NOT ({pending})""", (stamp, workspace))
                db.execute("DELETE FROM task_progress WHERE note_id IN "
                           "(SELECT note_id FROM tasks WHERE workspace_key=? AND workspace_retired=1)", (workspace,))
            db.execute("DELETE FROM sessions WHERE session_key=? OR session_key IN "
                       "(SELECT session_key FROM tasks WHERE workspace_key=?)", (workspace, workspace))
            db.execute("DELETE FROM workspaces WHERE workspace_key=?", (workspace,))
            db.execute("UPDATE workspace_cleanup SET retiring=? WHERE workspace_key=?", (CLEANED, workspace))
            db.commit()

    def begin_idle_retirement(self, workspace, *, protect_outbox=False, observed=None):
        # Serialize the last idle check with claim_next() and note enqueue.
        with closing(self.store._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            placeholders = ",".join("?" for _ in ACTIVE_STATES)
            if db.execute(f"""SELECT 1 FROM tasks WHERE workspace_key=? AND (
                          state IN ({placeholders}) OR created_at>=? OR (? AND state='needs_review' AND send_target IS NOT NULL))
                          LIMIT 1""", (workspace, *ACTIVE_STATES, observed, protect_outbox)).fetchone():
                db.rollback()
                return False
            db.execute("""INSERT INTO workspace_cleanup (workspace_key,retiring) VALUES (?,?)
                          ON CONFLICT(workspace_key) DO UPDATE SET retiring=excluded.retiring""", (workspace, RETIRING))
            db.commit()
        return True

    def journals(self, rows):
        states = {}
        for row in rows:
            note = row["note_id"]
            directory = self.manager.directory(note)
            if directory.is_symlink():
                raise ValueError("unsafe task directory")
            path = directory / "state.json"
            if path.is_symlink():
                continue
            try:
                state = json.loads(path.read_text())
            except (FileNotFoundError, ValueError):
                continue
            if isinstance(state, dict):
                states[note] = state
        return states

    def release_shared_packs(self, pid, iid, states):
        cache_projects = {pid}
        for state in states.values():
            try:
                baseline = MergeRequestBaseline(**state["request"]["baseline"])
            except (KeyError, TypeError, ValueError, RuntimeError):
                continue
            if (baseline.project_id, baseline.iid) == (pid, iid):
                cache_projects.add(baseline.cache_project_id)
        for project in cache_projects:
            worker_objects.release_unused(self.manager.repo_cache.repo_path(project))

    def compact(self, row, state, stamp, kept=None):
        directory = self.manager.directory(row["note_id"])
        state = state or {}
        digest = state.get("archive_sha")
        evidence_record = state.get("evidence")
        candidate = evidence_record.get("source_sha256") if isinstance(evidence_record, dict) else None
        if (not state.get("materials_expired_at") and isinstance(candidate, str)
                and len(candidate) == 64 and all(c in "0123456789abcdef" for c in candidate)):
            archive = directory.parent / ".source-archives" / candidate
            source = directory / "source.tar"
            if archive.exists() and source.exists() and source.samefile(archive):
                digest = candidate
        directory.mkdir(exist_ok=True, mode=0o700)
        result = state.get("result")
        result = result if isinstance(result, dict) else {}
        metadata = result.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        publication = metadata.get("publication") or state.get("publication_receipt")
        receipt = {key: publication[key] for key in ("status", "branch", "commit", "draft_mr", "expected")
                   if key in publication} if isinstance(publication, dict) else {}
        kept = kept or metadata.get("kept_results") or state.get("kept_results")
        _write_json(directory / "state.json", {
            **({"kept_results": kept} if kept else {}),
            **({"publication_receipt": receipt} if receipt else {}),
            "status": "completed", "fingerprint": state.get("fingerprint"),
            ("issue_cleaned_at" if row["noteable_type"] == "Issue" else "mr_cleaned_at"): stamp,
            "archive_sha": digest, "request": {"task": {key: row[key] for key in
                ("note_id", "project_id", "noteable_type", "noteable_iid", "discussion_id")}},
            "result": {"status": result.get("status", "failed"),
                       "metadata": {"materials_removed": True}},
        })
        for path in directory.iterdir():
            if path.name != "state.json":
                if path.is_dir() and not path.is_symlink():
                    slot_files(path, apply=True)
                else:
                    path.unlink()
        evidence.sync_directory(directory)
        evidence.collect_archive(directory.parent, digest)

    def confirmed_state(self, identity, label, apply, *, retiring=False):
        workspace = identity.key
        issue = identity.noteable_type == "Issue"
        try:
            get_state = self.gitlab.issue_state if issue else self.gitlab.merge_request_state
            state = get_state(identity.project_id, identity.iid)
        except FAILURES:
            if apply:
                self.clear(workspace)
            return None, f"GitLab {label} state could not be confirmed"
        if state == "opened":
            if issue and retiring:
                return state, None
            if apply:
                self.clear(workspace, opened=True)
            return state, f"{label} is open; keep all data"
        if state != "closed" and (issue or state != "merged"):
            if apply:
                self.clear(workspace)
            return state, f"GitLab {label} state does not allow cleanup"
        return state, None

    def workspace(self, identity, apply, disk, recover_orphan):
        key, workspace = identity.worker_key, identity.key
        issue = identity.noteable_type == "Issue"
        label = "Issue" if issue else "MR"
        item = {"project": identity.project_id, label.lower(): identity.iid}
        try:
            observed = utc_now()
            phase = self.phase(workspace)
            rows = self.rows(workspace)
            orphan = issue and phase in (None, CLEANED) and not rows and bool(disk)
            if orphan and not recover_orphan:
                return {**item, "slots": sorted(disk), "skip": "orphan Issue slot requires scoped recovery"}
            if issue and phase is None and not rows and not orphan:
                return {**item, "skip": "Issue has no managed tasks"}
            requested_close = not issue and phase in (REQUESTED, DRAINING)
            state = None
            if issue or phase != RETIRING:
                state, reason = self.confirmed_state(identity, label, apply, retiring=phase == RETIRING or orphan)
                if reason:
                    return {**item, "skip": reason}
            if phase != RETIRING:
                if phase == CLEANED and not rows and not orphan:
                    return {**item, "skip": f"{label} already cleaned"}
                if apply and requested_close:
                    self.drain(workspace, observed, DRAINING)

            rows = self.rows(workspace)
            if phase != RETIRING and not requested_close and any(row["state"] in ACTIVE_STATES for row in rows):
                return {**item, "skip": f"{label} still has queued, running, paused or sending tasks"}
            if issue and phase != RETIRING and any(
                row["state"] == "needs_review" and row["send_target"] is not None for row in rows
            ):
                return {**item, "skip": "Issue still has an unconfirmed reply"}
            running = [row for row in rows if row["state"] == "running"]
            sending = [row for row in rows if row["state"] == "sending"]
            if running and apply and not issue:
                for row in running:
                    self.manager.fence(row["note_id"])
            if running or sending:
                return {**item, "skip": "waiting for active task cancellation or delivery"}
            rows = [row for row in rows if row["state"] != "queued"]
            states = self.journals(rows)
            if issue and any((self.manager.directory(row["note_id"]) / "PUBLICATION-REVIEW.json").exists()
                             for row in rows):
                return {**item, "skip": "Issue fork publication still awaits confirmation"}
            keys = {key, *disk}
            for note, journal in states.items():
                if issue and journal.get("issue_development"):
                    keys.add(f"{key}-note-{note}")
            for candidate in keys - {key}:
                note = int(worker_path(candidate).name.split("-note-")[1])
                task = self.store.get_task(note)
                if task and task.workspace_key != workspace:
                    return {**item, "skip": "slot note belongs to another workspace"}
                if not task and not recover_orphan:
                    return {**item, "slots": [candidate], "skip": "orphan Issue slot requires scoped recovery"}
            slot_size = 0
            for slot in sorted(keys):
                self.launcher.require_quiescent(slot)
                if ENV_KEY.fullmatch(slot):
                    compute = self.runtime("workspace", key=slot)
                    if compute.get("skip"):
                        return {**item, "skip": compute["skip"]}
                    slot_size += compute["bytes"]
                slot_size += self.launcher.activation.call("measure", key=slot)["bytes"]
                slot_size += slot_files(self.control_state / "channels" / worker_path(slot))
            task_size = sum(slot_files(self.manager.directory(row["note_id"])) for row in rows)
            preview = {**item, "kind": f"{label} data", "bytes": slot_size + task_size, "tasks": len(rows),
                       "reason": f"confirmed ended {label}" if phase != RETIRING else f"resume started {label} cleanup"}
            if not apply:
                if issue and state == "opened":
                    preview.update(bytes=slot_size, tasks=0, reason="repair retiring slot for reopened Issue")
                return preview
            if issue or phase != RETIRING:
                state, reason = self.confirmed_state(identity, label, apply, retiring=phase == RETIRING or orphan)
                if reason:
                    return {**item, "skip": reason}
            if phase != RETIRING:
                if requested_close:
                    self.drain(workspace, observed, RETIRING)
                elif not self.begin_idle_retirement(workspace, protect_outbox=issue, observed=observed):
                    return {**item, "skip": f"{label} acquired new work during the cleanup checks"}
            kept_results = {}
            for slot in sorted(keys):
                if ENV_KEY.fullmatch(slot):
                    removed = self.runtime("workspace", key=slot, apply=True)
                    if removed.get("skip"):
                        return {**item, "skip": removed["skip"]}
                    for batch, paths in removed.get("kept_results", {}).items():
                        kept_results[batch] = paths
                        note = int(batch.removeprefix("note-"))
                        self.store.record_kept_results(workspace, note, paths)
                self.launcher.activation.call("retire", key=slot)
                slot_files(self.control_state / "channels" / worker_path(slot), apply=True)
            if issue and state == "opened":
                self.manager.blocked_workspaces.discard(workspace)
                self.finish(workspace, observed, slots_only=True)
                return {**preview, "bytes": slot_size, "tasks": 0, "reason": "repaired slot for reopened Issue",
                        "applied": True}
            if not issue:
                self.release_shared_packs(identity.project_id, identity.iid, states)
            for row in rows:
                note = row["note_id"]
                kept = kept_results.get(f"note-{note}")
                self.compact(row, states.get(note), observed, kept)
            self.manager.blocked_workspaces.discard(workspace)
            self.finish(workspace, observed)
            return {**preview, "applied": True}
        except FAILURES as exc:
            return {**item, "skip": "cleanup requires retry or operator review", "error": type(exc).__name__}

    def run(self, *, project=None, mr=None, issue=None, hub=None, apply=False, build_action=None, recover_orphan=False,
            note=None):
        if (mr is not None or issue is not None) and (project is None or mr is not None and issue is not None):
            raise ValueError("a project and one MR or Issue are required")
        with self.lock:
            if hub is not None:
                if project is None or mr is not None or issue is not None or build_action != "retry-keep":
                    raise ValueError("select one enrolled Real Hub conversation for --retry-keep")
                identity = WorkspaceIdentity(project, "Hub", hub)
                with closing(self.store._connect()) as db:
                    registered = db.execute("SELECT 1 FROM hub_conversations WHERE id=? AND project_id=?",
                                            (hub, project)).fetchone()
                settings = self.manager.projects.get(str(project))
                if (not registered or not settings or
                        self.projects is not None and str(project) not in self.projects and settings["path"] not in self.projects):
                    raise ValueError("Real Hub conversation is outside the enrolled scope")
                return self.retry_kept_results(identity, identity.worker_key)
            if recover_orphan and (issue is None or project is None):
                raise ValueError("orphan recovery requires one project and Issue")
            scopes, inventory, disk = self.scopes(project, mr, issue)
            if build_action is not None:
                if build_action != "retry-keep" or project is None or not (mr or issue):
                    raise ValueError("select one enrolled MR or Issue for build maintenance")
                identity = scopes[0]
                key = identity.worker_key
                if issue is not None:
                    task = self.store.get_task(note) if type(note) is int else None
                    if not task or task.workspace_key != identity.key:
                        raise ValueError("select a development note from this Issue")
                    key += f"-note-{note}"
                elif note is not None:
                    raise ValueError("only Issue development workspaces are note-scoped")
                return self.retry_kept_results(identity, key)
            errors = inventory.get("issue_inventory_errors", {})
            output = [{"project": pid, "kind": "Issue slots", "skip": "owner inventory unavailable", "error": reason}
                      for pid, reason in errors.items()]
            for identity in scopes:
                if identity.noteable_type == "Issue" and identity.project_id in errors:
                    continue
                slots = disk.get((identity.project_id, identity.noteable_type, identity.iid), ())
                output.append(self.workspace(identity, apply, slots, recover_orphan))
            if project is None:
                if inventory.get("unconfirmed"):
                    output.append({"kind": "container", "count": inventory["unconfirmed"],
                                   "skip": "platform label without matching Runtime journal"})
                if inventory.get("inventory_unavailable"):
                    output.append({"kind": "container", "skip": "Docker inventory unavailable"})
                today = date.fromisoformat(utc_now()[:10])
                cutoff = today - timedelta(days=SERVICE_LOG_DAYS)
                try:
                    control = rotate_service_log(self.control_state / "logs/service.log", today, cutoff, apply=apply)
                    runtime = self.runtime("logs", today=today.isoformat(), cutoff=cutoff.isoformat(), apply=apply)
                    for role, result in (("Control", control), ("Runtime", runtime)):
                        output.append({"kind": "service log", "role": role, "days": SERVICE_LOG_DAYS, **result})
                except FAILURES as exc:
                    output.append({"kind": "service log", "skip": type(exc).__name__})
            return {"mode": "apply" if apply else "dry-run", "items": output,
                    "estimated_bytes": sum(item.get("bytes", 0) for item in output)}

    def retry_kept_results(self, identity, key):
        result = self.runtime("retry-keep", key=key)
        if identity.noteable_type == "Hub":
            for note, paths in result.get("batches", {}).items():
                self.store.record_kept_results(identity.key, int(note.removeprefix("note-")), paths)
            return result
        if result.get("paths"):
            note = int(Path(result["paths"][0]).parent.name.removeprefix("note-"))
            self.store.record_kept_results(identity.key, note, result["paths"])
        return result


def serve(retention):
    if SOCKET.is_socket() and not SOCKET.is_symlink():
        SOCKET.unlink()  # The Control manager holds the owner lock.
    server = RuntimeServer(SOCKET, retention, allowed_uids=(control_uid(),))
    server_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .1})
    event_thread = threading.Thread(target=retention.watch, name="real-agent-workspace-cleanup")
    server_thread.start()
    event_thread.start()

    def stop():
        with retention.events:
            retention.stopping = True
            retention.events.notify()
        server.shutdown()
        server.server_close()
        server_thread.join()
        event_thread.join()

    return stop


def main():
    parser = argparse.ArgumentParser(description="Preview or apply REAL Agent retention as the Control account")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--retry-keep", dest="build_action", action="store_const", const="retry-keep")
    parser.add_argument("--recover-orphan", action="store_true", help="check an isolated Issue slot for recovery")
    parser.add_argument("--project", type=int)
    parser.add_argument("--note", type=int, help="Issue development note for --retry-keep")
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--mr", type=int)
    target.add_argument("--issue", type=int)
    target.add_argument("--hub", type=int, help="Real Hub conversation for --retry-keep")
    args = parser.parse_args()
    if any(value is not None for value in (args.mr, args.issue, args.hub)) and args.project is None:
        parser.error("--mr, --issue and --hub require --project")
    if args.recover_orphan and (args.issue is None or args.build_action):
        parser.error("--recover-orphan requires --issue and a preview or apply")
    if args.note is not None and (not args.build_action or args.issue is None):
        parser.error("--note requires --retry-keep and --issue")
    if args.hub is not None and not args.build_action:
        parser.error("--hub requires --retry-keep")
    if args.build_action and args.mr is None and args.hub is None and (args.note is None or args.issue is None):
        parser.error("--retry-keep requires --mr, --hub or --issue with --note")
    result = RuntimeClient(SOCKET, expected_uid=control_uid()).call(
        "cleanup", project=args.project, mr=args.mr, issue=args.issue, apply=args.apply, build_action=args.build_action,
        recover_orphan=args.recover_orphan, **({"note": args.note} if args.note is not None else {}),
        **({"hub": args.hub} if args.hub is not None else {}))
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
