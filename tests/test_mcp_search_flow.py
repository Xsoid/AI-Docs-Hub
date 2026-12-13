from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from rag.config import HUB_ROOT


class McpSearchFlowTest(unittest.TestCase):
    def test_scoped_search_reads_a_real_temporary_index(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            configs = base / "projects"
            configs.mkdir()
            for name in ("alpha", "beta"):
                root = base / name
                root.mkdir()
                (root / "docs").mkdir()
                (configs / f"{name}.yaml").write_text(
                    f"schema_version: 1\nproject: {name}\nroot: {root}\n"
                    "docs_backend: standard\ninclude:\n  - docs/**/*.md\n",
                    encoding="utf-8",
                )
            alpha = base / "alpha" / "docs"
            (alpha / "deploy.md").write_text("# Worker handover\n\nDocumented worker handover.\n")
            (alpha / "notes.md").write_text("# Notes\n\nWorker dispatch has separate settings.\n")
            (alpha / "private-token.md").write_text("# Worker handover\n\nexcludedmarker\n")
            (alpha / "fixture.md").write_text("# Synthetic fixture\n\napi_key=" + "synthetic" * 4 + "123\n\nblockedmarker\n")
            (base / "beta/docs/other.md").write_text("# Worker handover\n\nbetamarker\n")

            def rpc(identifier, name, args):
                return {"jsonrpc": "2.0", "id": identifier, "method": "tools/call",
                        "params": {"name": name, "arguments": args}}

            requests = [
                {"jsonrpc": "2.0", "id": 0, "method": "initialize",
                 "params": {"protocolVersion": "2025-06-18", "capabilities": {}}},
                rpc(1, "index_project", {"confirm": True}),
                rpc(2, "search_docs", {"query": "worker handover"}),
                rpc(3, "search_docs", {"query": "blockedmarker excludedmarker betamarker"}),
                rpc(4, "search_docs", {"project": "beta", "query": "worker"}),
            ]
            isolation = """
import runpy, sys
from dataclasses import replace
from pathlib import Path
import rag.config as config
sandbox = Path(sys.argv.pop(1))
load = config.load_project_configs
config.load_project_configs = lambda: {
    key: replace(binding, config_path=config.HUB_ROOT / "configs/projects" / binding.config_path.name)
    for key, binding in load(sandbox).items()
}
sys.argv[0] = "mcp/server.py"
runpy.run_path("mcp/server.py", run_name="__main__")
"""
            storage = base / "storage"
            result = subprocess.run(
                [sys.executable, "-c", isolation, str(configs), "--project", "alpha"],
                input="\n".join(map(json.dumps, requests)) + "\n",
                cwd=HUB_ROOT, env={**os.environ, "HUB_STORAGE_DIR": str(storage),
                                   "MCP_AUDIT_DIR": str(storage / "audit")},
                text=True, capture_output=True, check=True, timeout=15,
            )
            results = {r["id"]: r["result"] for r in map(json.loads, result.stdout.splitlines())}
            self.assertFalse(results[1]["isError"], results[1]["structuredContent"])
            self.assertEqual(results[1]["structuredContent"]["documents_count"], 2)
            index_path = storage / "index/alpha.json"
            index = json.loads(index_path.read_text(encoding="utf-8"))
            self.assertEqual(index["security"]["skipped_source_files"], ["docs/fixture.md"])
            self.assertEqual({d["source_path"] for d in index["documents"]}, {"docs/deploy.md", "docs/notes.md"})
            hits = results[2]["structuredContent"]["results"]
            self.assertEqual(hits[0]["source_path"], "docs/deploy.md")
            self.assertIn("Documented worker handover", hits[0]["snippet"])
            self.assertEqual(results[3]["structuredContent"]["results"], [])
            self.assertTrue(results[4]["isError"])
            self.assertFalse((storage / "index/beta.json").exists())
