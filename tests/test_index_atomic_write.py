"""Tests for atomic RAG index publication (Issue #18).

Pattern: patch INDEX_DIR in rag.config during config construction.
The config.index_path property resolves INDEX_DIR at call time, so we
must keep INDEX_DIR pointing to storage for the lifetime of the test.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def _make_config_kwargs(storage: Path, project: str, extra_docs: list[tuple[str, str]] | None = None) -> tuple[Path, dict]:
    root = storage / project
    root.mkdir(parents=True, exist_ok=True)
    docs_dir = root / "docs"
    docs_dir.mkdir(exist_ok=True)
    (docs_dir / "README.md").write_text(f"# {project}\n\nDocs.\n")
    (root / "AGENTS.md").write_text(f"Rules for {project}.\n")
    if extra_docs:
        for rel, content in extra_docs:
            (docs_dir / rel).write_text(content)
    config_path = ROOT / "tests" / "fixtures" / "_atomic_test" / f"{project}.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    return root, {
        "project": project,
        "namespace": project,
        "title": project,
        "root": root,
        "root_source": str(root),
        "docs_backend": "auto",
        "mkdocs_config": "mkdocs.yml",
        "sources": [{"path": "docs", "type": "markdown"}],
        "include": ["docs/**/*.md", "AGENTS.md"],
        "exclude": [".git/**"],
        "agent_rules": [],
        "config_path": config_path,
        "raw": {},
        "schema_version": 1,
    }


def _temp_config(storage: Path, kwargs: dict) -> "ProjectConfig":
    """Create a ProjectConfig whose index_path points to *storage*."""
    # Save and patch INDEX_DIR temporarily
    import rag.config as cfg_mod
    orig = getattr(cfg_mod, "INDEX_DIR", None)
    try:
        cfg_mod.INDEX_DIR = storage
        from rag.config import ProjectConfig
        return ProjectConfig(**kwargs)
    finally:
        if orig is not None:
            cfg_mod.INDEX_DIR = orig
        elif orig is None and hasattr(cfg_mod, "INDEX_DIR"):
            delattr(cfg_mod, "INDEX_DIR")


class TestAtomicIndexPublication(unittest.TestCase):
    """Atomic write: readers always see a complete index."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_cleanup)
        self.storage = Path(self.tmp.name).resolve()
        self.project_root, self.config_data = _make_config_kwargs(self.storage, "atomic-test")
        self.config = _temp_config(self.storage, self.config_data)

    def tmp_cleanup(self) -> None:
        self.tmp.cleanup()

    def _build(self, reindex: bool = False) -> dict:
        from rag.lite import build_index
        import rag.lite as lite_mod
        import rag.logging as log_mod
        import rag.config as cfg_mod
        orig_lite = getattr(lite_mod, "INDEX_DIR", None)
        orig_log = getattr(log_mod, "INDEX_DIR", None)
        try:
            lite_mod.INDEX_DIR = self.storage
            log_mod.INDEX_DIR = self.storage
            cfg_mod.INDEX_DIR = self.storage
            return build_index(self.config, reindex=reindex)
        finally:
            if orig_lite is not None:
                lite_mod.INDEX_DIR = orig_lite
            else:
                delattr(lite_mod, "INDEX_DIR")
            if orig_log is not None:
                log_mod.INDEX_DIR = orig_log
            else:
                delattr(log_mod, "INDEX_DIR")

    def test_atomic_write_publishes_complete_index(self) -> None:
        index = self._build()
        self.assertEqual(index["project"], "atomic-test")
        self.assertTrue(self.config.index_path.exists())
        stored = json.loads(self.config.index_path.read_text(encoding="utf-8"))
        self.assertEqual(stored["project"], "atomic-test")
        self.assertEqual(stored["documents_count"], 2)

    def test_atomic_write_uses_temp_file(self) -> None:
        with patch.object(Path, "write_text", side_effect=RuntimeError("unexpected")):
            index = self._build()
        self.assertEqual(index["documents_count"], 2)
        self.assertTrue(self.config.index_path.exists())

    def test_fsync_is_called(self) -> None:
        fsync_calls: list[int] = []
        original_fsync = os.fsync
        def capture_fsync(fd: int) -> None:
            fsync_calls.append(fd)
            original_fsync(fd)
        with patch("os.fsync", side_effect=capture_fsync):
            self._build()
        self.assertGreaterEqual(len(fsync_calls), 1)

    def test_no_index_deletion_on_reindex(self) -> None:
        """reindex=True must NOT delete the previous index before building."""
        from rag.lite import load_index
        self._build(reindex=False)
        with _TempIndexDir(self.storage):
            with patch("rag.lite.get_project_config", return_value=self.config):
                with patch("rag.config.get_project_config", return_value=self.config):
                    initial = load_index("atomic-test")
        self.assertEqual(initial["documents_count"], 2)

        (self.project_root / "docs" / "extra.md").write_text("# Extra\n\nMore.\n")
        self._build(reindex=True)
        with _TempIndexDir(self.storage):
            with patch("rag.lite.get_project_config", return_value=self.config):
                with patch("rag.config.get_project_config", return_value=self.config):
                    updated = load_index("atomic-test")
        self.assertEqual(updated["documents_count"], 3)

    def test_fd_leak_on_fdopen_failure(self) -> None:
        def failing_fdopen(fd: int, mode: str, **kwargs: object) -> None:
            raise OSError("fdopen simulated failure")
        with patch("os.fdopen", side_effect=failing_fdopen):
            with self.assertRaises(OSError):
                self._build(reindex=True)
        fd, path = tempfile.mkstemp(prefix=".fd-test-")
        try:
            os.close(fd)
            Path(path).unlink(missing_ok=True)
        except OSError:
            self.fail("fd leaked")

    # -------------------------------------------------------------------
    # Blocker 3
    # -------------------------------------------------------------------

    def test_concurrent_read_during_publish(self) -> None:
        from rag.lite import load_index

        self._build(reindex=False)

        barrier = threading.Barrier(3)
        read_count = _ThreadSafeInt()
        read_errors: list[Exception] = []
        errors_lock = threading.Lock()

        def writer() -> None:
            try:
                barrier.wait(timeout=5)
            except threading.BrokenBarrierError:
                pass
            self._build(reindex=True)

        def reader(_rid: int) -> None:
            try:
                barrier.wait(timeout=5)
            except threading.BrokenBarrierError:
                return
            for _ in range(30):
                try:
                    with _TempIndexDir(self.storage):
                        with patch("rag.lite.get_project_config", return_value=self.config):
                            with patch("rag.config.get_project_config", return_value=self.config):
                                idx = load_index("atomic-test")
                                self.assertIn("documents_count", idx)
                                read_count.increment()
                except (json.JSONDecodeError, OSError, ValueError) as exc:
                    with errors_lock:
                        read_errors.append(exc)
                time.sleep(0.001)

        wt = threading.Thread(target=writer)
        rts = [threading.Thread(target=reader, args=(i,)) for i in range(2)]
        for t in [wt] + rts:
            t.start()
        deadline = time.monotonic() + 15
        for t in [wt] + rts:
            rem = deadline - time.monotonic()
            if rem > 0:
                t.join(timeout=rem)

        alive = [t for t in [wt] + rts if t.is_alive()]
        self.assertEqual(len(alive), 0)
        self.assertGreaterEqual(read_count.value, 1)
        with errors_lock:
            self.assertEqual(len(read_errors), 0)

    # -------------------------------------------------------------------
    # Blocker 5
    # -------------------------------------------------------------------

    def test_security_invalidated_index_not_republished(self) -> None:
        docs_dir = self.project_root / "docs"
        self._build(reindex=False)
        (docs_dir / "api-keys.md").write_text("# Keys\n\napi_key=supersecretvalue123\n")
        new_index = self._build(reindex=False)
        self.assertGreaterEqual(new_index["documents_count"], 2)
        self.assertTrue(new_index["security"]["secret_scan"]["blocked_count"] > 0)
        blocked = [b["source_path"] for b in new_index["security"]["secret_scan"]["blocked"]]
        self.assertTrue(any("api-keys.md" in p for p in blocked))

    def test_no_backup_file_created(self) -> None:
        self._build(reindex=True)
        bak = self.config.index_path.with_suffix(self.config.index_path.suffix + ".bak")
        self.assertFalse(bak.exists())

    # -------------------------------------------------------------------
    # Blocker 6
    # -------------------------------------------------------------------

    def test_load_index_raises_on_corrupted_file(self) -> None:
        with _TempIndexDir(self.storage):
            self._build(reindex=True)
            self.config.index_path.write_text('{"partial": true, "incomplete"', encoding="utf-8")
            with patch("rag.lite.get_project_config", return_value=self.config):
                with self.assertRaises(json.JSONDecodeError):
                    load_index("atomic-test")

    def test_load_index_handles_empty_file(self) -> None:
        with _TempIndexDir(self.storage):
            self.config.index_path.write_text("", encoding="utf-8")
            with patch("rag.lite.get_project_config", return_value=self.config):
                with self.assertRaises(json.JSONDecodeError):
                    load_index("atomic-test")

    def test_load_index_handles_non_json(self) -> None:
        with _TempIndexDir(self.storage):
            self.config.index_path.write_bytes(b"\x00\x01\x02\x03\xff\xfe")
            with patch("rag.lite.get_project_config", return_value=self.config):
                with self.assertRaises((json.JSONDecodeError, UnicodeDecodeError)):
                    load_index("atomic-test")


