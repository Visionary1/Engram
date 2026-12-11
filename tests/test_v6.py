import array
import contextlib
import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from engram.cli import main
from engram.mcp_server import EngramMCPServer
from engram.types import EmbedConfig
from engram.vault import extract_wikilinks, init_vault, iter_markdown_segments


class VocabularyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "example"

    def test_init_storage_and_both_mcp_contracts(self):
        with contextlib.redirect_stdout(None):
            self.assertEqual(main(["--vault", str(self.root), "init", "--no-git"]), 0)
        self.assertEqual({p.name for p in (self.root / "memories").iterdir()}, {"life", "reflections", "invest"})
        server = EngramMCPServer(self.root, embed_config=EmbedConfig(enabled=False))
        args = {"text": "Read the release checklist", "kind": "workflow"}
        stored = server.call_tool("mem_capture", args)
        self.assertTrue(stored["trace_id"].startswith("trc_"))
        path = self.root / "traces/fresh" / (stored["trace_id"] + ".json")
        self.assertEqual(json.loads(path.read_text())["trace_id"], stored["trace_id"])
        self.assertEqual(server.call_tool("mem_capture", args)["matched_source"], "fresh")
        row = {"ids": [stored["trace_id"]], "query": "checklist", "orient": True, "debug": True}
        result = server.call_tool("mem_context", row)
        self.assertEqual([result[k][0]["source_type"] for k in ("items", "hits")], ["trace", "trace"])
        orient = result["orient"]
        self.assertEqual(orient["fresh_recent"][0]["id"], stored["trace_id"])
        self.assertEqual(orient["fresh_count"], 1)
        self.assertIn("atlas_hint", orient)
        self.assertEqual((result["debug"]["total_memories"], result["debug"]["fresh_traces"]), (0, 1))

    def test_only_prose_links_enter_the_graph(self):
        body = ("[[life/alpha#section|title]] `[[life/literal]]`\n"
                "<code>[[life/hidden]]</code> then [[life/beta]]\n"
                "prefix <pre>[[life/snippet]]</pre> [[life/gamma]]\n"
                "$$ [[life/math]] $$\n"
                "```txt\n[[life/fence]]\n```\n"
                "\\[[life/escaped]] <!-- hidden\n\n[[life/comment]] -->\n")
        self.assertEqual("".join(s for s, _ in iter_markdown_segments(body)), body)
        self.assertEqual(extract_wikilinks(body), ("life/alpha", "life/beta", "life/gamma"))

    def test_first_literal_opener_owns_markers_inside_it(self):
        examples = [
            "Use `<!--` to open a comment. See [[life/live]].",
            "<!--\n```\nx\n```\n[[life/example]]\n-->\n[[life/live]]",
            "<!--\n```\n[[life/example]]\n--> [[life/live]]",
            "```md\n<!-- [[life/example]]\n```\n[[life/live]]",
            "Use `<!--` then <!-- [[life/example]] --> [[life/live]]",
            "Use `a <!--\nb` then [[life/live]]",
            "<!-- [[life/example]] ` --> [[life/live]]",
            "<code><!-- </code> -->[[life/example]]</code> [[life/live]]",
            "Use `<pre title='` to start, then [[life/live]]",
            "> - <pre>\n>   [[life/example]]\n> - sibling [[life/live]]",
            "- <!-- unmatched\n  [[life/example]]\n- next [[life/live]]",
        ]
        for example in examples:
            for eol in ["\n", "\r\n"]:
                body = example.replace("\n", eol)
                with self.subTest(body=body):
                    self.assertEqual("".join(s for s, _ in iter_markdown_segments(body)), body)
                    self.assertEqual(extract_wikilinks(body), ("life/live",))

    def test_inline_delimiters_never_pair_through_block_boundaries(self):
        for middle in ["```txt\n`\n```", "> - ```txt\n>   `\n>   ```",
                       "## Heading `closer", "$$\n`\n$$", "- last `", "    code: `"]:
            body = "Use ` once. [[life/live]]\n" + middle + "\n[[life/after]]"
            with self.subTest(middle=middle):
                self.assertEqual(extract_wikilinks(body), ("life/live", "life/after"))
                self.assertEqual("".join(s for s, _ in iter_markdown_segments(body)), body)
        for delimiter in ["`", "$$"]:
            text = "Start " + delimiter + "first\n[[life/example]] end" + delimiter + " [[life/live]]"
            self.assertEqual(extract_wikilinks(text), ("life/live",))

        list_body = "- Start `first\n    [[life/example]] end` [[life/live]]"
        self.assertEqual(extract_wikilinks(list_body), ("life/live",))

    def test_history_excludes_retired_links_after_a_comment_containing_a_fence(self):
        init_vault(self.root, ["life"], init_git=False)
        body = ("<!--\n```\n## History inside comment\n-->\nvisible [[life/live]]\n"
                "## History\nobsolete [[life/retired]]")
        path = self.root / "memories/life/example.md"
        path.write_text(body, encoding="utf-8")
        server = EngramMCPServer(self.root, embed_config=EmbedConfig(enabled=False))
        active = server.call_tool("mem_context", {"ids": ["life/example"]})["items"][0]["body"]
        full = server.call_tool("mem_context", {"ids": ["life/example"], "include_history": True})["items"][0]["body"]
        self.assertEqual(extract_wikilinks(active), ("life/live",))
        self.assertIn("## History inside comment", active)
        self.assertNotIn("life/retired", active)
        self.assertEqual(extract_wikilinks(full), ("life/live", "life/retired"))

    def test_previous_layout_stays_untouched_if_opened_before_cutover(self):
        self.root.mkdir()
        (self.root / "nodes").mkdir()
        server = EngramMCPServer(self.root, embed_config=EmbedConfig(enabled=False))
        for operation in (lambda: init_vault(self.root, [], init_git=False), server.index.sync,
                          lambda: server.call_tool("mem_capture", {"text": "example"})):
            with self.subTest(operation=operation), self.assertRaisesRegex(OSError, "Migrate"):
                operation()
        self.assertEqual([p.name for p in self.root.iterdir()], ["nodes"])

    def test_partial_cutover_refuses_reads_and_writes(self):
        init_vault(self.root, [], init_git=False)
        (self.root / "nodes").mkdir()
        server = EngramMCPServer(self.root, embed_config=EmbedConfig(enabled=False))
        for name, args in (("mem_context", {"query": "example"}), ("mem_capture", {"text": "example"})):
            with self.subTest(tool=name), self.assertRaisesRegex(OSError, "Migrate"):
                server.call_tool(name, args)
        self.assertFalse(list((self.root / "traces/fresh").iterdir()))

    def test_v5_index_upgrade_preserves_content_query_vectors_and_recency(self):
        init_vault(self.root, [], init_git=False)
        (self.root / "lenses/example.md").write_text("---\nkind: lens\nsummary: release guide\n---\nexample")
        server = EngramMCPServer(self.root, embed_config=EmbedConfig(enabled=False))
        ro = EngramMCPServer(self.root, mode="ro", embed_config=EmbedConfig(enabled=False))
        db_path = server.index.db_path
        vector = array.array("f", [1.0, 0.0]).tobytes()
        cached = ("previous-content", "test", 2, vector)
        query = (hashlib.sha256(b"phrase").digest(), "test", 2, vector, 43)
        for rebuild in (False, True):
            with self.subTest(rebuild=rebuild):
                db_path.unlink(missing_ok=True)
                with contextlib.closing(sqlite3.connect(db_path)) as db, db:
                    db.executescript("""
                        CREATE TABLE schema_meta(key TEXT PRIMARY KEY,value TEXT);
                        INSERT INTO schema_meta VALUES ('schema_version','5');
                        CREATE TABLE docs(id TEXT PRIMARY KEY);
                        CREATE TABLE captures(capture_id TEXT PRIMARY KEY);
                        CREATE VIRTUAL TABLE docs_fts_word USING fts5(id);
                        CREATE TABLE embedding_cache(content_hash TEXT,model TEXT,dim INTEGER,vec BLOB,
                                                     PRIMARY KEY(content_hash,model,dim));
                        CREATE TABLE query_embedding_cache(query_hash BLOB,model TEXT,dim INTEGER,vec BLOB,
                                                           last_used INTEGER,PRIMARY KEY(query_hash,model,dim));
                    """)
                    db.execute("INSERT INTO embedding_cache VALUES (?,?,?,?)", cached)
                    db.execute("INSERT INTO query_embedding_cache VALUES (?,?,?,?,?)", query)
                snapshot = db_path.read_bytes()
                self.assertEqual(ro.call_tool("mem_context", {"query": "release"})["hits"][0]["id"], "lenses/example")
                self.assertEqual(db_path.read_bytes(), snapshot)
                self.assertEqual(server.index.sync(force_rebuild=rebuild)["total_memories"], 1)
                with contextlib.closing(sqlite3.connect(db_path)) as db:
                    self.assertEqual(db.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone(), ("7",))
                    self.assertEqual(db.execute("SELECT * FROM embedding_cache").fetchall(), [cached])
                    self.assertEqual(db.execute("SELECT * FROM query_embedding_cache").fetchall(), [query])
                    self.assertFalse(db.execute("SELECT name FROM sqlite_master WHERE name IN ('docs','captures','docs_fts_word')").fetchall())
