import hashlib
import importlib.util
import json
import subprocess
import sys
import unittest
from unittest.mock import patch
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "benchmarks" / "korean_recall.py"
spec = importlib.util.spec_from_file_location("korean_recall_eval", SCRIPT)
evaluation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluation)


class KoreanRecallTests(unittest.TestCase):
    def test_exported_source_without_git_reports_content_identity(self):
        with patch.object(evaluation.subprocess, "run", side_effect=FileNotFoundError):
            identity = evaluation.engine_identity()
        self.assertRegex(identity["engine_source_sha256"], r"^[a-f0-9]{64}$")
        self.assertIsNone(identity["engine_commit"])
        self.assertIsNone(identity["engine_diff_sha256"])

    def test_one_turn_separate_corpora_and_evidence(self):
        proc = subprocess.run([sys.executable, "-B", str(SCRIPT), "--split", "all", "--details", "--repeats", "1"],
                              check=True, capture_output=True, timeout=60)
        report = json.loads(proc.stdout)
        self.assertEqual(report["reference_date"], "2033-04-17")
        self.assertEqual(set(report["splits"]), {"dev", "holdout"})
        self.assertEqual(report["evaluator_sha256"], hashlib.sha256(SCRIPT.read_bytes()).hexdigest())
        fixture = SCRIPT.with_name("korean_recall_cases.json").read_bytes()
        self.assertEqual(report["fixture_sha256"], hashlib.sha256(fixture).hexdigest())
        self.assertRegex(report["engine_source_sha256"], "^[a-f0-9]{64}$")
        questions = set()
        for split in report["splits"].values():
            self.assertEqual(set(split["by_category"]),
                             {"alias", "time", "correction", "exclusion", "no_answer", "long_tail"})
            self.assertLessEqual(split["no_answer_fp_rate"], 1 / 3)
            self.assertGreaterEqual(len({r["gold_id"] for r in split["cases"] if r["category"] == "time"}), 4)
            self.assertEqual(split["superseded_only_rate"], 0)
            self.assertEqual(split["time_grounded_evidence_rate"], 1)
            self.assertEqual(split["samples"], split["queries"])
            self.assertLessEqual(split["wire_bytes"]["max"], 9000)
            for case in split["cases"]:
                self.assertNotIn(case["query"], questions)
                questions.add(case["query"])
                if case["category"] != "no_answer":
                    self.assertTrue(case["id_hit"], case)
                    self.assertTrue(case["top3_evidence"], case)
                    self.assertTrue(case["evidence"], case)

    def test_dev_is_default_and_gold_details_are_opt_in(self):
        proc = subprocess.run([sys.executable, "-B", str(SCRIPT), "--repeats", "1"],
                              check=True, capture_output=True, timeout=60)
        report = json.loads(proc.stdout)
        self.assertEqual(set(report["splits"]), {"dev"})
        self.assertNotIn("cases", report["splits"]["dev"])

    def test_visible_fourth_result_is_not_a_top_three_hit(self):
        case = ["time", "질문", "leaf", "근거 문장"]
        hits = [{"id": "other"} for _ in range(3)] + [{"id": "grove/leaf", "snippet": "근거 문장"}]
        row = evaluation.score("grove", case, hits)
        self.assertFalse(row["id_hit"])
        self.assertFalse(row["top3_evidence"])
        self.assertTrue(row["evidence"])

    def test_date_and_answer_must_share_the_gold_row(self):
        case = ["time", "질문", "leaf", "근거 문장"]
        hits = [{"id": "grove/leaf", "body": "근거 문장", "updated": "2032-05"},
                {"id": "grove/other", "occurred_on": "2032-05", "snippet": "근거 문장"}]
        for wrong in (None, "2032-05-01"):
            hits[0]["occurred_on"] = wrong
            result = evaluation.score("grove", case, hits, "2032-05")
            self.assertTrue(result["evidence"])
            self.assertFalse(result["time_grounded_evidence"])
        hits[0]["occurred_on"] = "2032-05"
        self.assertTrue(evaluation.score("grove", case, hits, "2032-05")["time_grounded_evidence"])

    def test_correct_id_does_not_imply_visible_evidence(self):
        case = ["correction", "질문", "gate", "확정 문장", "철회 문장"]
        hits = [{"id": "grove/gate", "title": "확정 문장", "body": "철회 문장"},
                {"id": "grove/other", "snippet": "확정 문장"}]
        score = evaluation.score("grove", case, hits)
        self.assertTrue(score["id_hit"])
        self.assertFalse(score["evidence"])
        self.assertTrue(score["superseded_only"])
        hits[0]["snippet"] = "확정 문장"
        score = evaluation.score("grove", case, hits)
        self.assertTrue(score["evidence"])
        self.assertFalse(score["superseded_only"])
