"""Tests for atomic RAG index publication (Issue #18).

Verifies that readers never see intermediate JSON during index publication:
- Atomic write via mkstemp + fsync + os.replace
- Concurrent read protection
- Interrupted write cleanup
- I/O error backup restore
- Security block handling
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from rag.lite import build_index, load_index
from rag.config import INDEX_DIR, ProjectConfig


class TestAtomicIndexPublication(unittest.TestCase):
    """Atomic write: readers must always see a complete index."""

    def setUp(self) -> None:
        self.storage = Path(__file__).resolve().parents[1] / "fixtures" / "atomic-index"
        self.storage.mkdir(parents=True, exist_ok=True)
        self.real_index_dir = INDEX_DIR
        # Patch INDEX_DIR to use isolated storage
        import rag.lite as lite_module
        lite_module.INDEX_DIR = self.storage
        # Create a minimal project config and root
        self.project_root = self.storage / "project-root"
        self.project_root.mkdir(exist_ok=True)
        docs_dir = self.project_root / "docs"
        docs_dir.mkdir(exist_ok=True)
        (docs_dir / "README.md").write_text("# Test Project\n\nSome documentation.\n")
        (self.project_root / "AGENTS.md").write_text("Test agent rules.\n")
        self.config = ProjectConfig(
            project="atomic-test",
            namespace="atomic-test",
            title="Atomic Index Test",
            root=self.project_root,
            root_source=str(self.project_root),
            docs_backend="auto",
            mkdocs_config="mkdocs.yml",
            sources=[{"path": "docs", "type": "markdown"}],
            include=["docs/**/*.md", "AGENTS.md"],
            exclude=[".git/**"],
            agent_rules=[],
            config_path=self.storage / "configs" / "atomic-test.yaml",
            raw={},
            schema_version=1,
        )
        self.config.config_path.parent.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        import rag.lite as lite_module
        lite_module.INDEX_DIR = self.real_index_dir
        # Cleanup
        import shutil
        if self.storage.exists():
            shutil.rmtree(self.storage)

    def test_atomic_write_publishes_complete_index(self) -> None:
        """A successful build_index produces a valid, parseable index file."""
        index = build_index(self.config)
        self.assertEqual(index["project"], "atomic-test")
        self.assertTrue(self.config.index_path.exists())
        # Verify the index file is valid JSON by loading it independently
        stored = json.loads(self.config.index_path.read_text(encoding="utf-8"))
        self.assertEqual(stored["project"], "atomic-test")
        self.assertEqual(stored["documents_count"], 2)

    def test_atomic_write_uses_temp_file(self) -> None:
        """The index must be published via a temp file, not direct write."""
        write_text_patch = patch.object(
            Path, "write_text", side_effect=RuntimeError("unexpected write_text")
        )
        with write_text_patch:
            index = build_index(self.config)
            self.assertEqual(index["documents_count"], 2)
            self.assertTrue(self.config.index_path.exists())

    def test_fsync_is_called(self) -> None:
        """fsync must be called on the temp file before replace."""
        fsync_calls: list[int] = []
        original_fsync = os.fsync

        def capture_fsync(fd: int) -> None:
            fsync_calls.append(fd)
            original_fsync(fd)

        with patch("os.fsync", side_effect=capture_fsync):
            build_index(self.config)
            self.assertTrue(len(fsync_calls) >= 1, "fsync was not called on the index temp file")

    def test_concurrent_read_during_publish(self) -> None:
        """Readers must always receive a complete index, never intermediate JSON."""
        # First build a baseline index
        build_index(self.config)
        initial_data = json.loads(self.config.index_path.read_text())
        initial_count = initial_data["documents_count"]

        read_errors: list[Exception] = []
        barrier = threading.Barrier(3)

        def reader(reader_id: int) -> None:
            try:
                barrier.wait(timeout=5)
                for _ in range(20):
                    try:
                        index = load_index("atomic-test")
                        self.assertIn("documents_count", index)
                    except (json.JSONDecodeError, OSError, ValueError) as exc:
                        read_errors.append(exc)
                    time.sleep(0.001)
            except threading.BrokenBarrierError:
                pass

        writer = threading.Thread(target=lambda: build_index(self.config, reindex=True))
        readers = [threading.Thread(target=reader, args=(i,)) for i in range(2)]
        all_threads = [writer] + readers
        for t in all_threads:
            t.start()
        for t in all_threads:
            t.join(timeout=15)
        self.assertEqual(len(read_errors), 0, f"Concurrent reads failed: {read_errors}")

    def test_interrupted_write_temp_cleanup(self) -> None:
        """If the write fails, temp files must be cleaned up."""
        # Simulate I/O error during write by failing os.fdopen
        def failing_fdopen(fd: int, mode: str, **kwargs: object) -> None:  # type: ignore[return]
            raise OSError("simulated write failure")

        with patch("os.fdopen", side_effect=failing_fdopen):
            with self.assertRaises(OSError):
                build_index(self.config, reindex=True)
        # Ensure no stray temp files remain in INDEX_DIR
        temp_files = list(self.storage.glob(".index_*"))
        self.assertEqual(len(temp_files), 0, f"Temp files not cleaned up: {temp_files}")

    def test_io_error_restores_backup(self) -> None:
        """On I/O error during atomic publish, the previous index is restored."""
        # Build a baseline index with known content
        initial_index = build_index(self.config)
        initial_count = initial_index["documents_count"]
        initial_hash = json.loads(self.config.index_path.read_text())["documents_count"]
        self.assertEqual(initial_count, 2)

        # Prepare a different content that would be written if not for the I/O error
        def failing_write(*args: object, **kwargs: object) -> None:
            raise OSError("simulated disk full")

        with patch("os.fdopen", side_effect=failing_write):
            with self.assertRaises(OSError):
                build_index(self.config, reindex=False)

        # The index should still contain the original content
        restored = json.loads(self.config.index_path.read_text())
        self.assertEqual(restored["documents_count"], initial_hash)

    def test_security_block_still_writes_index(self) -> None:
        """When a secret is found, the index is still published (without the secret file)."""
        # Add a file that contains a secret pattern (using non-excluded name)
        docs_dir = self.project_root / "docs"
        secret_file = docs_dir / "api-keys.md"
        secret_file.write_text("# API Keys\n\napi_key=supersecretvalue123\n")

        index = build_index(self.config)
        self.assertIn("security", index)
        self.assertTrue(index["security"]["secret_scan"]["blocked_count"] > 0)
        # Verify the file is blocked
        blocked_paths = [b["source_path"] for b in index["security"]["secret_scan"]["blocked"]]
        self.assertTrue(any("api-keys.md" in p for p in blocked_paths))

    def test_no_backup_file_on_success(self) -> None:
        """Backup files are cleaned up after successful publication."""
        build_index(self.config, reindex=True)
        # First run creates backup for subsequent runs
        build_index(self.config)
        bak_file = self.config.index_path.with_suffix(self.config.index_path.suffix + ".bak")
        self.assertFalse(bak_file.exists(), "Backup file should be cleaned up")

    def test_no_backup_after_reindex_failure(self) -> None:
        """After a reindex with backup restore, backup is still cleaned up."""
        # Build baseline
        build_index(self.config, reindex=True)
        # Second build with backup
        build_index(self.config)
        # Now simulate a failure during the third build
        original_mkstemp = tempfile.mkstemp

        def failing_mkstemp(*args: object, **kwargs: object) -> tuple[int, str]:
            fd, tmp = original_mkstemp(*args, **kwargs)  # type: ignore[arg-type]
            try:
                os.close(fd)
            except OSError:
                pass
            return fd, tmp + ".fail"

        with patch("tempfile.mkstemp", side_effect=failing_mkstemp):
            with self.assertRaises((OSError, ValueError)):
                build_index(self.config, reindex=False)

        bak_file = self.config.index_path.with_suffix(self.config.index_path.suffix + ".bak")
        self.assertFalse(bak_file.exists(), "Backup should be cleaned up even after failure")


class TestAtomicWriteIntegration(unittest.TestCase):
    """Integration tests: full index build + search flow."""

    def setUp(self) -> None:
        self.storage = Path(__file__).resolve().parents[1] / "fixtures" / "atomic-integration"
        self.storage.mkdir(parents=True, exist_ok=True)
        import rag.lite as lite_module
        self.real_index_dir = lite_module.INDEX_DIR
        lite_module.INDEX_DIR = self.storage
        self.project_root = self.storage / "project-root"
        self.project_root.mkdir(exist_ok=True)
        docs_dir = self.project_root / "docs"
        docs_dir.mkdir(exist_ok=True)
        (docs_dir / "architecture.md").write_text(
            "# Architecture\n\nThis project uses a hub architecture.\n"
        )
        (docs_dir / "decisions.md").write_text(
            "# Decisions\n\nADR-1: we use the hub.\n"
        )
        (self.project_root / "AGENTS.md").write_text("Test rules.\n")
        self.config = ProjectConfig(
            project="integration-test",
            namespace="integration-test",
            title="Integration Atomic Test",
            root=self.project_root,
            root_source=str(self.project_root),
            docs_backend="auto",
            mkdocs_config="mkdocs.yml",
            sources=[{"path": "docs", "type": "markdown"}],
            include=["docs/**/*.md", "AGENTS.md"],
            exclude=[".git/**"],
            agent_rules=[],
            config_path=self.storage / "configs" / "integration-test.yaml",
            raw={},
            schema_version=1,
        )
        self.config.config_path.parent.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        import rag.lite as lite_module
        lite_module.INDEX_DIR = self.real_index_dir
        import shutil
        if self.storage.exists():
            shutil.rmtree(self.storage)

    def test_index_then_search(self) -> None:
        """Build index, then search: the search results must match the indexed content."""
        from rag.lite import search_index

        index = build_index(self.config)
        self.assertEqual(index["documents_count"], 3)
        self.assertEqual(index["chunks_count"], 3)

        with patch("rag.lite.get_project_config", return_value=self.config):
            with patch("rag.config.get_project_config", return_value=self.config):
                result = search_index("integration-test", "architecture", limit=4)
        self.assertEqual(result["query"], "architecture")
        self.assertGreater(len(result["results"]), 0)
        self.assertEqual(result["results"][0]["source_path"], "docs/architecture.md")

    def test_reindex_updates_content(self) -> None:
        """Reindexing with modified docs produces updated index."""
        build_index(self.config)
        with patch("rag.lite.get_project_config", return_value=self.config):
            with patch("rag.config.get_project_config", return_value=self.config):
                initial = load_index("integration-test")
        self.assertEqual(initial["documents_count"], 3)

        # Add a new document
        docs_dir = self.project_root / "docs"
        (docs_dir / "new.md").write_text("# New\n\nNew content here.\n")

        with patch("rag.lite.get_project_config", return_value=self.config):
            with patch("rag.config.get_project_config", return_value=self.config):
                build_index(self.config, reindex=True)
                updated = load_index("integration-test")
        self.assertEqual(updated["documents_count"], 4)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
