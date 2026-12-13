from __future__ import annotations

import os
import selectors
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from rag.config import HUB_ROOT


WORKER = r"""
import sys
from pathlib import Path
from unittest.mock import patch
from rag.config import HUB_ROOT, ProjectConfig
from rag.lite import build_index, check_project_secrets

project, mode, root_arg = sys.argv[1:]
root = Path(root_arg)
config = ProjectConfig(
    project, project, project, root, str(root), "standard", "mkdocs.yml",
    [{"path": "README.md", "type": "markdown"}], ["README.md"], [], [],
    HUB_ROOT / "configs/projects/example.yaml", {}, 1,
)

def pause(config, **kwargs):
    print("scan", flush=True)
    if not sys.stdin.readline():
        raise RuntimeError("parent closed stdin")
    return check_project_secrets(config, **kwargs)

try:
    if mode == "pause":
        with patch("rag.lite.check_project_secrets", side_effect=pause):
            build_index(config)
    else:
        with patch("rag.lite.INDEX_LOCK_TIMEOUT", 0, create=True):
            build_index(config)
except TimeoutError:
    print("busy", flush=True)
else:
    print("published", flush=True)
"""


class IndexProcessLockTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.docs = base / "docs"
        self.docs.mkdir()
        (self.docs / "README.md").write_text("# Handbook\n\nworker marker\n")
        self.storage = base / "storage"

    def worker(self, project, mode):
        proc = subprocess.Popen(
            [sys.executable, "-c", WORKER, project, mode, str(self.docs)],
            cwd=HUB_ROOT, env={**os.environ, "HUB_STORAGE_DIR": str(self.storage)},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(self.finish, proc)
        return proc

    @staticmethod
    def finish(proc):
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=5)

    def signal(self, proc):
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            self.assertTrue(selector.select(5), "worker did not signal")
        return proc.stdout.readline().strip()

    def attempt(self, project):
        proc = self.worker(project, "once")
        stdout, stderr = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0, stderr)
        return stdout.strip()

    def test_writer_holds_lock_before_scan_until_publish(self):
        lock_owner = self.worker("one", "pause")
        self.assertEqual(self.signal(lock_owner), "scan")
        self.assertEqual(self.attempt("one"), "busy")
        self.assertEqual(self.attempt("two"), "published")
        (self.docs / "README.md").write_text("# Handbook\n\nlatest marker\n")
        stdout, stderr = lock_owner.communicate("continue\n", timeout=5)
        self.assertEqual(lock_owner.returncode, 0, stderr)
        self.assertIn("published", stdout)
        self.assertIn("latest marker", (self.storage / "index/one.json").read_text())
        self.assertEqual(self.attempt("one"), "published")

    def test_lock_is_released_if_writer_is_killed(self):
        self.assertEqual(self.attempt("one"), "published")
        old_index = (self.storage / "index/one.json").read_bytes()
        owner = self.worker("one", "pause")
        self.assertEqual(self.signal(owner), "scan")
        owner.kill()
        owner.communicate(timeout=5)
        self.assertEqual((self.storage / "index/one.json").read_bytes(), old_index)
        self.assertEqual(self.attempt("one"), "published")
