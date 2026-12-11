"""Resolve source and destination for one delegated Issue task in Control."""
import json
import re
from urllib.parse import quote

from .gitlab import GitLabError, literal_quick_actions, public_issue_repository
from .events import PANEL_FOLLOWUP_MARKER
from .mentions import strip_quoted_blocks
from .publication import Publication, PublicationRefused, _api, _git_commit
from .task_routing import RouteError
from .workspace import MergeRequestBaseline, WorkspaceIdentity


BRANCH = r"[A-Za-z0-9][A-Za-z0-9._/-]*"
# An explicit creation instruction is shared by admission and destination selection.
# A determiner after "open" distinguishes the verb from "the open draft MR".
EN_MR = r"(?:MR|merge request)\b"
EN_CREATE = (r"\b(?:create (?:me )?(?:(?:a|an|new|another|separate|draft) +)*"
             r"|open (?:a|an|another) +(?:(?:new|separate|draft) +)*)" + EN_MR)
DRAFT_REQUEST = re.compile(
    r"(?:提(?:交|交一个|出)?|创建|新建|发起|新开|另开|(?<![\u3400-\u9fff])开|(?<=[请并再])开)(?:一个|个)?(?:新的?)?\s*(?:Draft\s*)?(?:MR\b|合并请求)|"
    + EN_CREATE + r"|\b(?:submit|raise) +(?:(?:a|an|new|another|separate|draft) +)*" + EN_MR, re.I | re.ASCII)
# Examples and unresolved decisions cannot authorize a write in a later clause.
HYPOTHETICAL = re.compile(r"假设|例如|举例|比如|是否|能否|如何|怎么|如果.{0,30}(?:同意|允许|确认|批准)|"
                          r"\b(?:examples?|whether|unless|how to|if .{0,30}(?:approved|permitted|confirmed))\b", re.I)
QUALIFIED = re.compile(r"不要|不用|无需|暂缓|先别|禁止|暂不|先不|勿|如果|"
                       r"\b(?:not|never|if|could you explain)\b|[?？]", re.I)
NEW_MR = re.compile(r"(?:创建|新建|新开|另开|另提|再提|重新提|发起)(?:一个|个)?(?:新的?)?\s*(?:Draft\s*)?(?:MR|合并请求)|"
                    r"(?:提|开)(?:一个|个)?新(?:的)?\s*(?:Draft\s*)?(?:MR|合并请求)|"
                    r"(?:另建|新建|单独建|另开|新开)(?:一个|个)?(?:新的?)?分支|"
                    r"(?:在|创建)(?:一个|个)?(?:新(?:的)?|单独的|独立的)分支|"
                    r"\b(?:another|separate|new|different|fresh)\s+branch\b|"
                    + EN_CREATE + r"|\b(?:submit|raise) (?:a )?(?:new|another|separate) (?:draft )?" + EN_MR,
                    re.I | re.ASCII)
BOUND_MR = r"(?:(?:原(?:有)?|现有|既有|已交付|这个|该)?\s*(?:Draft\s*)?(?:MR\b|合并请求)|![1-9]\d*)"
# An exclamation mark followed by digits is a GitLab MR reference. Preserve
# question marks on clauses so that asking about a publication never grants it.
CLAUSES = re.compile(r"[。；;，,\n]+|(?<=[?？！])|(?<=!)(?![0-9])")
REMOTE_VERB = (DRAFT_REQUEST.pattern + r"|推(?:送|到|至|往|(?=\s*[!！?？.]?\s*$))|发布|提交|更新\s*" + BOUND_MR + r"|"
               r"\b(?:push(?:ing|ed)?|publish(?:ing|ed)?|submit(?:ting|ted)?)\b")
REMOTE_WRITE = re.compile(REMOTE_VERB + r"|上游|远端|合并请求|!\d+|\b(?:upstream|remote|merge request|MR)\b", re.I | re.ASCII)
NEGATION = re.compile(r"暂缓|延后|暂且别|不要|不得|不必|不用|无需|禁止|勿|先别|暂不|先不|请别|不再|"
                      r"\b(?:without|avoid|skip|not|never|no|don['’]t)\b", re.I | re.ASCII)
