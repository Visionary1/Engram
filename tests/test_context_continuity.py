from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from engram.mcp_server import EngramMCPServer
from engram.types import EmbedConfig
from engram.vault import init_vault, write_trace


class ContinuityTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "vault"
        init_vault(self.root, ["life"], init_git=False)
        self.s = EngramMCPServer(self.root, mode="ro", embed_config=EmbedConfig(enabled=False))
        self.note = self.root / "memories/life/schedule.md"
        self.note.write_text("---\ntitle: Red plan\nkind: decision\nsummary: Red plan\n---\nPrevious schedule")

    def test_unmerged_evidence_is_linked_not_substituted(self):
        args = {"ids": ["life/schedule"]}
        def read(**kwargs):
            return self.s.call_tool("mem_context", {**args, **kwargs})["items"][0]

        self.assertNotIn("related_fresh_ids", read())
        trace = write_trace(self.root, mode="capture", text="possible update", entities=["life/schedule"])
        write_trace(self.root, mode="rw", text="near match", entities=["life/schedule-2"])
        self.assertEqual(read()["related_fresh_ids"], [trace.trace_id])
        self.assertIn("Previous schedule", read()["body"])
        self.assertNotIn("related_fresh_ids", read(include_fresh=False))
        self.assertEqual(read(view="summary")["related_fresh_ids"], [trace.trace_id])
        (self.root / trace.rel_path).rename(self.root / "traces/settled/event.json")
        self.assertNotIn("related_fresh_ids", read())

    def test_related_and_recent_sort_absolute_times_before_limiting(self):
        import json
        for i, stamp in enumerate(("2025-02-01T00:00:00+08:00", "2025-02-01T01:00:00+08:00",
                                   "2025-02-01T02:00:00+08:00", "2025-01-31T23:00:00Z")):
            path = self.root / f"traces/fresh/event{i}.json"
            path.write_text(json.dumps(dict(trace_id=f"event{i}", created_at=stamp,
                                            text="schedule", entities=["life/schedule"])))
        result = self.s.call_tool("mem_context", {"ids": ["life/schedule"], "orient": True})
        self.assertEqual(result["items"][0]["related_fresh_ids"], ["event3", "event2", "event1"])
        self.assertEqual(result["orient"]["fresh_recent"][0]["id"], "event3")

    def test_unbounded_link_list_cannot_starve_a_small_page(self):
        for i in range(12):
            write_trace(self.root, mode="rw", text=f"update {i}", entities=["life/schedule"])
        item = self.s.call_tool("mem_context", {"ids": ["life/schedule"], "max_bytes": 2000})["items"][0]
        self.assertEqual(len(item["related_fresh_ids"]) + item["related_fresh_ids_omitted"], 12)
        self.assertIn("Previous schedule", item["body"])

    def test_strong_decision_without_embeddings_skips_query_cost(self):
        write_trace(self.root, mode="rw", kind="decision", text="해외 장비를 수요일까지 검사하도록 한다.")
        server = EngramMCPServer(self.root, mode="ro", embed_config=EmbedConfig(enabled=True))
        with patch.object(server.index.embedder, "embed", side_effect=AssertionError("unneeded")):
            r = server.call_tool("mem_context", {"query": "수요일에도 장비 검사해?"})
            self.assertEqual(r["search_mode"], "lexical")
            self.assertIn("수요일", r["hits"][0]["body"])

    def test_legacy_records_do_not_claim_direct_authority(self):
        raw = self.root / "traces/fresh/signal.json"
        raw.write_text('{"text":"heliotrope","origin_tier":"invalid"}')
        output = self.s.call_tool("mem_context", {"ids": ["signal"], "query": "heliotrope"})
        for row in (output["hits"][0], output["items"][0]):
            self.assertEqual((row["origin_tier"], row["stakes"]), ("unknown", "unknown"))

    def test_legacy_index_reparses_trace_without_authority(self):
        import sqlite3
        from contextlib import closing
        from engram.index import EngramIndex, TRACE_PARSER_STAMP
        idx = EngramIndex(self.root, EmbedConfig(enabled=False))
        (self.root / "traces/fresh/report.json").write_text('{"text":"heliotrope"}')
        idx.sync(embed_missing=False)
        with closing(sqlite3.connect(idx.db_path)) as db, db:
            db.execute("UPDATE traces SET origin_tier='direct', stakes='normal'")
            db.execute("UPDATE file_manifest SET stamp=substr(stamp, ?) WHERE rel_path LIKE 'traces/%'",
                       (1 + len(TRACE_PARSER_STAMP),))
        for _ in range(2):
            hit = self.s.call_tool("mem_context", {"query": "heliotrope"})["hits"][0]
            self.assertEqual((hit["origin_tier"], hit["stakes"]), ("unknown", "unknown"))
            idx.sync(embed_missing=False)

    def test_invalid_trace_ids_cannot_shadow_the_memory(self):
        import json
        for i, value in enumerate(("life/schedule", "life/schedule.md", " spaced ")):
            (self.root / f"traces/fresh/{i}.json").write_text(json.dumps(
                dict(trace_id=value, text="proposed change", entities=["life/schedule"])))
        row = self.s.call_tool("mem_context", {"ids": ["life/schedule"]})["items"][0]
        self.assertEqual(row["related_fresh_ids"], [])
        self.assertEqual(row["related_fresh_ids_omitted"], 3)

    def test_duplicate_ids_appear_once_in_orientation_with_warning(self):
        for name in ("a", "z"):
            (self.root / f"traces/fresh/{name}.json").write_text('{"trace_id":"shared","text":"value"}')
        result = self.s.call_tool("mem_context", {"orient": True})
        self.assertEqual(len(result["orient"]["fresh_recent"]), 1)
        self.assertIn("DUPLICATE_TRACE_ID", [e["code"] for e in result["scan_errors"]])
