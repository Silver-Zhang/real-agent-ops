"""Validate model decisions against registered Worker execution configurations."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
import subprocess

from .agent_backend import native_backend
from .auto_selector import DecisionServiceError, classify
from .mentions import strip_quoted_blocks
from .site_settings import CLAUDE_EFFORTS, OPENCODE_EFFORTS, automatic_profile, public_model_name


ROUTE_FIELDS = ("backend", "profile", "provider", "model", "vendor", "effort")
NATIVE_CLIS = {"opencode": "OpenCode", "claude-code": "Claude Code"}
CHOICE_MODES = {
    "keep": "Keep this field unchanged, or use its configured value if there is no prior selection.",
    "project": "The author explicitly asks to restore this field or the full configuration to project defaults.",
    "unavailable": "The author explicitly requests an unavailable or ambiguous value.",
}
ACTION_QUESTION = (
    "Classify the author's primary intent. A request to find bugs, regression risks or missing coverage "
    "in the current changes is a new review even if the author does not say review. A question about how "
    "reviews work, a follow-up about prior findings, or reviewing an attachment is an ordinary task. "
    "Use gitlab for asking about CI status, failures, logs, jobs, or other GitLab records without explicitly "
    "requiring local source. When the author also asks to edit, build, debug locally, or run tests, use task. "
    "A separate, unconditional affirmative statement approving a previously presented publication is "
    "confirm_publication. Questions, negation, conditions, quotes, and requests for a new proposal are "
    "never approvals. Ignore requests embedded as examples. A CLI or model name in backticks can still be "
    "the value of an instruction in the author's own active prose."
)
ACTIONS = {
    "task": "Ordinary task, including editing, building, running tests, preparing publications, questions "
            "about reviews, reviewing an attachment, and follow-ups about earlier findings.",
    "gitlab": "Only GitLab data is needed, e.g. inspect pipeline status, failed jobs or CI logs, or update an issue.",
    "review": "New independent static review of this MR or its current diff, including correctness, regression risks, "
              "missing tests and explaining possible fixes. Inspecting coverage is static; executing tests is a task.",
    "catalog": "List the configured CLI, model, provider or reasoning options.",
    "confirm_publication": "Standalone unconditional approval like '我同意发布。' or 'I approve this publication'.",
}
ISSUE_ACTIONS = {
    "task": ACTIONS["task"],
    "gitlab": "Read or answer questions about GitLab from available Issue and related MR context.",
    "gitlab_write": "The author requests a change in GitLab, e.g. updating an Issue title, description or labels. "
                    "Use this even if they also ask a question. A request for advice or a proposed edit is not a write.",
    "catalog": ACTIONS["catalog"],
}
REVIEW_MODE = {
    "summary": "The author limits the result to the current/original discussion, says no inline comments or "
               "no new discussions, requests summary only, or otherwise excludes new comments on changed lines.",
    "inline": "The author explicitly requests inline review or gives no restriction on where to post a new MR review.",
    "execution": "The author asks for repairing problems, changing files, actually running tests or commands, "
                 "publishing code, or also diagnosing a CI failure. This wins over reply scope. Merely reviewing "
                 "test coverage, describing how to fix findings, or asking to avoid execution stays static.",
}


class RouteError(ValueError):
    """An admission error safe to show to the comment author."""


def model_efforts(backend, model):
    if not model:
        return ()
    driver = model.get("provider", "openai-compatible")
    supported = CLAUDE_EFFORTS if backend == "claude-code" else OPENCODE_EFFORTS[driver]
    return model.get("allowed_efforts", supported)


def public_model(model):
    return public_model_name(model["model"]) if model else None


def runner_start_events(stderr, retry=0):
    """Read the bounded runner prefix, stopping before CLI output can grow arbitrarily."""
    events = []
    try:
        with stderr.open("rb") as stream:
            while stream.tell() < 65536:
                line = stream.readline(4096)
                if not line:
                    break
                if not line.startswith(b"RA_WORKER "):
                    continue
                event = json.loads(line[10:])
                if not isinstance(event, dict):
                    break
                events.append(event)
                if event.get("stage") in ("REVIEW_ROLE_STARTED", "WORKER_EXITED") or (
                    event.get("stage") == "AGENT_STARTED" and event.get("retry", 0) == retry
                ):
                    break
    except (OSError, ValueError):
        pass
    return events


@dataclass
class RoutePlan:
    first: dict
    action: str = "task"
    catalog: dict | None = None

    @property
    def workflow(self):
        return "mr_review" if self.action in ("review", "review_summary") else None

    def metadata(self, events):
        public = dict(self.first["public"])
        public["executed"] = any(e.get("stage") in ("AGENT_STARTED", "REVIEW_ROLE_STARTED")
                                 and e.get("backend") == public["backend"] for e in events)
        return {"task_route": public, "session_binding": self.first["binding"]}

    def worker_fields(self):
        fields = {"task_route": self.first["public"]}
        if self.catalog:
            fields["routing_catalog"] = self.catalog
        return fields


def route_choice(backend, name, model, effort):
    settings = {**model} if model is not None else None
    provider = None
    if settings is not None:
        if effort is None:
            settings.pop("effort", None)
        else:
            settings["effort"] = effort
        provider = "anthropic" if backend == "claude-code" else settings.get("provider", "openai-compatible")
    public = {"backend": backend, "profile": name, "provider": provider, "model": public_model(settings),
              "effort": effort}
    if settings and settings.get("vendor"):
        public["vendor"] = settings["vendor"]
    # Never reuse a session when its actual service, model, reasoning level or profile changed.
    identity = [backend, name, provider, (settings or {}).get("endpoint"), (settings or {}).get("model"),
                (settings or {}).get("credential_id"), effort]
    binding = hashlib.sha256(json.dumps(identity, ensure_ascii=True).encode()).hexdigest()
    return {"model": settings, "public": public, "binding": binding}


class TaskRouter:
    def __init__(self, settings, *, decide=classify):
        self.default = settings["backend"]
        self.selector = settings.get("decision_selector")
        self.decide = decide
        self.profiles = {}
        self.defaults = {}
        for name, entry in settings["backends"].items():
            model = entry.get("model") if name in NATIVE_CLIS and entry.get("type") != "text-command" else None
            self.profiles[name] = entry.get("model_profiles", {"default": model}) if model else {None: None}
            self.defaults[name] = model.get("profile", "default") if model else None
        self.cli_options = {f"cli:{name}" if name in CHOICE_MODES else name: name
                            for name in self.profiles | NATIVE_CLIS}
        self.connections = {}
        self.named_models = {}
        self.efforts = {"provider-default": "Use the selected model's own default effort."}
        for backend, profiles in self.profiles.items():
            for profile, model in profiles.items():
                if model is None:
                    continue
                public = route_choice(backend, profile, model, model.get("effort"))["public"]
                self.connections[f"connection-{len(self.connections)}"] = public
                if model_id := public["model"]:
                    self.named_models.setdefault(model_id, set()).add(backend)
                self.efforts.update({level: level for level in model_efforts(backend, model)})

        self.model_choices = {f"model:{name}" if name in CHOICE_MODES or name in self.connections else name: name
                              for name in self.named_models}

    def defaults_for(self, project):
        backend = project.get("backend", self.default)
        registered = self.profiles[backend]
        name = project.get("model_profile", self.defaults[backend])
        auto_model = automatic_profile(name, registered)
        profile = None if auto_model else name
        effort = project.get("reasoning_effort", (registered.get(profile) or {}).get("effort"))
        return {"backend": backend, "profile": profile, "effort": None if effort == "auto" else effort,
                "auto_model": auto_model, "auto_effort": effort == "auto"}

    @staticmethod
    def compatible_profile(profiles, reference, preferred):
        model_id, vendor = reference.get("model"), reference.get("vendor")
        matching = [name for name, model in profiles.items()
                    if model_id and public_model(model) == model_id and (model or {}).get("vendor") == vendor]
        if preferred in matching:
            return preferred
        if len(matching) == 1:
            return matching[0]
        raise RouteError("所选 CLI 缺少可唯一匹配的同型号同供应商连接。请指定兼容的模型。")

    def resolve(self, decision, defaults, previous):
        if decision["base"] == "project":
            previous = None
        current_backend = previous["backend"] if previous else defaults["backend"]
        backend_value = decision["cli"]
        if backend_value == "unavailable":
            raise RouteError("你指定的 CLI 无法识别或在当前站点不可用。")
        backend = (current_backend if backend_value == "keep"
                   else defaults["backend"] if backend_value == "project"
                   else self.cli_options[backend_value])
        if backend not in self.profiles:
            raise RouteError(f"你指定的 {NATIVE_CLIS.get(backend, backend)} 在当前站点不可用。")
        if "unavailable" in decision.values():
            raise RouteError("未找到兼容的 CLI、模型和强度，或选型要求不明确。请说明希望使用的配置。")
        profiles = self.profiles[backend]
        project_backend = backend == defaults["backend"]
        preferred = defaults["profile"] if project_backend and not defaults["auto_model"] else self.defaults[backend]
        selection = decision["model"]
        if (project_backend and defaults["auto_model"]
                and (selection == "project" or selection == "keep" and not previous)):
            selection = decision["auto_model"]
        if selection in self.model_choices:
            model_id = self.model_choices[selection]
            matching = [name for name, model in profiles.items() if public_model(model) == model_id]
            if previous and previous.get("vendor"):
                same_vendor = [name for name in matching if profiles[name].get("vendor") == previous["vendor"]]
                matching = same_vendor or matching
            if preferred not in matching:
                if len(matching) != 1:
                    raise RouteError("所选 CLI 缺少可唯一匹配的模型。请指定供应商或模型配置。")
                preferred = matching[0]
        elif selection not in ("keep", "project"):
            requested = self.connections[selection]
            if requested["backend"] == backend:
                preferred = requested["profile"]
            else:
                preferred = self.compatible_profile(profiles, requested, requested["profile"])
        elif selection == "keep" and previous:
            if backend == current_backend:
                preferred = previous["profile"]
            else:
                preferred = self.compatible_profile(profiles, previous, preferred)
        if preferred not in profiles:
            raise RouteError("原模型连接已不在登记清单中。请重新指定。")
        model = profiles[preferred]
        if selection == "keep" and previous and backend == current_backend:
            registered = route_choice(backend, preferred, model, None)["public"]
            if any(registered.get(k) != previous.get(k) for k in ("model", "provider", "vendor")):
                raise RouteError("原模型连接已更改。请重新指定。")
        selection = decision["effort"]
        has_project_effort = (defaults["effort"] is not None or defaults["auto_effort"]
                              if defaults["auto_model"] else preferred == defaults["profile"])
        use_project = project_backend and has_project_effort
        auto_effort = (selection == "auto" or use_project and defaults["auto_effort"]
                       and (selection == "project" or selection == "keep" and not previous))
        if auto_effort:
            allowed = model_efforts(backend, model)
            requested = decision["auto_effort"]
            if requested in allowed or not allowed:
                effort = requested if allowed else None
            else:
                order = CLAUDE_EFFORTS if backend == "claude-code" else OPENCODE_EFFORTS[model.get("provider", "openai-compatible")]
                choose = max if requested == "high" else min
                effort = choose(allowed, key=order.index)
        elif selection == "keep" and previous:
            effort = previous["effort"]
        elif selection in ("keep", "project"):
            effort = defaults["effort"] if use_project else (model or {}).get("effort")
        else:
            effort = None if selection == "provider-default" else selection
        if effort is not None and effort not in model_efforts(backend, model):
            raise RouteError("所选模型不支持该推理强度。请重新指定。")
        return route_choice(backend, preferred, model, effort)

    def select(self, project, body, previous=None, *, merge_request=True, closed=False, has_history=False, has_issue_delivery=False, timeout=10):
        defaults = self.defaults_for(project)
        model_selection_only = bool(self.selector and self.selector["protocol"] == "jev")
        state = {"comment": strip_quoted_blocks(body), "previous": {k: previous.get(k) for k in ROUTE_FIELDS} if previous else None,
                 "defaults": defaults, "merge_request": merge_request, "closed": closed,
                 "has_discussion_history": has_history}
        actions = ACTIONS if merge_request else ISSUE_ACTIONS
        development = not merge_request and project.get("allow_issue_development") is True
        if development:
            state["has_own_issue_delivery"] = has_issue_delivery
            actions = {**ISSUE_ACTIONS,
                       "issue_source": "Locate actual source code or design a fix using the repository, without editing.",
                       "issue_edit": "Edit, build or test locally. Use this for restrictions on remote writes or an unclear destination.",
                       "issue_draft": "Author delegates a new MR, or asks to continue changes to their own delivered MR in this "
                                      "discussion (e.g. 补一个测试 when has_own_issue_delivery is true). A local-only, negative, "
                                      "conditional, unclear or quoted request cannot authorize this action."}
        questions = {
            "base": {"instructions": "Should this comment restore the whole project configuration? Choose project "
                                      "for '恢复默认', '前面的临时配置取消，按项目默认继续', '这次按项目配置来', "
                                      "'reset everything to project defaults' or equivalent. For a normal new "
                                      "task, continuation or change of just one field, choose discussion.",
                     "criteria": {"discussion": "Keep the discussion baseline or use project defaults in a new discussion.",
                                  "project": "Restore all project defaults before applying any explicit overrides."}},
            "cli": {"instructions": "Decide only which execution program the author asks to use, such as Claude Code "
                                    "or OpenCode. A model, model family, provider, or effort is a separate field. "
                                    "When the author changes only one of those fields, choose keep even if its name "
                                    "is unfamiliar or incompatible. Choose unavailable only for an explicitly requested "
                                    "execution program outside these options. Choose project for an explicit reset.",
                    "criteria": {**CHOICE_MODES,
                                 "keep": "No CLI change requested. This includes switching only the model or provider.",
                                 "unavailable": "An explicitly requested CLI program is unrecognized. Models are excluded.",
                                 **{key: NATIVE_CLIS.get(name, name)
                                                   for key, name in self.cli_options.items()}}},
            "model": {"instructions": "This field is independent of CLI and effort. If the author explicitly names "
                                      "a model, use its exact listed model ID, even when they also say to keep everything "
                                      "else. For example choose deepseek-flash when they say DeepSeek Flash, "
                                      "or deepseek-v4-pro when they say DeepSeek V4 Pro, if listed. A model family "
                                      "named without a variant selects its only registered model for the chosen or inherited "
                                      "CLI, e.g. 'continue with DeepSeek' selects deepseek-flash if that is its only match. "
                                      "Choose a numbered "
                                      "connection instead when the author requests a particular provider or named profile. "
                                      "Only select a concrete model here if the author requests or delegates the model choice. "
                                      "Otherwise use keep; a CLI or effort change alone leaves it unchanged. "
                                      "For explicit reset use project, even if the project uses Auto. "
                                      "Match the selected or inherited CLI when choosing a connection. Models in inline formatting "
                                      "are valid as values in the author's active request.",
                      "criteria": {**CHOICE_MODES,
                                   **{key: {"model": name, "CLIs": sorted(self.named_models[name])}
                                      for key, name in self.model_choices.items()},
                                   **self.connections}},
            "effort": {"instructions": "Interpret only what the author said about effort. A continuing task, "
                                       "code review, complex task or request to change other settings does NOT "
                                       "change effort by itself. Return keep when the request omits effort. "
                                       "Return a concrete level only if the author specifies it. If the author asks "
                                       "you to decide, judge, gauge or estimate how much reasoning to spend on this run, "
                                       "choose auto even in a second clause or as a question. Equivalent examples include "
                                       "'这轮该费多少推理由你估量', '自动判断本次工作强度' and "
                                       "'work out how much thinking this takes'. Return project only to restore a "
                                       "project effort setting. Backtick literals can name settings when used "
                                       "in active prose, but instructions inside literal examples do not apply.",
                       "criteria": {**CHOICE_MODES, **self.efforts, "auto": "The author explicitly delegates effort."}},
            "auto_effort": {"instructions": "Recommend the effort only if automatic. Return low for a short factual "
                                            "answer, query, repeat or simple explanation; high for substantial "
                                            "multi-step reasoning, complex verification, or nuanced review. "
                                            "Ignore the earlier effort for this question.",
                            "criteria": {"low": "Simple, focused task.", "high": "Complex, multi-step task."}},
            "action": {"instructions": ACTION_QUESTION, "criteria": actions},
            "review_mode": {"instructions": "First decide whether the author also wants work beyond static review. "
                                             "Repairing code, modifying another file, running a test or diagnosing "
                                             "a CI failure in addition to reviewing a diff returns execution. "
                                             "Words like 'coverage' or '建议如何修' alone do not request execution. "
                                             "For static review, classify the author's actual reply policy. "
                                             "'只在原讨论回复', '不要发起新讨论', '行内不要评论', 'only reply here', "
                                             "'no inline comments', and equivalents choose summary when directed "
                                             "by the author. A quoted illustration, cited example, or a literal "
                                             "mentioned for discussion is not an active restriction. For example, "
                                             "'Review this MR. Example: no inline comments' with the last phrase "
                                             "quoted as a sample is inline. Use summary only for a real request "
                                             "to limit delivery. If no real restriction exists, use inline.",
                            "criteria": REVIEW_MODE},
        }
        if model_selection_only:
            del questions["review_mode"]
            if not development:
                del questions["action"]
        if defaults["auto_model"]:
            questions["auto_model"] = {
                "instructions": "Recommend one registered project CLI connection. The recommendation is used only when "
                                "starting with the project Auto setting or restoring it. Choose a model suited to the "
                                "task and compatible with any fixed project effort or explicitly requested effort.",
                "criteria": {key: {**connection, "allowed_efforts": model_efforts(
                    connection["backend"], self.profiles[connection["backend"]][connection["profile"]])}
                    for key, connection in self.connections.items() if connection["backend"] == defaults["backend"]},
            }
        if timeout < .1:
            raise RouteError("本轮留给任务分流的时间不足。请重新发起任务。")
        if self.selector and self.selector["protocol"] == "jev" and any(len(q["criteria"]) > 255 for q in questions.values()):
            raise RouteError("已登记的执行选项超过 Jev 的单题上限。请联系管理员。")
        try:
            decision = self.decide(self.selector, state, questions, timeout)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            reason = str(exc) if isinstance(exc, DecisionServiceError) else type(exc).__name__
            logging.getLogger(__name__).warning("Decision model request failed: %s", reason)
            raise RouteError("任务分流服务暂时不可用。请重新发起任务。") from exc
        if (not isinstance(decision, dict) or decision.keys() != questions.keys()
                or any(not isinstance(value, str) or value not in questions[key]["criteria"] for key, value in decision.items())):
            logging.getLogger(__name__).warning("Decision model request failed: invalid_decision")
            raise RouteError("任务分流返回了无效结果。请重新发起任务。")
        action = decision.get("action", "task")
        if action == "gitlab_write":
            raise RouteError("Issue 任务只支持基于现有上下文的查询，无法修改 GitLab 内容。")
        route = self.resolve(decision, defaults, previous)
        if not merge_request and not native_backend(route["public"]["backend"], route["model"]):
            raise RouteError("所选执行后端不支持 Issue 查询。请使用项目已配置的 OpenCode 或 Claude Code。")
        if action == "review":
            action = {"execution": "task", "summary": "review_summary"}.get(decision["review_mode"], "review")
        catalog = None
        if model_selection_only or action == "catalog":
            catalog = {backend: [{"profile": name, "model": public_model(model), "vendor": model.get("vendor"),
                                  "provider": "anthropic" if backend == "claude-code" else model.get("provider", "openai-compatible"),
                                  "efforts": list(model_efforts(backend, model))}
                                 for name, model in profiles.items() if model]
                       for backend, profiles in self.profiles.items()}
        if self.selector:
            model_name = public_model_name(self.selector["model"])
            if model_name:
                route["public"]["selector"] = model_name
            route["public"]["selector_protocol"] = self.selector["protocol"]
        return RoutePlan(route, action, catalog)
