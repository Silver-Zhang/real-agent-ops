"""Entrypoint: ``python -m real_agent``.

Modes:

* default — run the HTTP listener and the serial worker in one process;
* ``--check`` — validate configuration and print the effective settings, then exit;
* ``--once`` — drain the current queue with the configured executor and exit
  (no HTTP listener). Useful for operators and for dry runs.
"""

from __future__ import annotations

from pathlib import Path
import argparse
import logging
from logging.handlers import WatchedFileHandler
import os
import signal
import sys
import threading
import time
from typing import Sequence

from .config import Config, ConfigError
from .executor import Executor, MockExecutor
from .gitlab import GitLabClient
from .httpd import AgentHTTPServer
from .ingress import Ingress
from .store import Store
from .worker import Worker
from .workspace import WorkspaceManager


def build_workspace_manager(config: Config, store: Store,
                            baseline_resolver=None) -> WorkspaceManager | None:
    """Workspaces are opt-in; an empty root keeps the Stage 3 behaviour.

    Enabled-but-unusable is worse than disabled, so this refuses to build a
    manager without a baseline source. Checking out a merge request needs its
    *source branch and reviewed head* from GitLab; guessing ``main`` would
    review the wrong code, and this build has no merge-request metadata client.
    """
    if not config.workspace_root:
        return None
    if not config.repo_cache_root:
        raise ConfigError(
            "RA_WORKSPACE_ROOT is set but RA_REPO_CACHE_ROOT is empty; both are required")
    if baseline_resolver is None:
        raise ConfigError(
            "workspace management needs a merge-request baseline (source branch + head "
            "SHA) and no baseline source is wired into this build; unset "
            "RA_WORKSPACE_ROOT or run a build that includes the GitLab MR metadata "
            "client (tracked for S4.3)")
    remote_url_for = None
    if config.git_remote_template:
        template = config.git_remote_template
        if "{project_path}" not in template:
            raise ConfigError(
                "RA_GIT_REMOTE_TEMPLATE must contain the {project_path} placeholder")

        def remote_url_for(project_path: str, _project_id: int) -> str:
            return template.replace("{project_path}", project_path)

    return WorkspaceManager(store, workspace_root=config.workspace_root,
                            repo_cache_root=config.repo_cache_root,
                            remote_url_for=remote_url_for)


def build_executor(config: Config, *, check_only=False) -> Executor:
    if config.executor_name == "worker":
        from .control_worker import build_worker_executor
        if config.workspace_root or config.repo_cache_root:
            raise ConfigError("Worker task manager owns Workspace roots")
        if check_only:
            return build_worker_executor(config, check_only=True)
        from .worker_host import start_worker_host
        return start_worker_host(config)
    if config.executor_name != "mock":
        raise ConfigError(
            f"executor {config.executor_name!r} is not available in this build; "
            "expected worker or mock"
        )
    return MockExecutor()


