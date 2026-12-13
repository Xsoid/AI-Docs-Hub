from __future__ import annotations

import json
import os
import runpy
import tempfile
import threading
import unittest
from contextlib import ExitStack
from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest.mock import patch

from mcp.server import McpServer
from rag.config import HUB_ROOT, ProjectConfig
from rag.decision_engine import DecisionEngine
from rag.lite import build_index, check_project_secrets, load_index, lookup_current_docs, read_project_doc, search_index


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
        stack.enter_context(patch.dict(os.environ, {"MCP_AUDIT_DIR": str(base / "audit")}))
        for target in ("rag.config.INDEX_DIR", "rag.lite.INDEX_DIR", "rag.logging.INDEX_DIR"):
            stack.enter_context(patch(target, self.storage))
        for target in ("rag.lite.get_project_config", "mcp.server.get_project_config", "rag.context_freshness.get_project_config"):
            stack.enter_context(patch(target, return_value=self.config))
        stack.enter_context(patch("rag.context_freshness.SNAPSHOT_DIR", base / "snapshots"))
        stack.enter_context(patch("rag.decision_engine.DecisionEngine", partial(DecisionEngine, storage_dir=base / "decision-engine")))
        self.index = self.config.index_path
        self.project = self.config.project

    def assert_search_hit(self, marker):
        [result] = search_index(self.project, marker)["results"]
        self.assertEqual(result["source_path"], "docs/README.md")
        self.assertIn(marker, result["snippet"])

    def publication_scenario(self, *, break_atomicity: bool):
        old_index = build_index(self.config)
        self.document.write_text("# Handbook\n\nnewmarker\n")
        expected = build_index(self.config)
        self.index.write_text(json.dumps(old_index))
        paused = threading.Event()
        resume = threading.Event()
        errors = []
        replace = os.replace

        def pause_before_replace(src, dst):
            candidate = json.loads(Path(src).read_text())
            self.assertEqual({**candidate, "indexed_at": expected["indexed_at"]}, expected)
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
                self.assertEqual(load_index(self.project), old_index)
                self.assert_search_hit("originalmarker")
            finally:
                resume.set()
                thread.join(5)
                self.assertFalse(thread.is_alive(), "writer did not finish")
                self.assertEqual(errors, [])
        self.assertEqual({**load_index(self.project), "indexed_at": expected["indexed_at"]}, expected)
        self.assert_search_hit("newmarker")
        self.assertEqual(search_index(self.project, "originalmarker")["results"], [])

    def test_old_and_new_indexes_visible_only_at_publication(self):
        self.publication_scenario(break_atomicity=False)

    def test_same_scenario_detects_partial_write(self):
        with self.assertRaisesRegex(ValueError, "Invalid project index"):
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

    def assert_index_withdrawn(self):
        self.assertFalse(self.index.exists())
        with self.assertRaises(FileNotFoundError):
            search_index(self.project, "originalmarker")
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "search_docs", "arguments": {"query": "originalmarker"}}}
        reply = McpServer(active_project=self.project).handle_request(request)
        self.assertTrue(reply["result"]["isError"])

    def test_confirmed_block_withdraws_index_even_if_next_source_disappears(self):
        later = self.document.with_name("z-later.md")
        later.write_text("# Later\n\nsafemarker\n")
        build_index(self.config)
        real_read = Path.read_bytes

        def read(path):
            if path == later:
                raise FileNotFoundError("source disappeared while scanning")
            return real_read(path)

        with patch("rag.lite.scan_text_for_secrets", return_value=[{"kind": "synthetic_block", "line": 1}]):
            with patch.object(Path, "read_bytes", read):
                with self.assertRaisesRegex(FileNotFoundError, "source disappeared"):
                    build_index(self.config, reindex=True)
        self.assert_index_withdrawn()
        build_index(self.config)
        self.assert_search_hit("originalmarker")

    def test_repair_withdraws_before_excluding_and_keeps_index_unavailable_on_failure(self):
        build_index(self.config)
        fixture = runpy.run_path(str(HUB_ROOT / "scripts/apply-fix"))
        action = fixture["action_project_repair"]
        rebound = replace(self.config, exclude=["docs/README.md"])

        def exclude(project, paths):
            self.assertEqual((project, paths), (self.project, ["docs/README.md"]))
            self.assertFalse(self.index.exists())
            return paths

        def run_action(argv, *, timeout):
            if str(argv[1]).endswith("index-project"):
                with patch("rag.lite.os.replace", side_effect=OSError("publication failed")):
                    build_index(rebound, reindex=True)
            return {"returncode": 0, "stdout": "", "stderr": ""}

        with patch("rag.lite.scan_text_for_secrets", return_value=[{"kind": "synthetic_block", "line": 1}]):
            with patch("rag.project_config_editor.exclude_project_paths", side_effect=exclude):
                with patch.dict(action.__globals__, {"validate_project": lambda _: self.config, "command_result": run_action}):
                    with self.assertRaisesRegex(OSError, "publication failed"):
                        action(self.project)
        self.assert_index_withdrawn()
        build_index(rebound)
        self.assertEqual(search_index(self.project, "originalmarker")["results"], [])

    def test_inconsistent_index_is_rejected_without_consulting_source_bytes(self):
        safe = self.document.with_name("safe.md")
        safe.write_text("# Safe\n\nsafemarker\n")
        index = build_index(self.config)
        self.document.write_text("# Handbook\n\nupdatedmarker\n")
        self.assert_search_hit("originalmarker")
        for change in ("path", "digest", "missing_document", "missing_chunk"):
            with self.subTest(change=change):
                corrupted = json.loads(json.dumps(index))
                if change == "path":
                    corrupted["chunks"][0]["source_path"] = "docs/safe.md"
                elif change == "digest":
                    corrupted["chunks"][0]["content_hash"] = "0" * 64
                elif change == "missing_document":
                    corrupted["documents"].pop()
                    corrupted["documents_count"] -= 1
                else:
                    corrupted["chunks"].pop()
                    corrupted["chunks_count"] -= 1
                self.index.write_text(json.dumps(corrupted))
                with self.assertRaisesRegex(ValueError, "Invalid project index"):
                    search_index(self.project, "originalmarker")

    def test_interrupted_scan_without_block_preserves_old_index(self):
        build_index(self.config)
        original = self.index.read_bytes()
        with patch("rag.lite._read_text", side_effect=FileNotFoundError("source disappeared")):
            with self.assertRaisesRegex(FileNotFoundError, "source disappeared"):
                build_index(self.config, reindex=True)
        self.assertEqual(self.index.read_bytes(), original)
        self.assert_search_hit("originalmarker")

    def index_status_views(self):
        status = runpy.run_path(str(HUB_ROOT / "scripts/hub-status"))
        diagnostics = status["rag_project_statuses"]
        with patch.dict(diagnostics.__globals__, {"real_project_configs": lambda: [self.config]}):
            projects, warnings, errors = diagnostics()
        pages = runpy.run_path(str(HUB_ROOT / "scripts/generate-project-pages"))
        context = self.mcp_call("get_project_context")["documentation"]
        return projects[0], warnings, errors, context, pages["render_project_page"](self.config)

    def mcp_call(self, tool, **arguments):
        reply = McpServer(active_project=self.project).handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": tool, "arguments": arguments}}
        )
        result = reply["result"]
        self.assertFalse(result["isError"], result["structuredContent"])
        return result["structuredContent"]

    def test_mcp_context_reports_corrupt_index_as_unavailable(self):
        build_index(self.config)
        original = self.index.read_bytes()
        baseline = self.mcp_call("capture_project_context")
        self.assertEqual(baseline["components"]["docs_index"]["status"], "available")
        marker = b"originalmarker"
        self.assertEqual(original.count(marker), 1)
        damaged = bytearray(original)
        damaged[original.index(marker) + 2] ^= 1
        for corrupted in (b"[]", b"null", damaged):
            with self.subTest(corrupted=type(corrupted).__name__ if len(corrupted) > 4 else corrupted):
                self.index.write_bytes(corrupted)
                context = self.mcp_call("get_project_context")
                self.assertEqual(context["documentation"]["status"], "invalid")
                self.assertIn("index_project", context["recommended_next_tools"])
                captured = self.mcp_call("capture_project_context")
                docs = captured["components"]["docs_index"]
                self.assertEqual((docs["status"], docs["fingerprint"]), ("unavailable", None))
                checked = self.mcp_call("check_project_context", snapshot_id=baseline["snapshot_id"])
                self.assertIn("docs_index", checked["unknown_components"])
                self.assertNotIn("docs_index", checked["unchanged_components"])

    def test_mcp_context_uses_one_index_across_atomic_replacement(self):
        build_index(self.config)
        old_bytes = self.index.read_bytes()
        # Establish both real versions without changing project sources during
        # the simulated read, so only the index can affect the fingerprint.
        self.document.with_name("more.md").write_text("# More\n\nmoremarker\n")
        build_index(self.config, reindex=True)
        new_bytes = self.index.read_bytes()
        new = self.mcp_call("get_project_context")
        self.index.write_bytes(old_bytes)
        old = self.mcp_call("get_project_context")
        self.assertNotEqual(old["context_fingerprint"], new["context_fingerprint"])
        self.assertEqual(old["documentation"]["documents_count"], 1)
        self.assertEqual(new["documentation"]["documents_count"], 2)

        candidate = self.index.with_name("next-index")
        candidate.write_bytes(new_bytes)
        original_read = Path.read_text
        reads = []

        def replace_after_read(path, *args, **kwargs):
            result = original_read(path, *args, **kwargs)
            if path == self.index:
                reads.append(path)
                if len(reads) == 1:
                    os.replace(candidate, self.index)
            return result

        with patch.object(Path, "read_text", replace_after_read):
            during = self.mcp_call("get_project_context")
        self.assertEqual(reads, [self.index])
        self.assertEqual(during["documentation"], old["documentation"])
        self.assertEqual(during["context_fingerprint"], old["context_fingerprint"])
        self.assertEqual(self.mcp_call("get_project_context")["context_fingerprint"], new["context_fingerprint"])

    def test_status_and_generated_page_handle_non_utf8_index(self):
        build_index(self.config)
        self.index.write_bytes(bytes([255, 254, 1]))
        status, _, errors, context, page = self.index_status_views()
        self.assertEqual(status["status"], "error")
        self.assertIn("UTF-8", errors[0]["message"])
        self.assertIn("reindex", status["next_step"])
        self.assertEqual(context["status"], "invalid")
        self.assertIn("index invalid", page)

    def test_changed_chunk_bit_is_rejected_by_all_index_readers(self):
        original = build_index(self.config)
        before = self.index.read_bytes()
        marker = b"originalmarker"
        self.assertEqual(before.count(marker), 1)
        damaged = bytearray(before)
        damaged[before.index(marker) + 2] ^= 1
        self.assertEqual(sum((a ^ b).bit_count() for a, b in zip(before, damaged)), 1)
        self.assertEqual(json.loads(damaged)["documents"], original["documents"])
        self.index.write_bytes(damaged)
        with patch("rag.lite._read_text", side_effect=AssertionError("unexpected source read")):
            with self.assertRaisesRegex(ValueError, "make reindex"):
                search_index(self.project, "handbook")
            found = lookup_current_docs(self.config, "handbook")
            self.assertEqual((found["status"], found["results"]), ("invalid", []))
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "search_docs", "arguments": {"query": "handbook"}}}
        reply = McpServer(active_project=self.project).handle_request(request)
        self.assertTrue(reply["result"]["isError"])
        self.assertNotIn("orhginalmarker", json.dumps(reply))
        self.assert_invalid_index_views()
        build_index(self.config, reindex=True)
        self.assert_search_hit("originalmarker")

    def assert_invalid_index_views(self):
        status, _, errors, context, page = self.index_status_views()
        self.assertEqual((status["status"], status["indexed"]), ("error", False))
        self.assertIn("reindex", status["next_step"])
        self.assertTrue(errors)
        self.assertEqual((context["status"], context["recommendation"]), ("invalid", "index_project"))
        self.assertIn("index invalid", page)
        self.assertIn("make reindex", page)

    def test_diagnostics_and_search_agree_on_malformed_structure(self):
        index = build_index(self.config)
        for label in ("null_counts", "wrong_source", "root_array", "no_checksum", "bad_scan_count"):
            with self.subTest(label=label):
                malformed = json.loads(json.dumps(index))
                if label == "null_counts":
                    malformed["chunks_count"] = None
                elif label == "wrong_source":
                    malformed["chunks"][0]["source_path"] = "docs/other.md"
                elif label == "root_array":
                    malformed = []
                elif label == "no_checksum":
                    del malformed["chunks"][0]["chunk_checksum"]
                else:
                    malformed["security"]["secret_scan"]["blocked_count"] = None
                self.index.write_text(json.dumps(malformed))
                with self.assertRaises(ValueError):
                    search_index(self.project, "originalmarker")
                self.assert_invalid_index_views()

    def test_legacy_index_is_readable_and_rebuild_enables_checksums(self):
        index = build_index(self.config)
        index["schema_version"] = 1
        for chunk in index["chunks"]:
            del chunk["chunk_checksum"]
        self.index.write_text(json.dumps(index))
        self.assert_search_hit("originalmarker")
        self.assertEqual(lookup_current_docs(self.config, "originalmarker")["integrity"], "legacy_unverified")
        status, warnings, errors, context, page = self.index_status_views()
        self.assertEqual(status["integrity"], "legacy_unverified")
        self.assertEqual(context["integrity"], "legacy_unverified")
        self.assertEqual(context["recommendation"], "index_project")
        self.assertTrue(warnings)
        self.assertFalse(errors)
        self.assertIn("no chunk checksums", page)
        self.assertEqual(build_index(self.config, reindex=True)["schema_version"], 2)
        self.assertEqual(lookup_current_docs(self.config, "originalmarker")["integrity"], "verified")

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
