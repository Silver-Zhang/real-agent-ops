"""Generate a disposable site using the same schema and policies as the deployment."""
import json
from pathlib import Path
import sys
import tomllib


def write_profile(path, profile):
    # Fixtures use TOML's inline tables to avoid another dependency.
    def literal(value):
        if isinstance(value, dict):
            return "{" + ", ".join(f"{json.dumps(k)} = {literal(v)}" for k, v in value.items()) + "}"
        if isinstance(value, list):
            return "[" + ", ".join(literal(item) for item in value) + "]"
        return json.dumps(value)

    path.write_text("".join(f"{key} = {literal(value)}\n" for key, value in profile.items()))


def fixture_site():
    template = Path(__file__).resolve().parents[2] / "deployment.toml"
    with template.open("rb") as source:
        site = tomllib.load(source)
    site["control"].update(allowed_author_ids=[99], allowed_projects=[], dry_run=False)
    gitlab_url = "https://gitlab.fixture.test"
    site["agent"]["backend"] = "opencode"
    site["agent"]["opencode"].update(endpoint=gitlab_url, model="fixture")
    site.update(hostname="agent-sandbox", control_url="http://127.0.0.1:18081", listen_host="127.0.0.1")
    site["gitlab"].update(url=gitlab_url, proxy_ip="127.0.0.2",
                          allowed_sources=["127.0.0.1/32"], bot_username="real-agent", bot_user_id=111)
    site["compute"].update(image="registry.fixture.test/build/ci@sha256:" + "a" * 64,
                           allowed_images=[])
    for index, role in enumerate(("control", "worker", "runtime"), 1):
        site["accounts"][role].update(user=f"fixture-{role}", group=f"fixture-{role}-group",
                                      uid=2400 + index, gid=2500 + index)
    site["accounts"]["rpc"].update(group="fixture-rpc", gid=2510)
    site["accounts"]["workspace"].update(group="fixture-workspace", gid=2511)
    paths = site["paths"]
    for role in ("control", "worker", "runtime", "release"):
        paths[role + "_home"] = "/srv/ra-fixture/" + role
    paths.update(runtime_run="/run/fixture-runtime", launcher_socket="/run/fixture-launch.sock",
                 gitlab_socket="/run/fixture-gitlab/socket", gitlab_header="/etc/fixture-ci/header",
                 legacy_control_home="/srv/ra-fixture/legacy")
    paths.pop("docker_socket", None)
    return site


if __name__ == "__main__":
    profile = fixture_site()
    profile["resources"]["worker_policy"]["max_workers"] = 2
    # The first release in the upgrade rehearsal uses the old strict schema.
    profile["agent"]["opencode"].pop("credential", None)
    profile["resources"]["worker_policy"]["provider_max_calls"] = 0
    write_profile(Path(sys.argv[1]), profile)
