import contextlib
import copy
import datetime as dt
import io
import json
import os
import subprocess
import sys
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
        self.fresh = self.repos["work"] / "traces/fresh/pending.json"
        self.fresh.write_text('{"text":"consolidation fixture"}')

    def publish(self):
        return backup.create_backup(self.root, self.repos)

    def test_dirty_engine_blocks_the_next_snapshot_even_with_a_good_previous_one(self):
        self.publish()
        self.assertIsNone(backup.preflight_error(self.repos))
        (self.repos["engram-engine"] / "uncommitted.py").write_text("pass")
        self.assertIn("engram-engine", backup.preflight_error(self.repos))
        self.assertIsNone(backup.backup_health(self.root, dt.datetime.now(dt.timezone.utc))["backup_error"])
        stream = io.StringIO()
        with patch.object(gate, "BACKUP_ROOT", self.root), contextlib.redirect_stdout(stream):
            gate.check_vault(self.repos["personal"], backup_repos=self.repos)
        result = json.loads(stream.getvalue())
        self.assertTrue(result["wakeAgent"])
        self.assertIn("engram-engine", result["backup_preflight_error"])

    def test_preflight_keeps_other_vault_paths_private(self):
        path = self.fresh.with_name("private-client-123.json")
        path.symlink_to(self.fresh)
        error = backup.preflight_error(self.repos)
        self.assertTrue(error)
        self.assertNotIn("private-client", error)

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

    def historical_snapshot(self):
        # This test needs Git history just like a real restore across a format upgrade.
        # A shallow source snapshot can still run all current-format backup tests.
        previous = self.repos["engram-engine"]
        try:
            backup._git(previous, "cat-file", "-e", backup.PREVIOUS_READER_REVISION + "^{commit}")
        except subprocess.CalledProcessError:
            self.skipTest("Historical fixture requires the distribution's full Git history")
        parent = Path(self.tmp.name).resolve() / "history"
        parent.mkdir()
        engine = parent / "engine"
        backup._git(parent, "clone", "-q", str(previous), str(engine))
        backup._git(engine, "checkout", "-q", "--detach", backup.PREVIOUS_READER_REVISION)
        script = """from pathlib import Path
import json, subprocess, sys
sys.path.insert(0, sys.argv[1])
from engram import backup
from engram.vault import init_vault
root, engine = Path(sys.argv[2]), Path(sys.argv[1])
repos = {"engram-engine": engine}
for name in backup.VAULT_NAMES:
    vault = engine.parent / name
    init_vault(vault, ["example"], init_git=False)
    backup._git(vault, "init", "-q")
    backup._git(vault, "add", ".")
    backup._git(vault, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Initial vault")
    subprocess.run([sys.executable, "-B", "-m", "engram", "--vault", str(vault), "--no-embed",
                    "capture", "Historical backup observation"], cwd=engine, check=True, stdout=subprocess.DEVNULL)
    repos[name] = vault
print(json.dumps(backup.create_backup(root, repos)))
"""
        return json.loads(subprocess.check_output([sys.executable, "-I", "-S", "-B", "-c", script, str(engine),
                                                   str(self.root)], cwd=parent))["generation"]

    def test_previous_manifest_restores_across_upgrade_and_retention(self):
        generation = self.historical_snapshot()
        generations = self.root / "generations"
        # Put the only verified prior generation beyond the pruning cutoff.
        old = "2000-01-01-" + "a" * 32
        (generations / generation).rename(generations / old)
        path = self.root / backup.CURRENT
        pointer = json.loads(path.read_text())
        pointer["current"] = old
        path.write_text(json.dumps(pointer))
        now = dt.datetime.now(dt.timezone.utc)
        self.assertIsNone(backup.backup_health(self.root, now)["backup_error"])
        self.assertTrue(backup.verify_latest(self.root)["restore_verified"])
        before = {p.name: p.read_bytes() for p in (generations / old).iterdir()}
        current = self.publish()
        self.assertEqual(current["previous"], old)
        self.assertEqual(before, {p.name: p.read_bytes() for p in (generations / old).iterdir()})
        self.assertEqual(json.loads((generations / current["generation"] / "manifest.json").read_text())["schema_version"], 3)
        self.assertTrue(backup.verify_latest(self.root)["restore_verified"])
        self.assertTrue(backup.verify_restore(generations / old)["restore_verified"])

    def test_frozen_directory_and_unavailable_history(self):
        generation = self.historical_snapshot()
        current = self.root / backup.CURRENT
        old = self.root / "latest"
        (self.root / "generations" / generation).rename(old)
        current.unlink()
        path = old / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest["schema_version"] = 1
        path.write_text(json.dumps(manifest))
        self.assertTrue(backup.verify_restore(old)["restore_verified"])
        with patch.object(backup, "PREVIOUS_READER_SHA256", "0" * 64):
            with self.assertRaises(backup.PreviousReaderUnavailable):
                self.publish()
        self.assertTrue(path.is_file())
        self.assertFalse(current.exists())
        self.assertEqual(self.publish()["previous"], "legacy-latest")
        self.assertTrue(backup.verify_restore(old, follow_current=False)["restore_verified"])

    def test_consolidation_during_bundle_retries_and_dirty_state_blocks(self):
        snapshot = backup._snapshot
        calls = 0
        def race(repos):
            nonlocal calls
            calls += 1
            if calls == 2:
                p = repos["work"] / "COMPASS.md"
                p.write_text(p.read_text() + "\n" + json.loads(self.fresh.read_text())["text"] + "\n")
                self.fresh.unlink()
                backup._git(repos["work"], "commit", "-qam", "Consolidate fresh trace")
            return snapshot(repos)
        with patch.object(backup, "_snapshot", race):
            result = self.publish()
        self.assertGreaterEqual(calls, 4)
        self.assertEqual(result["restore"]["repos"]["work"], backup._git(self.repos["work"], "rev-parse", "HEAD"))
        self.assertEqual(result["restore"]["fresh_traces_files_verified"], 0)
        pointer = (self.root / backup.CURRENT).read_bytes()
        (self.repos["work"] / "COMPASS.md").write_text("Uncommitted changes")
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
                    m["fresh_traces_tar"] = "../wrong.tar"
                else:
                    m["fresh_traces_files"][0]["rel_path"] = "work/traces/fresh/../file.json"
                path.write_text(json.dumps(m))
                with self.assertRaises(ValueError):
                    backup.verify_restore(gen)
        path.write_text(json.dumps(original))
        for location in (self.repos["work"] / "traces/fresh/linked.json",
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
        fresh_traces_tar = gen_dir / backup.TAR
        original_tar = fresh_traces_tar.read_bytes()
        healthy = read_gate()
        self.assertIsNone(healthy["backup_error"])
        if not healthy["weekly_sweep"]:
            self.assertFalse(healthy["wakeAgent"])
        for fault in ("restore_missing", "restore_stale", "backup_stale", "manifest_broken", "manifest_missing",
                      "bundle_missing", "bundle_corrupt", "bundle_symlink", "fresh_traces_tar_missing", "fresh_traces_tar_corrupt"):
            with self.subTest(fault=fault):
                p = valid.copy()
                manifest.write_bytes(original)
                if bundle.is_symlink() or bundle.exists():
                    bundle.unlink()
                bundle.write_bytes(original_bundle)
                fresh_traces_tar.write_bytes(original_tar)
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
                elif fault == "fresh_traces_tar_missing":
                    fresh_traces_tar.unlink()
                else:
                    fresh_traces_tar.write_bytes(b"corrupted")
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
