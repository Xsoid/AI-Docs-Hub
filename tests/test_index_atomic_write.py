from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from mcp.server import McpServer
from rag.config import HUB_ROOT, ProjectConfig
from rag.lite import build_index, check_project_secrets, read_project_doc, search_index


class IndexPublicationTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        base = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        root = base / "project"
        root.mkdir()
        (root / "docs").mkdir()
        self.document = root / "docs/README.md"
        self.document.write_text("# Handbook\n\noriginalmarker\n")
        self.config = ProjectConfig(
            "atomic-test", "atomic-test", "Demo", root, str(root), "standard", "mkdocs.yml",
            [{"path": "docs", "type": "markdown"}], ["docs/**/*.md"], [],
            [], HUB_ROOT / "configs/projects/example.yaml", {}, 1,
        )
        self.storage = base / "index"
        for target in ("rag.config.INDEX_DIR", "rag.lite.INDEX_DIR", "rag.logging.INDEX_DIR"):
            stack.enter_context(patch(target, self.storage))
        stack.enter_context(patch("rag.lite.get_project_config", return_value=self.config))
        self.index = self.config.index_path
        self.project = self.config.project

    def assert_search_hit(self, marker):
        [result] = search_index(self.project, marker)["results"]
        self.assertEqual(result["source_path"], "docs/README.md")
        self.assertIn(marker, result["snippet"])

    def publication_scenario(self, *, break_atomicity: bool):
        build_index(self.config)
        self.document.write_text("# Handbook\n\nnewmarker\n")
        paused = threading.Event()
        resume = threading.Event()
        errors = []
        replace = os.replace

        def pause_before_replace(src, dst):
            if break_atomicity:
                data = Path(src).read_text()
                Path(dst).write_text(data[:17])
            paused.set()
            if not resume.wait(5):
                raise TimeoutError("test did not release writer")
            replace(src, dst)

        def writer():
            try:
                build_index(self.config, reindex=True)
            except Exception as exc:
                errors.append(exc)

        with patch("rag.lite.os.replace", side_effect=pause_before_replace):
            thread = threading.Thread(target=writer, daemon=True)
            thread.start()
            try:
                self.assertTrue(paused.wait(5), "writer did not reach publication")
                self.assert_search_hit("originalmarker")
            finally:
                resume.set()
                thread.join(5)
                self.assertFalse(thread.is_alive(), "writer did not finish")
                self.assertEqual(errors, [])
        self.assert_search_hit("newmarker")
        self.assertEqual(search_index(self.project, "originalmarker")["results"], [])

    def test_old_and_new_indexes_visible_only_at_publication(self):
        self.publication_scenario(break_atomicity=False)

    def test_same_scenario_detects_partial_write(self):
        with self.assertRaises(json.JSONDecodeError):
            self.publication_scenario(break_atomicity=True)

    def test_normal_publication_failures_preserve_previous_bytes(self):
        build_index(self.config)
        original = self.index.read_bytes()
        self.document.write_text("# Handbook\n\nnewmarker\n")
        for reindex in (False, True):
            for point in ("mkstemp", "fdopen", "write", "fsync", "replace"):
                with self.subTest(reindex=reindex, point=point):
                    old_mkstemp, old_fdopen = tempfile.mkstemp, os.fdopen
                    fds = []

                    def capture_fd(*args, **kwargs):
                        fd, name = old_mkstemp(*args, **kwargs)
                        fds.append(fd)
                        return fd, name

                    class FailingWriter:
                        def __init__(self, fd, *args, **kwargs):
                            self.stream = old_fdopen(fd, *args, **kwargs)

                        def __enter__(self):
                            return self

                        def __exit__(self, *exc):
                            self.stream.close()

                        def write(self, text):
                            raise OSError("simulated write failure")

                    with ExitStack() as patches:
                        patches.enter_context(patch("rag.lite.tempfile.mkstemp", side_effect=capture_fd))
                        target = {
                            "mkstemp": "tempfile.mkstemp", "fdopen": "os.fdopen",
                            "write": "os.fdopen", "fsync": "os.fsync", "replace": "os.replace",
                        }[point]
                        effect = FailingWriter if point == "write" else OSError("simulated " + point)
                        patches.enter_context(patch("rag.lite." + target, side_effect=effect))
                        with self.assertRaises(OSError):
                            build_index(self.config, reindex=reindex)
                    self.assertEqual(self.index.read_bytes(), original)
                    self.assert_search_hit("originalmarker")
                    self.assertEqual(list(self.storage.glob(".index_*")), [])
                    for fd in fds:
                        with self.assertRaises(OSError):
                            os.fstat(fd)

    def test_failed_rebuild_does_not_serve_previous_version_of_blocked_source(self):
        build_index(self.config)
        self.assert_search_hit("originalmarker")
        safe = self.document.with_name("safe.md")
        safe.write_text("# Safe\n\nsafemarker\n")
        self.document.write_text("# Synthetic fixture\n\napi_key=" + "synthetic" * 4 + "123\n")
        self.assertEqual(check_project_secrets(self.config)["blocked_count"], 1)
        with patch("rag.lite.os.replace", side_effect=OSError("simulated publication failure")):
            with self.assertRaisesRegex(OSError, "simulated publication failure"):
                build_index(self.config, reindex=True)
        with self.assertRaises(FileNotFoundError):
            search_index(self.project, "originalmarker")
        reply = McpServer(active_project=self.project).handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "search_docs", "arguments": {"query": "originalmarker"}}}
        )
        self.assertTrue(reply["result"]["isError"])
        self.assertNotIn("originalmarker", json.dumps(reply))
        self.assertEqual(read_project_doc(self.project, "docs/safe.md")["source_path"], "docs/safe.md")
        build_index(self.config)
        self.assertEqual(search_index(self.project, "originalmarker")["results"], [])
        self.assertEqual(search_index(self.project, "safemarker")["results"][0]["source_path"], "docs/safe.md")

    def test_read_source_and_rebuild_work_with_corrupted_index(self):
        for malformed in (b"", b'{"partial":', bytes([255, 254, 1])):
            with self.subTest(malformed=malformed):
                build_index(self.config)
                self.index.write_bytes(malformed)
                self.assertEqual(read_project_doc(self.project, "docs/README.md")["source_path"], "docs/README.md")
                with self.assertRaises((ValueError, UnicodeError)):
                    search_index(self.project, "originalmarker")
                build_index(self.config, reindex=True)
                self.assert_search_hit("originalmarker")

    def test_index_for_previous_checkout_cannot_be_searched(self):
        build_index(self.config)
        new_root = self.config.root.with_name("new-checkout")
        new_root.mkdir()
        rebound = replace(self.config, root=new_root, root_source=str(new_root))
        with patch("rag.lite.get_project_config", return_value=rebound):
            with self.assertRaisesRegex(ValueError, "current project binding"):
                search_index(self.project, "originalmarker")

    def test_index_alias_to_another_local_artifact_is_refused(self):
        build_index(self.config)
        separate = self.index.with_name("other.json")
        self.index.rename(separate)
        self.index.symlink_to(separate)
        with self.assertRaisesRegex(ValueError, "artifact path"):
            search_index(self.project, "originalmarker")
        self.assertTrue(separate.is_file())