def _describe(config: Config) -> str:
    return "\n".join([
        f"listen            {config.listen_host}:{config.listen_port}",
        f"database          {config.db_path}",
        f"bot username      {config.bot_username}",
        f"bot user id       {config.bot_user_id}",
        f"allowed projects  {', '.join(config.allowed_projects) or '(none - every note is ignored)'}",
        f"explicit authors  {', '.join(str(i) for i in sorted(config.allowed_author_ids)) or '(none)'}",
        f"allowed sources   {', '.join(config.allowed_sources) or '(any)'}",
        f"gitlab            {config.gitlab_base_url}",
        f"token configured  {'yes' if config.gitlab_token else 'no'}",
        f"executor          {config.executor_name}",
        f"dry run           {config.dry_run}",
        f"max attempts      {config.max_attempts}",
        f"workspaces        {config.workspace_root or '(disabled)'}",
        f"repo cache        {config.repo_cache_root or '(disabled)'}",
        f"git remote tmpl   {config.git_remote_template or '(not set)'}",
    ])


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="real_agent", description=__doc__)
    parser.add_argument("--check", action="store_true",
                        help="validate configuration and exit")
    parser.add_argument("--once", action="store_true",
                        help="process queued tasks once, without the HTTP listener")
    args = parser.parse_args(argv)

    try:
        config = Config.from_env()
        executor = build_executor(config, check_only=args.check)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[WatchedFileHandler(os.environ["RA_SERVICE_LOG"])] if os.getenv("RA_SERVICE_LOG") else None,
    )

    if config.gitlab_base_url.startswith("http://"):
        logging.getLogger(__name__).warning(
            "RA_GITLAB_BASE_URL uses plain HTTP: the bot token and comment bodies "
            "travel in cleartext")

    if args.check:
        print(_describe(config))
        return 0

    store = Store(config.db_path)
    if hasattr(executor, "bind_task_store"):
        executor.bind_task_store(store)
    recovered = store.recover_inflight()
    if recovered["requeued"] or recovered["needs_review"]:
        logging.getLogger(__name__).warning(
            "start-up recovery: requeued=%s needs_review=%s",
            recovered["requeued"], recovered["needs_review"])

    try:
        workspace_manager = build_workspace_manager(config, store)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    if workspace_manager is not None and not config.git_remote_template:
        logging.getLogger(__name__).warning(
            "workspaces are enabled without RA_GIT_REMOTE_TEMPLATE: only projects "
            "whose bare mirror already exists can be opened")

    gitlab_api = GitLabClient(base_url=config.gitlab_base_url, token=config.gitlab_token, timeout=config.http_timeout)
    gitlab = None if config.dry_run else gitlab_api

    retention = executor.retention(store) if hasattr(executor, "retention") and not args.once else None

    dispatch_file = None
    reply_worker = None
    if config.executor_name == "worker":
        from .deployment import SETTINGS, SITE
        dispatch_file = Path(SETTINGS["CONFIG_DIR"]) / "dispatch-project"
        if SITE["gitlab"].get("mcp_enabled"):
            from .worker_reply import WorkerReply
            reply_worker = WorkerReply(SETTINGS["GITLAB_MCP_REPLY_SOCKET"], gitlab_api)

    def consumer(assigned_executor, *, reconcile):
        return Worker(store=store, executor=assigned_executor, gitlab=gitlab, reconcile=reconcile,
                      dispatch_file=dispatch_file, reply_worker=reply_worker,
                      poll_interval=config.poll_interval, max_attempts=config.max_attempts, dry_run=config.dry_run,
                      timeout_seconds=config.executor_timeout_seconds, workspace_manager=workspace_manager,
                      on_task_settled=retention.settled if retention else None, bot_username=config.bot_username)

    workers = [consumer(executor, reconcile=True)]

    if args.once:
        try:
            while workers[0].process_one():
                pass
        finally:
            if hasattr(executor, "close"):
                executor.close()
        return 0

    stop = threading.Event()
    if config.executor_name == "worker":
        workers.extend(consumer(executor.new_consumer(), reconcile=False)
                       for _ in range(executor.max_workers - 1))

    def _shutdown(signum, _frame):
        logging.getLogger(__name__).info("signal %s received, stopping", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    ingress = Ingress(config, store, mr_recheck=retention.notify if retention else None, gitlab=gitlab_api,
                      issue_recheck=(lambda pid, iid: retention.notify(pid, iid, "Issue")) if retention else None)
    manager = executor.manager if config.executor_name == "worker" and not config.dry_run else None
    server = AgentHTTPServer((config.listen_host, config.listen_port), ingress, store, config,
                             request_stop=manager.request_stop if manager else None,
                             request_pause=manager.request_pause if manager else None,
                             request_resume=manager.request_resume if manager else None,
                             request_retry=manager.request_retry if manager else None)
    maintenance = None
    if retention:
        maintenance = retention.serve()
    for worker in workers:
        worker.start()
    server.timeout = 0.5
    logging.getLogger(__name__).info("listening on %s:%s",
                                     config.listen_host, config.listen_port)
    try:
        while not stop.is_set():
            if config.executor_name == "worker" and not executor.is_alive():
                raise RuntimeError("Worker supervisor exited")
            server.handle_request()
    finally:
        server.server_close()
        stop.set()
        for worker in workers:
            worker.stop()
        if maintenance:
            maintenance()
        deadline = time.monotonic() + 30
        for worker in workers:
            worker.join(timeout=max(0, deadline - time.monotonic()))
        if hasattr(executor, "close") and not any(worker.is_alive() for worker in workers):
            executor.close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
