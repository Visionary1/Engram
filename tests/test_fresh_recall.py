import array
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engram.index import EngramIndex
from engram.types import EmbedConfig
from engram.vault import init_vault, write_trace


class FreshRecallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.vault = Path(tmp.name) / "vault"
        init_vault(self.vault, ["life", "work"], init_git=False)
        self.index = EngramIndex(self.vault, read_only=True)

    def record(self, text, kind="decision", domain="life", mode="rw"):
        return write_trace(self.vault, mode=mode, text=text, kind=kind, domain=domain).trace_id

    def memory(self, slug, text, summary=None):
        path = self.vault / "memories" / "life" / f"{slug}.md"
        path.write_text(f"---\ntitle: {slug}\nkind: entity\nsummary: {summary or text}\n"
                        f"updated: 2026-01-01\n---\n{text}\n", encoding="utf-8")

    def test_inflected_terms_find_evidence_without_a_literal_fts_hit(self):
        self.memory("rota", "검사만 하던 시절의 기록")
        text = "장비를 미리 검사하도록 일정을 수요일까지 늘렸다."
        target = self.record("배경 설명 " * 75 + text)
        self.record("장비를 확인했다. " + "다른 주제 " * 80 + "자료를 검사하도록 했다.")
        for query in ("수요일에도 장비 검사해?", "장비 검사는 일주일에 몇 번 해?"):
            with self.subTest(query=query):
                result = self.index.recall(query, limit=1, inline_bodies=True)
                self.assertEqual([h.id for h in result.hits], [target])
                self.assertIn(text, result.hits[0].snippet)
                self.assertIn(text, result.inline_bodies[0])
                self.assertFalse(self.index.recall(query, domain="work").hits)
                self.assertFalse(self.index.recall(query, kind="thread").hits)

    def test_canonical_passage_survives_consolidation_without_exposing_history(self):
        text = "장비를 미리 검사하도록 일정을 수요일까지 늘렸다."
        query = "수요일에도 장비 검사해?"
        self.memory("rota", "배경 설명 " * 75 + text, "일정")
        self.memory("old", "별도 안건\n## History\n" + text, "보관")
        self.memory("apart", "장비를 들여왔다. " + "다른 안건 " * 80 + "수량을 검사하도록 했다.", "창고")
        result = self.index.recall(query)
        self.assertEqual([h.id for h in result.hits], ["life/rota"])
        self.assertIn(text, result.hits[0].snippet)
        self.assertFalse(self.index.recall(query, domain="work").hits)
        self.assertIn("life/old", [h.id for h in self.index.recall(query, include_history=True).hits])

    def test_direct_decision_and_pending_thread_remain_visible_together(self):
        old = self.record("Aurora 야간 배송 전환을 검토 중이다.", kind="thread")
        target = self.record("Aurora 운영팀은 야간 배송으로 전환을 확정했다.")
        self.record("Aurora 야간 배송 전환과는 다른 안건", kind="fact", mode="capture")
        hits = self.index.recall("Aurora 야간 배송 전환", limit=3).hits
        self.assertEqual(hits[0].id, target)
        self.assertIn(old, [h.id for h in hits])

    def test_one_stem_is_not_two_votes(self):
        self.record("예약을 다시 받는다.")
        self.assertFalse(self.index.recall("예약은 예약도 변경해?").hits)

    def test_equally_matched_direct_decisions_use_time_without_hiding_earlier_evidence(self):
        for name, hour, day in (("z-old", 10, "월요일"), ("a-new", 11, "목요일")):
            path = self.vault / "traces" / "fresh" / f"{name}.json"
            path.write_text(json.dumps({
                "created_at": f"2026-01-01T{hour}:00:00Z", "origin_tier": "direct", "stakes": "normal",
                "kind": "decision", "text": f"장비를 {day}에 검사하도록 정했다.",
            }), encoding="utf-8")
        self.record("장비를 금요일에 검사하도록 바꿀 수도 있다.", kind="fact", mode="capture")
        hits = self.index.recall("장비는 검사해?", limit=3).hits
        self.assertEqual(hits[0].id, "a-new")
        self.assertIn("z-old", [h.id for h in hits])

    def test_hybrid_keeps_unembedded_lexical_evidence_and_exact_id(self):
        for n in range(6):
            self.memory(f"fleet-{n}", "주 담당자를 지정한다.")
        index = EngramIndex(self.vault, EmbedConfig(enabled=True, dim=2))
        vector = array.array("f", [1.0, 0.0])
        with patch.object(index.embedder, "embed", return_value=vector):
            with patch.object(index.embedder, "embed_batch", return_value=[vector] * 6):
                self.assertEqual(index.sync(embed_missing=True)["embedded_now"], 6)
            target = self.record("Orion의 주 담당자를 교체했다.", kind="fact")
            self.record("주 단위 근무표를 편집했다.")
            result = index.recall("오리온 주 담당자", limit=3)
            self.assertEqual(result.search_mode, "hybrid")
            self.assertIn(target, [h.id for h in result.hits])
            self.assertTrue(any(h.source_type == "memory" for h in result.hits))
            self.assertEqual(index.recall("life/fleet-0 주 담당자", limit=1).hits[0].id, "life/fleet-0")

    def test_tied_fts_votes_do_not_prefer_older_id(self):
        for name, hour, day in (("a-old", 10, "월요일"), ("z-new", 11, "목요일")):
            path = self.vault / "traces/fresh" / f"{name}.json"
            path.write_text(json.dumps({
                "created_at": f"2026-01-01T{hour}:00:00Z", "origin_tier": "direct", "stakes": "normal",
                "kind": "decision", "text": f"장비 검사 {day}",
            }))
        self.assertEqual([h.id for h in self.index.recall("장비 검사").hits], ["z-new", "a-old"])

    def test_embedding_cannot_disable_stem_matching(self):
        item = self.record("장비를 미리 검사하도록 일정을 수요일까지 늘렸다.")
        idx = EngramIndex(self.vault, EmbedConfig(enabled=True, dim=2))
        with patch.object(idx.embedder, "embed_batch", return_value=[array.array("f", [1, 0])]):
            idx.sync(embed_missing=True)
        with patch.object(idx.embedder, "embed", return_value=array.array("f", [0, 1])):
            hit = idx.recall("수요일에도 장비 검사해?").hits[0]
        self.assertEqual(hit.id, item)
        self.assertNotIn("direct_passage", hit.signals)

    def test_embedded_tied_decisions_compare_instants_across_day_boundaries(self):
        for name, stamp, day in (("a-old", "2026-01-02T01:00:00+04:00", "월요일"),
                                 ("z-new", " 2026-01-01T23:00:00Z ", "목요일")):
            (self.vault / "traces/fresh" / f"{name}.json").write_text(json.dumps({
                "created_at": stamp, "origin_tier": "direct", "stakes": "normal",
                "kind": "decision", "text": f"장비 검사 {day}",
            }))
        idx = EngramIndex(self.vault, EmbedConfig(enabled=True, dim=2))
        with patch.object(idx.embedder, "embed_batch", return_value=[array.array("f", [0, 1])] * 2):
            idx.sync(embed_missing=True)
        with patch.object(idx.embedder, "embed", return_value=array.array("f", [1, 0])):
            hits = idx.recall("장비 검사").hits
        self.assertEqual(hits[0].score, hits[1].score)
        self.assertEqual([hit.id for hit in hits], ["z-new", "a-old"])
