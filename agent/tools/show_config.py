#!/usr/bin/env python3
"""Print the active release's public settings and project registration as JSON."""
import argparse
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlsplit

RELEASE = Path(__file__).resolve().parents[1]
if __name__ == "__main__" and (RELEASE / "RELEASE_COMMIT").is_file():
    # Import the same account identities as the release whose process we inspect.
    os.environ["RA_SITE_PROFILE"] = str(RELEASE / "deployment.toml")
try:
    if __package__:
        from . import onboard_projects as control
    else:
        import onboard_projects as control
    from real_agent.control_worker import compute_overrides, verify_backend
    from real_agent.opencode import OPENCODE_SHA256, OPENCODE_VERSION
    from real_agent.site_settings import public_model_name, values
except (OSError, ValueError, TypeError, KeyError, RuntimeError):
    sys.exit("Cannot load release configuration.")


def origin(url):
    # Access keys may appear in the path as well as in userinfo or a signed query.
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.scheme not in ("http", "https", "ssh") or not re.fullmatch(r"[A-Za-z0-9.:-]+", host):
            return None
        if ":" in host:
            host = f"[{host}]"
        return f"{parts.scheme}://{host}" + (f":{parts.port}" if parts.port is not None else "")
    except (ValueError, TypeError):
        return None


def public_identifier(value):
    # GitLab project IDs/slugs, model IDs and adapter names have no URL attributes.
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", value):
        return value
    return None


def report(profile, site, config):
    layout = values(site, profile)  # Strict public TOML schema, including nested keys.
    site = deepcopy(site)
    agent = site["agent"]
    opencode = agent["opencode"]
    models = [opencode, *opencode.get("profiles", {}).values()]
    if "claude_code" in agent:
        claude = agent["claude_code"]
        models.extend((claude, *claude.get("profiles", {}).values()))
    for model in models:
        if "endpoint" in model:
            model["endpoint"] = origin(model["endpoint"])
        if "model" in model:
            model["model"] = public_model_name(model["model"])
        model.pop("credential", None)
    site["control"]["allowed_projects"] = [public_identifier(p) for p in site["control"]["allowed_projects"]]
    images = {site["compute"]["image"], *site["compute"].get("allowed_images", [])}
    compute_defaults = compute_overrides(site["resources"]["compute"])
    settings = config.worker_settings
    projects = {}
    for pid, item in settings["projects"].items():
        compute = item.get("compute", {})
        image = compute.get("image", site["compute"]["image"])
        backend = item.get("backend", settings["backend"])
        projects[pid] = {
            "path": public_identifier(item["path"]), "remote_origin": origin(item["remote"]),
            "enabled": pid in config.allowed_projects, "merge_requests": item.get("merge_requests"),
            "allow_forks": item.get("allow_forks", False),
            "allow_developer_members": item.get("allow_developer_members", False),
            "allow_issue_tasks": item.get("allow_issue_tasks", False),
            "allow_issue_development": item.get("allow_issue_development", False),
            "issue_fork_project_id": item.get("issue_fork_project_id"),
            "source_profile": item.get("source_profile", "default"),
            "backend": public_identifier(backend),
            "timeout_seconds": item.get("timeout_seconds", config.executor_timeout_seconds),
            "compute": {**compute_defaults, **compute_overrides(compute),
                        "image": image if image in images else None},
            "package_source_origins": [origin(url) for url in item.get("package_sources", [])],
            "submodule_origins": [{"source": origin(url), "mirror": origin(mirror)}
                                 for url, mirror in item.get("submodule_remotes", {}).items()],
        }
        if "reasoning_effort" in item:
            projects[pid]["reasoning_effort"] = public_identifier(item["reasoning_effort"])
        if backend == "claude-code" and "claude_code" in agent and (
                "model_profile" in item or agent["claude_code"].get("profiles")):
            selected = item.get("model_profile", agent["claude_code"].get("default_profile", "default"))
            projects[pid]["model_profile"] = public_identifier(selected)
        if backend == "opencode":
            selected = item.get("model_profile", opencode.get("default_profile", "default"))
            projects[pid]["model_profile"] = public_identifier(selected)

    backends = {}
    for name, entry in settings["backends"].items():
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", name):
            raise ValueError("invalid backend name")
        try:
            verify_backend(name, entry)  # Same immutable binary and digest checks as Control.
            installed = {"verified": True, "binary": entry["binary"]}
            if name == "opencode":
                installed.update(version=OPENCODE_VERSION, sha256=OPENCODE_SHA256)
            elif name == "claude-code" and entry.get("type") == "claude-code":
                lock = json.loads((RELEASE / "real_agent/claude.lock.json").read_text(encoding="utf-8"))
                installed.update(version=lock["version"], sha256=lock["binary_sha256"])
            else:
                installed["sha256"] = entry["sha256"]
        except (KeyError, TypeError, ValueError, OSError, control.ConfigError):
            installed = {"verified": False}
        backends[name] = installed

    gitlab = urlsplit(config.gitlab_base_url)
    return {
        "deployment": site, "profile": str(profile),
        "effective": {"gitlab_url": origin(config.gitlab_base_url), "gitlab_upstream": f"{gitlab.hostname}:{gitlab.port or 443}",
                      "docker_socket": layout["DOCKER_SOCKET"], "bot_user_id": config.bot_user_id,
                      "worker_config": config.worker_config, "task_root": config.task_root,
                      "allowed_author_ids": sorted(config.allowed_author_ids),
                      "enrollment_projects": [public_identifier(p) for p in config.enrollment_projects],
                      "allowed_projects": list(config.allowed_projects)},
        "projects": projects, "backends": backends,
    }


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    try:
        env = control.control_environment(release=RELEASE)
        profile = RELEASE / "deployment.toml"
        if env.get("RA_SITE_PROFILE") != str(profile) or env.get("RA_EXECUTOR") != "worker":
            raise ValueError("Control is not using this release snapshot")
        commit = (RELEASE / "RELEASE_COMMIT").read_text(encoding="ascii").strip()
        if commit != RELEASE.name or not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ValueError("active release directory and commit do not match")
        site = control.read_site(profile)
        output = report(profile, site, control.Config.from_env(env))
        output["release_commit"] = commit
        print(json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True))
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        # Parser errors can contain the rejected value, including a private URL.
        sys.exit(f"Cannot read active configuration ({type(exc).__name__}). Run as root from the active release and check its configuration.")


if __name__ == "__main__":
    main()
