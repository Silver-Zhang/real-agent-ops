"""Trusted Worker supervisor. Shares the service cgroup, never the model's namespace."""
from dataclasses import replace
from multiprocessing import get_context
from multiprocessing.managers import BaseManager
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .control_worker import ControlWorkerExecutor, build_worker_executor, read_settings
from .deployment import SITE
from .gitlab import GitLabClient
from .retention import serve
from .store import Store


class WorkerHost:
    def __init__(self, config):
        self.store = Store(config.db_path)
        local = build_worker_executor(config, task_store=self.store)
        self.tasks = local.manager
        if self.tasks.client.call("health") != {"release": self.tasks.agent_commit}:
            self.tasks.close()
            raise RuntimeError("Runtime is not serving this Worker release")
        self.retention = local.retention(self.store)
        self.stop_retention = None

    def execute(self, request):
        return self.tasks.execute(request)

    def task_budget(self, project):
        return self.tasks.task_budget(project)

    def hub_publication_baseline(self, note_id):
        return self.tasks.hub_publication_baseline(note_id)

    def fence(self, note_id):
        return self.tasks.fence(note_id)

    def request_stop(self, project_id, iid, note_id, actor_id, *, noteable_type="MergeRequest"):
        return self.tasks.request_stop(project_id, iid, note_id, actor_id, noteable_type=noteable_type)

    def request_pause(self, project_id, iid, note_id, actor_id, *, noteable_type="MergeRequest"):
        return self.tasks.request_pause(project_id, iid, note_id, actor_id, noteable_type=noteable_type)

    def request_resume(self, project_id, iid, note_id, actor_id, *, noteable_type="MergeRequest"):
        return self.tasks.request_resume(project_id, iid, note_id, actor_id, noteable_type=noteable_type)

    def request_retry(self, project_id, iid, note_id, actor_id, expected_attempt, *, noteable_type="MergeRequest"):
        return self.tasks.request_retry(project_id, iid, note_id, actor_id, expected_attempt, noteable_type=noteable_type)

    def notify(self, project, iid, kind="MergeRequest"):
        self.retention.notify(project, iid, kind)

    def start_retention(self):
        self.stop_retention = serve(self.retention)

    def close(self):
        if self.stop_retention:
            self.stop_retention()
        self.tasks.close()


class Supervisor(BaseManager):
    pass


Supervisor.register("worker", WorkerHost, exposed=("execute", "fence", "request_stop", "request_pause",
                                                   "request_resume", "request_retry", "task_budget", "notify",
                                                   "start_retention", "close", "hub_publication_baseline"))


class ControlClient(ControlWorkerExecutor):
    def __init__(self, config, process, host, socket_dir):
        client = GitLabClient(config.gitlab_base_url, config.gitlab_token, config.http_timeout)
        super().__init__(host, projects=config.worker_settings["projects"], gitlab=client)
        self.process, self.socket_dir = process, socket_dir
        self.max_workers = SITE["resources"]["worker_policy"]["max_workers"]

    def is_alive(self):
        return self.process._process.is_alive()

    def bind_task_store(self, store):
        self.store = store

    def retention(self, store):
        return self

    def notify(self, project, iid, kind="MergeRequest"):
        self.manager.notify(project, iid, kind)

    def settled(self, task):
        if task.noteable_type == "Issue" or self.store.mr_cleanup_pending(task.workspace_key):
            self.notify(task.project_id, task.noteable_iid, task.noteable_type)

    def serve(self):
        self.manager.start_retention()
        # The host stops its watcher after all Control consumers have drained.
        return None

    def close(self):
        try:
            self.manager.close()
        finally:
            self.process.shutdown()
            self.socket_dir.cleanup()


def start_worker_host(config):
    # AF_UNIX in a private directory, fresh per-process authentication key.
    # Neither this directory nor the key is exposed to a Worker or a build.
    if config.worker_settings is None:
        config = replace(config, worker_settings=read_settings(config.worker_config))
    directory = TemporaryDirectory(prefix="ra-host-")
    process = Supervisor(address=str(Path(directory.name) / "worker.sock"), authkey=os.urandom(32),
                         ctx=get_context("spawn"))
    process.start()
    try:
        return ControlClient(config, process, process.worker(config), directory)
    except BaseException:
        process.shutdown()
        directory.cleanup()
        raise
