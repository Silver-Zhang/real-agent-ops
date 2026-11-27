"""Give subprocesses the same disposable site as their parent test process."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .site_fixture import fixture_site, write_profile

_directory = TemporaryDirectory(prefix="agent-test-site-")
_profile = Path(_directory.name, "deployment.toml")
write_profile(_profile, fixture_site())
os.environ["RA_SITE_PROFILE"] = str(_profile)
