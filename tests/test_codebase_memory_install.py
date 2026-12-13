from __future__ import annotations

import hashlib
import io
import runpy
import shutil
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/codebase-memory-install"


class CodebaseMemoryInstallTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.archive = base / "fixture.tar.gz"
        self.dest = base / "installed" / "codebase-memory-mcp"
        self.dest.parent.mkdir()
        self.dest.write_bytes(b"previous")
        self.module = runpy.run_path(str(SCRIPT))
        self.install = self.module["install"]

    def fixture(self):
        with tarfile.open(self.archive, "w:gz") as tar:
            for name, value in [("codebase-memory-mcp", b"fixture binary"), ("install.sh", b"never execute")]:
                member = tarfile.TarInfo(name)
                member.size = len(value)
                tar.addfile(member, io.BytesIO(value))
        return hashlib.sha256(self.archive.read_bytes()).hexdigest()

    def mocked_release(self, digest, fetch=None):
        return patch.dict(self.install.__globals__, {
            "ASSETS": {("Darwin", "arm64"): ("darwin-arm64", digest)},
            "download": fetch or (lambda url, target: shutil.copyfile(self.archive, target)),
        })

    def test_hash_mismatch_leaves_existing_binary(self):
        self.fixture()
        with self.mocked_release("0" * 64), self.assertRaisesRegex(ValueError, "SHA-256"):
            self.install(self.dest, "Darwin", "arm64")
        self.assertEqual(self.dest.read_bytes(), b"previous")
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])

    def test_failed_download_leaves_existing_binary(self):
        def fail(url, target):
            target.write_bytes(b"incomplete")
            raise OSError("download interrupted")
        with self.mocked_release("0" * 64, fail), self.assertRaises(OSError):
            self.install(self.dest, "Darwin", "arm64")
        self.assertEqual(self.dest.read_bytes(), b"previous")

    def test_unsupported_platform_does_not_download(self):
        def fail(*args):
            self.fail("unexpected download")
        with self.mocked_release("", fail), self.assertRaisesRegex(ValueError, "Unsupported"):
            self.install(self.dest, "Unsupported", "arm64")
        self.assertEqual(self.dest.read_bytes(), b"previous")

    def test_verified_binary_is_only_file_installed_and_repeat_is_noop(self):
        with self.mocked_release(self.fixture()):
            self.assertEqual(self.install(self.dest, "Darwin", "arm64"), "installed")
            stat = self.dest.stat()
            self.assertEqual(self.install(self.dest, "Darwin", "arm64"), "already installed")
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])
        self.assertEqual(self.dest.read_bytes(), b"fixture binary")
        self.assertEqual(self.dest.stat().st_ino, stat.st_ino)
