"""Offline compatibility check using the actual RMC !1 loader and pinned HighFive."""
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest

from tests.gitsupport import git


PINS = Path(__file__).resolve().parents[2] / "runbooks/rmc-441-mr1-dependencies.json"


def export_tree(repo, commit, dest, *paths):
    dest.mkdir(parents=True, exist_ok=True)
    archive = subprocess.check_output(["git", "-C", repo, "archive", commit, *paths])
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(dest, filter="data")


class RMCHighFiveTests(unittest.TestCase):
    @unittest.skipUnless(all(os.getenv(k) for k in ("RA_TEST_RMC_REPO", "RA_TEST_OCI_ROOT", "RA_TEST_CMAKE312_BIN")),
                         "requires local RMC Git objects, rootless OCI fixture and CMake 3.12.4")
    def test_pinned_loader_compiles_with_uninitialized_read_only_gitlink(self):
        repo = Path(os.environ["RA_TEST_RMC_REPO"])
        store = Path(os.environ["RA_TEST_OCI_ROOT"])
        cmake = Path(os.environ["RA_TEST_CMAKE312_BIN"]).parent
        pins = json.loads(PINS.read_text())
        highfive = "dependencies/HighFive"
        nested = "deps/git-cmake-format"
        hf = git("rev-parse", pins["baseline"] + ":" + highfive, cwd=repo).stdout.strip()
        fmt = git("rev-parse", hf + ":" + nested, cwd=repo / highfive).stdout.strip()
        self.assertEqual(hf, pins["submodules"][highfive]["commit"])
        self.assertEqual(fmt, pins["submodules"][highfive + "/" + nested]["commit"])
        with tempfile.TemporaryDirectory() as tmp:
            src, build = Path(tmp, "src"), Path(tmp, "build")
            build.mkdir()
            export_tree(repo, pins["baseline"], src, ".gitmodules", "cmake/LoadPackage")
            export_tree(repo / highfive, hf, src / highfive)
            export_tree(repo / highfive / nested, fmt, src / highfive / nested)
            git("init", "-q", cwd=src)
            git("add", ".gitmodules", cwd=src)
            git("update-index", "--add", "--cacheinfo", f"160000,{hf},{highfive}", cwd=src)
            git("commit", "-qm", "pinned HighFive fixture", cwd=src)
            # RMC consumes the include paths and libraries from the imported target.
            (src / "CMakeLists.txt").write_text("""\
cmake_minimum_required(VERSION 3.10)
project(review C CXX)
find_package(Git REQUIRED)
set(loadmodules ON)
include(cmake/LoadPackage/load_package.cmake)
load_package(HighFive REQUIRED)
get_target_property(includes HighFive_find_target INTERFACE_INCLUDE_DIRECTORIES)
get_target_property(libs HighFive_find_target INTERFACE_LINK_LIBRARIES)
add_executable(h5probe probe.cpp)
target_include_directories(h5probe PRIVATE ${includes})
target_link_libraries(h5probe PRIVATE ${libs})
""")
            (src / "probe.cpp").write_text('#include <highfive/H5File.hpp>\n'
                                          'int main() { HighFive::File f("review.h5", HighFive::File::Overwrite); }\n')
            result = subprocess.run([
                "podman", "--root", store / "store", "--runroot", store / "run", "run", "--rm", "--pull=never",
                "--network=none", "--read-only", "--cap-drop=ALL", "--cpus=1", "--memory=512m", "--pids-limit=64",
                "-v", "/usr:/usr:ro", "-v", f"{cmake}:/cmake:ro", "-v", f"{src}:/workspace:ro",
                "-v", f"{build}:/build:rw", "-w", "/build", "-e", "HOME=/tmp", "-e", "LC_ALL=C",
                "-e", "CC=/usr/bin/gcc", "-e", "CXX=/usr/bin/g++", "ra-worker-synthetic:local", "/bin/sh", "-ec",
                """git config --global --add safe.directory /workspace
git -C /workspace submodule status -- dependencies/HighFive
git -C /workspace submodule sync
/cmake/bin/cmake --version
/cmake/bin/cmake /workspace
/cmake/bin/cmake --build . --target h5probe -- -j1
./h5probe""",
            ], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn("cmake version 3.12.4\n", result.stdout)
            self.assertIn(f"-{hf} {highfive}\n", result.stdout)
            self.assertRegex(result.stdout, r"git submodule update --init for HighFive failed with\s+128\b")
            self.assertIn("Read-only file system", result.stdout)
            with (build / "review.h5").open("rb") as created:
                self.assertEqual(created.read(8), b"\x89HDF\r\n\x1a\n")
