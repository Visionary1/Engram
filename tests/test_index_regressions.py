from __future__ import annotations

import array
import contextlib
import fcntl
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engram import cli
from engram.embeddings import EmbeddingError, GeminiEmbedder
from engram.index import EngramIndex
from engram.lint import lint_vault
from engram.mcp_server import EngramMCPServer
from engram.types import EmbedConfig
from engram.vault import MIGRATION_MARKER, MigrationRecoveryRequired, VaultBoundaryError, init_vault, load_memory, write_trace, write_atlas


class IndexRegressionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.vault = Path(tmp.name) / "vault"
        init_vault(self.vault, ["life"], init_git=False)
        self.memory = self.vault / "memories/life/note.md"
        self.memory.write_text("---\ntitle: Note\nkind: entity\nsummary: amber\nupdated: 2026-12-10\n---\namber\n")
        write_atlas(self.vault)
        self.idx = EngramIndex(self.vault, EmbedConfig(enabled=False))
        self.index_dir = self.vault / ".index"
        self.db = self.idx.db_path

    def test_graph_ties_are_stable_across_hash_seeds(self):
        self.memory.write_text("---\ntitle: Lantern\nupdated: 2030-01-01\n---\n"
                               + " ".join(f"[[life/near{i}]]" for i in range(8)))
        for i in range(8):
            for name, body in ((f"near{i}", f"[[life/far{i}]]"), (f"far{i}", "Stone")):
                self.memory.with_name(name + ".md").write_text(
                    f"---\ntitle: {name}\nupdated: 2030-01-01\n---\n{body}")
        self.idx.sync()
        for hops in (1, 2):
            results = []
            for seed in ("1", "2", "3"):
                output = subprocess.check_output(
                    [sys.executable, "-B", "-m", "engram", "--vault", str(self.vault), "--mode", "ro",
                     "--no-embed", "recall", "lantern", "--hops", str(hops), "--limit", "12"],
                    cwd=Path(__file__).resolve().parents[1], env={**os.environ, "PYTHONHASHSEED": seed})
                results.append([(row["id"], row["score"]) for row in json.loads(output)["hits"]])
            with self.subTest(hops=hops):
                self.assertEqual(results[0], results[1])
                self.assertEqual(results[1], results[2])
                ids = [key for key, _ in results[0]]
                expected = ["life/note", *(f"life/near{i}" for i in range(8))]
                if hops == 2:
                    expected.extend(f"life/far{i}" for i in range(3))
                self.assertEqual(ids, expected)

    def test_graph_seed_cutoff_and_diamond_on_all_read_paths(self):
        # The sixth direct hit stays visible but cannot start a graph walk.
        for i, neighbor in enumerate(("left", "right", "left", "right", "left", "excluded")):
            self.memory.with_name(f"seed{i}.md").write_text(
                f"---\ntitle: Beacon 2030년\nupdated: 2030-01-01\n---\n[[life/{neighbor}]]")
        for name, body in (("left", "[[life/tip]]"), ("right", "[[life/tip]]"),
                           ("tip", "quiet"), ("excluded", "quiet")):
            self.memory.with_name(name + ".md").write_text(
                f"---\ntitle: {name}\noccurred_on: 2030-01\n---\n{body}")
        ro = EngramMCPServer(self.vault, mode="ro", embed_config=EmbedConfig(enabled=False))

        def read_graph(hops):
            rows = ro.call_tool("mem_context", {"query": "Beacon 2030년", "debug": True,
                                                "hops": hops, "limit": 12})["hits"]
            return [(r["id"], r["score"], r["signals"], r["via_graph"]) for r in rows]

        cold = [read_graph(hops) for hops in (1, 2)]
        for hops, rows in enumerate(cold, start=1):
            ids = [r[0] for r in rows]
            self.assertEqual(set(ids[:6]), {f"life/seed{i}" for i in range(6)})
            self.assertEqual(ids[6:], ["life/left", "life/right"] + (["life/tip"] if hops == 2 else []))
            for item_id, score, signals, via_graph in rows[6:]:
                depth = 2 if item_id == "life/tip" else 1
                bonus = 0.35 / depth / 45
                self.assertEqual((score, signals, via_graph),
                                 (round(bonus, 6), {f"graph_hop{depth}": round(bonus, 5)}, True))
        self.idx.sync()
        self.assertEqual([read_graph(hops) for hops in (1, 2)], cold)
        self.memory.write_text(self.memory.read_text() + "\n")
        self.assertEqual([read_graph(hops) for hops in (1, 2)], cold)

    def test_unreadable_memory_suppresses_only_inventory_based_lint(self):
        target = self.memory.with_name("lamp.md")
        target.write_text(self.memory.read_text())
        self.memory.write_text(self.memory.read_text() + "[[life/lamp]]\n")
        (self.vault / "COMPASS.md").write_text("[[life/lamp]]\n")
        write_atlas(self.vault)

        def errors():
            return {(issue.path, issue.code) for issue in lint_vault(self.vault)
                    if issue.severity == "error"}

        target.write_bytes(b"\xff")
        self.assertEqual(errors(), {("memories/life/lamp.md", "BAD_MEMORY")})
        target.unlink()
        self.assertEqual(errors(), {("memories/life/note.md", "BROKEN_LINK"),
                                    ("COMPASS.md", "BROKEN_LINK"), ("ATLAS.md", "ATLAS_DRIFT")})

    def test_unreadable_dormant_memory_keeps_active_atlas_check(self):
        dormant = self.vault / "dormant/retired.md"
        dormant.write_bytes(b"\xff")
        (self.vault / "COMPASS.md").write_text("[[life/absent]]")
        (self.vault / "ATLAS.md").write_text("# Out of date\n")
        errors = {(issue.path, issue.code) for issue in lint_vault(self.vault) if issue.severity == "error"}
        self.assertEqual(errors, {("dormant/retired.md", "BAD_MEMORY"), ("ATLAS.md", "ATLAS_DRIFT")})

    def test_embedding_writeback_checks_current_memory_and_trace_owners(self):
        idx = EngramIndex(self.vault, EmbedConfig(model="test", dim=2))
        notes = {}
        for name in ("removed", "edited", "private", "pending", "shared"):
            note = self.memory.with_name(name + ".md")
            note.write_text(f"---\ntitle: {name}\n---\nBefore update.\n")
            notes[name] = note
        # Both paths own the same hash. Withdrawing one must preserve the other.
        self.memory.with_name("shared-copy.md").write_text(notes["shared"].read_text())
        gone = write_trace(self.vault, mode="rw", text="Retired trace.")
        edited = write_trace(self.vault, mode="rw", text="Earlier wording.")
        kept = write_trace(self.vault, mode="rw", text="Current trace.")
        expected = {load_memory(self.vault, p).content_hash for p in (self.memory, notes["shared"])}
        expected.add(kept.content_hash)

        def embed(texts, **kwargs):
            notes["removed"].unlink()
            notes["edited"].write_text("Changed content.")
            notes["private"].write_text("---\nno_embed: true\n---\nPrivate.")
            (self.vault / gone.rel_path).rename(self.vault / "traces/settled/gone.json")
            self.idx.sync(force_rebuild=True)
            # Also cover canonical edits that arrived after the last published generation.
            notes["shared"].unlink()
            note = notes["pending"]
            note.write_text(note.read_text().replace("title:", "no_embed: true\ntitle:"))
            path = self.vault / edited.rel_path
            data = json.loads(path.read_text())
            data["text"] = "New wording."
            path.write_text(json.dumps(data))
            return [array.array("f", [1, 0]) for _ in texts]

        with patch.object(idx.embedder, "embed_batch", side_effect=embed):
            info = idx.sync(embed_missing=True)
        self.assertEqual(info["scan_errors"], [])
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            actual = {r[0] for r in conn.execute("SELECT content_hash FROM embedding_cache")}
        self.assertEqual(actual, expected)
        self.assertEqual(info["embedded_now"], len(expected))

    def test_embedding_writeback_leaves_a_removed_index_absent(self):
        idx = EngramIndex(self.vault, EmbedConfig(model="test", dim=2))
        def remove_index(texts, **kwargs):
            self.db.unlink()
            return [array.array("f", [1, 0]) for _ in texts]

        with patch.object(idx.embedder, "embed_batch", side_effect=remove_index):
            info = idx.sync(embed_missing=True)
        self.assertFalse(self.db.exists())
        self.assertEqual(info["embedded_now"], 0)

    def test_embedding_writeback_leaves_replacement_older_schema_untouched(self):
        idx = EngramIndex(self.vault, EmbedConfig(model="test", dim=2))
        replacement = self.db.with_suffix(".old")
        expected = []
        def replace_index(texts, **kwargs):
            with contextlib.closing(sqlite3.connect(self.db)) as current, contextlib.closing(
                sqlite3.connect(replacement)
            ) as older:
                current.backup(older)
                older.execute("DROP INDEX memories_occurred_on")
                older.execute("ALTER TABLE memories DROP COLUMN occurred_on")
                older.execute("UPDATE schema_meta SET value='6' WHERE key='schema_version'")
                older.execute("INSERT INTO embedding_cache VALUES ('kept','test',2,x'0102')")
                older.execute("INSERT INTO query_embedding_cache VALUES (x'11','test',2,x'0304',7)")
                older.commit()
            replacement.replace(self.db)
            expected.append(self.db.read_bytes())
            self.memory.write_bytes(b"\xff")
            return [array.array("f", [1, 0]) for _ in texts]

        with patch.object(idx.embedder, "embed_batch", side_effect=replace_index):
            info = idx.sync(embed_missing=True)
        self.assertEqual(self.db.read_bytes(), expected[0])
        self.assertEqual(info["embedded_now"], 0)

    def files(self):
        return {
            path.name: (path.stat().st_mtime_ns, path.read_bytes())
            for path in self.index_dir.iterdir() if path.is_file()
        }

    def test_partial_scan_rebuild_keeps_last_good_generation_and_reports_errors(self):
        self.idx.sync()
        previous = self.files()
        self.memory.write_bytes(b"\xff")
        bad = self.vault / "traces/fresh/bad.json"
        bad.write_text("{")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = cli.main(["--vault", str(self.vault), "--no-embed", "reindex", "--rebuild"])
        self.assertEqual(status, 1)
        errors = {e["path"] for e in json.loads(out.getvalue())["scan_errors"]}
        self.assertEqual(errors, {"memories/life/note.md", "traces/fresh/bad.json"})
        self.assertEqual(self.files(), previous)
        for mode in ("ro", "rw"):
            server = EngramMCPServer(self.vault, mode=mode, embed_config=EmbedConfig(enabled=False))
            result = server.recall({"query": "amber"})
            self.assertEqual({e["path"] for e in result["scan_errors"]}, errors)
            orient = server.orient({})
            self.assertEqual([e["path"] for e in orient["scan_errors"]], ["traces/fresh/bad.json"])

    def test_failed_rebuild_keeps_last_good_database_and_removes_staging_files(self):
        self.idx.sync()
        previous = self.files()
        with patch.object(self.idx, "_upsert_memory", side_effect=sqlite3.DatabaseError("failed insertion")):
            with self.assertRaisesRegex(sqlite3.DatabaseError, "failed insertion"):
                self.idx.sync(force_rebuild=True)
        self.assertEqual(self.files(), previous)
        self.db.write_bytes(b"bad cache")
        self.idx.sync(force_rebuild=True)
        self.assertEqual(self.idx.recall("amber").hits[0].id, "life/note")

    def test_partial_regular_sync_never_publishes_other_changes(self):
        cap = write_trace(self.vault, mode="rw", text="previous capture")
        self.idx.sync()
        previous = self.files()
        (self.vault / cap.rel_path).unlink()
        self.memory.write_bytes(b"\xff")
        changed = self.memory.with_name("current.md")
        changed.write_text("---\ntitle: Current\nkind: entity\nsummary: violet\n---\nviolet\n")
        result = self.idx.recall("violet")
        self.assertEqual([err.path for err in result.scan_errors], ["memories/life/note.md"])
        self.assertEqual([hit.id for hit in result.hits], ["life/current"])
        self.assertEqual(result.fresh_traces, 0)
        self.assertEqual(self.files(), previous)

        self.memory.unlink()
        (self.vault / "traces/fresh/bad.json").write_text("{")
        info = self.idx.sync()
        self.assertEqual([err["path"] for err in info["scan_errors"]], ["traces/fresh/bad.json"])
        self.assertEqual(self.files(), previous)

    def test_partial_first_sync_serves_current_data_without_publishing_a_database(self):
        (self.vault / "traces/fresh/bad.json").write_text("{")
        result = EngramMCPServer(self.vault, mode="rw", embed_config=EmbedConfig(enabled=False)).recall({"query": "amber"}
        )
        self.assertEqual([hit["id"] for hit in result["hits"]], ["life/note"])
        self.assertEqual([err["path"] for err in result["scan_errors"]], ["traces/fresh/bad.json"])
        self.assertFalse(self.db.exists())

    def test_rebuild_preserves_valid_vectors_and_discards_bad_or_stale_rows_offline(self):
        cfg = EmbedConfig(model="test", dim=2, enabled=True)
        idx = EngramIndex(self.vault, cfg)
        vector = array.array("f", [1.0, 0.0])
        with patch.object(idx.embedder, "embed_batch", return_value=[vector]):
            self.assertEqual(idx.sync(embed_missing=True)["embedded_now"], 1)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            h = conn.execute("SELECT content_hash FROM memories WHERE id = 'life/note'").fetchone()[0]
            with conn:
                conn.executemany("INSERT INTO embedding_cache VALUES (?, ?, ?, ?)", [
                    (h, "second-model", 2, vector.tobytes()),
                    (h, "corrupt-model", 2, b"short"),
                    (h, "bad-dimension", "invalid", vector.tobytes()),
                    ("stale", "test", 2, vector.tobytes()),
                ])

        self.memory.with_name("another.md").write_text(self.memory.read_text().replace("amber", "jade"))
        with patch.object(idx.embedder, "embed_batch", side_effect=EmbeddingError(None, "offline")) as embed:
            info = idx.sync(force_rebuild=True, embed_missing=True)
        self.assertEqual(info["embed_error"], "offline")
        self.assertEqual(info["embedded_now"], 0)
        self.assertEqual(len(embed.call_args.args[0]), 1)
        self.assertIn("jade", embed.call_args.args[0][0])

        # A later lexical-only rebuild still preserves usable cached models.
        self.idx.sync(force_rebuild=True)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            rows = set(conn.execute("SELECT content_hash, model, dim, vec FROM embedding_cache"))
            self.assertEqual(rows, {(h, model, 2, vector.tobytes()) for model in ("test", "second-model")})
        ro = EngramIndex(self.vault, cfg, read_only=True)
        with patch.object(ro.embedder, "embed", return_value=vector):
            self.assertEqual(ro.recall("semantic-only").hits[0].id, "life/note")

    def test_non_regular_db_and_sidecars_never_reach_sqlite(self):
        self.idx.sync()
        self.db.unlink()
        for suffix in ("", "-journal", "-shm", "-wal"):
            with self.subTest(suffix=suffix):
                entry = self.db.with_name(self.db.name + suffix)
                entry.mkdir()
                try:
                    for rebuild in (False, True):
                        with self.assertRaises(VaultBoundaryError):
                            self.idx.sync(force_rebuild=rebuild)
                    issues = lint_vault(self.vault)
                    self.assertIn("DUPLICATE_CHECK_SKIPPED", {i.code for i in issues})
                finally:
                    entry.rmdir()

    def test_idle_legacy_wal_migrates_and_preserves_cached_vectors(self):
        self.idx.sync()
        # Exiting without SQLite's last-close cleanup leaves genuine idle sidecars.
        fixture = """
import array, os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
assert db.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
h, = db.execute('SELECT content_hash FROM memories WHERE id = ?', ('life/note',)).fetchone()
db.executemany('INSERT OR REPLACE INTO embedding_cache VALUES (?, ?, ?, ?)',
               [(key, 'legacy', 2, array.array('f', [1, 0]).tobytes()) for key in (h, 'historical')])
db.commit()
if sys.argv[2] == 'empty':
    assert db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone() == (0, 0, 0)
os._exit(0)
"""
        for rebuild in (False, True):
            for wal in ("dirty", "empty"):
                with self.subTest(rebuild=rebuild, wal=wal):
                    subprocess.run([sys.executable, "-c", fixture, str(self.db), wal], check=True)
                    self.assertEqual(self.db.with_suffix(".db-wal").stat().st_size == 0, wal == "empty")
                    self.assertTrue(self.db.with_suffix(".db-shm").is_file())
                    self.idx.sync(force_rebuild=rebuild)
                    self.assertFalse(self.db.with_suffix(".db-wal").exists())
                    self.assertFalse(self.db.with_suffix(".db-shm").exists())
                    with contextlib.closing(sqlite3.connect(self.db)) as db:
                        self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("delete",))
                        rows = dict(db.execute("SELECT content_hash, vec FROM embedding_cache"))
                        h, = db.execute("SELECT content_hash FROM memories WHERE id = 'life/note'").fetchone()
                        expected_keys = {h} if rebuild else {h, "historical"}
                        self.assertEqual(rows, {k: array.array("f", [1, 0]).tobytes() for k in expected_keys})

    def test_pinned_wal_reader_allows_capture_and_related_candidates_but_blocks_rebuild(self):
        self.idx.sync()
        server = EngramMCPServer(self.vault, mode="rw", embed_config=EmbedConfig(enabled=False))
        with contextlib.closing(sqlite3.connect(self.db)) as reader:
            reader.execute("PRAGMA journal_mode=WAL")
            reader.execute("BEGIN")
            self.assertEqual(reader.execute("SELECT count(*) FROM memories").fetchone(), (1,))
            self.memory.with_name("current.md").write_text(self.memory.read_text().replace("amber", "violet"))
            result = server.call_tool("mem_capture", {"text": "violet observation", "actor": "tester"})
            self.assertTrue(result["indexed_immediately"], result)
            self.assertEqual([x["id"] for x in result["related_candidates"]], ["life/current"])
            with self.assertRaises(sqlite3.OperationalError):
                self.idx.sync(force_rebuild=True)
            self.assertEqual(reader.execute("SELECT count(*) FROM memories").fetchone(), (1,))
            self.assertEqual(self.idx.find_related_memories("violet")[0]["id"], "life/current")
            self.assertFalse(list(self.index_dir.glob(".rebuild-*")))

        self.idx.sync(force_rebuild=True)
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("delete",))
            self.assertEqual(db.execute("SELECT count(*) FROM traces").fetchone(), (1,))

    def test_rebuild_protects_cache_snapshot_and_idle_handles_see_publication(self):
        self.idx.sync()
        self.memory.write_text(self.memory.read_text().replace("amber", "violet"))
        original = self.idx._upsert_memory
        with contextlib.closing(sqlite3.connect(self.db, timeout=0)) as other:
            self.assertEqual(other.execute("SELECT summary FROM memories").fetchone(), ("amber",))

            def insert(conn, memory):
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    other.execute("BEGIN IMMEDIATE")
                return original(conn, memory)

            with patch.object(self.idx, "_upsert_memory", side_effect=insert):
                self.idx.sync(force_rebuild=True)
            self.assertEqual(other.execute("SELECT summary FROM memories").fetchone(), ("violet",))

    def test_rebuild_replaces_read_only_rollback_db_and_retains_live_vectors(self):
        self._assert_read_only_rebuild_preserves_cache("delete")

    def test_rebuild_replaces_clean_read_only_wal_db_and_retains_live_vectors(self):
        self._assert_read_only_rebuild_preserves_cache("wal")

    def _assert_read_only_rebuild_preserves_cache(self, journal_mode):
        self.idx.sync()
        blob = array.array("f", [0.0, 1.0]).tobytes()
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=" + journal_mode).fetchone(), (journal_mode,))
            h, = db.execute("SELECT content_hash FROM memories WHERE id = 'life/note'").fetchone()
            db.execute("INSERT INTO embedding_cache VALUES (?, 'offline', 2, ?)", (h, blob))
            db.commit()
        self.db.chmod(0o444)
        self.memory.with_name("new.md").write_text(self.memory.read_text().replace("amber", "violet"))
        with self.db.open("rb") as original:
            previous = original.read()
            if journal_mode == "wal":
                self.assertEqual(previous[18:20], b"\x02\x02")
            self.assertFalse(any(self.index_dir.glob("engram.db-*")))
            genuinely_read_only = not os.access(self.db, os.W_OK)
            self.idx.sync(force_rebuild=True)
            if genuinely_read_only:
                self.assertFalse(os.path.samestat(self.db.stat(), os.fstat(original.fileno())))
                original.seek(0)
                self.assertEqual(original.read(), previous)
            self.assertEqual(os.fstat(original.fileno()).st_mode & 0o777, 0o444)
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("delete",))
            self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone(), (2,))
            self.assertEqual(list(db.execute("SELECT * FROM embedding_cache")), [(h, "offline", 2, blob)])

    def test_read_only_rebuild_refuses_any_sidecar_and_unverified_header(self):
        self.idx.sync()
        self.db.chmod(0o444)
        if os.access(self.db, os.W_OK):
            self.skipTest("current user can write a mode-0444 file")
        for suffix in ("-journal", "-wal", "-shm"):
            with self.subTest(suffix=suffix):
                sidecar = self.db.with_name(self.db.name + suffix)
                sidecar.touch()
                before = self.files()
                with self.assertRaisesRegex(sqlite3.OperationalError, "journal sidecars"):
                    self.idx.sync(force_rebuild=True)
                self.assertEqual(self.files(), before)
                sidecar.unlink()

        self.db.chmod(0o600)
        with self.db.open("r+b") as db:
            db.seek(18)
            db.write(b"\x02\x03")
        self.db.chmod(0o444)
        before = self.files()
        with self.assertRaisesRegex(sqlite3.OperationalError, "verify read-only index"):
            self.idx.sync(force_rebuild=True)
        self.assertEqual(self.files(), before)

    def test_read_only_rebuild_refuses_writer_journal_created_during_staging(self):
        self.idx.sync()
        insert = self.idx._upsert_memory
        with contextlib.closing(sqlite3.connect(self.db, timeout=0)) as writer:
            writer.execute("SELECT count(*) FROM memories").fetchone()
            self.db.chmod(0o444)
            if os.access(self.db, os.W_OK):
                self.skipTest("current user can write a mode-0444 file")
            original = self.db.stat()

            def write_during_rebuild(conn, memory):
                writer.execute("UPDATE memories SET summary='external'")
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    writer.commit()
                return insert(conn, memory)

            with patch.object(self.idx, "_upsert_memory", side_effect=write_during_rebuild):
                with self.assertRaisesRegex(sqlite3.OperationalError, "journal sidecars"):
                    self.idx.sync(force_rebuild=True)
            self.assertTrue(os.path.samestat(original, self.db.stat()))
            writer.rollback()

    def test_read_only_wal_rebuild_refuses_sidecar_or_file_change_during_staging(self):
        self.idx.sync()
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.execute("PRAGMA journal_mode=WAL")
        self.db.chmod(0o444)
        if os.access(self.db, os.W_OK):
            self.skipTest("current user can write a mode-0444 file")
        original = self.db.stat()
        insert = self.idx._upsert_memory
        sidecar = self.db.with_suffix(".db-wal")
        for change, message in (("sidecar", "journal sidecars"), ("mtime", "index changed")):
            with self.subTest(change=change):
                def insert_with_change(conn, memory):
                    self.assertFalse(sidecar.exists())
                    if change == "sidecar":
                        sidecar.touch()
                    else:
                        os.utime(self.db, ns=(original.st_atime_ns, original.st_mtime_ns + 1_000_000_000))
                    return insert(conn, memory)

                with patch.object(self.idx, "_upsert_memory", side_effect=insert_with_change):
                    with self.assertRaisesRegex(sqlite3.OperationalError, message):
                        self.idx.sync(force_rebuild=True)
                self.assertTrue(os.path.samestat(self.db.stat(), original))
                if change == "sidecar":
                    sidecar.unlink()

    def test_read_only_cache_is_side_effect_free_and_uses_only_checkpointed_vectors(self):
        cfg = EmbedConfig(model="test", dim=2, enabled=True)
        duplicate = self.memory.with_name("second.md")
        duplicate.write_text(self.memory.read_text().replace("Note", "Second"))
        write_atlas(self.vault)
        vector = array.array("f", [1.0, 0.0])
        with patch.object(GeminiEmbedder, "embed_batch", side_effect=lambda texts, **kw: [vector] * len(texts)):
            EngramIndex(self.vault, cfg).sync(embed_missing=True)

        ro = EngramIndex(self.vault, cfg, read_only=True)
        with patch.object(GeminiEmbedder, "embed", return_value=vector):
            before = self.files()
            self.assertEqual(ro.recall("amber").search_mode, "hybrid")
            self.assertIn("NEAR_DUPLICATE", {i.code for i in lint_vault(self.vault)})
            self.assertEqual(self.files(), before)

            # A legacy WAL-mode database can have committed changes absent from
            # its main file. A reader must not open it writable or return old vectors.
            with contextlib.closing(sqlite3.connect(self.db)) as writer:
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("DELETE FROM embedding_cache")
                writer.commit()
                before = self.files()
                res = ro.recall("amber")
                self.assertEqual(res.search_mode, "lexical_fallback")
                self.assertTrue(res.hits)
                self.assertIn("DUPLICATE_CHECK_SKIPPED", {i.code for i in lint_vault(self.vault)})
                self.assertEqual(self.files(), before)
                # A writer-capable query can still read the current SQLite generation.
                self.assertTrue(self.idx.recall("amber").hits)

            # A cleanly closed WAL database is readable even with both sidecars absent.
            before = self.files()
            ro.recall("amber")
            lint_vault(self.vault)
            self.assertEqual(self.files(), before)
            self.assertNotIn("engram.db-wal", before)

    def test_embedding_phase_allows_rebuild_and_cache_write_reacquires_lock(self):
        cfg = EmbedConfig(model="test", dim=2, enabled=True)
        idx = EngramIndex(self.vault, cfg)
        vector = array.array("f", [1.0, 0.0])
        real_connect = sqlite3.connect
        cache_write_locked = []
        network_unlocked = []

        def lock_available():
            with (self.index_dir / ".sync.lock").open("rb") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return False
                return True

        def connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            def trace(sql):
                if sql.startswith("INSERT OR IGNORE INTO embedding_cache"):
                    cache_write_locked.append(not lock_available())
            conn.set_trace_callback(trace)
            return conn

        def embed(texts, **kwargs):
            available = lock_available()
            network_unlocked.append(available)
            if available:
                self.idx.sync(force_rebuild=True)
            return [vector] * len(texts)

        with patch("engram.index.sqlite3.connect", side_effect=connect), patch.object(idx.embedder, "embed_batch", side_effect=embed):
            self.assertEqual(idx.sync(embed_missing=True)["embedded_now"], 1)
        self.assertEqual(network_unlocked, [True])
        # SQLite traces the containing INSERT once more for each triggered statement.
        self.assertTrue(cache_write_locked)
        self.assertTrue(all(cache_write_locked))

    def test_embedding_result_cannot_write_while_migration_requires_recovery(self):
        idx = EngramIndex(self.vault, EmbedConfig(model="test", dim=2, enabled=True))
        previous = {}

        def embed(texts, **kwargs):
            previous.update(self.files())
            (self.vault / MIGRATION_MARKER).write_text('{"backup":"fixture-backup"}')
            return [array.array("f", [1.0, 0.0]) for _ in texts]

        with patch.object(idx.embedder, "embed_batch", side_effect=embed), self.assertRaises(MigrationRecoveryRequired):
            idx.sync(embed_missing=True)
        self.assertEqual(self.files(), previous)
