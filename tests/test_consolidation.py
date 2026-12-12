import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from engram.vault import init_vault


class ConsolidationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name, "vault")
        init_vault(self.root, ["demo"], init_git=False)
        self.compass = self.root / "COMPASS.md"
        self.note = self.root / "memories/demo/schedule.md"

    def trace(self, name, bucket="fresh", **fields):
        path = self.root / "traces" / bucket / f"{name}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {"created_at": "2026-01-01T01:00:00Z", "trace_id": name, "text": "private", "origin_tier": "direct", "stakes": "normal"}
        path.write_text(json.dumps({**data, **fields}), encoding="utf-8")
        return path

    def check(self, *ids, ok=True):
        command = "after" if ids else "before"
        args = ["--fingerprint", self.fingerprint, "--ids", *ids] if ids else []
        result = subprocess.run([sys.executable, "-B", "-m", "engram.consolidation", command,
                                 "--vault", str(self.root), *args], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0 if ok else 1, result)
        self.assertNotIn("private", result.stdout + result.stderr)
        data = json.loads(result.stdout)
        self.assertIs(data["ok"], ok)
        return data

    def preview(self):
        data = self.check()
        self.fingerprint = data["fingerprint"]
        self.assertRegex(self.fingerprint, r"^[a-f0-9]{64}$")
        return data

    def move_batch(self):
        data = self.preview()
        destination = self.root / "traces/settled/2026/week"
        destination.mkdir(parents=True)
        for name in data["ids"]:
            path = self.root / "traces/fresh" / f"{name}.json"
            path.rename(destination / path.name)
        return destination

    def snapshot(self):
        return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in self.root.rglob("*")}

    def test_preview_groups_only_evidence_and_never_writes(self):
        self.assertEqual(self.check()["ids"], [])
        self.trace("a", text="정기 회의 토요일 private", entities=["Project private"], stakes="high")
        self.trace("b", text="private 날짜 변경", origin_tier="radar", entities=["project private"])
        self.trace("c", text="회의 다른 정기 private")
        self.note.write_text("정기 회의 금요일\n## History\n회의 다른 정기", encoding="utf-8")
        old = self.snapshot()
        data = self.check()
        self.assertEqual(data, self.check())
        self.assertEqual(self.snapshot(), old)
        self.assertEqual(data["ids"], ["a", "b", "c"])
        self.assertEqual(data["direct"], ["a", "c"])
        self.assertEqual(data["radar"], ["b"])
        self.assertEqual(data["high"], ["a"])
        self.assertFalse(data["truncated"])
        self.assertCountEqual(data["candidates"], [
            {"traces": ["a", "b"], "memories": [], "basis": "entity"},
            {"traces": ["a"], "memories": ["demo/schedule"], "basis": "phrase"},
        ])

    def test_cap_never_truncates_batch_ids(self):
        for n in range(30):
            self.trace(str(n), text="shared meeting private")
        data = self.check()
        self.assertTrue(data["truncated"])
        self.assertEqual(len(data["ids"]), 30)
        self.assertLessEqual(len(data["candidates"]), 50)

    def test_ranking_over_cap_reserves_exact_links_and_high_stakes(self):
        for n in range(15):
            self.trace(str(n), text=f"record {n}", entities=["common"])
        self.trace("x", text="same private")
        self.trace("y", text="same private")
        self.trace("z", text="[[demo/schedule]]", entities=["common"], stakes="high")
        self.note.write_text("demo")
        result = self.check()
        self.assertTrue(result["truncated"])
        self.assertEqual(result["candidates"][0], {"traces": ["x", "y"], "memories": [], "basis": "exact"})
        self.assertEqual(result["candidates"][1], {"traces": ["z"], "memories": ["demo/schedule"], "basis": "link"})
        self.assertIn("z", result["candidates"][2]["traces"])

    def test_long_text_rejects_boilerplate_and_dates(self):
        self.trace("a", text="2026-11-02 Shared heading. Schedule review dinner planning arrangements "
                            "Friday apple pie three kitchen tables retired.")
        self.trace("b", text="2026-11-02 Shared heading. Unrelated office drawing annual poster project "
                            "design manager wrote sample technical notes.")
        self.trace("c", text="Schedule review dinner planning arrangements Saturday.")
        self.assertEqual(self.check()["candidates"],
                         [{"traces": ["a", "c"], "memories": [], "basis": "phrase"}])

    def test_first_high_stakes_outcome_requires_confirmation(self):
        self.trace("important", stakes="high")
        self.move_batch()
        self.note.write_text("---\nsource_trace_ids: [important]\n---\nMerged.")
        self.check("important", ok=False)
        self.note.unlink()
        self.compass.write_text("## Needs Confirmation\n- important pending verification\n")
        self.assertEqual(self.check("important")["pending"], ["important"])

    def test_settled_with_sources_or_pending_and_late_arrivals(self):
        self.trace("old", "settled/2025")
        for name in ("a", "b", "c"):
            self.trace(name)
        self.move_batch()
        self.trace("new")
        self.note.write_text("---\nsource_trace_ids: [a, b]\n---\nMerged evidence.")
        self.compass.write_text("## Needs Confirmation\n- c private source conflict\n")
        old = self.snapshot()
        data = self.check("a", "b", "c")
        self.assertEqual(data["linked"], {"a": ["demo/schedule"], "b": ["demo/schedule"]})
        self.assertEqual(data["pending"], ["c"])
        self.assertEqual(self.snapshot(), old)

    def test_fingerprint_rejects_byte_changes_and_omitted_ids(self):
        self.trace("one")
        self.trace("two", stakes="high")
        archive = self.move_batch()
        self.compass.write_text("## Needs Confirmation\n- two review required\n")
        self.note.write_text("---\nsource_trace_ids: [one]\n---\nMerged.")
        self.check("two", "one")
        self.assertIn("fingerprint", self.check("one", ok=False)["error"])
        path = archive / "two.json"
        original = path.read_bytes()
        for changed in (original + b"\r\n", original.replace(b"high", b"normal")):
            path.write_bytes(changed)
            self.assertIn("fingerprint", self.check("one", "two", ok=False)["error"])
        missing = subprocess.run([sys.executable, "-B", "-m", "engram.consolidation", "after",
                                  "--vault", str(self.root), "--ids", "one"], capture_output=True)
        self.assertEqual(missing.returncode, 2)
        self.assertIn(b"--fingerprint", missing.stderr)

    def test_reject_incomplete_ambiguous_or_invalid_ids(self):
        fresh = self.trace("one")
        self.preview()
        self.note.write_text("---\nsource_trace_ids: [one]\n---\nMerged.")
        self.check("one", ok=False)
        self.check("missing", ok=False)
        self.trace("one", "settled")
        self.check(ok=False)
        self.check("one", ok=False)
        fresh.unlink()
        self.check("one", "one", ok=False)
        self.check("../one", ok=False)
        self.trace("copy", "settled/elsewhere", trace_id="one")
        self.check("one", ok=False)

    def test_bad_provenance_or_inactive_memory_cannot_count(self):
        self.trace("one")
        self.move_batch()
        for fields in ("status: dormant\nsource_trace_ids: [one]", "source_trace_ids: [one, one]",
                       "source_trace_ids: one", "source_trace_ids: [one-more]", "title: one"):
            with self.subTest(fields=fields):
                self.note.write_text(f"---\n{fields}\n---\nBody mentions one.")
                self.check("one", ok=False)

    def test_confirmation_must_be_a_real_bullet_with_exact_id_and_reason(self):
        self.trace("one")
        self.move_batch()
        for body in ("- one-more reason", "- one", "- one <!-- hidden -->", "- one (none)", "## Other\n- one reason",
                     "```\n- one reason\n```", "<!--\n- one reason\n-->"):
            with self.subTest(body=body):
                self.compass.write_text("## Needs Confirmation\n" + body)
                self.check("one", ok=False)

    def test_repeated_outcome_or_repeated_ids_cannot_hide_a_gap(self):
        self.trace("one")
        self.move_batch()
        self.compass.write_text("## Needs Confirmation\n- one first\n- one second\n")
        self.check("one", ok=False)
        self.compass.write_text("## Needs Confirmation\n- one first\n")
        self.check("missing", "--ids", "one", ok=False)
        self.note.write_text("---\nsource_trace_ids: [one]\n---\nMerged.")
        self.check("one", ok=False)

    def test_scan_failure_cannot_mean_clean(self):
        bad = self.trace("bad", origin_tier="unclear")
        self.check(ok=False)
        bad.write_text('{"text":"private"}')
        self.check(ok=False)
        bad.write_text('{"trace_id":"x","origin_tier":"direct","stakes":"normal","text":" "}')
        self.check(ok=False)
        bad.write_text('{"trace_id":"x","trace_id":"x","origin_tier":"direct","stakes":"normal","text":"private"}')
        self.check(ok=False)
        bad.write_text("private {")
        self.check(ok=False)
        bad.unlink()
        self.note.symlink_to(self.compass)
        self.check(ok=False)
        self.note.unlink()
        (self.root / "traces/fresh").rmdir()
        self.check(ok=False)

    def test_prior_lineage_pending_and_late_archive_cannot_disappear(self):
        self.trace("old", "settled")
        self.trace("one")
        self.note.write_text("---\nsource_trace_ids: [old]\n---\nOriginal")
        self.compass.write_text("## Needs Confirmation\n- prior verify claim\n")
        self.move_batch()
        self.note.write_text("---\nsource_trace_ids: [one]\n---\nNew")
        self.check("one", ok=False)
        self.note.write_text("---\nsource_trace_ids: [old, one]\n---\nNew")
        self.check("one")
        self.compass.write_text("## Needs Confirmation\n")
        self.check("one", ok=False)
        self.compass.write_text("## Needs Confirmation\n- prior verify claim\n")
        self.trace("late", "settled")
        self.check("one", ok=False)

    def test_unknown_or_future_creation_time_blocks_archive(self):
        for stamp in ("", "2099-01-01T00:00:00Z", "broken", "2026-01-01"):
            self.trace("item", created_at=stamp)
            self.check(ok=False)

    def test_indented_pending_ids_remain_protected(self):
        self.trace("one")
        self.compass.write_text("## Needs Confirmation\n  - prior verify claim\n")
        self.move_batch()
        self.compass.write_text("## Needs Confirmation\n- one reason\n")
        self.assertIn("fingerprint", self.check("one", ok=False)["error"])
