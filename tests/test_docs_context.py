from __future__ import annotations

import contextlib
import io
import json
import os
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rag.config import HUB_ROOT, ProjectConfig
from rag.lite import build_index


class DocsContextTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        root = base / "demo"
        root.mkdir()
        self.doc = root / "README.md"
        self.doc.write_text("# Maintenance\n\nCron restarts the worker.\n")
        self.config = ProjectConfig(
            "demo", "demo", "Demo", root, str(root), "standard", "mkdocs.yml",
            [{"path": "README.md", "type": "markdown"}], ["*.md"], ["private*"],
            [], HUB_ROOT / "configs/projects/example.yaml", {}, 1,
        )
        for name, value in {
            "rag.config.get_project_config": lambda _: self.config,
            "rag.config.INDEX_DIR": base / "index",
            "rag.lite.INDEX_DIR": base / "index",
            "rag.logging.INDEX_DIR": base / "index",
        }.items():
            patcher = patch(name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def cli(self):
        with patch("sys.argv", ["docs-context", "--project", "demo", "cron"]):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                with self.assertRaises(SystemExit) as result:
                    runpy.run_path(str(HUB_ROOT / "scripts/docs-context"), run_name="__main__")
        return result.exception.code, json.loads(output.getvalue())

    def test_missing_index_does_not_create_it(self):
        code, result = self.cli()
        self.assertEqual((code, result["status"], result["results"]), (2, "missing", []))
        self.assertFalse(self.config.index_path.exists())

    def test_fresh_results_include_source_and_do_not_rewrite_index(self):
        build_index(self.config)
        original = self.config.index_path.stat().st_mtime_ns
        code, result = self.cli()
        self.assertEqual((code, result["status"]), (0, "fresh"))
        self.assertEqual(result["results"][0]["source_path"], "README.md")
        self.assertIn("Cron", result["results"][0]["snippet"])
        self.assertEqual(self.config.index_path.stat().st_mtime_ns, original)

    def test_changed_content_with_same_mtime_is_stale(self):
        build_index(self.config)
        stat = self.doc.stat()
        self.doc.write_text("# Maintenance\n\nCron restarts the daemon.\n")
        os.utime(self.doc, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        code, result = self.cli()
        self.assertEqual((code, result["status"], result["results"]), (2, "stale", []))

    def test_added_and_removed_allowed_files_are_stale(self):
        build_index(self.config)
        extra = self.doc.with_name("notes.md")
        extra.write_text("# Notes\n\nCron runs daily.\n")
        self.assertEqual(self.cli()[1]["status"], "stale")
        extra.unlink()
        self.doc.unlink()
        self.assertEqual(self.cli()[1]["status"], "stale")

    def test_excluded_files_do_not_influence_results(self):
        build_index(self.config)
        self.doc.with_name("private.md").write_text("Cron private notes.\n")
        self.assertEqual(self.cli()[1]["status"], "fresh")
