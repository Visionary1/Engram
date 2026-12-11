import json
import os
import subprocess
import sys
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from engram.lint import lint_vault
from engram.mcp_server import EngramMCPServer
from engram.types import EmbedConfig
from engram.vault import init_vault, load_memory, write_atlas


class SourceTraceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.vault = Path(tmp.name, "vault")
        init_vault(self.vault, ["demo"], init_git=False)
        self.server = EngramMCPServer(self.vault, embed_config=EmbedConfig(enabled=False))
        self.note = self.vault / "memories/demo/note.md"

    def write_note(self, extra="", name=None):
        path = name or self.note
        path.write_text("---\ntitle: Note\nkind: entity\nupdated: 2026-12-01\nsummary: Example\n"
                        + extra + "---\nExample conclusion.\n", encoding="utf-8")

    def trace(self, path, trace_id, body):
        path = self.vault / "traces" / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"trace_id": trace_id, "text": body}), encoding="utf-8")

    def codes(self):
        return {i.code for i in lint_vault(self.vault) if i.severity == "error"}

    def context(self, **args):
        packet = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                  "params": {"name": "mem_context", "arguments": args}}
        reply = self.server.handle_message(packet)["result"]
        self.assertFalse(reply["isError"], reply)
        return json.loads(reply["content"][0]["text"])

    def test_links_survive_move_without_embedding_or_default_search_changes(self):
        self.write_note()
        original = load_memory(self.vault, self.note).content_hash
        self.assertNotIn("source_trace_ids", self.context(ids=["demo/note"])["items"][0])
        self.trace("fresh/imported.json", "trc_b", "Nested source evidence")
        self.trace("settled/year/week/renamed.json", "trc_a", "Retired marker")
        self.write_note("source_trace_ids:\n  - trc_b\n  - 'trc_a'\n")
        write_atlas(self.vault)
        self.assertEqual(self.codes(), set())
        self.server.index.sync(embed_missing=False)
        with patch("engram.context.scan_traces_with_errors", side_effect=AssertionError("settled scan")):
            row = self.context(ids=["demo/note"])["items"][0]
            self.assertEqual(row["source_trace_ids"], ["trc_b", "trc_a"])
            self.assertNotIn("Retired marker", str(row))
            self.assertIn("error", self.context(ids=["trc_a"])["items"][0])
            self.assertEqual(self.context(ids=["trc_b"], include_history=True)["items"][0]["body"],
                             "Nested source evidence")
            self.assertFalse(self.context(query="Retired marker")["hits"])
        self.assertEqual(load_memory(self.vault, self.note).content_hash, original)
        (self.vault / "traces/fresh/imported.json").rename(self.vault / "traces/settled/year/imported.json")
        self.assertEqual(self.codes(), set())
        self.assertEqual([r["body"] for r in self.context(ids=["trc_a", "trc_b"], include_history=True)["items"]],
                         ["Retired marker", "Nested source evidence"])
        self.assertEqual(self.server.read({"id": "trc_b", "include_history": True})["text"], "Nested source evidence")
        self.server.index.sync(embed_missing=False)
        self.assertFalse(self.context(query="Retired marker", include_history=True)["hits"])
        with closing(sqlite3.connect(self.server.index.db_path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM traces").fetchone()[0], 0)

    def test_large_provenance_list_preserves_documents_and_reports_omissions(self):
        ids = [f"trc_20300101T000000Z_example_{i:032x}" for i in range(150)]
        self.write_note("source_trace_ids: " + json.dumps(ids) + "\n")
        self.write_note(name=self.note.with_name("second.md"))
        for maximum in (2000, 9000, 32000):
            with self.subTest(maximum=maximum):
                packet = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "mem_context", "arguments": {
                              "ids": ["demo/note", "demo/second"], "max_bytes": maximum}}}
                reply = self.server.handle_message(packet)
                wire = json.dumps(reply, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
                self.assertLessEqual(len(wire), maximum)
                data = json.loads(reply["result"]["content"][0]["text"])
                self.assertEqual([row["id"] for row in data["items"]], ["demo/note", "demo/second"])
                for row in data["items"]:
                    self.assertEqual(row["body"], "Example conclusion.")
                first = data["items"][0]
                visible = first["source_trace_ids"]
                self.assertTrue(visible)
                self.assertEqual(visible, ids[:len(visible)])
                if maximum == 32000:
                    self.assertEqual(visible, ids)
                    self.assertNotIn("source_trace_ids_omitted", first)
                    self.assertFalse(data["truncated"])
                else:
                    self.assertLess(len(visible), len(ids))
                    self.assertEqual(first["source_trace_ids_omitted"], len(ids) - len(visible))
                    self.assertTrue(data["truncated"])

    def test_invalid_and_missing_sources(self):
        self.trace("fresh/id.json", "trc_b", "An example")
        for value in ("scalar", "null", "['']", '[" a"]', "[false]", "[123]", "[a/b]", "['a\\b']",
                      "[a..b]", "[a b]", r'["a\u0000b"]', "[trc_b,trc_b]", "\n  - 0\n", "[a,,b]"):
            with self.subTest(value=value):
                self.write_note(f"source_trace_ids: {value}\n")
                self.assertIn("BAD_FRONTMATTER", self.codes())
        self.write_note("source_trace_ids: [trc_b, trc_a, trc_b]\n")
        self.assertEqual(load_memory(self.vault, self.note).source_trace_ids, ("trc_b", "trc_a"))
        self.write_note("source_trace_ids: [trc_b, trc_missing]\n")
        write_atlas(self.vault)
        self.assertEqual(self.codes(), {"BROKEN_SOURCE_TRACE"})
        self.write_note("status: dormant\nsource_trace_ids: [trc_missing]\n")
        write_atlas(self.vault)
        self.assertEqual(self.codes(), set())

    def test_fresh_wins_even_with_history_and_references_stay_within_the_vault(self):
        self.trace("fresh/first.json", "shared", "Current source")
        self.trace("settled/year/archive.json", "shared", "Older source")
        self.assertEqual(self.context(ids=["shared"], include_history=True)["items"][0]["body"], "Current source")
        self.assertEqual(self.server.read({"id": "shared", "include_history": True})["text"], "Current source")
        other = self.vault.parent / "other"
        init_vault(other, ["demo"], init_git=False)
        (other / "traces/settled/remote.json").write_text('{"trace_id":"external","text":"outside"}')
        self.write_note("source_trace_ids: [external]\n")
        write_atlas(self.vault)
        self.assertEqual(self.codes(), {"BROKEN_SOURCE_TRACE"})
        self.assertIn("error", self.context(ids=["external"], include_history=True)["items"][0])

    def cli_read(self, item, *, history=False):
        command = [sys.executable, "-B", "-m", "engram", "--vault", str(self.vault),
                   "--no-embed", "read", item]
        if history:
            command.append("--include-history")
        return subprocess.run(command, text=True, capture_output=True)

    def test_bare_trace_ids_are_exact_and_path_document_ids_keep_shorthand(self):
        for item in ("report.md", "report", ".ledger"):
            self.trace(f"fresh/import-{len(item)}.json", item, f"source for {item}")
        self.write_note("source_trace_ids: [report, report.md, .ledger]\n")
        write_atlas(self.vault)
        self.assertEqual(self.codes(), set())
        for history in (False, True):
            if history:
                for path in (self.vault / "traces/fresh").iterdir():
                    path.rename(self.vault / "traces/settled" / path.name)
            rows = self.context(ids=["report.md", "report", ".ledger", "demo/note.md"], include_history=history)["items"]
            for row, item in zip(rows, ("report.md", "report", ".ledger")):
                with self.subTest(item=item, history=history):
                    self.assertEqual((row["id"], row["body"]), (item, f"source for {item}"))
                    cli = self.cli_read(item, history=history)
                    self.assertEqual(cli.returncode, 0, cli.stderr)
                    self.assertEqual(json.loads(cli.stdout)["text"], row["body"])
            self.assertEqual(rows[-1]["id"], "demo/note")
            self.assertEqual(json.loads(self.cli_read("demo/note.md").stdout)["id"], "demo/note")

    def test_invalid_yaml_cannot_authorize_a_truncated_trace_id(self):
        self.trace("fresh/import.json", "sample", "A source")
        self.trace("fresh/other.json", "other", "Another source")
        self.trace("fresh/hash.json", "#b", "Hash source")
        for value in ("[sample] junk", "[sample]#junk", "[sample]\n   junk", "\n  - sample\n    rest",
                      "\n  - sample\n    - unrelated", "\n  - sample\n    rest\n  - other",
                      "[sample # comment, other]", '["sample" # comment, other]',
                      '[sample, "other]', "[sample, 'other]",
                      '[sample, "other" junk]', '[sample, "other"#junk]', "[sample, [other]",
                      "[sample,,other]", "[,sample]",
                      '\n  - sample\n  - "other', '\n  - sample\n  - "other" junk',
                      '\n  - "sample" # ok\x00bad',
                      "[sample]\x0b", "[sample] # ok\x00bad"):
            with self.subTest(value=value):
                self.write_note(f"source_trace_ids: {value}\n")
                write_atlas(self.vault)
                self.assertEqual(self.codes(), {"BAD_FRONTMATTER"})
                self.assertNotIn("source_trace_ids", self.context(ids=["demo/note"])["items"][0])
        for valid, expected in (("[sample]  # published source", ["sample"]),
                                ("[sample]\t# published", ["sample"]),
                                ("\t[sample]", ["sample"]),
                                ("[sample]\t", ["sample"]),
                                ("[sample,\tother]", ["sample", "other"]),
                                ("[sample,#b]", ["sample", "#b"]),
                                ("\t\n  - sample", ["sample"]),
                                ("\n  - sample\t# published", ["sample"]),
                                ("\n  - sample\t", ["sample"]),
                                ("\n  - sample # ok\tcomment", ["sample"]),
                                ("# ok\tcomment\n  - sample", ["sample"])):
            with self.subTest(valid=valid):
                self.write_note(f"source_trace_ids: {valid}\n")
                write_atlas(self.vault)
                self.assertEqual(self.codes(), set())
                self.assertEqual(self.context(ids=["demo/note"])["items"][0]["source_trace_ids"], expected)

    def test_incomplete_settled_scan_withholds_both_partial_hits_and_missing_claims(self):
        self.trace("settled/first.json", "shared", "Partial evidence")
        self.trace("settled/zzz.json", "shared", "Second copy")
        broken = self.vault / "traces/settled/zzz.json"
        for failure in ("malformed", "symlink"):
            if failure == "malformed":
                broken.write_text('{"trace_id":"shared","text":')
            else:
                broken.unlink()
                broken.symlink_to(self.vault / "traces/settled/first.json")
            result = self.context(ids=["shared", "missing"], include_history=True)
            self.assertTrue(result["scan_errors"])
            for row in result["items"]:
                with self.subTest(failure=failure, target=row["id"]):
                    self.assertIn("scan incomplete", row["error"].lower())
                    self.assertNotIn("body", row)
                    cli = self.cli_read(row["id"], history=True)
                    self.assertNotEqual(cli.returncode, 0)
                    self.assertIn("Scan incomplete", cli.stderr)
                    self.assertEqual(cli.stdout, "")

    def test_inspection_failure_only_suppresses_checks_using_that_inventory(self):
        self.write_note('source_trace_ids: ["trc_missing"]\n')
        (self.vault / "COMPASS.md").write_text("[[demo/missing]]\n")
        (self.vault / "ATLAS.md").write_text("# Stale atlas\n")
        checks = {"BROKEN_LINK", "ATLAS_DRIFT", "BROKEN_SOURCE_TRACE"}
        cases = {
            "memories/demo/.hidden": checks, "dormant/.hidden": checks, "lenses/.hidden": checks,
            "traces/settled/.hidden": checks, "traces/fresh/nested": checks, "traces/other": checks,
            "memories/demo/visible": {"BROKEN_SOURCE_TRACE"},
            "dormant/visible": {"ATLAS_DRIFT", "BROKEN_SOURCE_TRACE"},
            "traces/settled/visible": {"BROKEN_LINK", "ATLAS_DRIFT"},
        }
        for rel, expected in cases.items():
            with self.subTest(directory=rel):
                path = self.vault / rel
                path.mkdir()
                path.chmod(0)
                try:
                    if os.access(path, os.R_OK | os.X_OK):
                        self.skipTest("Directory permissions are not enforced for this user")
                    issues = lint_vault(self.vault)
                finally:
                    path.chmod(0o700)
                    path.rmdir()
                self.assertIn(("INSPECTION_BLOCKED", rel), {(i.code, i.path) for i in issues})
                self.assertEqual(checks & {i.code for i in issues}, expected)

    def test_blocked_history_does_not_prove_a_reference_is_missing(self):
        self.write_note("source_trace_ids: [trc_missing]\n")
        write_atlas(self.vault)
        blocked = self.vault / "traces/settled/locked"
        blocked.symlink_to(self.vault / "memories", target_is_directory=True)
        self.assertIn("INSPECTION_BLOCKED", self.codes())
        self.assertNotIn("BROKEN_SOURCE_TRACE", self.codes())
        result = self.context(ids=["trc_missing"], include_history=True)
        self.assertIn("INSPECTION_BLOCKED", {e["code"] for e in result["scan_errors"]})
        self.assertIn("error", result["items"][0])
