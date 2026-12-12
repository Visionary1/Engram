import json
import tempfile
import unittest
from pathlib import Path

from engram.context import compact_json
from engram.mcp_server import EngramMCPServer
from engram.types import EmbedConfig
from engram.vault import init_vault


class EvidencePageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.vault = Path(tmp.name, "vault")
        init_vault(self.vault, ["work"], init_git=False)
        self.server = EngramMCPServer(self.vault, mode="ro", embed_config=EmbedConfig(enabled=False))
        self.note = self.vault / "memories/work/plan.md"
        self.trace = self.vault / "traces/fresh/report.json"

    def context(self, *, error=False, **args):
        reply = self.server.handle_message({"jsonrpc": "2.0", "id": '자료"😀', "method": "tools/call",
                                             "params": {"name": "mem_context", "arguments": args}})
        self.assertLessEqual(len(compact_json(reply).encode()) + 1, args.get("max_bytes", 9000))
        result = reply["result"]
        payload = json.loads(result["content"][0]["text"])
        self.assertEqual(result["isError"], error, payload)
        if error:
            self.assertIn("error", payload)
            self.assertNotIn("items", payload)
        return payload

    def test_trace_provenance_in_search_id_and_recent_even_after_indexing(self):
        for origin, stakes in (("radar", "normal"), ("direct", "high")):
            metadata = dict(actor="observer", origin_tier=origin, stakes=stakes,
                            review_by="2030-07-01", source_chat="기획 회의")
            self.trace.write_text(json.dumps({"text": "heliotrope", **metadata}))
            for view in ("summary", "detail"):
                out = self.context(ids=["report"], query="heliotrope", orient=True, view=view)
                for rows in (out["orient"]["fresh_recent"], out["items"], out["hits"]):
                    self.assertEqual({k: rows[0][k] for k in metadata}, metadata)
            if origin == "radar":
                writer = EngramMCPServer(self.vault, mode="rw", embed_config=EmbedConfig(enabled=False))
                writer.index.sync(embed_missing=False)

    def test_dormant_requires_history_and_keeps_replacement(self):
        self.note.write_text("---\nreview_by: 2020-01-02\nstatus: dormant\nsuperseded_by: work/new\n"
                             "source_chat: archived\n---\nheliotrope")
        hidden = self.context(ids=["work/plan"], query="heliotrope")
        self.assertIn("error", hidden["items"][0])
        self.assertFalse(hidden["hits"])
        for view in ("summary", "detail"):
            out = self.context(ids=["work/plan"], query="heliotrope", include_history=True, view=view)
            for item in (out["items"][0], out["hits"][0]):
                self.assertEqual(item["status"], "dormant")
                self.assertEqual(item["superseded_by"], "work/new")
                self.assertEqual(item["review_by"], "2020-01-02")
                self.assertEqual(item["source_chat"], "archived")
                self.assertNotIn("stakes", item)

    def test_unicode_body_round_trip_with_budget_and_provenance(self):
        body = '한글👩🏿‍💻"\\\t\n' * 300 + "끝"
        sources = [f"trc_{i:032x}" for i in range(100)]
        chat = "🙂" * 200
        self.note.write_text("---\nsource_trace_ids: " + json.dumps(sources) + "\nsource_chat: " + chat
                             + "\n---\n" + body + "\n\n## History\nold")
        self.trace.write_text(json.dumps(dict(text=body, actor="author", origin_tier="radar", source_chat=chat)))
        for target, history, expected in (("work/plan", False, body), ("work/plan", True, body + "\n\n## History\nold"),
                                          ("report", False, body)):
            options = dict(ids=[target], max_bytes=2000, include_history=history)
            parts = []
            for _ in range(100):
                out = self.context(**options)
                item = out["items"][0]
                self.assertEqual(item["source_chat"], chat)
                if target == "report":
                    self.assertEqual(item["origin_tier"], "radar")
                else:
                    self.assertEqual(item["status"], "active")
                    self.assertEqual(item["source_trace_ids_omitted"] + len(item["source_trace_ids"]), len(sources))
                self.assertTrue(item["body"])
                parts.append(item["body"])
                if "next_cursor" not in item:
                    self.assertNotIn("body_truncated", item)
                    break
                self.assertTrue(item["body_truncated"])
                self.assertTrue(out["truncated"])
                options["cursor"] = item["next_cursor"]
            self.assertGreater(len(parts), 1)
            self.assertEqual("".join(parts), expected)

    def test_invalid_stale_and_mixed_continuations_are_errors(self):
        body = "abc" * 1500
        self.note.write_text(body)
        self.note.with_name("other.md").write_text(body)
        args = dict(ids=["work/plan"], max_bytes=2000)
        cursor = self.context(**args)["items"][0]["next_cursor"]
        args["cursor"] = cursor
        tampered = cursor[:-1] + ("0" if cursor[-1] != "0" else "1")
        for change in ({"ids": []}, {"ids": ["missing"]}, {"ids": ["work/other"]},
                       {"ids": ["work/plan", "work/other"]}, {"orient": True}, {"query": "abc"},
                       {"view": "summary"}, {"include_history": True}, {"cursor": 1}, {"cursor": "broken"},
                       {"cursor": tampered}, {"cursor": "0" * len(cursor)}, {"cursor": cursor + "\n"}):
            with self.subTest(change=change):
                self.context(error=True, **(args | change))
        self.assertEqual(self.context(**args), self.context(**args))
        self.note.write_text(body[:-1] + "Z")
        self.context(error=True, **args)

    def test_only_standalone_detail_offers_a_cursor(self):
        self.note.write_text("heliotrope " * 500)
        for options in ({"view": "summary"}, {"orient": True}, {"query": "heliotrope"},
                        {"ids": ["work/plan", "work/other"]}, {"max_bytes": 32000}):
            out = self.context(**({"ids": ["work/plan"], "max_bytes": 2000} | options))
            for row in out["items"] + out.get("hits", []):
                self.assertNotIn("next_cursor", row)

    def test_oversized_title_does_not_displace_source_or_body(self):
        title = "🙂" * 180
        chat = "😀" * 200
        self.note.write_text(f"---\ntitle: {title}\nsummary: {title}\nsource_chat: {chat}\n---\n" + "abc" * 1000)
        item = self.context(ids=["work/plan"], max_bytes=2000)["items"][0]
        self.assertEqual(item["source_chat"], chat)
        self.assertTrue(item["body"])
        self.assertTrue(item["title_omitted"])
        self.assertTrue(item["next_cursor"])
