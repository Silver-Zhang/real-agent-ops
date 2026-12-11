"""Server-to-server bridge for the native GitLab MR task panel."""
from __future__ import annotations

from hmac import compare_digest

from .store import PROGRESS_TASK_LIMIT


class ProgressError(ValueError):
    def __init__(self, status, reason):
        super().__init__(reason)
        self.status = status


class MRProgress:
    def __init__(self, store, key, bot_username, *, request_stop=None, request_pause=None, request_resume=None,
                 request_retry=None):
        self.store = store
        self.authorization = f"Bearer {key}".encode("ascii") if key else b""
        self.bot_username = bot_username
        self.actions = {"stop": request_stop, "pause": request_pause, "resume": request_resume, "retry": request_retry}

    def authorize(self, headers, trusted_source):
        if not self.authorization or not trusted_source:
            raise ProgressError(404, "not_found")
        if len(headers) != 1 or not compare_digest(headers[0].encode("utf-8"), self.authorization):
            raise ProgressError(401, "unauthorized")

    def read(self, project_id, iid, discussion_id=None, before_note_id=None, *, noteable_type="MergeRequest", note_ids=None):
        tasks = self.store.mr_progress(project_id, iid, discussion_id, before_note_id, noteable_type=noteable_type,
                                       note_ids=note_ids)
        more = len(tasks) > PROGRESS_TASK_LIMIT
        if more:
            tasks.pop()
        for task in tasks:
            for action in ("pause", "resume", "retry"):
                key = f"can_{action}"
                task[key] = bool(self.actions[action] and task[key])
        result = {"project_id": project_id, "iid": iid, "bot_username": self.bot_username, "tasks": tasks}
        if discussion_id is not None:
            result["next_before_note_id"] = tasks[-1]["note_id"] if more else None
        return result

    def stop(self, **identity):
        return self.act("stop", **identity)

    def act(self, action, **identity):
        callback = self.actions[action]
        refused = f"cannot_{action}"
        if callback is None:
            raise ProgressError(409, refused)
        status = callback(**identity)
        if status == "not_found":
            raise ProgressError(404, status)
        if status == refused:
            raise ProgressError(409, status)
        return {"status": status}