# Locate short Chinese negations within the requested operation. 不同 and nouns
# ending in 别 (e.g. 识别) can describe the bug being fixed.
SHORT_NEGATION = re.compile(r"不(?!同(?!意))|(?<![识级分区类特个辨判差性告离临])别")
REMOTE_OPERATION = re.compile(REMOTE_VERB, re.I | re.ASCII)
LOCAL_ONLY = re.compile(r"(?:仅|只)(?:限于|在)?本地|"
                        r"\b(?:local(?:ly)?[ -]only|only (?:edit |work )?locally)\b", re.I)

# Remote continuation needs an instruction directed at the existing delivery.
# An incremental test request is the supported shorthand in its original thread.
DIRECTIVE = r"(?:^|[，,。.;；\n]|并(?:且)?|然后|完成后|\b(?:and|then)\b)\s*(?:@[\w.-]+[\s,:，：]*)?(?:请(?:你)?|please )?"
END_TARGET = r"(?=\s*(?:$|[，,。.;；!?！？\n]|并|然后|\band\b))"
UPDATE_BOUND = re.compile(DIRECTIVE + r"(?:(?:更新|续改|继续修改|推送到|追加到)\s*" + BOUND_MR + END_TARGET +
                          r"|(?:修复|修改)\s*![1-9]\d*\b|在(?:同一(?:个)?|原来|原有|既有|已交付)(?:修复)?分支"
                          r"[^。！？!?;；\n]{0,40}(?:补|改|修|实现|增加|添加|更新)|"
                          r"(?:update|edit|fix|push to) (?:the )?(?:same|existing|delivered|this|original) "
                          r"(?:draft )?(?:branch|MR|merge request)\b" + END_TARGET + r")", re.I | re.ASCII)
ADD_TEST = re.compile(r"^\s*(?:@[\w.-]+[\s,:，：]*)?(?:(?:请(?:你)?|再|继续|接着)\s*)*"
                      r"(?:(?:补(?:充)?|添加|增加)(?:(?!并|然后|同时)[^，。！？!?;；\n]){0,60}(?:测试|回归|用例)|"
                      r"(?:please )?(?:add|extend) (?:(?:a|an|one|some|the|new|another|unit|regression|boundary|"
                      r"integration|edge[- ]case) +)*(?:tests?|coverage)\b)", re.I | re.ASCII)


def forbids_publication(active):
    if LOCAL_ONLY.search(active) or HYPOTHETICAL.search(active):
        return True
    for clause in CLAUSES.split(active):
        negation = NEGATION.search(clause)
        if negation and REMOTE_WRITE.search(clause, negation.end()):
            return True
        for operation in re.split(r"(?<!合)并(?:且)?|然后|同时", clause):
            negation = SHORT_NEGATION.search(operation)
            if negation and REMOTE_OPERATION.search(operation[negation.end():]):
                return True
        if re.match(r"\s*(?:别|不(?:要|能|可|许|准|需|应|向|对|把|在))", clause) and REMOTE_WRITE.search(clause):
            return True
    return False


def active_request(body):
    return re.sub(r'`[^`\n]*`|“[^”]*”|「[^」]*」|"[^"\n]*"|<!--.*?-->', ' ',
                  strip_quoted_blocks(body), flags=re.S)


def explicit_draft(body):
    active = active_request(body)
    if forbids_publication(active):
        return False
    return any(DRAFT_REQUEST.search(sentence) and not QUALIFIED.search(sentence)
               for sentence in CLAUSES.split(active))


def draft_allowed(development):
    # Older in-flight Issue tasks recorded the publication grant as an action.
    return development.get("allow_draft", development.get("action") == "issue_draft") is True


