"""Fixed MR review contract and aggregation for a Worker and its parent supervisor."""
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

from .review_evidence import MAX_BLOB_BYTES, checked_refs, git_bytes, make_view, pinned_repo
from .review_roles import REVIEWERS, no_space, prompt, run_roles

WORKFLOW = "mr_review"
ROLES = (*REVIEWERS, "adjudicator")
TERMINAL = ("succeeded", "failed", "timed_out", "storage_exhausted", "skipped")
MAX_FINDINGS = 30
MAX_REPORT = 4 * 1024**2
FIELDS = ("title", "body", "evidence")


def short_text(value, limit=2800):
    if (not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value
            or any(0xD800 <= ord(c) <= 0xDFFF for c in value)):
        raise ValueError("invalid review text")
    return value.strip()


def limitations(value):
    items = value.get("limitations", [])
    if not isinstance(items, list) or len(items) > 30:
        raise ValueError("invalid limitations")
    return [short_text(item, 600) for item in items]


def validate_finding(item):
    if not isinstance(item, dict) or item.get("side") not in ("old", "new"):
        raise ValueError("invalid diff side")
    if type(item.get("line")) is not int or item["line"] < 1 or item.get("severity") not in ("high", "medium", "low"):
        raise ValueError("invalid review finding")
    value = {key: short_text(item[key]) for key in FIELDS}
    path = short_text(item["path"], 1024)
    if any(ord(c) < 32 for c in path) or any(part in ("", ".", "..") for part in path.split("/")):
        raise ValueError("invalid repository path")
    return {**value, "side": item["side"], "line": item["line"], "severity": item["severity"], "path": path}


def candidates_for(role, answer, anchors):
    items = answer.get("findings")
    if not isinstance(items, list) or len(items) > MAX_FINDINGS:
        raise ValueError("invalid reviewer report")
    gaps = limitations(answer)
    candidates = []
    for index, item in enumerate(items, start=1):
        finding = validate_finding(item)
        anchor = anchors.get((finding["path"], finding["side"], finding["line"]))
        if anchor is None:
            gaps.append(f"{role} 的候选意见 {index} 无法绑定到原始差异中的变更行。")
            continue
        old_path, new_path, original_line = anchor
        candidates.append({**finding, "id": f"{role}-{index}", "old_path": old_path, "new_path": new_path,
                           "original_line": original_line})
    return candidates, gaps


def verify_citation(citation, repo, refs, deadline):
    if not isinstance(citation, dict) or citation.get("side") not in ("old", "new"):
        return None
    path, line = citation.get("path"), citation.get("line")
    if (not isinstance(path, str) or len(path) > 1024 or any(ord(c) < 32 for c in path)
            or any(part in ("", ".", "..", ".git") for part in path.split("/"))
            or type(line) is not int or line < 1):
        return None
    sha = refs["head_sha" if citation["side"] == "new" else "base_sha"]
    quote = citation.get("quote")
    if not isinstance(quote, str) or not quote.strip() or len(quote) > 2800:
        return None
    try:
        data = git_bytes(repo, ["cat-file", "blob", f"{sha}:{path}"], deadline, MAX_BLOB_BYTES)
    except subprocess.CalledProcessError:
        return None
    if data is None or b"\0" in data:
        return None
    for number, original in enumerate(BytesIO(data), start=1):
        if number == line:
            if quote.strip() == original.decode("utf-8", "replace").strip():
                return f"{path}（{'新' if citation['side'] == 'new' else '旧'}版第 {line} 行）"
            break
    return None


