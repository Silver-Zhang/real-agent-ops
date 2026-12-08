"""Reconcile closed or merged MR data through the existing service owners."""
import argparse
from contextlib import closing
from datetime import date, timedelta
import json
import logging
from pathlib import Path
import subprocess
import threading

from . import evidence, worker_objects
from .deployment import SITE, SETTINGS, CONTROL_STATE, ENV_KEY, control_uid, mr_path
from .local_runtime import _write_json
from .retention_files import rotate_service_log, slot_files
from .runtime_socket import RuntimeClient, RuntimeServer
from .store import ACTIVE_STATES, MR_CLEANUP_COMPLETE as CLEANED, RETAINED_RESULT_SQL, utc_now
from .workspace import MergeRequestBaseline

SOCKET = Path(SETTINGS["RETENTION_SOCKET"])
SERVICE_LOG_DAYS = SITE["control"]["service_log_days"]
# The existing SQLite guard also blocks claim_next(). Phase 1 is the durable
# point of no return. New tasks wait for a clean rebuild during retirement.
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

    def scopes(self, project, mr):
        enrolled = {int(pid): settings for pid, settings in self.manager.projects.items()
                    if self.projects is None or pid in self.projects or settings["path"] in self.projects}
        if project is not None and project not in enrolled:
            raise ValueError("project is not enrolled")

        def allowed(pid, iid):
            settings = enrolled.get(pid)
            return (settings is not None and project in (None, pid) and mr in (None, iid)
                    and (settings.get("merge_requests") is None or iid in settings["merge_requests"]))

        with closing(self.store._connect()) as db:
            known = {(row[0], row[1]) for row in db.execute(
                "SELECT DISTINCT project_id,noteable_iid FROM tasks WHERE noteable_type='MergeRequest'")}
        inventory = self.runtime("inventory")
        known.update((int(key.split("-mr-")[0]), int(key.split("-mr-")[1]))
                     for key in inventory["keys"] if ENV_KEY.fullmatch(key))
        if mr is not None:
            if not allowed(project, mr):
                raise ValueError("MR is outside the enrolled scope")
            known.add((project, mr))
        return sorted((pid, iid) for pid, iid in known if allowed(pid, iid)), inventory

    def notify(self, project, mr):
        with self.events:
            self.pending.add((project, mr))
            self.events.notify()

    def settled(self, task):
        if task.noteable_type == "MergeRequest" and self.store.mr_cleanup_pending(task.workspace_key):
            self.notify(task.project_id, task.noteable_iid)

    def watch(self):
        with closing(self.store._connect()) as db:
            resume = db.execute("SELECT workspace_key FROM workspace_cleanup WHERE retiring<>?", (CLEANED,)).fetchall()
        for row in resume:
            pid, _, iid = row["workspace_key"].split(":")
            self.notify(int(pid), int(iid))
        while True:
            with self.events:
                self.events.wait_for(lambda: self.pending or self.stopping)
                if self.stopping:
                    return
                project, mr = self.pending.pop()
            try:
                report = self.run(project=project, mr=mr, apply=True)
                LOGGER.info("MR cleanup %s", report["items"])
            except FAILURES as exc:
                LOGGER.warning("MR cleanup %s / !%s could not run (%s)", project, mr, type(exc).__name__)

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

    def finish(self, workspace, stamp):
        with closing(self.store._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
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

    def begin_idle_retirement(self, workspace):
        # Serialize the last idle check with claim_next() and note enqueue.
        with closing(self.store._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            placeholders = ",".join("?" for _ in ACTIVE_STATES)
            if db.execute(f"SELECT 1 FROM tasks WHERE workspace_key=? AND state IN ({placeholders}) LIMIT 1",
                          (workspace, *ACTIVE_STATES)).fetchone():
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
            "status": "completed", "fingerprint": state.get("fingerprint"), "mr_cleaned_at": stamp,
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

    def confirmed_state(self, pid, iid, workspace, apply):
        try:
            state = self.gitlab.merge_request_state(pid, iid)
        except FAILURES:
            if apply:
                self.clear(workspace)
            return "GitLab MR state could not be confirmed"
        if state == "opened":
            if apply:
                self.clear(workspace, opened=True)
            return "MR is open; keep all data"
        if state not in ("closed", "merged"):
            if apply:
                self.clear(workspace)
            return "GitLab MR state does not allow cleanup"
        return None

    def workspace(self, pid, iid, apply):
        key = f"{pid}-mr-{iid}"
        workspace = f"{pid}:MergeRequest:{iid}"
        item = {"project": pid, "mr": iid}
        try:
            phase = self.phase(workspace)
            requested_close = phase in (REQUESTED, DRAINING)
            observed = utc_now()
            if phase != RETIRING:
                reason = self.confirmed_state(pid, iid, workspace, apply)
                if reason:
                    return {**item, "skip": reason}
                if phase == CLEANED and not self.rows(workspace):
                    return {**item, "skip": "MR already cleaned"}
                if apply and requested_close:
                    self.drain(workspace, observed, DRAINING)

            rows = self.rows(workspace)
            if phase != RETIRING and not requested_close and any(row["state"] in ACTIVE_STATES for row in rows):
                return {**item, "skip": "MR still has queued, running, paused or sending tasks"}
            running = [row for row in rows if row["state"] == "running"]
            sending = [row for row in rows if row["state"] == "sending"]
            if running and apply:
                for row in running:
                    self.manager.fence(row["note_id"])
            if running or sending:
                return {**item, "skip": "waiting for active task cancellation or delivery"}
            self.launcher.require_quiescent(key)
            rows = [row for row in rows if row["state"] != "queued"]
            channel = self.control_state / "channels" / mr_path(key)
            states = self.journals(rows)
            compute = self.runtime("workspace", key=key)
            if compute.get("skip"):
                return {**item, "skip": compute["skip"]}
            worker = self.launcher.activation.call("measure", key=key)
            size = worker["bytes"] + compute["bytes"] + slot_files(channel)
            size += sum(slot_files(self.manager.directory(row["note_id"])) for row in rows)
            preview = {**item, "kind": "MR data", "bytes": size, "tasks": len(rows),
                       "reason": "confirmed ended MR" if phase != RETIRING else "resume started MR cleanup"}
            if not apply:
                return preview
            if phase != RETIRING:
                reason = self.confirmed_state(pid, iid, workspace, apply)
                if reason:
                    return {**item, "skip": reason}
                if requested_close:
                    self.drain(workspace, observed, RETIRING)
                elif not self.begin_idle_retirement(workspace):
                    return {**item, "skip": "MR acquired new work during the cleanup checks"}
            removed = self.runtime("workspace", key=key, apply=True)
            if removed.get("skip"):
                return {**item, "skip": removed["skip"]}
            self.launcher.activation.call("retire", key=key)
            slot_files(channel, apply=True)
            self.release_shared_packs(pid, iid, states)
            for row in rows:
                note = row["note_id"]
                kept = removed.get("kept_results", {}).get(f"note-{note}")
                if kept:
                    self.store.record_kept_results(workspace, note, kept)
                self.compact(row, states.get(note), observed, kept)
            self.manager.blocked_workspaces.discard(workspace)
            self.finish(workspace, observed)
            return {**preview, "applied": True}
        except FAILURES as exc:
            return {**item, "skip": "cleanup requires retry or operator review", "error": type(exc).__name__}

    def run(self, *, project=None, mr=None, apply=False, build_action=None):
        with self.lock:
            scopes, inventory = self.scopes(project, mr)
            if build_action is not None:
                if build_action != "retry-keep" or mr is None or project is None:
                    raise ValueError("a project and MR are required for build maintenance")
                key = f"{project}-mr-{mr}"
                result = self.runtime(build_action, key=key)
                if result.get("paths"):
                    note = int(Path(result["paths"][0]).parent.name.removeprefix("note-"))
                    self.store.record_kept_results(f"{project}:MergeRequest:{mr}", note, result["paths"])
                return result
            output = [self.workspace(pid, iid, apply) for pid, iid in scopes]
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


def serve(retention):
    if SOCKET.is_socket() and not SOCKET.is_symlink():
        SOCKET.unlink()  # The Control manager holds the owner lock.
    server = RuntimeServer(SOCKET, retention, allowed_uids=(control_uid(),))
    server_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .1})
    event_thread = threading.Thread(target=retention.watch, name="real-agent-mr-cleanup")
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
    parser.add_argument("--project", type=int)
    parser.add_argument("--mr", type=int)
    args = parser.parse_args()
    if args.mr is not None and args.project is None:
        parser.error("--mr requires --project")
    if args.build_action == "retry-keep" and args.mr is None:
        parser.error("build maintenance requires --project and --mr")
    result = RuntimeClient(SOCKET, expected_uid=control_uid()).call(
        "cleanup", project=args.project, mr=args.mr, apply=args.apply, build_action=args.build_action)
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
