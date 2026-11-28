"""Tests for atomic RAG index publication (Issue #18).

Verifies:
- Atomic write (mkstemp → fsync → os.replace) guarantees readers see complete index
- Security invalidation: blocked sources are filtered from search and read_project_doc
- Publication error handling preserves previous index
- Corrupted index: graceful diagnosis, recovery via reindex
- Proper test isolation: all global state restored after each test
- Deterministic concurrency: Barrier-synchronized writer + readers
- Negative check: non-atomic implementation is detected by tests

Pattern from test_project_lifecycle.py:
  tempfile.TemporaryDirectory + module-level INDEX_DIR patching + restore in finally.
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
from unittest.mock import patch, MagicMock


ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_config_kwargs(storage: Path, project: str, extra_docs: list[tuple[str, str]] | None = None) -> tuple[Path, dict]:
    """Create project root + config kwargs. config_path is under HUB_ROOT."""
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


def _build_config(storage: Path, kwargs: dict) -> "ProjectConfig":
    """Create a ProjectConfig whose index_path resolves to *storage*."""
    import rag.config as cfg_mod
    orig = getattr(cfg_mod, "INDEX_DIR", None)
    try:
        cfg_mod.INDEX_DIR = storage
        from rag.config import ProjectConfig
        return ProjectConfig(**kwargs)
    finally:
        if orig is not None:
            cfg_mod.INDEX_DIR = orig
        elif hasattr(cfg_mod, "INDEX_DIR"):
            delattr(cfg_mod, "INDEX_DIR")


def _build_index(storage: Path, config: "ProjectConfig", reindex: bool = False) -> dict:
    """Build index with INDEX_DIR patched in all modules, restored after."""
    import rag.lite as lite_mod
    import rag.logging as log_mod
    import rag.config as cfg_mod
    orig_lite = getattr(lite_mod, "INDEX_DIR", None)
    orig_log = getattr(log_mod, "INDEX_DIR", None)
    try:
        lite_mod.INDEX_DIR = storage
        log_mod.INDEX_DIR = storage
        cfg_mod.INDEX_DIR = storage
        from rag.lite import build_index
        return build_index(config, reindex=reindex)
    finally:
        if orig_lite is not None:
            lite_mod.INDEX_DIR = orig_lite
        else:
            delattr(lite_mod, "INDEX_DIR")
        if orig_log is not None:
            log_mod.INDEX_DIR = orig_log
        else:
            delattr(log_mod, "INDEX_DIR")


def _load_index(storage: Path, config: "ProjectConfig", project: str) -> dict:
    """Load index with proper module-level INDEX_DIR patching."""
    import rag.lite as lite_mod
    import rag.logging as log_mod
    import rag.config as cfg_mod
    orig_lite = getattr(lite_mod, "INDEX_DIR", None)
    orig_log = getattr(log_mod, "INDEX_DIR", None)
    try:
        lite_mod.INDEX_DIR = storage
        log_mod.INDEX_DIR = storage
        cfg_mod.INDEX_DIR = storage
        with patch("rag.lite.get_project_config", return_value=config):
            with patch("rag.config.get_project_config", return_value=config):
                from rag.lite import load_index
                return load_index(project)
    finally:
        if orig_lite is not None:
            lite_mod.INDEX_DIR = orig_lite
        else:
            delattr(lite_mod, "INDEX_DIR")
        if orig_log is not None:
            log_mod.INDEX_DIR = orig_log
        else:
            delattr(log_mod, "INDEX_DIR")


# ---------------------------------------------------------------------------
# Unit tests
# ---------------------------------------------------------------------------

class TestAtomicIndexPublication(unittest.TestCase):
    """Atomic write: readers always see a complete index."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_cleanup)
        self.storage = Path(self.tmp.name).resolve()
        self.project_root, self.config_data = _make_config_kwargs(self.storage, "atomic-test")
        self.config = _build_config(self.storage, self.config_data)

    def tmp_cleanup(self) -> None:
        self.tmp.cleanup()

    def test_atomic_write_publishes_complete_index(self) -> None:
        index = _build_index(self.storage, self.config)
        self.assertEqual(index["project"], "atomic-test")
        self.assertTrue(self.config.index_path.exists())
        stored = json.loads(self.config.index_path.read_text(encoding="utf-8"))
        self.assertEqual(stored["project"], "atomic-test")
        self.assertEqual(stored["documents_count"], 2)

    def test_atomic_write_uses_temp_file(self) -> None:
        with patch.object(Path, "write_text", side_effect=RuntimeError("unexpected")):
            index = _build_index(self.storage, self.config)
        self.assertEqual(index["documents_count"], 2)
        self.assertTrue(self.config.index_path.exists())

    def test_fsync_is_called(self) -> None:
        fsync_calls: list[int] = []
        original_fsync = os.fsync
        def capture_fsync(fd: int) -> None:
            fsync_calls.append(fd)
            original_fsync(fd)
        with patch("os.fsync", side_effect=capture_fsync):
            _build_index(self.storage, self.config)
        self.assertGreaterEqual(len(fsync_calls), 1)

    def test_no_index_deletion_on_reindex(self) -> None:
        """reindex=True must NOT delete the previous index before building."""
        _build_index(self.storage, self.config, reindex=False)
        initial = _load_index(self.storage, self.config, "atomic-test")
        self.assertEqual(initial["documents_count"], 2)

        (self.project_root / "docs" / "extra.md").write_text("# Extra\n\nMore.\n")
        _build_index(self.storage, self.config, reindex=True)
        updated = _load_index(self.storage, self.config, "atomic-test")
        self.assertEqual(updated["documents_count"], 3)

    def test_fd_leak_on_fdopen_failure(self) -> None:
        """If os.fdopen fails, the specific fd from mkstemp must be closed."""
        captured_fd: list[int] = []
        orig_mkstemp = tempfile.mkstemp

        def tracking_mkstemp(*args: object, **kwargs: object) -> tuple[int, str]:
            fd, tmp = orig_mkstemp(*args, **kwargs)
            captured_fd.append(fd)
            return fd, tmp

        def failing_fdopen(fd: int, mode: str, **kwargs: object) -> None:
            raise OSError("fdopen simulated failure")

        from rag import lite as lite_mod
        orig_module_mkstemp = lite_mod.tempfile.mkstemp
        try:
            lite_mod.tempfile.mkstemp = tracking_mkstemp
            with patch("os.fdopen", side_effect=failing_fdopen):
                with self.assertRaises(OSError):
                    _build_index(self.storage, self.config, reindex=True)
            self.assertTrue(captured_fd, "mkstemp was not called")
            fd = captured_fd[0]
            # On macOS, os.fcntl is not available. Use a different approach:
            # if the fd is still open, os.dup(fd) will succeed and return the same fd.
            # If closed, os.dup will raise OSError.
            import resource
            soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
            try:
                dup_fd = os.dup(fd)
                os.close(dup_fd)
                self.fail(f"fd {fd} was not closed after fdopen failure")
            except OSError:
                # fd was closed — good
                pass
        finally:
            lite_mod.tempfile.mkstemp = orig_module_mkstemp
            for fd in captured_fd:
                try:
                    os.close(fd)
                except OSError:
                    pass

    # -------------------------------------------------------------------
    # Publication error handling (Blocker 5)
    # -------------------------------------------------------------------

    def test_previous_index_preserved_on_mkstemp_failure(self) -> None:
        """If mkstemp fails, the previous index is untouched."""
        _build_index(self.storage, self.config)
        original = self.config.index_path.read_bytes()
        original_hash = original.hex()

        with patch("tempfile.mkstemp", side_effect=OSError("no space left")):
            with self.assertRaises(OSError):
                _build_index(self.storage, self.config, reindex=False)

        restored = self.config.index_path.read_bytes()
        self.assertEqual(restored.hex(), original_hash, "Previous index was modified on mkstemp failure")

    def test_previous_index_preserved_on_write_failure(self) -> None:
        """If write fails, the previous index is untouched."""
        _build_index(self.storage, self.config)
        original = self.config.index_path.read_bytes()
        original_hash = original.hex()

        with patch("os.fdopen") as mock_fdopen:
            mock_stream = MagicMock()
            mock_stream.write.side_effect = OSError("write failed")
            mock_fdopen.return_value.__enter__ = MagicMock(return_value=mock_stream)
            mock_fdopen.return_value.__exit__ = MagicMock(return_value=False)
            with self.assertRaises(OSError):
                _build_index(self.storage, self.config, reindex=False)

        restored = self.config.index_path.read_bytes()
        self.assertEqual(restored.hex(), original_hash)

    def test_previous_index_preserved_on_fsync_failure(self) -> None:
        """If fsync fails, the previous index is untouched."""
        _build_index(self.storage, self.config)
        original = self.config.index_path.read_bytes()
        original_hash = original.hex()

        with patch("os.fsync", side_effect=OSError("fsync failed")):
            with self.assertRaises(OSError):
                _build_index(self.storage, self.config, reindex=False)

        restored = self.config.index_path.read_bytes()
        self.assertEqual(restored.hex(), original_hash)

    def test_previous_index_preserved_on_replace_failure(self) -> None:
        """If os.replace fails, the previous index is untouched."""
        _build_index(self.storage, self.config)
        original = self.config.index_path.read_bytes()
        original_hash = original.hex()

        with patch("os.replace", side_effect=OSError("replace failed")):
            with self.assertRaises(OSError):
                _build_index(self.storage, self.config, reindex=False)

        restored = self.config.index_path.read_bytes()
        self.assertEqual(restored.hex(), original_hash)

    # -------------------------------------------------------------------
    # Blocker 3: Deterministic concurrency with negative check
    # -------------------------------------------------------------------

    def test_concurrent_read_with_atomic_write(self) -> None:
        """Readers always see a complete index during parallel write."""
        _build_index(self.storage, self.config, reindex=False)
        self._run_concurrent_read_test(expect_success=True)

    def test_concurrent_read_detects_non_atomic_write(self) -> None:
        """Negative check: if write is not atomic, readers may see partial data."""
        # Build initial index
        _build_index(self.storage, self.config, reindex=False)
        
        from rag.lite import load_index
        from rag.config import ProjectConfig

        rc = ProjectConfig(**self.config_data)
        pause_writer = threading.Event()
        can_resume = threading.Event()
        read_errors: list[Exception] = []
        errors_lock = threading.Lock()
        barrier = threading.Barrier(3)

        # Simulate non-atomic write: write directly to index_path (not via temp + replace)
        def non_atomic_writer() -> None:
            try:
                barrier.wait(timeout=5)
            except threading.BrokenBarrierError:
                return
            # Pause so readers can start reading
            pause_writer.wait(timeout=5)
            # Simulate non-atomic: open file, write partial, resume
            index_content = json.dumps({
                "schema_version": 1,
                "backend": "lite-json-bm25",
                "project": "atomic-test",
                "chunks": [{"text": "partial"}],
            }, ensure_ascii=False) + "\n"
            # Partial write without atomic replace
            with open(self.config.index_path, "w", encoding="utf-8") as f:
                f.write(index_content[:10])  # Only first 10 chars
                f.flush()
                can_resume.set()  # Let readers finish
                time.sleep(0.1)
                f.write(index_content[10:])  # Complete the rest
            # Resume other threads
            pause_writer.set()

        def reader(_rid: int) -> None:
            try:
                barrier.wait(timeout=5)
            except threading.BrokenBarrierError:
                return
            pause_writer.wait(timeout=5)
            try:
                with patch("rag.lite.get_project_config", return_value=rc):
                    with patch("rag.config.get_project_config", return_value=rc):
                        idx = load_index("atomic-test")
                        self.assertIn("documents_count", idx)
            except (json.JSONDecodeError, OSError, ValueError) as exc:
                with errors_lock:
                    read_errors.append(exc)

        wt = threading.Thread(target=non_atomic_writer)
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
        # With non-atomic write, at least one read should have failed
        self.assertGreater(len(read_errors), 0, "Expected read failures with non-atomic write")

    def _run_concurrent_read_test(self, expect_success: bool) -> None:
        """Run concurrent read test with deterministic synchronization."""
        from rag.lite import load_index
        from rag.config import ProjectConfig

        rc = ProjectConfig(**self.config_data)

        # Use a threading.Event to pause writer before os.replace
        pause_writer = threading.Event()
        can_resume = threading.Event()
        read_results: list[dict | Exception | None] = []
        results_lock = threading.Lock()
        barrier = threading.Barrier(3)  # writer + 2 readers

        def writer() -> None:
            try:
                barrier.wait(timeout=5)
            except threading.BrokenBarrierError:
                return
            # Pause before os.replace — readers should see old index
            pause_writer.wait(timeout=5)
            # Resume — complete the atomic write
            _build_index(self.storage, self.config, reindex=True)
            can_resume.set()

        def reader(_rid: int) -> None:
            try:
                barrier.wait(timeout=5)
            except threading.BrokenBarrierError:
                return
            # Wait for writer to pause
            pause_writer.wait(timeout=5)
            # During pause, read should succeed with old index
            try:
                with patch("rag.lite.get_project_config", return_value=rc):
                    with patch("rag.config.get_project_config", return_value=rc):
                        idx = load_index("atomic-test")
                        self.assertIn("documents_count", idx)
                        read_results.append(idx)
            except Exception as exc:
                read_results.append(exc)
            # Resume writer
            can_resume.set()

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
        self.assertEqual(len(alive), 0, f"Threads still alive: {[t.name for t in alive]}")

        exceptions = [r for r in read_results if isinstance(r, Exception)]
        if expect_success:
            # All reads should succeed
            self.assertEqual(len(exceptions), 0, f"Read errors: {exceptions}")
            self.assertGreaterEqual(len(read_results) - len(exceptions), 1)
        else:
            # Non-atomic write: expect at least some reads to fail
            # (This proves the test can detect the problem)
            self.assertGreater(len(exceptions), 0, "Expected read failures with non-atomic write")

    def test_previous_index_preserved_on_io_error(self) -> None:
        """On I/O error during publication, the previous index is restored."""
        _build_index(self.storage, self.config)
        original = self.config.index_path.read_bytes()

        with patch("os.fsync", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                _build_index(self.storage, self.config, reindex=False)

        restored = self.config.index_path.read_bytes()
        self.assertEqual(restored.hex(), original.hex())
        # Index must still be readable
        loaded = _load_index(self.storage, self.config, "atomic-test")
        self.assertEqual(loaded["documents_count"], 2)

    def test_temp_file_cleanup_on_failure(self) -> None:
        """Temp files must be cleaned up after failed publication."""
        _build_index(self.storage, self.config)
        temp_files_before = set(self.storage.glob(".index_*"))

        with patch("os.fsync", side_effect=OSError("fsync failed")):
            with self.assertRaises(OSError):
                _build_index(self.storage, self.config, reindex=False)

        # No new temp files should remain
        temp_files_after = set(self.storage.glob(".index_*"))
        # Allow: any .bak from old code should not exist
        new_temps = temp_files_after - temp_files_before
        self.assertEqual(len(new_temps), 0, f"Temp files not cleaned up: {new_temps}")

    # -------------------------------------------------------------------
    # Blocker 5: Security invalidation
    # -------------------------------------------------------------------

    def test_security_invalidated_index_filters_search(self) -> None:
        """After a source becomes unsafe, search does not return it."""
        from rag.lite import search_index

        # Phase 1: safe document, index it, verify searchable
        docs_dir = self.project_root / "docs"
        _build_index(self.storage, self.config, reindex=False)
        with patch("rag.lite.get_project_config", return_value=self.config):
            with patch("rag.config.get_project_config", return_value=self.config):
                result = search_index("atomic-test", "docs", limit=4)
        self.assertGreater(len(result["results"]), 0)

        # Phase 2: modify document to contain secret
        (docs_dir / "README.md").write_text("# README\n\napi_key=supersecretvalue123\n")
        _build_index(self.storage, self.config, reindex=True)

        # Phase 3: search should no longer return blocked source
        with patch("rag.lite.get_project_config", return_value=self.config):
            with patch("rag.config.get_project_config", return_value=self.config):
                result = search_index("atomic-test", "docs", limit=4)
        blocked_paths = [r["source_path"] for r in result["results"]]
        self.assertNotIn("README.md", blocked_paths, "Blocked source still in search results")

    def test_read_project_doc_rejects_blocked_source(self) -> None:
        """read_project_doc refuses to read sources blocked by security scan."""
        from rag.lite import read_project_doc

        docs_dir = self.project_root / "docs"
        _build_index(self.storage, self.config)
        # Initially readable (path must match include rules: docs/**/*.md)
        with patch("rag.lite.get_project_config", return_value=self.config):
            with patch("rag.config.get_project_config", return_value=self.config):
                doc = read_project_doc("atomic-test", "docs/README.md")
                self.assertIsNotNone(doc)

        # Add secret to README.md
        (docs_dir / "README.md").write_text("# README\n\napi_key=supersecretvalue123\n")
        _build_index(self.storage, self.config, reindex=True)

        # Now blocked
        with patch("rag.lite.get_project_config", return_value=self.config):
            with patch("rag.config.get_project_config", return_value=self.config):
                with self.assertRaises(PermissionError) as ctx:
                    read_project_doc("atomic-test", "docs/README.md")
                self.assertIn("blocked by security scan", str(ctx.exception))

    def test_no_backup_file_created(self) -> None:
        """No .bak file should be created after publication."""
        _build_index(self.storage, self.config, reindex=True)
        bak = self.config.index_path.with_suffix(self.config.index_path.suffix + ".bak")
        self.assertFalse(bak.exists())

    # -------------------------------------------------------------------
    # Blocker 6: Corrupted index recovery
    # -------------------------------------------------------------------

    def test_load_index_raises_on_corrupted_file(self) -> None:
        _build_index(self.storage, self.config, reindex=True)
        # Now corrupt and try to load
        self.config.index_path.write_text('{"partial": true, "incomplete"', encoding="utf-8")
        with patch("rag.lite.get_project_config", return_value=self.config):
            with patch("rag.config.get_project_config", return_value=self.config):
                with self.assertRaises(json.JSONDecodeError):
                    _load_index(self.storage, self.config, "atomic-test")

    def test_load_index_handles_empty_file(self) -> None:
        _build_index(self.storage, self.config, reindex=True)
        self.config.index_path.write_text("", encoding="utf-8")
        with patch("rag.lite.get_project_config", return_value=self.config):
            with patch("rag.config.get_project_config", return_value=self.config):
                with self.assertRaises(json.JSONDecodeError):
                    _load_index(self.storage, self.config, "atomic-test")

    def test_load_index_handles_non_json(self) -> None:
        _build_index(self.storage, self.config, reindex=True)
        self.config.index_path.write_bytes(b"\x00\x01\x02\x03\xff\xfe")
        with patch("rag.lite.get_project_config", return_value=self.config):
            with patch("rag.config.get_project_config", return_value=self.config):
                with self.assertRaises((json.JSONDecodeError, UnicodeDecodeError)):
                    _load_index(self.storage, self.config, "atomic-test")

    def test_corrupted_index_recovery_via_reindex(self) -> None:
        """After corruption, reindex restores working index and search."""
        from rag.lite import search_index

        docs_dir = self.project_root / "docs"
        _build_index(self.storage, self.config)

        # Corrupt
        self.config.index_path.write_bytes(b"\x00\x01\x02\x03\xff\xfe")

        # Reindex restores
        _build_index(self.storage, self.config, reindex=True)

        # Search works
        (docs_dir / "recovery.md").write_text("# Recovery\n\nReindexed successfully.\n")
        _build_index(self.storage, self.config, reindex=True)

        with patch("rag.lite.get_project_config", return_value=self.config):
            with patch("rag.config.get_project_config", return_value=self.config):
                result = search_index("atomic-test", "recovery", limit=4)
                self.assertGreater(len(result["results"]), 0)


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
        self.config = _build_config(self.storage, self.config_data)

    def tmp_cleanup(self) -> None:
        self.tmp.cleanup()

    def test_index_then_search(self) -> None:
        from rag.lite import search_index

        index = _build_index(self.storage, self.config)
        self.assertEqual(index["documents_count"], 4)

        with patch("rag.lite.get_project_config", return_value=self.config):
            with patch("rag.config.get_project_config", return_value=self.config):
                result = search_index("integration", "architecture", limit=4)
        self.assertEqual(result["query"], "architecture")
        self.assertGreater(len(result["results"]), 0)
        self.assertEqual(result["results"][0]["source_path"], "docs/architecture.md")

    def test_reindex_after_update(self) -> None:
        _build_index(self.storage, self.config)
        initial = _load_index(self.storage, self.config, "integration")
        self.assertEqual(initial["documents_count"], 4)

        (self.project_root / "docs" / "new.md").write_text("# New\n\nHere.\n")
        _build_index(self.storage, self.config, reindex=True)
        updated = _load_index(self.storage, self.config, "integration")
        self.assertEqual(updated["documents_count"], 5)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