def resolve_source(client, task, project, context, deadline, *, binding=None):
    pid, iid = task["project_id"], task["noteable_iid"]
    if not client.project_member_has_role(pid, task["author_id"], deadline=deadline):
        return None
    info = client._issue_get(pid, "", dict, deadline)
    if info.get("id") != pid or info.get("path_with_namespace") != project["path"] or info.get(
            "repository_access_level") not in ("enabled", "private"):
        raise RouteError("无法确认此项目的仓库可读权限。")
    body = strip_quoted_blocks(task["body"])
    active = active_request(body)
    wants_draft = explicit_draft(body)
    continuing = bool(binding and not NEW_MR.search(active))
    default = info.get("default_branch")
    branches = set(re.findall(
        rf"(?:目标分支|基线分支|target branch|base branch)\s*(?:为|是|is\s+|[：:=])?\s*`?({BRANCH})"
        rf"|(?:向|基于|从)\s*`?({BRANCH})`?\s*分支", body, flags=re.I))
    branches = {name for pair in branches for name in pair if name}
    branches.update(re.findall(rf"(?:合入|合并到)\s*`?({BRANCH})", body, flags=re.I))
    branches.update(re.findall(rf"向\s*`?({BRANCH})`?\s*(?=(?:分支)?(?:提|创|发起)|$)", body, flags=re.I))
    branches.update(re.findall(rf"\b(?:targeting|(?:merge|MR|merge request)\s+into)\s+`?({BRANCH})", body, flags=re.I))
    branches = {name.rstrip(".") for name in branches if name.lower() not in ("the", "default")}
    target = next(iter(branches), binding["target_branch"] if continuing else default)
    if len(branches) > 1 or not target or target not in (default, *project.get("issue_target_branches", [])):
        raise RouteError("目标分支不明确或不在本项目准入范围，请指定默认分支或已获准的目标分支。")
    if re.search(r"[A-Za-z0-9_./-]+![1-9][0-9]*", body):
        raise RouteError("请使用本项目内的 MR 编号，跨项目引用不能用作本次基线。")
    numbers = {int(n) for n in re.findall(r"(?<![\w/])!([1-9][0-9]{0,14})\b", body, flags=re.ASCII)}
    related = {m["reference"] for m in context["related_merge_requests"]}
    use_related = bool(re.search(r"(?:上述|相关|关联|这个|那个|该)\s*MR|(?:that|related|linked)\s+MR", body, re.I))
    default_requested = "默认分支" in body or "default branch" in body.lower()
    if not numbers and use_related and not binding and not (branches or wants_draft and default_requested):
        if len(related) != 1 or context.get("related_merge_requests_may_be_truncated"):
            refs = "、".join(sorted(related)) if public_issue_repository(info) else ""
            raise RouteError("请指定作为基线的 MR 编号或上游分支。" + ("当前可引用 " + refs if refs else ""))
        numbers = {int(next(iter(related))[1:])}
    if len(numbers) > 1:
        raise RouteError("请指定一个作为本次开发基线的 MR。")
    # A named branch is always verified against the upstream project, even when
    # a related MR supplies the checkout. Remember its tip for publication.
    head = client._issue_get(pid, "/repository/branches/" + quote(target, safe=""), dict, deadline)
    if head.get("name") != target:
        raise RouteError("无法核实上游目标分支。")
    base = MergeRequestBaseline(project_id=pid, iid=iid, source_project_id=pid, source_branch=target,
                               head_sha=head["commit"]["id"], target_branch=target)
    delivery = {"allow_draft": wants_draft and not continuing, "target_branch": target, "target_sha": base.head_sha,
                "fork": project.get("issue_fork_project_id")}
    identity = WorkspaceIdentity(pid, "Issue", iid)
    if continuing:
        if (target != binding["target_branch"] or numbers and numbers != {binding["mr_iid"]}
                or binding["fork"] != project.get("issue_fork_project_id")):
            raise RouteError("本讨论既有 MR 的目标已变化，请明确发起新的委托。")
        mr = client._issue_get(pid, f"/merge_requests/{binding['mr_iid']}", dict, deadline)
        if not matches_mr(mr, binding, client.token_user_id()) or mr.get("sha") != binding["commit"]:
            raise RouteError("本讨论交付的 MR 已关闭、合并或分支发生变化，请确认新的开发目标。")
        numbers = {binding["mr_iid"]}
        # A follow-up can use the delivered branch as its baseline while keeping
        # a request for local-only edits entirely inside the private checkout.
        if (not forbids_publication(active) and not re.search(r"[?？]", active)
                and (ADD_TEST.search(active) or UPDATE_BOUND.search(active))):
            delivery["binding"] = binding
            delivery["allow_draft"] = True
    if numbers:
        number = next(iter(numbers))
        identity = WorkspaceIdentity(pid, "MergeRequest", number)
        base = client.baseline(identity, allow_forks=continuing or project.get("allow_forks", False), require_diff=True,
                               use_target_mr_ref=True, require_current_head=True, deadline=deadline)
        delivery["source_mr"] = number
        if base.source_project_id != pid and not continuing:
            foreign = client._issue_get(base.source_project_id, "", dict, deadline)
            if foreign.get("id") != base.source_project_id:
                raise RouteError("无法确认来源仓库。")
            public = foreign.get("visibility") == "public" and foreign.get("repository_access_level") == "enabled"
            if not public and not client.project_member_has_role(base.source_project_id, task["author_id"],
                                                                 minimum=20, deadline=deadline):
                raise RouteError("发起人缺少来源仓库的读取权限。")
            delivery["source_project"] = base.source_project_id
    return identity, base, delivery