def resolve_decisions(answer, candidates, repo, refs, deadline):
    decisions = answer.get("decisions")
    if not isinstance(decisions, list) or len(decisions) != len(candidates):
        raise ValueError("adjudication coverage mismatch")
    pending = {item["id"]: item for item in candidates}
    accepted, gaps, seen = [], limitations(answer), set()
    for decision in decisions:
        candidate = pending.pop(decision["id"])
        reason = short_text(decision["reason"])
        verdict = decision["verdict"]
        if verdict == "accept":
            try:
                cite = verify_citation(decision.get("verification"), repo, refs, deadline)
            except (OSError, subprocess.TimeoutExpired):
                cite = None
            if not cite:
                gaps.append(f"{candidate['path']} 第 {candidate['line']} 行的裁决缺少可复核的源码引文。")
                continue
            value = {key: short_text(decision[key]) for key in FIELDS}
            key = candidate["path"], candidate["side"], candidate["line"], value["title"].casefold()
            if key in seen:
                continue
            seen.add(key)
            value["evidence"] = (cite + "：" + value["evidence"])[:2800]
            accepted.append({**{k: candidate[k] for k in ("side", "line", "severity", "path", "old_path", "new_path")},
                             **value})
        elif verdict == "uncertain":
            gaps.append(f"{candidate['path']} 第 {candidate['line']} 行仍待核实。{reason[:300]}")
        elif verdict not in ("reject", "duplicate"):
            raise ValueError("unknown adjudication verdict")
    return accepted, gaps


def run(spec, deadline, report):
    refs = {name: (spec.get("merge_request") or {}).get(name, spec["base"] if name == "head_sha" else "")
            for name in ("base_sha", "start_sha", "head_sha")}
    result = {"version": 1, "workflow": WORKFLOW, "diff_refs": refs, "status": "blocked",
              "roles": dict.fromkeys(ROLES, "skipped"), "findings": [], "limitations": []}
    try:
        return run_review(spec, refs, result, deadline, report)
    except OSError as exc:
        if not no_space(exc):
            raise
        result.update(status="blocked", findings=[])
        result["limitations"].append("Worker 任务临时空间不足，未能完成审查。")
        return result


def run_review(spec, refs, result, deadline, report):
    roles, gaps = result["roles"], result["limitations"]
    # Reserve the tail of the same task budget for adjudication and handoff.
    cutoff = None if deadline is None else deadline - 1
    review_cutoff = None if cutoff is None else time.monotonic() + max(0, cutoff - time.monotonic()) * .65
    with tempfile.TemporaryDirectory(prefix="ra-review-") as tmp:
        root = Path(tmp)
        view = root / "evidence"
        view.mkdir()
        try:
            checked_refs(refs, spec["base"])
            lease = spec.get("review_objects")
            if not isinstance(lease, str) or not re.fullmatch(r"note-[1-9][0-9]*", lease):
                raise ValueError("missing review object identity")
            objects = Path(os.environ.get("RA_CONTROL", "/control")) / ("review-objects-" + lease)
            if json.loads((objects / "refs.json").read_text(encoding="ascii")) != refs:
                raise ValueError("review object diff references do not match")
            repo = pinned_repo(root, refs, review_cutoff, objects=objects)
            anchors, snapshot_gaps = make_view(view, refs, review_cutoff, repo=repo)
        except (subprocess.SubprocessError, OSError, ValueError, StopIteration) as exc:
            if no_space(exc) or (isinstance(exc, subprocess.CalledProcessError) and os.statvfs(root).f_bavail == 0):
                gaps.append("Worker 任务临时空间不足，未能准备审查材料。")
                return result
            gaps.append("当前任务未能核实原始 MR 差异或准备完整的审查材料，未执行审查。")
            return result
        gaps.extend(snapshot_gaps)
        first = run_roles(spec, {role: prompt(spec, role) for role in REVIEWERS},
                          view, root, review_cutoff, report)
        candidates = []
        for role, (status, answer) in first.items():
            roles[role] = status
            if status == "succeeded":
                try:
                    proposals, missing = candidates_for(role, answer, anchors)
                    candidates.extend(proposals)
                    gaps.extend(missing)
                except (KeyError, ValueError, TypeError, AttributeError):
                    roles[role] = "failed"
        if not any(roles[r] == "succeeded" for r in REVIEWERS):
            gaps.append("两名审查员均未交付可核实的结果。")
            return result
        final = run_roles(spec, {"adjudicator": prompt(spec, "adjudicator", candidates)},
                          view, root, cutoff, report)["adjudicator"]
        roles["adjudicator"], answer = final
        if roles["adjudicator"] == "succeeded":
            try:
                findings, missing = resolve_decisions(answer, candidates, repo, refs, cutoff)
                result["findings"] = findings
                gaps.extend(missing)
            except (KeyError, ValueError, TypeError, AttributeError):
                roles["adjudicator"] = "failed"
        if roles["adjudicator"] != "succeeded":
            gaps.append("裁决员未能逐项核实候选意见。")
            return result
        result["status"] = "complete" if all(v == "succeeded" for v in roles.values()) and not gaps else "partial"
        return result


