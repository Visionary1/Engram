import array
import contextlib
import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from engram.cli import main
from engram.context import compact_json
from engram.lint import lint_vault
from engram.mcp_server import EngramMCPServer
from engram.types import EmbedConfig
from engram.vault import init_vault, load_capture, load_doc, write_capture


class OriginTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        init_vault(self.root, ["work"], init_git=False)
        cfg = EmbedConfig(enabled=False)
        self.rw = EngramMCPServer(self.root, embed_config=cfg)
        self.ro = EngramMCPServer(self.root, mode="ro", embed_config=cfg)

    def doc(self, stem, field="", body="Searchable observation"):
        path = self.root / "nodes/work" / (stem + ".md")
        path.write_text(f"---\ntitle: {stem}\nkind: entity\nsummary: Searchable summary\n"
                        f"updated: 2026-01-01\nsource_ref: case-file\n{field}---\n{body}")
        return path

    def imported(self, stem, **fields):
        path = self.root / "captures/inbox" / (stem + ".json")
        path.write_text(json.dumps({"text": "Searchable capture", **fields}))
        return path

    def test_capture_cli_schema_and_public_reads_roundtrip(self):
        label = "채" * 190 + '🪐"\\x123456'  # 200 codepoints, including JSON escapes.
        self.assertEqual(len(label), 200)
        args = ["--vault", str(self.root), "--no-embed", "capture", "Searchable capture",
                "--source-chat", "  " + label + "  "]
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(main(args), 0)
        saved = json.loads(stdout.getvalue())
        self.assertEqual(saved["source_chat"], label)
        self.assertEqual(json.loads((self.root / saved["rel_path"]).read_text())["source_chat"], label)
        self.doc("document", "source_chat: " + json.dumps(label, ensure_ascii=False) + "\n")
        ids = [saved["capture_id"], "work/document"]
        doc = self.ro.read({"id": ids[1]})
        self.assertEqual((doc["source_ref"], doc["source_chat"]), ("case-file", label))
        self.assertEqual(self.ro.read({"id": ids[0]})["source_chat"], label)
        source = self.rw.handle_message({"method": "tools/list", "id": 1})["result"]["tools"][1]["inputSchema"]
        self.assertEqual(source["properties"]["source_chat"]["type"], "string")
        self.assertNotIn("source_chat", source["required"])
        for maximum in (2000, 32000):
            reply = self.ro.handle_message({"method": "tools/call", "id": "출처",
                                            "params": {"name": "mem_context", "arguments": {
                                                "orient": True, "ids": ids, "query": "searchable",
                                                "max_bytes": maximum}}})
            self.assertLessEqual(len(compact_json(reply).encode("utf-8")) + 1, maximum)
            self.assertFalse(reply["result"]["isError"])
            payload = json.loads(reply["result"]["content"][0]["text"])
            for rows in (payload["items"], payload["hits"], payload["orient"]["pending_recent"]):
                self.assertTrue(all(row["source_chat"] == label for row in rows))
            if maximum == 32000:
                self.assertCountEqual([row["id"] for row in payload["items"]], ids)
                self.assertCountEqual([row["id"] for row in payload["hits"]], ids)
                self.assertEqual(payload["orient"]["pending_recent"][0]["id"], ids[0])

    def test_missing_and_legacy_null_are_omitted(self):
        cap = self.rw.capture({"text": "Searchable legacy capture"})
        self.assertNotIn("source_chat", cap)
        self.assertNotIn("source_chat", json.loads((self.root / cap["rel_path"]).read_text()))
        self.imported("imported", source_chat=None)
        self.doc("legacy", "source_chat: null\n")
        self.doc("untagged")
        ids = [cap["capture_id"], "imported", "work/legacy", "work/untagged"]
        for item_id in ids:
            self.assertNotIn("source_chat", self.ro.read({"id": item_id}))
        out = self.ro.call_tool("mem_context", {"orient": True, "ids": ids, "query": "Searchable"})
        self.assertCountEqual([r["id"] for r in out["hits"]], ids)
        for row in out["items"] + out["hits"] + out["orient"]["pending_recent"]:
            self.assertNotIn("source_chat", row)

    def test_invalid_capture_inputs_and_persisted_values(self):
        invalid = [1, {}, [], False, "", "   ", "a" * 201, "a\x00b", "a\x7fb", "a\nb",
                   "a\t", "\ra", "a\u0085b", "a\u2028b", "a\u2029b", "a\ud800"]
        for value in [None, *invalid]:
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "source_chat"):
                self.rw.call_tool("mem_capture", {"text": "Example", "source_chat": value})
        self.assertFalse(list((self.root / "captures/inbox").iterdir()))
        for i, value in enumerate(invalid):
            self.imported(f"bad{i}", source_chat=value)
        issues = lint_vault(self.root, check_duplicates=False)
        self.assertCountEqual([issue.path for issue in issues if issue.code == "BAD_CAPTURE"],
                              [f"captures/inbox/bad{i}.json" for i in range(len(invalid))])

    def test_frontmatter_validation_including_multiline_and_controls(self):
        invalid = ["true", "123", "[]", "{}", "\n- item", "|\n  line one\n  line two", "plain\n  more",
                   '"one\ntwo"', '"one\\ntwo"', '"a\u2028b"', 'a\u2029b', 'end\x01',
                   '"  "', "x" * 201, "'label'\nsource_chat: second"]
        for i, value in enumerate(invalid):
            self.doc(f"bad{i}", f"source_chat: {value}\n")
        for i, value in enumerate(["", "null", '""', '"123"', "'short name' # why"]):
            self.doc(f"good{i}", f"source_chat: {value}\n")
        self.assertEqual(self.ro.read({"id": "work/good3"})["source_chat"], "123")
        issues = lint_vault(self.root, check_duplicates=False)
        self.assertCountEqual([issue.path for issue in issues if issue.code == "BAD_FRONTMATTER"],
                              [f"nodes/work/bad{i}.md" for i in range(len(invalid))])

    def test_quoted_frontmatter_requires_a_complete_scalar(self):
        invalid = ['"first" second', "'first' second", '"first"#adjacent', "'first'#adjacent",
                   "'" * 3, '"unterminated', "'unterminated"]
        for i, value in enumerate(invalid):
            path = self.doc(f"malformed{i}", f"source_chat: {value}\n")
            self.assertIsNone(load_doc(self.root, path).source_chat)
        valid = [(' "first"  ', "first"), ("'first'  # fine", "first"),
                 ('"one\\"two" \t# fine  ', 'one"two'), ("'don''t'  \t", "don't")]
        for i, (value, expected) in enumerate(valid):
            path = self.doc(f"quoted{i}", f"source_chat: {value}\n")
            self.assertEqual(load_doc(self.root, path).source_chat, expected)
        issues = lint_vault(self.root, check_duplicates=False)
        self.assertCountEqual([issue.path for issue in issues if issue.code == "BAD_FRONTMATTER"],
                              [f"nodes/work/malformed{i}.md" for i in range(len(invalid))])

    def test_new_origin_enriches_dedup_and_leaves_embedding_input_unchanged(self):
        path = self.doc("observation", body="Observation alpha")
        original_hash = load_doc(self.root, path).content_hash
        self.doc("observation", "source_chat: meeting-one\n", body="Observation alpha")
        self.assertEqual(load_doc(self.root, path).content_hash, original_hash)
        capture = self.rw.capture
        self.assertTrue(capture({"text": "Observation alpha", "source_chat": "meeting-one"})["deduped"])
        second = capture({"text": "Observation alpha", "source_chat": "meeting-two"})
        self.assertFalse(second["deduped"])
        self.assertTrue(capture({"text": "Observation alpha", "source_chat": " meeting-two "})["deduped"])
        self.assertTrue(capture({"text": "Observation alpha"})["deduped"])
        legacy = write_capture(self.root, mode="rw", text="Unlabelled event")
        enriched = capture({"text": legacy.text, "source_chat": "meeting-three"})
        self.assertFalse(enriched["deduped"])
        self.assertEqual(load_capture(self.root, self.root / enriched["rel_path"]).content_hash, legacy.content_hash)
        self.assertFalse(self.ro.recall({"query": "meeting-three"})["hits"])

    def check_v4_upgrade(self, rebuild):
        self.doc("old", "source_chat: existing-chat\n")
        self.imported("note", source_chat="first-chat")
        self.rw.index.sync()
        db_path = self.rw.index.db_path
        vec = array.array("f", [1.0, 0.0]).tobytes()
        query_rows = [(hashlib.sha256(term.encode()).digest(), "model", 2, vec, last_used)
                      for term, last_used in (("first", 8), ("last", 31))]
        with contextlib.closing(sqlite3.connect(db_path)) as db, db:
            # Real v4 table shapes and complete v4 manifest stamps for both records.
            for table in ("docs", "captures"):
                db.execute(f"ALTER TABLE {table} DROP COLUMN source_chat")
            db.execute("UPDATE schema_meta SET value='4' WHERE key='schema_version'")
            hashes = db.execute("SELECT content_hash FROM docs UNION SELECT content_hash FROM captures").fetchall()
            doc_rows = [(h, "model", 2, vec) for h, in hashes]
            db.executemany("INSERT INTO embedding_cache VALUES (?, ?, ?, ?)", doc_rows)
            db.executemany("INSERT INTO query_embedding_cache VALUES (?, ?, ?, ?, ?)", query_rows)

        # One unchanged document and a capture edited since the recorded manifest.
        self.imported("note", source_chat="edited-chat")
        def cache_files():
            return {p.name: (p.read_bytes(), p.stat().st_mtime_ns)
                    for p in db_path.parent.iterdir() if p.is_file()}
        before = cache_files()
        expected = {"work/old": "existing-chat", "note": "edited-chat"}
        def origins():
            return {r["id"]: r["source_chat"] for r in self.ro.recall({"query": "searchable"})["hits"]}
        self.assertEqual(origins(), expected)
        self.assertEqual(cache_files(), before)
        self.assertEqual(self.rw.index.sync(force_rebuild=rebuild)["scan_errors"], [])
        self.assertEqual(origins(), expected)
        with contextlib.closing(sqlite3.connect(db_path)) as db:
            self.assertEqual(db.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone(), ("5",))
            self.assertEqual(db.execute("SELECT source_chat FROM docs").fetchone(), ("existing-chat",))
            self.assertEqual(db.execute("SELECT source_chat FROM captures").fetchone(), ("edited-chat",))
            self.assertCountEqual(db.execute("SELECT * FROM embedding_cache").fetchall(), doc_rows)
            self.assertCountEqual(db.execute("SELECT * FROM query_embedding_cache").fetchall(), query_rows)

    def test_v4_upgrade(self):
        self.check_v4_upgrade(False)

    def test_v4_forced_rebuild(self):
        self.check_v4_upgrade(True)