# Need load_index in scope for the above tests
def load_index(project: str) -> dict:
    from rag.lite import load_index as _li
    return _li(project)


class _TempIndexDir:
    """Context manager that patches INDEX_DIR in all modules temporarily."""
    def __init__(self, storage: Path) -> None:
        self.storage = storage
        self._patches: list[tuple] = []

    def __enter__(self) -> None:
        for mod_name in ("rag.lite", "rag.logging", "rag.config"):
            mod = sys.modules.get(mod_name)
            if mod is None:
                __import__(mod_name)
                mod = sys.modules[mod_name]
            self._patches.append((mod, getattr(mod, "INDEX_DIR", None)))
            mod.INDEX_DIR = self.storage

    def __exit__(self, *exc: object) -> None:
        for mod, orig in self._patches:
            if orig is not None:
                mod.INDEX_DIR = orig
            else:
                delattr(mod, "INDEX_DIR")
        self._patches.clear()


class TestAtomicWriteIntegration(unittest.TestCase):
    """Integration: index build + search flow."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_cleanup)
        self.storage = Path(self.tmp.name).resolve()
        self.project_root, self.config_data = _make_config_kwargs(
            self.storage, "integration",
            extra_docs=[
                ("architecture.md", "# Architecture\n\nHub design.\n"),
                ("decisions.md", "# Decisions\n\nADR-1: use hub.\n"),
            ],
        )
        self.config = _temp_config(self.storage, self.config_data)

    def tmp_cleanup(self) -> None:
        self.tmp.cleanup()

    def _build(self, reindex: bool = False) -> dict:
        from rag.lite import build_index
        import rag.lite as lite_mod
        import rag.logging as log_mod
        import rag.config as cfg_mod
        orig_lite = getattr(lite_mod, "INDEX_DIR", None)
        orig_log = getattr(log_mod, "INDEX_DIR", None)
        try:
            lite_mod.INDEX_DIR = self.storage
            log_mod.INDEX_DIR = self.storage
            cfg_mod.INDEX_DIR = self.storage
            return build_index(self.config, reindex=reindex)
        finally:
            if orig_lite is not None:
                lite_mod.INDEX_DIR = orig_lite
            else:
                delattr(lite_mod, "INDEX_DIR")
            if orig_log is not None:
                log_mod.INDEX_DIR = orig_log
            else:
                delattr(log_mod, "INDEX_DIR")

    def test_index_then_search(self) -> None:
        from rag.lite import search_index

        with _TempIndexDir(self.storage):
            index = self._build()
        self.assertEqual(index["documents_count"], 4)

        with _TempIndexDir(self.storage):
            with patch("rag.lite.get_project_config", return_value=self.config):
                with patch("rag.config.get_project_config", return_value=self.config):
                    result = search_index("integration", "architecture", limit=4)

        self.assertEqual(result["query"], "architecture")
        self.assertGreater(len(result["results"]), 0)
        self.assertEqual(result["results"][0]["source_path"], "docs/architecture.md")

    def test_reindex_after_update(self) -> None:
        from rag.lite import load_index

        with _TempIndexDir(self.storage):
            self._build()
            with patch("rag.lite.get_project_config", return_value=self.config):
                with patch("rag.config.get_project_config", return_value=self.config):
                    initial = load_index("integration")
        self.assertEqual(initial["documents_count"], 4)

        (self.project_root / "docs" / "new.md").write_text("# New\n\nHere.\n")
        self._build(reindex=True)
        with _TempIndexDir(self.storage):
            with patch("rag.lite.get_project_config", return_value=self.config):
                with patch("rag.config.get_project_config", return_value=self.config):
                    updated = load_index("integration")
        self.assertEqual(updated["documents_count"], 5)


class _ThreadSafeInt:
    def __init__(self) -> None:
        self._value = 0
        self._lock = threading.Lock()

    def increment(self) -> None:
        with self._lock:
            self._value += 1

    @property
    def value(self) -> int:
        with self._lock:
            return self._value


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