def read_result(path, expected_refs):
    """Only the trusted workflow branch accepts this bounded handoff from stdout."""
    with path.open("rb") as stream:
        raw = stream.read(MAX_REPORT + 1)
    if len(raw) > MAX_REPORT:
        raise ValueError("review report too large")
    # The Runner falls back to stdout for its own terminal log if stderr fails.
    lines = [line for line in raw.split(b"\n") if not line.startswith(b"RA_WORKER ")]
    result = json.loads(b"\n".join(lines))
    expected = {k: (expected_refs or {}).get(k, "") for k in ("base_sha", "start_sha", "head_sha")}
    if (not isinstance(result, dict) or type(result.get("version")) is not int or result["version"] != 1
            or result.get("workflow") != WORKFLOW or result.get("diff_refs") != expected
            or result.get("status") not in ("complete", "partial", "blocked")):
        raise ValueError("review result binding mismatch")
    roles, findings, gaps = result["roles"], result["findings"], result["limitations"]
    if (not isinstance(roles, dict) or set(roles) != set(ROLES) or any(v not in TERMINAL for v in roles.values())
            or not isinstance(findings, list) or len(findings) > MAX_FINDINGS * len(REVIEWERS)
            or not isinstance(gaps, list) or len(gaps) > 256):
        raise ValueError("invalid review result")
    if result["status"] == "blocked":
        if findings or not gaps:
            raise ValueError("blocked review has invalid outcome")
    else:
        checked_refs(expected, expected["head_sha"])
        if roles["adjudicator"] != "succeeded" or not any(roles[r] == "succeeded" for r in REVIEWERS):
            raise ValueError("missing review adjudication")
    if result["status"] == "complete" and (gaps or any(v != "succeeded" for v in roles.values())):
        raise ValueError("incomplete review marked complete")
    for finding in findings:
        validate_finding(finding)
        for field in ("old_path", "new_path"):
            p = short_text(finding[field], 1024)
            if any(ord(c) < 32 for c in p) or any(s in ("", ".", "..") for s in p.split("/")):
                raise ValueError("invalid repository path")
        if finding["path"] != finding[finding["side"] + "_path"]:
            raise ValueError("review path mismatch")
    for gap in gaps:
        short_text(gap)
    return result


def summary(result):
    status = {"complete": "已完成", "partial": "部分完成", "blocked": "未完成"}[result["status"]]
    names = {"correctness": "正确性审查", "tests": "边界与回归审查", "adjudicator": "裁决"}
    stages = {"skipped": "未执行", "failed": "失败", "timed_out": "超时", "succeeded": "完成",
              "storage_exhausted": "因 Worker 临时空间不足而未完成"}
    body = [f"MR 审查{status}。", "，".join(f"{names[r]}{stages[result['roles'][r]]}" for r in ROLES) + "。"]
    if result["status"] != "blocked":
        findings = result["findings"]
        if findings:
            body.append("\n".join(f"- {item['title']}（`{item['path']}` 第 {item['line']} 行）" for item in findings))
        else:
            body.append("在已核实的范围内，没有确认需要行内反馈的问题。")
    if result["limitations"]:
        body.append("\n".join("- " + note for note in result["limitations"]))
    return "\n\n".join(body)
