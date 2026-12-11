"""Project-scoped GitLab operations for a private Real Hub Worker."""

import json
import logging
import re
import time
from urllib.parse import urlencode

from .gitlab import GitLabError, literal_quick_actions
from .issue_development import active_request
from .local_runtime import _write_json


READ_PATHS = {"issue": "issues", "mr": "merge_requests", "pipeline": "pipelines", "job": "jobs"}
OBJECT_FIELDS = ("id", "iid", "title", "description", "state", "status", "name", "sha", "ref", "web_url")
LOGGER = logging.getLogger(__name__)


class HubGitLab:
    def __init__(self, client, task, directory, grants, *, goal):
        self.client, self.task, self.directory, self.grants = client, task, directory, grants
        self.goal = goal
        self.project = task.project_id

    def permitted(self, action):
        return self.task.mode == "live" and action in self.grants

    def receipt(self):
        record = self.directory / "hub-issue-write.json"
        if not record.is_file():
            return None
        try:
            journal = json.loads(record.read_text())
            if journal.get("receipt"):
                return journal["receipt"]
            if not self.permitted(journal["intent"]["action"]):
                return None
            deadline = time.monotonic() + 5
            self.check_actor(deadline)
            return self.reconcile_issue(record, journal, deadline)
        except (GitLabError, OSError, ValueError, KeyError, TypeError):
            LOGGER.info("Real Hub Issue write for task %s awaits readback", self.task.note_id)
            return None

    def check_actor(self, deadline):
        if not self.client.project_member_has_role(self.project, self.task.author_id, deadline=deadline):
            raise ValueError("The requester no longer has project Developer access")

    def command(self, message):
        deadline = time.monotonic() + 12
        self.check_actor(deadline)
        action = message.get("action")
        if action in READ_PATHS:
            iid = message.get("id")
            if message.keys() != {"action", "id"} or type(iid) is not int or not 0 < iid < 2**53:
                raise ValueError("Use one project object number")
            item = self.read(action, iid, deadline)
            return {key: item[key][:6000] if isinstance(item[key], str) else item[key]
                    for key in OBJECT_FIELDS if key in item}
        if action not in ("issue_create", "issue_update") or not self.permitted(action):
            raise ValueError("This task has no authorization for that GitLab write")
        return self.write_issue(action, message, deadline)

    def read(self, kind, iid, deadline):
        if kind == "issue":
            item = self.client._read_issue(self.project, iid, deadline)
            if item.get("confidential") is not False:
                raise ValueError("Use the authorized GitLab Issue discussion for confidential work")
            return item
        item = self.client._issue_get(self.project, f"/{READ_PATHS[kind]}/{iid}", dict, deadline)
        if kind == "mr" and (item.get("target_project_id") != self.project or item.get("iid") != iid):
            raise ValueError("GitLab returned a different MR")
        if kind in ("pipeline", "job") and item.get("id") != iid:
            raise ValueError("GitLab returned a different CI object")
        return item

    def write_issue(self, action, message, deadline):
        iid = message.get("id")
        fields = {k: v for k, v in message.items() if k in ("title", "description")}
        expected = {"action", *fields}
        if action == "issue_update":
            expected.add("id")
            targets = {int(value) for value in re.findall(r"(?<![\w/])#([1-9][0-9]{0,14})\b", active_request(self.goal))}
            if type(iid) is not int or targets != {iid}:
                raise ValueError("Name the one Issue number that this task may update")
        if (message.keys() != expected or not fields or (action == "issue_create" and not fields.get("title"))
                or any(not isinstance(value, str) or len(value.encode()) > (250 if key == "title" else 12_000)
                       for key, value in fields.items()) or "title" in fields and not fields["title"].strip()):
            raise ValueError("Provide a bounded Issue title or description")
        if "description" in fields:
            fields["description"] = literal_quick_actions(fields["description"])
        marker = f"<!-- real-hub-task:{self.task.note_id} -->"
        if action == "issue_create":
            fields["description"] = (fields.get("description", "") + "\n\n" + marker).lstrip()
        intent = {"action": action, "id": iid, "fields": fields}
        record = self.directory / "hub-issue-write.json"
        journal = json.loads(record.read_text()) if record.is_file() else None
        if journal and journal["intent"] != intent:
            raise ValueError("This task already has a different Issue write")
        if journal and journal.get("receipt"):
            return journal["receipt"]
        if not journal:
            if iid:
                self.read("issue", iid, deadline)
            journal = {"intent": intent}
            _write_json(record, journal)
            result = self.submit_issue(fields, iid, deadline)
            if not iid and (type(result.get("iid")) is not int or result["iid"] <= 0):
                raise ValueError("GitLab Issue creation is awaiting readback")
            if not iid:
                journal["confirmed_iid"] = result["iid"]
                _write_json(record, journal)
        return self.reconcile_issue(record, journal, deadline)

    def reconcile_issue(self, record, journal, deadline):
        intent = journal["intent"]
        fields = intent["fields"]
        iid = intent["id"] or journal.get("confirmed_iid")
        if not iid:
            marker = f"<!-- real-hub-task:{self.task.note_id} -->"
            bot = self.client.token_user_id()
            query = urlencode({"scope": "all", "author_id": bot, "search": fields["title"], "per_page": 100})
            issues = self.client._issue_get(self.project, f"/issues?{query}", list, deadline)
            matches = [item for item in issues if item.get("project_id") == self.project
                       and item.get("author", {}).get("id") == bot and marker in (item.get("description") or "")]
            if len(issues) >= 100 or len(matches) != 1:
                raise ValueError("GitLab Issue creation is awaiting readback; the request was not repeated")
            iid = matches[0]["iid"]
        item = self.read("issue", iid, deadline)
        if any(item.get(key) != value for key, value in fields.items()):
            raise ValueError("GitLab Issue changes could not be confirmed; the request was not repeated")
        receipt = {"kind": "issue", "iid": iid, "url": item.get("web_url"), "status": "confirmed"}
        _write_json(record, {**journal, "receipt": receipt})
        return receipt

    def submit_issue(self, fields, iid, deadline):
        method = "PUT" if iid else "POST"
        path = f"/api/v4/projects/{self.project}/issues" + (f"/{iid}" if iid else "")
        credentials = {"PRIVATE-TOKEN": self.client.token, "Content-Type": "application/json"}
        timeout = min(self.client.timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise TimeoutError("Issue write deadline reached")
        status, raw = self.client.metadata_request(method, self.client.base_url.rstrip("/") + path,
                                                   credentials, json.dumps(fields).encode(), timeout)
        if status not in (200, 201):
            raise GitLabError("GitLab Issue write remains unconfirmed", status=status)
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError("GitLab Issue write response could not be verified")
        return result
