from __future__ import annotations

import array
import contextlib
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engram import cli, index
from engram.embeddings import GeminiEmbedder
from engram.index import EngramIndex
from engram.types import EmbedConfig
from engram.vault import init_vault, write_trace


class CacheTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.vault = Path(temp.name) / "vault"
        init_vault(self.vault, ["life"], init_git=False)
        self.config = EmbedConfig(model="local-fake", dim=2)
        self.idx = EngramIndex(self.vault, self.config)
        self.memory = self.vault / "memories/life/item.md"
        self.memory.write_text("---\ntitle: Item\n---\n- green prism\n")
        self.idx.sync(embed_missing=False)
        self.vector = array.array("f", [1, 0])

    def disk_state(self):
        return {p.name: (p.stat().st_mtime_ns, p.read_bytes())
                for p in self.idx.db_path.parent.iterdir() if p.is_file()}

    def test_default_sync_leaves_embedding_backlog_for_cli_reindex(self):
        self.memory.write_text("---\ntitle: Updated\n---\nNew marker")
        with patch.object(GeminiEmbedder, "embed_batch", return_value=[self.vector]) as fetch:
            self.assertEqual(self.idx.sync()["embedded_now"], 0)
            self.assertEqual(self.idx.sync()["embedded_now"], 0)
            fetch.assert_not_called()
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = cli.main(["--vault", str(self.vault), "--embed-model", self.config.model,
                                 "--embed-dim", "2", "reindex"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output.getvalue())["embedded_now"], 1)
            fetch.assert_called_once()
            self.assertIn("New marker", fetch.call_args.args[0][0])

    def test_query_cache_normalization_restart_privacy_and_readonly(self):
        sensitive = "Café confidential"
        with patch.object(GeminiEmbedder, "embed_batch", return_value=[self.vector]), \
             patch.object(GeminiEmbedder, "embed", return_value=self.vector) as embed:
            self.idx.recall("  Cafe\u0301\t confidential  ")
            self.idx.recall(sensitive)
            embed.assert_called_once_with(sensitive)
            with contextlib.closing(sqlite3.connect(self.idx.db_path)) as db:
                rows = db.execute("SELECT query_hash, model, dim FROM query_embedding_cache").fetchall()
            self.assertEqual(rows, [(hashlib.sha256(sensitive.encode()).digest(), self.config.model, 2)])
            self.assertNotIn(sensitive.encode(), self.idx.db_path.read_bytes())
            ro = EngramIndex(self.vault, self.config, read_only=True)
            before = self.disk_state()
            ro.recall(sensitive)
            self.assertEqual(embed.call_count, 1)
            ro.recall("new private prompt")
            ro.recall("new   private prompt")
            self.assertEqual(embed.call_count, 2)
            self.assertEqual(self.disk_state(), before)
            EngramIndex(self.vault, EmbedConfig(enabled=False)).recall("local only")
            self.assertEqual(embed.call_count, 2)
            with contextlib.closing(sqlite3.connect(self.idx.db_path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM query_embedding_cache").fetchone()[0], 1)

    def test_recall_when_query_embedding_outlives_the_index(self):
        for replacement in ("missing", "v6"):
            with self.subTest(replacement=replacement):
                self.idx.sync()
                db_path = self.idx.db_path
                expected = {}
                def replace_during_embedding(query):
                    if replacement == "missing":
                        db_path.unlink()
                    else:
                        older = db_path.with_suffix(".old")
                        shutil.copyfile(db_path, older)
                        with contextlib.closing(sqlite3.connect(older)) as db, db:
                            db.execute("DROP INDEX memories_occurred_on")
                            db.execute("ALTER TABLE memories DROP COLUMN occurred_on")
                            db.execute("UPDATE schema_meta SET value='6' WHERE key='schema_version'")
                            db.execute("INSERT INTO query_embedding_cache VALUES (x'11','fixture',2,x'1234',5)")
                        older.replace(db_path)
                    expected.update(self.disk_state())
                    return self.vector

                idx = EngramIndex(self.vault, self.config)
                with patch.object(idx.embedder, "embed", side_effect=replace_during_embedding) as embed:
                    result = idx.recall("green prism")
                embed.assert_called_once()
                self.assertEqual([hit.id for hit in result.hits], ["life/item"])
                self.assertEqual(result.scan_errors, ())
                self.assertEqual(self.disk_state(), expected)

    def test_legacy_wal_replacement_is_unchanged_after_cache_and_search(self):
        db_path = self.idx.db_path
        donor = self.vault.parent / "donor.db"
        shutil.copyfile(db_path, donor)
        with contextlib.closing(sqlite3.connect(donor)) as old:
            self.assertEqual(old.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            old.execute("PRAGMA wal_autocheckpoint=0")
            old.execute("DROP INDEX memories_occurred_on")
            old.execute("ALTER TABLE memories DROP COLUMN occurred_on")
            old.execute("UPDATE schema_meta SET value='6' WHERE key='schema_version'")
            old.commit()
            # The checkpoint still identifies itself as current. Only the WAL knows it is v6.
            pending = {suffix: Path(str(donor) + suffix).read_bytes() for suffix in ("", "-wal", "-shm")}
        clean = {"": donor.read_bytes()}
        for state in (clean, {key: pending[key] for key in ("", "-wal")}, pending):
            for operation in ("query", "batch"):
                with self.subTest(sidecars=len(state)-1, operation=operation):
                    self.idx.sync(force_rebuild=True)
                    idx = EngramIndex(self.vault, self.config)
                    expected = {}
                    def fingerprint():
                        return {name: (stamp, hashlib.sha256(data).hexdigest())
                                for name, (stamp, data) in self.disk_state().items()}

                    def swap(*args, **kwargs):
                        for suffix, data in state.items():
                            Path(str(db_path) + suffix).write_bytes(data)
                        expected.update(fingerprint())
                        return self.vector if operation == "query" else [self.vector] * len(args[0])

                    if operation == "query":
                        with patch.object(idx.embedder, "embed", side_effect=swap):
                            self.assertEqual(idx.recall("green prism").hits[0].id, "life/item")
                    else:
                        with patch.object(idx.embedder, "embed_batch", side_effect=swap):
                            self.assertEqual(idx.sync(embed_missing=True)["embedded_now"], 0)
                    self.assertTrue(expected)
                    self.assertEqual(fingerprint(), expected)
                    ro = EngramIndex(self.vault, EmbedConfig(enabled=False), read_only=True)
                    self.assertEqual(ro.recall("green prism").hits[0].id, "life/item")
                    idx.find_related_memories("green prism")
                    self.assertEqual(fingerprint(), expected)

    def test_delete_reader_releases_before_embedding_cache_deadline(self):
        hold = """import sqlite3,sys,time
with sqlite3.connect(sys.argv[1]) as db:
    assert db.execute('PRAGMA journal_mode').fetchone() == ('delete',)
    db.execute('BEGIN')
    db.execute('SELECT count(*) FROM memories').fetchone()
    print('reading', flush=True)
    time.sleep(0.75)
"""
        for operation in ("document", "query"):
            with self.subTest(operation=operation), contextlib.ExitStack() as stack:
                def embed(*args, **kwargs):
                    reader = stack.enter_context(subprocess.Popen(
                        [sys.executable, "-B", "-c", hold, str(self.idx.db_path)],
                        stdout=subprocess.PIPE, text=True,
                    ))
                    self.assertEqual(reader.stdout.readline().strip(), "reading")
                    return [self.vector] if operation == "document" else self.vector

                if operation == "document":
                    with patch.object(self.idx.embedder, "embed_batch", side_effect=embed):
                        result = self.idx.sync(embed_missing=True)
                    self.assertEqual(result["embedded_now"], 1)
                    table = "embedding_cache"
                else:
                    with patch.object(self.idx.embedder, "embed", side_effect=embed):
                        self.assertEqual(self.idx.recall("green prism").hits[0].id, "life/item")
                    table = "query_embedding_cache"
                with contextlib.closing(sqlite3.connect(self.idx.db_path)) as db:
                    self.assertEqual(db.execute(f"SELECT vec FROM {table}").fetchall(),
                                     [(self.vector.tobytes(),)])

    def test_current_wal_query_cache_can_write_beside_a_reader(self):
        db = self.idx.db_path
        with contextlib.closing(sqlite3.connect(db)) as reader:
            reader.execute("PRAGMA journal_mode=WAL")
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM memories").fetchall()
            self.idx._persist_query_vector((b"wal", "test", 2), self.vector)
            self.assertEqual(reader.execute("SELECT count(*) FROM query_embedding_cache").fetchone(), (0,))
            reader.rollback()
            self.assertEqual(reader.execute("SELECT query_hash,vec FROM query_embedding_cache").fetchall(),
                             [(b"wal", self.vector.tobytes())])

    def test_reading_live_wal_preserves_another_readers_sqlite_lock(self):
        switch = """import sqlite3,sys
with sqlite3.connect(sys.argv[1],timeout=0) as c:
    c.execute('PRAGMA locking_mode=EXCLUSIVE')
    try:
        print(c.execute('PRAGMA journal_mode=DELETE').fetchone()[0])
    except sqlite3.OperationalError as e:
        print(e)
"""
        db = self.idx.db_path
        with contextlib.closing(sqlite3.connect(db)) as pin:
            pin.execute("PRAGMA journal_mode=WAL")
            pin.execute("INSERT INTO schema_meta VALUES ('fixture','current')")
            pin.commit()
            pin.execute("BEGIN")
            pin.execute("SELECT * FROM memories").fetchall()
            def external_switch():
                return subprocess.check_output([sys.executable, "-B", "-c", switch, str(db)], text=True).strip()
            self.assertEqual(external_switch(), "database is locked")
            self.assertTrue(self.idx.find_related_memories("green prism"))
            self.assertEqual(external_switch(), "database is locked")

    def test_schema_change_after_cache_probe_cannot_touch_replacement_journal(self):
        downgrade = """import os,sqlite3,sys
db=sqlite3.connect(sys.argv[1])
db.execute('PRAGMA journal_mode=WAL')
db.execute('PRAGMA wal_autocheckpoint=0')
db.execute("UPDATE schema_meta SET value='6' WHERE key='schema_version'")
db.commit()
os._exit(0)
"""
        expected = {}
        check = index._has_current_schema
        def after_probe(conn):
            current = check(conn)
            if not expected:
                subprocess.run([sys.executable, "-B", "-c", downgrade, str(self.idx.db_path)], check=True)
                expected.update(self.disk_state())
            return current

        with patch.object(index, "_has_current_schema", side_effect=after_probe):
            self.idx._persist_query_vector((b"key", "test", 2), self.vector)
        self.assertTrue(expected)
        self.assertEqual(self.disk_state(), expected)

    def test_related_results_remain_available_with_a_rollback_journal(self):
        with contextlib.closing(sqlite3.connect(self.idx.db_path)) as writer:
            writer.execute("PRAGMA journal_mode=PERSIST")
            writer.execute("INSERT INTO schema_meta VALUES ('fixture','one')")
            writer.commit()
            for pending in (False, True):
                if pending:
                    writer.execute("UPDATE schema_meta SET value='two' WHERE key='fixture'")
                with self.subTest(pending=pending):
                    self.assertGreater(Path(str(self.idx.db_path) + "-journal").stat().st_size, 0)
                    before = self.disk_state()
                    self.assertEqual([r["id"] for r in self.idx.find_related_memories("green prism")], ["life/item"])
                    self.assertEqual(self.disk_state(), before)

    def test_query_model_dim_and_invalid_disk_entry(self):
        with patch.object(GeminiEmbedder, "embed", return_value=self.vector) as embed:
            self.idx._query_vector("query", persist=True)
            with contextlib.closing(sqlite3.connect(self.idx.db_path)) as db, db:
                db.execute("UPDATE query_embedding_cache SET vec=?", (array.array("f", [float("nan"), 0]).tobytes(),))
            EngramIndex(self.vault, self.config)._query_vector("query", persist=True)
            EngramIndex(self.vault, EmbedConfig(model="other", dim=2))._query_vector("query", persist=True)
            embed.return_value = array.array("f", [1, 0, 0])
            EngramIndex(self.vault, EmbedConfig(model=self.config.model, dim=3))._query_vector("query", persist=True)
            self.assertEqual(embed.call_count, 4)
        with contextlib.closing(sqlite3.connect(self.idx.db_path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM query_embedding_cache").fetchone()[0], 3)

    def test_query_lru_bounds_and_recency_across_instances(self):
        with patch.object(GeminiEmbedder, "embed", return_value=self.vector) as embed:
            for n in range(256):
                self.idx._query_vector(str(n), persist=True)
            self.assertEqual(len(self.idx._query_vectors), 128)
            self.idx._query_vector("0", persist=True)
            self.idx._query_vector("256", persist=True)
            fresh = EngramIndex(self.vault, self.config)
            fresh._query_vector("0", persist=True)
            self.assertEqual(embed.call_count, 257)
            fresh._query_vector("1", persist=True)
            self.assertEqual(embed.call_count, 258)
        with contextlib.closing(sqlite3.connect(self.idx.db_path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM query_embedding_cache").fetchone()[0], 256)

    def test_decoded_atlas_reuses_and_invalidates_on_external_write_and_replacement(self):
        db_path = self.idx.db_path
        ro = EngramIndex(self.vault, self.config, read_only=True)
        with contextlib.closing(sqlite3.connect(db_path)) as db, db:
            db.execute("INSERT INTO embedding_cache VALUES (?, ?, 2, ?)",
                       ("first", self.config.model, self.vector.tobytes()))
        with patch.object(index, "_decode_vec", wraps=index._decode_vec) as decode:
            self.assertEqual(ro._load_vec_map_ro()["first"], self.vector)
            self.assertEqual(ro._load_vec_map_ro()["first"], self.vector)
            self.assertEqual(decode.call_count, 1)
            replacement = db_path.with_name("replacement")
            shutil.copyfile(db_path, replacement)
            with contextlib.closing(sqlite3.connect(db_path)) as db, db:
                db.execute("UPDATE embedding_cache SET vec=?", (array.array("f", [0, 1]).tobytes(),))
            self.assertEqual(list(ro._load_vec_map_ro()["first"]), [0, 1])
            os.replace(replacement, db_path)
            self.assertEqual(ro._load_vec_map_ro()["first"], self.vector)
            self.assertEqual(decode.call_count, 3)

    def test_dedup_changed_deleted_and_symlinked_inputs(self):
        cap = write_trace(self.vault, mode="rw", text="pending marker")
        with patch.object(index, "load_index_file", wraps=index.load_index_file) as load:
            self.assertEqual(self.idx.check_capture_duplicate("green prism")["matched_source"], "memory")
            cold_calls = load.call_count
            self.assertGreaterEqual(cold_calls, 2)
            self.assertEqual(self.idx.check_capture_duplicate("pending marker")["matched_id"], cap.trace_id)
            self.assertEqual(load.call_count, cold_calls)
            original = self.memory.stat()
            self.memory.write_text(self.memory.read_text().replace("green", "black"))
            os.utime(self.memory, ns=(original.st_atime_ns, original.st_mtime_ns))
            self.assertIsNone(self.idx.check_capture_duplicate("green prism"))
            self.assertEqual(self.idx.check_capture_duplicate("black prism")["matched_id"], "life/item")
            self.assertEqual(load.call_count, cold_calls + 1)
            (self.vault / cap.rel_path).unlink()
            self.assertIsNone(self.idx.check_capture_duplicate("pending marker"))
            moved = self.vault.parent / "outside.md"
            self.memory.rename(moved)
            self.memory.symlink_to(moved)
            self.assertIsNone(self.idx.check_capture_duplicate("black prism"))
            self.assertEqual(load.call_count, cold_calls + 1)

    def test_related_candidates_follow_unsynced_memory_edit_and_delete_locally(self):
        self.memory.write_text("---\ntitle: Item\n---\n- purple crystal\n")
        with patch.object(GeminiEmbedder, "embed", side_effect=AssertionError("network")):
            self.assertEqual(self.idx.find_related_memories("purple crystal")[0]["id"], "life/item")
            self.assertEqual(self.idx.find_related_memories("green prism"), [])
            self.memory.unlink()
            self.assertEqual(self.idx.find_related_memories("purple crystal"), [])