def matches_mr(mr, receipt, bot):
    return (mr.get("source_project_id") == receipt["fork"] and mr.get("target_project_id") == receipt["project"]
            and mr.get("source_branch") == receipt["branch"] and mr.get("target_branch") == receipt["target_branch"]
            and mr.get("state") == "opened" and mr.get("author", {}).get("id") == bot
            and type(mr.get("iid")) is int and mr["iid"] > 0
            and receipt.get("mr_iid", mr["iid"]) == mr["iid"])


def delegation_ref(task):
    kind = "hub" if task.get("noteable_type") == "Hub" else "issue"
    return {kind: task["noteable_iid"]}


def delegation_branch(task):
    kind, iid = next(iter(delegation_ref(task).items()))
    return f"real-agent/{kind}-{iid}-note-{task['note_id']}"


def fork_destination(client, task, project, development, deadline, *, pending_sha=None):
    pid, iid = task["project_id"], task["noteable_iid"]
    fork = project.get("issue_fork_project_id")
    if type(fork) is not int or fork <= 0 or fork == pid or fork != development["fork"]:
        raise PublicationRefused("项目尚未配置机器人 fork。")
    if not client.project_member_has_role(pid, task["author_id"], deadline=deadline):
        raise PublicationRefused("发起人的项目开发权限已变化。")
    if task.get("noteable_type") != "Hub":
        issue = client._read_issue(pid, iid, deadline)
        if issue.get("confidential") is not False:
            raise PublicationRefused("无法保证机密 Issue 的内容只对原受众可见，已保留本地成果。")
        original = client._issue_get(pid, f"/issues/{iid}/discussions/" + quote(task["discussion_id"], safe=""), dict, deadline)
        if original.get("id") != task["discussion_id"] or not any(
            note.get("id") == task["note_id"] and note.get("author", {}).get("id") == task["author_id"]
            and PANEL_FOLLOWUP_MARKER.sub("", note.get("body") or "") == task["body"] and note.get("internal") is not True
            and note.get("noteable_type") == "Issue" and note.get("noteable_iid") == iid
            for note in original.get("notes", [])
        ):
            raise PublicationRefused("原讨论中的发布委托已变化。")
    upstream = client._issue_get(pid, "", dict, deadline)
    repository = client._issue_get(fork, "", dict, deadline)
    bot = client.token_user_id()
    if (upstream.get("id") != pid or upstream.get("path_with_namespace") != project["path"]
            or upstream.get("repository_access_level") not in ("private", "enabled")
            or upstream.get("issues_access_level") not in ("private", "enabled")
            or upstream.get("merge_requests_access_level") not in ("private", "enabled")
            or repository.get("id") != fork or repository.get("namespace", {}).get("kind") != "user"
            or repository.get("owner", {}).get("id") != bot or repository.get("forked_from_project", {}).get("id") != pid):
        raise PublicationRefused("未能确认上游项目和机器人名下的指定 fork。")
    branch = development["target_branch"]
    if branch != upstream.get("default_branch") and branch not in project.get("issue_target_branches", []):
        raise PublicationRefused("目标分支已不在项目当前的准入范围内。")
    world_readable = public_issue_repository(upstream)
    if source_project := development.get("source_project"):
        foreign = client._issue_get(source_project, "", dict, deadline)
        if (foreign.get("id") != source_project or foreign.get("visibility") != "public"
                or foreign.get("repository_access_level") != "enabled"):
            raise PublicationRefused("无法确认来源 fork 的源码适合目标 MR 的受众。")
    if not world_readable:
        if (upstream.get("visibility") != "private" and upstream["merge_requests_access_level"] != "private"
                or repository.get("visibility") != "private" or repository.get("shared_with_groups") != []):
            raise PublicationRefused("fork 或目标 MR 的可见范围与本讨论不兼容。")
        # A private personal fork can have additional direct or inherited readers.
        for page in range(1, 101):
            members = client._issue_get(fork, f"/members/all?per_page=100&page={page}", list, deadline)
            for member in members:
                user = member.get("id")
                if type(user) is not int or user != bot and not client.project_member_has_role(
                        pid, user, minimum=20, deadline=deadline):
                    raise PublicationRefused("无法确认 fork 读者均可查看上游源码和 Issue。")
            if len(members) < 100:
                break
        else:
            raise PublicationRefused("fork 的完整受众尚未确认。")
    # Resolve the exact trusted HTTPS remote using the MR fork ancestry verifier.
    def get(path):
        project_id = int(path.removeprefix("/projects/"))
        return client._issue_get(project_id, "", dict, deadline)
    _, remote = client._fork_source(get, fork, pid)
    if task.get("noteable_type") != "Hub" or not pending_sha:
        verify_target_sha(client, pid, development, deadline)
    binding = development.get("binding")
    if binding:
        current = client._issue_get(pid, f"/merge_requests/{binding['mr_iid']}", dict, deadline)
        if not matches_mr(current, binding, bot) or current.get("sha") not in {binding["commit"], pending_sha or binding["commit"]}:
            raise PublicationRefused("原 MR 或分支已有变化，已保留本地成果。")
    return {"project": pid, **delegation_ref(task), "fork": fork, "remote": remote, "target_branch": branch,
            "branch": binding["branch"] if binding else delegation_branch(task),
            "expected": binding["commit"] if binding else ""}, bot


