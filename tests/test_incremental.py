from __future__ import annotations

import array
import contextlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engram import index, vault
from engram.types import EmbedConfig


class IncrementalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        vault.init_vault(self.root, ["ideas"], init_git=False)
        self.one = self.root / "memories/ideas/one.md"
        self.two = self.root / "memories/ideas/two.md"
        self.one.write_text("---\ntitle: One\nsummary: marble\n---\nobsolete quartz [[ideas/two]]")
        self.two.write_text("---\ntitle: Two\n---\nQuiet companion.")
        self.rw = index.EngramIndex(self.root)
        self.ro = index.EngramIndex(self.root, read_only=True)
        self.rw.sync()

    def disk_state(self):
        return {p.name: (p.stat().st_mtime_ns, p.read_bytes())
                for p in self.rw.db_path.parent.iterdir() if p.is_file()}

    def test_clean_sync_does_not_parse_write_or_acquire_exclusive_lock(self):
        previous = self.disk_state()
        with patch.object(index, "_vault_lock", wraps=index._vault_lock) as locks, \
             patch.object(index, "load_index_file", side_effect=AssertionError("unchanged file parsed")), \
             patch.object(index, "_write_index", side_effect=AssertionError("writer opened")), \
             patch.object(self.ro, "_in_memory_snapshot", side_effect=AssertionError("rebuilt snapshot")):
            self.assertEqual(self.rw.sync()["total_memories"], 2)
            self.assertEqual(self.ro.recall("marble").hits[0].id, "ideas/one")
            self.assertTrue(all(call.kwargs.get("shared") for call in locks.call_args_list))
        self.assertEqual(self.disk_state(), previous)

    def test_equal_size_and_mtime_edit_refreshes_only_changed_metadata(self):
        old = self.one.stat()
        self.one.write_text(self.one.read_text().replace("One", "New"))
        os.utime(self.one, ns=(old.st_atime_ns, old.st_mtime_ns))
        with patch.object(index, "load_index_file", wraps=index.load_index_file) as parse:
            self.rw.sync()
            self.assertEqual([call.args[1] for call in parse.call_args_list], ["memories/ideas/one.md"])
        self.assertEqual(self.rw.recall("New").hits[0].title, "New")

    def test_overlay_masks_stale_fts_links_and_traces_without_writing(self):
        fresh = self.root / "traces/fresh/old.json"
        fresh.write_text(json.dumps({"trace_id": "old-id", "text": "retired-capture"}))
        self.rw.sync()
        previous = self.disk_state()
        fresh.write_text(json.dumps({"trace_id": "new-id", "text": "current-capture"}))
        self.one.write_text("---\ntitle: New\naliases: [aurora]\n---\nCurrent first body.")
        self.two.rename(self.two.with_name("three.md"))
        with patch.object(self.ro, "_in_memory_snapshot", side_effect=AssertionError("full scan")), \
             patch.object(index, "load_index_file", wraps=index.load_index_file) as parse:
            match = self.ro.recall("aurora", hops=2)
            self.assertCountEqual([call.args[1] for call in parse.call_args_list], [
                "memories/ideas/one.md", "memories/ideas/three.md", "traces/fresh/old.json",
            ])
            self.assertEqual(match.hits[0].id, "ideas/one")
            self.assertEqual(match.hits[0].linked_ids, ())
            self.assertFalse(self.ro.recall("quartz").hits)
            self.assertEqual(self.ro.recall("companion").hits[0].id, "ideas/three")
            self.assertEqual(self.ro.recall("current-capture").hits[0].id, "new-id")
            self.assertNotIn("old-id", [h.id for h in self.ro.recall("retired-capture").hits])
        self.assertEqual(self.disk_state(), previous)

    def test_duplicate_trace_id_restores_the_preceding_file(self):
        fresh = self.root / "traces/fresh"
        for name, word in (("a", "first"), ("z", "last")):
            (fresh / f"{name}.json").write_text(json.dumps({"trace_id": "shared", "text": word}))
        self.rw.sync()
        self.assertEqual(self.ro.recall("last").hits[0].id, "shared")
        (fresh / "z.json").unlink()
        self.assertEqual(self.ro.recall("first").hits[0].id, "shared")
        self.rw.sync()
        self.assertEqual(self.ro.recall("first").hits[0].id, "shared")

    def test_backlog_uses_db_without_reopening_clean_files_or_embedding_private(self):
        self.one.write_text("---\ntitle: Private\nno_embed: true\n---\nConfidential.")
        idx = index.EngramIndex(self.root, EmbedConfig(dim=2, enabled=True))
        with patch.object(idx.embedder, "embed_batch", side_effect=AssertionError("network")):
            idx.sync(embed_missing=False)
        with patch.object(index, "load_index_file", side_effect=AssertionError("clean file parsed")), \
             patch.object(idx.embedder, "embed_batch", return_value=[array.array("f", [1, 0])]) as embed:
            self.assertEqual(idx.sync(embed_missing=True)["embedded_now"], 1)
            self.assertEqual(embed.call_args.args[0], ["Two\n\nQuiet companion."])

    def test_descriptor_stamp_mismatch_is_an_inspection_error(self):
        before, _ = vault.scan_index_files(self.root)
        rel = "memories/ideas/one.md"
        self.one.write_text("Changed after enumeration.")
        record, error = vault.load_index_file(self.root, rel, expected_stamp=before[rel])
        self.assertIsNone(record)
        self.assertEqual((error.code, error.path), ("INSPECTION_BLOCKED", rel))

    def test_failed_schema_upgrade_restores_old_generation(self):
        with contextlib.closing(sqlite3.connect(self.rw.db_path)) as db, db:
            db.execute("UPDATE schema_meta SET value='3' WHERE key='schema_version'")
        with patch.object(self.rw, "_upsert_memory", side_effect=RuntimeError("indexing interrupted")):
            with self.assertRaisesRegex(RuntimeError, "indexing interrupted"):
                self.rw.sync()
        with contextlib.closing(sqlite3.connect(self.rw.db_path)) as db:
            self.assertEqual(db.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0], "3")
            self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone()[0], 2)

    def test_delta_bm25_matches_the_combined_corpus_before_rank_limits(self):
        for n in range(120):
            body = ("cobalt " if n < 41 else "") + "background " * 60
            (self.one.parent / f"entry-{n:03}.md").write_text(body)
            (self.root / f"traces/fresh/item-{n:03}.json").write_text(json.dumps({"text": body}))
        self.rw.sync()
        (self.one.parent / "fresh.md").write_text("cobalt " * 10)
        (self.root / "traces/fresh/fresh.json").write_text(json.dumps({"text": "cobalt " * 10}))
        # Include a replacement and a deletion. Neither old row can contribute
        # to live document frequencies or average length.
        self.one.write_text("priority cobalt amber")
        (self.one.parent / "entry-005.md").unlink()
        (self.root / "traces/fresh/item-005.json").unlink()
        (self.root / "traces/fresh/item-006.json").write_text(json.dumps(
            {"text": "priority cobalt amber", "domain": "ideas", "entities": ["cobalt amber"]}))

        def ranks():
            found = {}
            with self.ro._readonly_snapshot() as (db, overlay):
                for items in ("memories", "traces"):
                    key = "id" if items == "memories" else "trace_id"
                    for tokenizer in ("word", "tri"):
                        table = items + "_fts_" + tokenizer
                        scope = "{summary active_body}" if items == "memories" else "{text entities}"
                        for query in ('"cobalt"', scope + ': ("cobalt" OR "cobalt amber")'):
                            for filters in ("", " AND c.domain=?" if items == "traces" else " AND d.domain=?"):
                                rows = index._fts_matches(db, table, query, overlay=overlay, filters=filters,
                                                          params=("ideas",) if filters else (), limit=30)
                                found[table, query, filters] = [(row[key], row["score"]) for row in rows]
            return found

        before = ranks()
        self.assertEqual(before["memories_fts_word", '"cobalt"', ""][0][0], "ideas/fresh")
        self.assertEqual(before["traces_fts_tri", '"cobalt"', ""][0][0], "fresh")
        hits = [h.id for h in self.ro.recall("cobalt", limit=30).hits]
        self.assertIn("ideas/fresh", hits)
        self.rw.sync()
        self.assertEqual(hits, [h.id for h in self.ro.recall("cobalt", limit=30).hits])
        for query, expected in ranks().items():
            with self.subTest(query=query):
                self.assertEqual([x[0] for x in before[query]], [x[0] for x in expected])
                for actual, wanted in zip(before[query], expected):
                    self.assertAlmostEqual(actual[1], wanted[1], places=12)

    def test_equal_rank_cutoff_is_stable_after_rebuild(self):
        text = "---\ntitle: Same\n---\nneedle"
        for n in range(42):
            (self.one.parent / f"b{n:02}.md").write_text(text)
        self.rw.sync()
        (self.one.parent / "a00.md").write_text(text)

        def hit_ids():
            return [hit.id for hit in self.ro.recall("needle", limit=30).hits]

        dirty = hit_ids()
        self.assertIn("ideas/a00", dirty)
        self.rw.sync()
        self.assertEqual(hit_ids(), dirty)
        self.rw.sync(force_rebuild=True)
        self.assertEqual(hit_ids(), dirty)
