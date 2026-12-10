import contextlib
import copy
import datetime as dt
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engram import backup, dreaming_check as gate
from engram.vault import init_vault

class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.root = base / "backups"
        self.repos = {name: base / name for name in backup.DEFAULT_REPOS}
        for name in backup.VAULT_NAMES:
            p = self.repos[name]
            init_vault(p, ["example"], init_git=False)
            backup._git(p, "init", "-q")
            backup._git(p, "config", "user.name", "Fixture")
            backup._git(p, "config", "user.email", "fixture@example.invalid")
            backup._git(p, "add", ".")
            backup._git(p, "commit", "-qm", "Initial vault")
        # A linked worktree or installed package uses the configured trusted checkout.
        # Keep that trust anchor separate from the engine being backed up.
        trusted = base / "trusted-engine"
        backup._git(base, "clone", "-q", str(Path(backup.__file__).resolve().parents[1]), str(trusted))
        backup._git(base, "clone", "-q", str(trusted), str(self.repos["engram-engine"]))
        self.enterContext(patch.dict(backup.DEFAULT_REPOS, {"engram-engine": trusted}))
        self.inbox = self.repos["work"] / "captures/inbox/pending.json"
        self.inbox.write_text('{"text":"consolidation fixture"}')

    def publish(self):
        return backup.create_backup(self.root, self.repos)

    def test_previous_generation_survives_publication_and_restore_failures(self):
        first = self.publish()
        pointer = self.root / backup.CURRENT
        before = pointer.read_bytes()
        replace = os.replace
        def failed_switch(src, dst, **kwargs):
            if dst == backup.CURRENT:
                raise OSError("injected write failure")
            return replace(src, dst, **kwargs)
        for failure in (patch.object(backup.os, "replace", failed_switch),
                        patch.object(backup, "verify_restore", side_effect=OSError("restore failure")),
                        patch.object(backup, "_write_new", side_effect=OSError("incomplete generation"))):
            with failure, self.assertRaises(OSError):
                self.publish()
            self.assertEqual(pointer.read_bytes(), before)
            self.assertEqual([p.name for p in (self.root / "generations").iterdir()], [first["generation"]])
        second = self.publish()
        self.assertEqual(second["previous"], first["generation"])
        self.assertTrue(backup.verify_restore(self.root / "generations" / second["previous"])["restore_verified"])
        self.assertTrue(backup.verify_restore(self.root / "latest")["restore_verified"])

    def test_repair_preserves_a_restorable_predecessor(self):
        first = self.publish()["generation"]
        broken = self.publish()["generation"]
        (self.root / "generations" / broken / backup.TAR).write_bytes(b"incomplete")
        repaired = self.publish()
        self.assertEqual(repaired["previous"], first)
        self.assertTrue(backup.verify_restore(self.root / "generations" / first)["restore_verified"])
        # A partial pointer download must not prevent the next verified publication.
        (self.root / backup.CURRENT).write_text("{")
        recovered = self.publish()
        self.assertIn(recovered["previous"], {first, repaired["generation"]})
        self.assertIsNone(backup.backup_health(self.root, dt.datetime.now(dt.timezone.utc))["backup_error"])

    def test_first_upgrade_preserves_verified_legacy_and_refreshes_verification_time(self):
        self.root.mkdir()
        legacy = self.root / "latest"
        legacy.mkdir()
        manifest = backup._build(legacy, self.repos)
        manifest["schema_version"] = 1
        (legacy / "manifest.json").write_text(json.dumps(manifest))
        saved = {p.name: p.read_bytes() for p in legacy.iterdir()}
        result = self.publish()
        self.assertEqual(result["previous"], "legacy-latest")
        self.assertEqual(saved, {p.name: p.read_bytes() for p in legacy.iterdir()})
        self.assertTrue(backup.verify_restore(legacy, follow_current=False)["restore_verified"])
        pointer = self.root / backup.CURRENT
        p = json.loads(pointer.read_text())
        p["last_restore_verified_at_utc"] = "2001-01-01T00:00:00+00:00"
        pointer.write_text(json.dumps(p))
        self.assertTrue(backup.verify_latest(self.root)["restore_verified"])
        self.assertIsNone(backup.backup_health(self.root, dt.datetime.now(dt.timezone.utc))["backup_error"])

    def test_consolidation_during_bundle_retries_and_dirty_state_blocks(self):
        snapshot = backup._snapshot
        calls = 0
        def race(repos):
            nonlocal calls
            calls += 1
            if calls == 2:
                p = repos["work"] / "HORIZON.md"
                p.write_text(p.read_text() + "\n" + json.loads(self.inbox.read_text())["text"] + "\n")
                self.inbox.unlink()
                backup._git(repos["work"], "commit", "-qam", "Consolidate pending capture")
            return snapshot(repos)
        with patch.object(backup, "_snapshot", race):
            result = self.publish()
        self.assertGreaterEqual(calls, 4)
        self.assertEqual(result["restore"]["repos"]["work"], backup._git(self.repos["work"], "rev-parse", "HEAD"))
        self.assertEqual(result["restore"]["inbox_files_verified"], 0)
        pointer = (self.root / backup.CURRENT).read_bytes()
        (self.repos["work"] / "HORIZON.md").write_text("Uncommitted changes")
        with self.assertRaisesRegex(RuntimeError, "Uncommitted"):
            self.publish()
        self.assertEqual((self.root / backup.CURRENT).read_bytes(), pointer)

    def test_symlinks_and_unexpected_restore_paths_are_rejected(self):
        result = self.publish()
        gen = self.root / "generations" / result["generation"]
        path = gen / "manifest.json"
        original = json.loads(path.read_text())
        for field in ("repo", "bundle", "tar", "member"):
            with self.subTest(field=field):
                m = copy.deepcopy(original)
                if field == "repo":
                    m["repos"]["unknown"] = m["repos"].pop("work")
                elif field == "bundle":
                    m["repos"]["work"]["bundle_file"] = "/invalid.bundle"
                elif field == "tar":
                    m["inbox_tar"] = "../wrong.tar"
                else:
                    m["inbox_files"][0]["rel_path"] = "work/captures/inbox/../file.json"
                path.write_text(json.dumps(m))
                with self.assertRaises(ValueError):
                    backup.verify_restore(gen)
        path.write_text(json.dumps(original))
        for location in (self.repos["work"] / "captures/inbox/linked.json",
                         self.root / "generations/2000-01-01-00000000000000000000000000000000",
                         self.root / "daily"):
            location.symlink_to(self.tmp.name)
            try:
                with self.assertRaises((ValueError, OSError, RuntimeError)):
                    self.publish()
            finally:
                location.unlink()
        alias = Path(self.tmp.name).resolve() / "alias"
        alias.symlink_to(self.root)
        with self.assertRaises(OSError):
            backup.verify_restore(alias / "generations" / gen.name)

    def test_missing_corrupt_stale_backup_or_restore_wakes_gate(self):
        def read_gate():
            stream = io.StringIO()
            with patch.object(gate, "BACKUP_ROOT", self.root), contextlib.redirect_stdout(stream):
                gate.check_vault(self.repos["personal"])
            return json.loads(stream.getvalue())
        self.assertTrue(read_gate()["backup_error"])
        self.assertTrue(read_gate()["wakeAgent"])
        published = self.publish()
        pointer = self.root / backup.CURRENT
        valid = json.loads(pointer.read_text())
        gen_dir = self.root / "generations" / published["generation"]
        manifest = gen_dir / "manifest.json"
        original = manifest.read_bytes()
        bundle = gen_dir / "work.bundle"
        original_bundle = bundle.read_bytes()
        inbox_tar = gen_dir / backup.TAR
        original_tar = inbox_tar.read_bytes()
        healthy = read_gate()
        self.assertIsNone(healthy["backup_error"])
        if not healthy["weekly_sweep"]:
            self.assertFalse(healthy["wakeAgent"])
        for fault in ("restore_missing", "restore_stale", "backup_stale", "manifest_broken", "manifest_missing",
                      "bundle_missing", "bundle_corrupt", "bundle_symlink", "inbox_tar_missing", "inbox_tar_corrupt"):
            with self.subTest(fault=fault):
                p = valid.copy()
                manifest.write_bytes(original)
                if bundle.is_symlink() or bundle.exists():
                    bundle.unlink()
                bundle.write_bytes(original_bundle)
                inbox_tar.write_bytes(original_tar)
                old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=4)).isoformat()
                if fault == "restore_missing":
                    del p["last_restore_verified_at_utc"]
                elif fault == "restore_stale":
                    p["last_restore_verified_at_utc"] = old
                elif fault == "backup_stale":
                    m = json.loads(original)
                    m["created_at_utc"] = old
                    manifest.write_text(json.dumps(m))
                    p["manifest_sha256"] = backup._digest(manifest.read_bytes())
                elif fault == "manifest_broken":
                    manifest.write_bytes(b"{")
                elif fault == "manifest_missing":
                    manifest.unlink()
                elif fault == "bundle_missing":
                    bundle.unlink()
                elif fault == "bundle_corrupt":
                    bundle.write_bytes(b"corrupted")
                elif fault == "bundle_symlink":
                    copy_target = Path(self.tmp.name).resolve() / "identical-work.bundle"
                    copy_target.write_bytes(original_bundle)
                    bundle.unlink()
                    bundle.symlink_to(copy_target)
                elif fault == "inbox_tar_missing":
                    inbox_tar.unlink()
                else:
                    inbox_tar.write_bytes(b"corrupted")
                pointer.write_text(json.dumps(p))
                out = read_gate()
                self.assertTrue(out["backup_error"])
                self.assertTrue(out["wakeAgent"])

    def test_retention_pruning_untrusted_engine_and_no_flag_cli(self):
        first = self.publish()
        old_gen = self.root / "generations" / "2000-01-01-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        old_gen.mkdir()
        (old_gen / "marker.txt").write_text("stale")
        invalid_day = old_gen.with_name("2000-02-31-" + "b" * 32)
        invalid_day.mkdir()
        ordinary_file = old_gen.with_name("2000-01-02-" + "c" * 32)
        ordinary_file.write_text("not a generation")
        stream = io.StringIO()
        with patch.object(backup, "DEFAULT_REPOS", self.repos), contextlib.redirect_stdout(stream):
            rc = backup.main(["--backup-root", str(self.root), "--keep-days", "14"])
        self.assertEqual(rc, 0)
        cli_out = json.loads(stream.getvalue())
        self.assertTrue(cli_out["backup"]["restore"]["restore_verified"])
        self.assertFalse(old_gen.exists())
        remaining = {p.name for p in (self.root / "generations").iterdir()}
        self.assertEqual(remaining, {first["generation"], cli_out["backup"]["generation"],
                                     invalid_day.name, ordinary_file.name})

        # Untrusted engine commit outside trusted repo history must fail restore verification
        eng = self.repos["engram-engine"]
        backup._git(eng, "config", "user.name", "Fixture")
        backup._git(eng, "config", "user.email", "fixture@example.invalid")
        (eng / "untrusted.txt").write_text("not in trusted history\n")
        backup._git(eng, "add", "untrusted.txt")
        backup._git(eng, "commit", "-qm", "Untrusted engine commit")
        with self.assertRaises(Exception):
            self.publish()