def verify_target_sha(client, project, development, deadline):
    branch = development["target_branch"]
    verified = client._issue_get(project, "/repository/branches/" + quote(branch, safe=""), dict, deadline)
    if verified.get("name") != branch or verified.get("commit", {}).get("id") != development["target_sha"]:
        raise PublicationRefused("目标分支已前移，请基于新提交重新核对。")


def read_or_create_mr(client, receipt, bot, project_path, plan, deadline, *, before_create=None):
    pid, fork = receipt["project"], receipt["fork"]
    query = ("/merge_requests?scope=all&state=all&source_branch=" + quote(receipt["branch"], safe="")
             + "&target_branch=" + quote(receipt["target_branch"], safe="") + "&per_page=100")
    page = client._issue_get(pid, query, list, deadline)
    if len(page) >= 100:
        raise PublicationRefused("同名来源分支的 MR 清单可能不完整，请核对后重试。")
    candidates = [mr for mr in page if mr.get("source_project_id") == fork]
    if candidates:
        if len(candidates) != 1 or not matches_mr(candidates[0], receipt, bot):
            raise PublicationRefused("已有同源分支 MR 的状态或归属发生变化。")
        iid = candidates[0]["iid"]
    else:
        if "mr_iid" in receipt:
            raise PublicationRefused("未能回读原委托交付的 MR。")
        if before_create:
            before_create()
        linked_issue = receipt.get("issue", receipt.get("linked_issue"))
        ref = f"{project_path}#{linked_issue}" if linked_issue else None
        title = f"Resolve {ref}" if ref else "Real Hub change"
        created = _api(client, f"/projects/{fork}/merge_requests", {
            "source_branch": receipt["branch"], "target_project_id": pid, "target_branch": receipt["target_branch"],
            "title": "Draft: " + re.sub(r"^draft:\s*", "", plan.title or title, flags=re.I),
            "description": literal_quick_actions(plan.description) + (f"\n\nRefs {ref}." if ref else "")})
        if not matches_mr(created, receipt, bot) or created.get("draft") is not True:
            raise GitLabError("Draft MR 创建回执待确认。")
        iid = created["iid"]
    mr = client._issue_get(pid, f"/merge_requests/{iid}", dict, deadline)
    if not matches_mr(mr, receipt, bot) or (
            "mr_iid" not in receipt and mr.get("draft") is not True):
        raise PublicationRefused("MR 的状态或目标发生变化。")
    if mr.get("sha") != receipt["commit"]:
        raise GitLabError("MR 的提交尚未回读确认。")
    return {**receipt, "status": "published", "mr_iid": iid,
            "draft_mr": f"{client.base_url.rstrip('/')}/{project_path}/-/merge_requests/{iid}"}

