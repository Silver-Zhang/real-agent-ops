"""Publish adjudicated review comments and prepare the reply in the triggering discussion."""

import json
import logging
import re

from .gitlab import GitLabReplyRefused, GitLabReviewPositionError, MCP_NOTE_MAX_LENGTH, QUICK_ACTION, reply_rejected
from .task_presentation import route_footer
from .workspace import WorkspaceIdentity

LOGGER = logging.getLogger(__name__)
DIFF_REFS = ("base_sha", "start_sha", "head_sha")


def marked_finding(note_id, index, finding):
    side = finding["side"]
    if side not in ("old", "new") or type(finding["line"]) is not int or finding["line"] < 1:
        raise ValueError("invalid finding side or line")
    anchor = {name: finding[name] for name in ("old_path", "new_path")}
    if any(not isinstance(path, str) or not path or path.startswith("/") or "\x00" in path
           or any(part in ("", ".", "..") for part in path.split("/")) for path in anchor.values()):
        raise ValueError("invalid finding path")
    if finding["path"] != anchor[side + "_path"]:
        raise ValueError("finding side/path mismatch")
    for name in ("old_line", "new_line"):
        if name in finding:
            value = finding[name]
            if type(value) is not int or value < 1:
                raise ValueError("invalid finding line")
            anchor[name] = value
    key = side + "_line"
    if anchor.get(key, finding["line"]) != finding["line"]:
        raise ValueError("finding line mismatch")
    anchor[key] = finding["line"]
    content = f"**{finding['title']}**\n\n{finding['body']}"
    if finding.get("evidence"):
        content += f"\n\n依据：{finding['evidence']}"
    if QUICK_ACTION.search(content):
        content = "\n".join(f"> {line}" if line else ">" for line in content.split("\n"))
    return content + f"\n\n<!-- real-agent:review-{note_id}-{index + 1} -->", anchor


def review_summary(marked_body, data, details=()):
    """Fit the GitLab note limit while preserving delivery links, footer, baseline and marker."""
    summary, marker = marked_body.rsplit("\n\n", 1)
    footer = route_footer(data.get("task_route"))
    baseline = f"本次 MR 基线提交 `{data['artifacts']['commit_sha']}`"
    tail = []
    for _ in range(2):
        before, separator, last = summary.rpartition("\n\n")
        if not separator or last not in (footer, baseline):
            break
        summary = before
        tail.insert(0, last)
    suffix = "\n\n" + "\n\n".join([*details, *tail, marker])
    if len(summary) + len(suffix) > MCP_NOTE_MAX_LENGTH:
        notice = "\n\n总结超过 GitLab 评论长度限制，正文已截短。"
        summary = summary[:MCP_NOTE_MAX_LENGTH - len(suffix) - len(notice)] + notice
    return summary + suffix


class ReviewDelivery:
    def __init__(self, store, gitlab, reply_worker, stop_event):
        self.store = store
        self.gitlab = gitlab
        self.reply_worker = reply_worker
        self.stop_event = stop_event

    def prepare_summary(self, task):
        """Return the saved final reply, or park an uncertain write for marker readback."""
        data = json.loads(task.result_json)
        report = data["mr_review"]
        progress = data["review_delivery"]
        summary_only = progress.get("summary_only", True)
        reason = ""
        stale = False
        try:
            refs = {key: report["diff_refs"][key] for key in DIFF_REFS}
            if any(not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value) for value in refs.values()):
                raise ValueError("invalid review refs")
            notes = [marked_finding(task.note_id, i, finding) for i, finding in enumerate(report["findings"])]
        except (KeyError, ValueError, TypeError):
            notes = []
            reason = "审查记录缺少可核对的版本或行位置。"
        if not self.reply_worker and notes and not summary_only:
            reason = "行内评论投递服务未配置。"
        uid = None
        identity = WorkspaceIdentity(task.project_id, "MergeRequest", task.noteable_iid)
        try:
            while not reason:
                if self.stop_event.is_set():
                    self.store.park_delivery(task.note_id, rejected=False)
                    return None
                index = len(progress["receipts"])
                discussion_id = None
                if not progress["attempted"]:
                    baseline = self.gitlab.baseline(identity, allow_forks=True, require_diff=True,
                                                    use_target_mr_ref=True, require_current_head=True)
                    if any(getattr(baseline, key) != refs[key] for key in DIFF_REFS):
                        stale = True
                        reason = "MR 差异版本已变化，审查结论仅对应本次审查基线。"
                        break
                    # A previously attempted write is read back below, regardless of the reply destination.
                    if summary_only or index == len(notes):
                        break
                    if self.stop_event.is_set():
                        self.store.park_delivery(task.note_id, rejected=False)
                        return None
                    body, anchor = notes[index]
                    progress["attempted"] = True
                    self.store.save_review_delivery(task.note_id, progress)
                    try:
                        discussion_id = self.reply_worker.send_diff_note(task, body, refs["head_sha"], anchor)
                    except GitLabReplyRefused:
                        reason = "GitLab 已拒绝行内评论。"
                        break
                    except Exception as exc:
                        if reply_rejected(exc):
                            progress["attempted"] = False
                            self.store.save_review_delivery(task.note_id, progress)
                            raise
                        # A timeout or malformed reply may follow a successful write.
                body, anchor = notes[index]
                if uid is None:
                    uid = self.gitlab.token_user_id()
                receipt = self.gitlab.confirmed_diff_note(task, body, refs, anchor, uid=uid,
                                                          stop_event=self.stop_event, discussion_id=discussion_id)
                if receipt is None:
                    self.store.park_delivery(task.note_id, rejected=False)
                    return None
                progress["receipts"].append(receipt)
                progress["attempted"] = False
                self.store.save_review_delivery(task.note_id, progress)
        except GitLabReviewPositionError:
            reason = "GitLab 中的评论内容或差异位置与审查记录不一致，需要维护者核对。"
        except Exception:
            LOGGER.warning("note %s review delivery parked pending readback or preflight", task.note_id)
            self.store.park_delivery(task.note_id, rejected=False)
            return None

        outcome = "stale" if stale else "incomplete" if reason else "confirmed"
        progress.update(stage="summary", outcome=outcome, reason=reason)
        receipts = progress["receipts"]
        details = []
        if reason:
            prefix = "" if stale and (summary_only or len(receipts) == len(notes)) else "行内投递未完成。"
            details.append(f"{prefix}{reason} 已核实 {len(receipts)} 条行内回执。")
        if receipts:
            links = [f"[{i + 1}](#note_{note})" for i, note in enumerate(receipts)]
            details.append("行内讨论：" + "、".join(links))
        summary = review_summary(task.reply_body, data, details)
        self.store.save_review_delivery(task.note_id, progress, summary=summary, incomplete=bool(reason))
        return self.store.get_task(task.note_id)
