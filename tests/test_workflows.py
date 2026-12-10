import contextlib
import datetime as dt
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engram import cli, dreaming_check
from engram.lint import lint_vault
from engram.mcp_server import EngramMCPServer
from engram.types import EmbedConfig
from engram.vault import init_vault, write_atlas


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.vault = Path(temp.name) / "vault"
        init_vault(self.vault, ["projects"], init_git=False)

    def note(self, path, kind, body, status="active"):
        path = self.vault / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\ntitle: Release checks\nkind: {kind}\nsummary: Verify the release\n"
                        f"updated: 2024-01-01\nstatus: {status}\n---\n{body}\n", encoding="utf-8")

    def test_oversized_active_utf8_content_only(self):
        equal = "한" * 4000
        self.note("memories/projects/equal.md", "workflow", equal + "\n\n## History\n" + equal)
        self.note("memories/projects/large.md", "workflow", equal + "a")
        self.note("lenses/large.md", "lens", equal + "ab")
        self.note("dormant/projects/old.md", "workflow", equal + "abc")
        self.note("memories/projects/retired.md", "workflow", equal + "abcd", "dormant")
        issues = lint_vault(self.vault, today="2025-01-01")
        large = {i.path: (i.severity, i.message) for i in issues if i.code == "MEMORY_TOO_LARGE"}
        self.assertEqual(set(large), {"memories/projects/large.md", "lenses/large.md"})
        self.assertEqual(large["memories/projects/large.md"][0], "warning")
        self.assertIn("12001 bytes (> 12000)", large["memories/projects/large.md"][1])
        self.assertTrue(any(i.code == "STALE_MEMORY" and i.path.endswith("/equal.md") for i in issues))
        self.assertFalse(any(i.code == "MISSING_REVIEW_BY" for i in issues))
        self.assertFalse(any(i.code == "MEMORY_TOO_LARGE" for i in lint_vault(self.vault, max_memory_bytes=12002)))

    def test_size_warning_allows_lint_success_and_does_not_wake_writer(self):
        self.note("memories/projects/large.md", "workflow", "a" * 12001)
        write_atlas(self.vault)
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = cli.main(["--vault", str(self.vault), "--no-embed", "lint"])
        self.assertEqual(code, 0)
        self.assertIn("MEMORY_TOO_LARGE", stream.getvalue())

        class Monday(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 1, 5, 12, tzinfo=tz)

        stream = io.StringIO()
        with patch.object(dreaming_check.dt, "datetime", Monday), \
             patch.object(dreaming_check, "backup_health", return_value={"backup_error": None}), \
             contextlib.redirect_stdout(stream):
            dreaming_check.check_vault(self.vault)
        report = json.loads(stream.getvalue())
        self.assertEqual(report["oversized_memories"], 1)
        self.assertFalse(report["wakeAgent"])

    def test_workflow_capture_and_filtered_search_in_both_writing_modes(self):
        self.note("memories/projects/checklist.md", "workflow", "release checklist")
        self.note("memories/projects/reference.md", "reference", "release reference")
        for mode in ("capture", "rw"):
            server = EngramMCPServer(self.vault, mode=mode, embed_config=EmbedConfig(enabled=False))
            defs = server.handle_message({"method": "tools/list", "id": 1})["result"]["tools"]
            for tool in defs:
                self.assertIn("workflow", tool["inputSchema"]["properties"]["kind"]["enum"])
            cap = server.call_tool("mem_capture", {"text": "release checklist for " + mode, "kind": "workflow"})
            hits = server.call_tool("mem_context", {"query": "release", "kind": "workflow"})["hits"]
            self.assertTrue(all(h["kind"] == "workflow" for h in hits))
            self.assertTrue({cap["trace_id"], "projects/checklist"}.issubset({h["id"] for h in hits}))
            if mode == "capture":
                with self.assertRaises(PermissionError):
                    server.call_tool("mem_capture", {"text": "release approval", "kind": "decision"})
                self.assertNotIn("stakes", defs[1]["inputSchema"]["properties"])