def issue_intent(directory, task, development, baseline_iid):
    marker = directory / "PUBLICATION-REVIEW.json"
    if not marker.exists():
        return {}
    intent = json.loads(marker.read_text())
    binding = development.get("binding") or {}
    expected = {**delegation_ref(task), "project": task["project_id"], "fork": development["fork"],
                "note": task["note_id"], "mr": baseline_iid, "expected": binding.get("commit", ""),
                "branch": binding.get("branch", delegation_branch(task))}
    if (not isinstance(intent, dict) or any(intent.get(key) != value for key, value in expected.items())
            or not isinstance(intent.get("commit"), str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", intent["commit"])):
        raise PublicationRefused("本地发布回执与原委托不一致。")
    return {**expected, "commit": intent["commit"]}


def publish_development(client, source, directory, task, project, development, proposal, deadline):
    if not draft_allowed(development):
        raise PublicationRefused("本次评论未明确授权创建或更新 Draft MR，已保留本地成果。")
    intent = issue_intent(directory, task, development, source.mr.iid)
    dest, bot = fork_destination(client, task, project, development, deadline, pending_sha=intent.get("commit"))
    def check_target():
        verify_target_sha(client, task["project_id"], development, deadline)

    plan = Publication.parse(**proposal)
    receipt = {k: dest[k] for k in ("project", "fork", "target_branch", "branch", "expected", *delegation_ref(task))}
    if linked_issue := development.get("linked_issue"):
        receipt["linked_issue"] = linked_issue
    if binding := development.get("binding"):
        receipt["mr_iid"] = binding["mr_iid"]
    remote_branch = "/repository/branches/" + quote(dest["branch"], safe="")
    def branch_head():
        try:
            branch = client._issue_get(dest["fork"], remote_branch, dict, deadline)
        except GitLabError as exc:
            if exc.status == 404:
                return ""
            raise
        if branch.get("name") != dest["branch"]:
            raise PublicationRefused("未能核实 fork 分支。")
        return branch["commit"]["id"]

    current = branch_head()
    commit = intent.get("commit")
    if not intent or current != commit:
        if current != dest["expected"]:
            raise PublicationRefused("fork 的同名分支已有其他提交。")
        if intent and task.get("noteable_type") == "Hub":
            check_target()
        commit = _git_commit(source, directory, plan, dest["branch"], task["note_id"], destination=dest)
    if branch_head() != commit:
        raise GitLabError("fork 分支提交尚未回读确认。")
    receipt["commit"] = commit
    return read_or_create_mr(client, receipt, bot, project["path"], plan, deadline,
                             before_create=check_target if intent and task.get("noteable_type") == "Hub" else None)
