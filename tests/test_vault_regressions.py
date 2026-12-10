from __future__ import annotations

import datetime as dt
import errno
import fcntl
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from engram import vault
from engram.index import EngramIndex
from tests import publication_fixture as migration


class VaultRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.vault = self.root / "vault"
        self.src = self.root / "source"
        (self.src / "entities").mkdir(parents=True)
        (self.src / "entities/sample.md").write_text("# Sample\n\nSample body.\n")

    def test_init_preserves_existing_compass_and_rejects_linked_layout(self):
        vault.init_vault(self.vault, ["core"], init_git=False)
        compass = self.vault / "COMPASS.md"
        compass.write_text("Existing compass")
        vault.init_vault(self.vault, ["core"], init_git=False)
        self.assertEqual(compass.read_text(), "Existing compass")

        fixture_dir = self.root / "other"
        fixture_dir.mkdir()
        (self.vault / "memories/linked").symlink_to(fixture_dir)
        with self.assertRaises(vault.VaultBoundaryError):
            vault.init_vault(self.vault, ["linked"], init_git=False)
        self.assertEqual(list(fixture_dir.iterdir()), [])

    def test_boundary_rejects_parent_components_before_creating_directories(self):
        vault.init_vault(self.vault, [], init_git=False)
        with self.assertRaises(vault.VaultBoundaryError):
            vault.ensure_safe_dir(self.vault, self.vault / "../other")
        self.assertFalse((self.root / "other").exists())

    def test_incomplete_bucket_is_reported_and_atlas_is_preserved(self):
        vault.init_vault(self.vault, [], init_git=False)
        old_atlas = (self.vault / "ATLAS.md").read_bytes()
        (self.vault / "dormant").rmdir()
        (self.vault / "dormant").write_text("Unexpected file")
        _, errors = vault.scan_memories_with_errors(self.vault)
        self.assertIn(("dormant", "INSPECTION_BLOCKED"), [(e.path, e.code) for e in errors])
        with self.assertRaises(PermissionError):
            vault.write_atlas(self.vault)
        self.assertEqual((self.vault / "ATLAS.md").read_bytes(), old_atlas)

    def test_invalid_document_encoding_preserves_last_complete_map(self):
        vault.init_vault(self.vault, ["core"], init_git=False)
        memory = self.vault / "memories/core/old.md"
        memory.write_text("# Old\n")
        previous = vault.write_atlas(self.vault).encode()
        self.assertIn(b"core/old", previous)
        memory.write_bytes(b"\xff")
        with self.assertRaisesRegex(PermissionError, r"memories/core/old\.md \(BAD_MEMORY\)"):
            vault.write_atlas(self.vault)
        self.assertEqual((self.vault / "ATLAS.md").read_bytes(), previous)

    def test_capture_collision_publishes_both_complete_records(self):
        vault.init_vault(self.vault, [], init_git=False)
        first_suffix, second_suffix = uuid.uuid4(), uuid.uuid4()
        now = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        with patch.object(vault.dt, "datetime", wraps=dt.datetime) as clock:
            clock.now.return_value = now
            with patch.object(vault.uuid, "uuid4", side_effect=[first_suffix, first_suffix, second_suffix]):
                a = vault.write_trace(self.vault, mode="rw", text="First record")
                b = vault.write_trace(self.vault, mode="rw", text="Second record")
        for record, suffix in [(a, first_suffix), (b, second_suffix)]:
            self.assertEqual(record.trace_id.rsplit("_", 1)[1], suffix.hex)
            body = json.loads((self.vault / record.rel_path).read_text())
            self.assertEqual((body["trace_id"], body["text"]), (record.trace_id, record.text))
        self.assertEqual(len(list((self.vault / "traces/fresh").iterdir())), 2)

    def test_failed_capture_leaves_no_visible_or_temporary_record(self):
        vault.init_vault(self.vault, [], init_git=False)
        with patch.object(os, "link", side_effect=OSError(errno.ENOSPC, "No space")):
            with self.assertRaises(OSError):
                vault.write_trace(self.vault, mode="rw", text="First record")
        self.assertEqual(list((self.vault / "traces/fresh").iterdir()), [])

    def test_default_migration_protects_every_populated_target(self):
        for target in ("memories/.note", "lenses/notes.txt", "dormant/data.json",
                       "traces/settled/imported-sessions/session.jsonl", "COMPASS.md", "ATLAS.md"):
            with self.subTest(target=target):
                dst = self.root / ("dst-" + target.replace("/", "-"))
                path = dst / target
                path.parent.mkdir(parents=True)
                path.write_bytes(b"existing data")
                with self.assertRaises(FileExistsError):
                    migration.migrate(self.src, dst, init_git=False)
                self.assertEqual(path.read_bytes(), b"existing data")
                self.assertFalse((dst / ".index").exists())

    def test_incomplete_source_prevents_overwrite(self):
        self.vault.mkdir()
        original = self.vault / "COMPASS.md"
        original.write_bytes(b"current compass")
        for bucket in ("decisions", "sessions"):
            directory = self.src / bucket
            directory.mkdir()
            directory.chmod(0)
            try:
                with self.subTest(bucket=bucket), self.assertRaises(PermissionError):
                    migration.migrate(self.src, self.vault, allow_overwrite=True, init_git=False)
            finally:
                directory.chmod(0o700)
                directory.rmdir()
            self.assertEqual(original.read_bytes(), b"current compass")
            self.assertEqual(list(self.vault.iterdir()), [original])

    def fixture_compass(self, stage):
        (stage / "COMPASS.md").write_text("# Compass\n\n[[core/sample]]\n")

    def test_reindex_waits_for_full_migration_publication_or_rollback(self):
        for rollback in (False, True):
            with self.subTest(rollback=rollback):
                dst = self.root / ("rollback" if rollback else "publish")
                vault.init_vault(dst, ["core"], init_git=False)
                (dst / "memories/core/old.md").write_text("# Old\n")
                index = EngramIndex(dst)
                index.sync()
                root_stat = dst.stat()
                memories_displaced = threading.Event()
                resume_swap = threading.Event()
                sync_reached_lock_or_finished = threading.Event()
                lock_contended = threading.Event()
                rename = os.rename
                flock = fcntl.flock

                def pause_after_displacement(source, dest, **kwargs):
                    if rollback and isinstance(source, Path) and source.name == "ATLAS.md" and dest == "ATLAS.md":
                        raise OSError(errno.ENOSPC, "Simulated publication failure")
                    rename(source, dest, **kwargs)
                    if source == "memories" and dest == "memories" and "src_dir_fd" in kwargs:
                        memories_displaced.set()
                        if not resume_swap.wait(10):
                            raise TimeoutError("Test did not release migration")

                def observe_reader_lock(fd, operation):
                    if (memories_displaced.is_set() and operation == fcntl.LOCK_SH
                            and os.path.samestat(os.fstat(fd), root_stat)):
                        try:
                            return flock(fd, operation | fcntl.LOCK_NB)
                        except BlockingIOError:
                            lock_contended.set()
                            sync_reached_lock_or_finished.set()
                    return flock(fd, operation)

                with patch.object(migration, "_write_compass", self.fixture_compass), \
                     patch.object(os, "rename", pause_after_displacement), \
                     patch.object(fcntl, "flock", observe_reader_lock), ThreadPoolExecutor(2) as pool:
                    migrate = pool.submit(migration.migrate, self.src, dst, allow_overwrite=True, init_git=False)
                    try:
                        self.assertTrue(memories_displaced.wait(5))
                        self.assertFalse((dst / "memories").exists())
                        sync = pool.submit(index.sync)
                        sync.add_done_callback(lambda _: sync_reached_lock_or_finished.set())
                        self.assertTrue(sync_reached_lock_or_finished.wait(5))
                        self.assertTrue(lock_contended.is_set(), "reindex could see a missing managed bucket")
                    finally:
                        resume_swap.set()
                    if rollback:
                        with self.assertRaises(OSError):
                            migrate.result(5)
                    else:
                        self.assertTrue(migrate.result(5)["applied"])
                    self.assertEqual(sync.result(5)["total_memories"], 1)

                with closing(sqlite3.connect(index.db_path)) as db:
                    self.assertEqual(db.execute("SELECT id FROM memories").fetchall(),
                                     [("core/old" if rollback else "core/sample",)])

    def test_cleanup_failure_reports_published_destination_and_retained_files(self):
        for fail_backup, fail_stage in ((True, False), (False, True), (True, True)):
            with self.subTest(fail_backup=fail_backup, fail_stage=fail_stage):
                dst = self.root / f"cleanup-{fail_backup}-{fail_stage}"
                vault.init_vault(dst, ["core"], init_git=False)
                (dst / "memories/core/old.md").write_text("Previous document")
                (dst / "traces/fresh/independent.json").write_text("Keep this")
                rmtree = shutil.rmtree

                def fail_cleanup(path, *args, **kwargs):
                    name = Path(path).name
                    if ((fail_backup and name.startswith(".engram-migration-backup-"))
                            or (fail_stage and name.startswith(".engram-migrate-"))):
                        raise PermissionError(errno.EACCES, "Simulated cleanup failure", str(path))
                    return rmtree(path, *args, **kwargs)

                with patch.object(migration, "_write_compass", self.fixture_compass), \
                     patch.object(shutil, "rmtree", fail_cleanup):
                    result = migration.migrate(self.src, dst, allow_overwrite=True, init_git=False)
                self.assertTrue(result["applied"])
                self.assertFalse((dst / vault.MIGRATION_MARKER).exists())
                self.assertIn("Simulated cleanup failure", result["cleanup_warning"])
                self.assertIn("Sample body.", (dst / "memories/core/sample.md").read_text())
                self.assertEqual((dst / "traces/fresh/independent.json").read_text(), "Keep this")
                if fail_backup:
                    backup = Path(result["retained_backup"])
                    self.assertEqual((backup / "memories/core/old.md").read_text(), "Previous document")
                if fail_stage:
                    self.assertTrue(Path(result["retained_stage"]).is_dir())

    def test_failed_memory_restoration_blocks_reads_reindex_init_and_retry_until_recovery(self):
        vault.init_vault(self.vault, ["core"], init_git=False)
        previous = b"# Old\n\nOriginal memory body.\n"
        (self.vault / "memories/core/old.md").write_bytes(previous)
        index = EngramIndex(self.vault)
        index.sync()
        db_before = index.db_path.read_bytes()
        marker = self.vault / vault.MIGRATION_MARKER
        rename = os.rename
        root_stat = self.vault.stat()

        def fail_install_and_restore(source, dest, **kwargs):
            if isinstance(source, Path) and source.name == "ATLAS.md" and dest == "ATLAS.md":
                raise OSError(errno.ENOSPC, "Simulated ATLAS install failure")
            if source == dest == "memories":
                self.assertTrue(marker.is_file())
                if os.path.samestat(os.fstat(kwargs["dst_dir_fd"]), root_stat):
                    raise OSError(errno.EIO, "Simulated memories restoration failure")
            rename(source, dest, **kwargs)

        with patch.object(migration, "_write_compass", self.fixture_compass), \
             patch.object(os, "rename", fail_install_and_restore), \
             self.assertRaisesRegex(vault.MigrationRecoveryRequired, "rollback incomplete") as failed:
            migration.migrate(self.src, self.vault, allow_overwrite=True, init_git=False)

        record = json.loads(marker.read_bytes())
        backup = Path(record["backup"])
        self.assertEqual(Path(record["destination"]), self.vault)
        self.assertIn(str(backup), str(failed.exception))
        self.assertEqual((backup / "memories/core/old.md").read_bytes(), previous)
        self.assertFalse((self.vault / "memories").exists())
        operations = (
            ("sync", index.sync),
            ("rebuild", lambda: index.sync(force_rebuild=True)),
            ("read-only recall", lambda: EngramIndex(self.vault, read_only=True).recall("original")),
            ("atlas", lambda: vault.write_atlas(self.vault)),
            ("init", lambda: vault.init_vault(self.vault, [], init_git=False)),
            ("migration retry", lambda: migration.migrate(self.src, self.vault, allow_overwrite=True, init_git=False)),
        )
        for label, operation in operations:
            with self.subTest(operation=label), self.assertRaises(vault.MigrationRecoveryRequired) as refused:
                operation()
            self.assertIn(str(marker), str(refused.exception))
            self.assertEqual(index.db_path.read_bytes(), db_before)
            self.assertEqual(json.loads(marker.read_bytes()), record)
        self.assertFalse((self.vault / "memories").exists())
        self.assertEqual(list(self.root.glob(".engram-migration-backup-*")), [backup])
        with closing(sqlite3.connect(f"{index.db_path.as_uri()}?mode=ro&immutable=1", uri=True)) as db:
            self.assertEqual(db.execute("SELECT id FROM memories").fetchall(), [("core/old",)])

        # Restore the one failed target before clearing its marker in this fixture.
        (backup / "memories").rename(self.vault / "memories")
        marker.unlink()
        self.assertEqual(index.sync()["total_memories"], 1)

    def test_migration_restores_all_originals_after_interrupted_swap_then_retries(self):
        vault.init_vault(self.vault, ["core"], init_git=False)
        sessions = self.vault / "traces/settled/imported-sessions"
        sessions.mkdir()
        for name in ("memories/core/old.md", "lenses/old.txt", "dormant/old.md", "COMPASS.md", "ATLAS.md",
                     "traces/fresh/kept.json", ".index/kept.dat", ".gitignore"):
            (self.vault / name).write_text("before " + name)
        (sessions / "old.jsonl").write_text("old")
        (self.src / "sessions").mkdir()
        (self.src / "sessions/new.jsonl").write_text("new")

        def snapshot():
            return {p.relative_to(self.vault): p.read_bytes() if p.is_file() else None
                    for p in self.vault.rglob("*")}

        before = snapshot()
        rename = os.rename

        def fail_atlas_install(source, dest, **kwargs):
            if isinstance(source, Path) and source.name == "ATLAS.md" and dest == "ATLAS.md":
                raise OSError(errno.ENOSPC, "Simulated storage failure")
            rename(source, dest, **kwargs)

        # This fixture's compass uses its only document; staging still runs the real linter.
        with patch.object(migration, "_write_compass", self.fixture_compass):
            with patch.object(os, "rename", side_effect=fail_atlas_install):
                with self.assertRaises(OSError):
                    migration.migrate(self.src, self.vault, allow_overwrite=True, init_git=False)
            self.assertEqual(snapshot(), before)
            self.assertFalse((self.vault / vault.MIGRATION_MARKER).exists())
            result = migration.migrate(self.src, self.vault, allow_overwrite=True, init_git=False)
        self.assertTrue(result["applied"])
        self.assertFalse((self.vault / vault.MIGRATION_MARKER).exists())
        self.assertIn("Sample body.", (self.vault / "memories/core/sample.md").read_text())
        self.assertEqual((sessions / "new.jsonl").read_text(), "new")
        self.assertFalse((sessions / "old.jsonl").exists())
        for name in ("traces/fresh/kept.json", ".index/kept.dat", ".gitignore"):
            self.assertEqual((self.vault / name).read_text(), "before " + name)
        self.assertEqual(list(self.root.glob(".engram-mig*")), [])


if __name__ == "__main__":
    unittest.main()
