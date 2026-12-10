from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import unicodedata
from pathlib import Path
from unittest.mock import patch

from engram.context import compact_json
from engram.embeddings import GeminiEmbedder
from engram.mcp_server import EngramMCPServer
from engram.types import EmbedConfig
from engram.vault import init_vault, load_doc, load_index_file


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name, "vault")
        init_vault(self.root, ["work"], init_git=False)
        self.server = EngramMCPServer(self.root, embed_config=EmbedConfig(enabled=False))
        self.ro = EngramMCPServer(self.root, mode="ro", embed_config=EmbedConfig(enabled=False))

    def doc(self, name, body, *, directory="nodes/work"):
        path = self.root / directory / (name + ".md")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\ntitle: {name}\nsummary: A concise summary\n---\n{body}", encoding="utf-8")
        return path

    def capture_file(self, filename, capture_id, day=1):
        path = self.root / "captures/inbox" / (filename + ".json")
        path.write_text(json.dumps({"capture_id": capture_id, "created_at": f"2026-01-{day:02}T00:00:00Z",
                                    "domain": "work", "actor": "author", "text": "새 소식\n둘째 줄"}))
        return path

    def context(self, args, *, server=None):
        return (server or self.ro).call_tool("mem_context", args)

    def on_wire(self, args):
        reply = self.ro.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                        "params": {"name": "mem_context", "arguments": args}})
        self.assertFalse(reply["result"]["isError"])
        return json.loads(reply["result"]["content"][0]["text"]), len(compact_json(reply).encode()) + 1

    def test_long_first_id_and_ranked_hit_fit_together_with_short_followers(self):
        self.doc("needle", "needle " * 700 + "end")
        self.doc("second", "needle here")
        self.doc("third", "needle there")
        ranked = self.context({"query": "needle", "max_bytes": 32000})["hits"]
        ids = [r["id"] for r in ranked]
        self.assertEqual(ids[0], "work/needle")
        for args, key in [({"ids": ids}, "items"), ({"query": "needle"}, "hits")]:
            with self.subTest(section=key):
                out, size = self.on_wire(args)
                self.assertLessEqual(size, 9000)
                self.assertFalse(out["truncated"])
                self.assertEqual([r["id"] for r in out[key]], ids)
                self.assertEqual([r["body"] for r in out[key]], [r["body"] for r in ranked])

    def test_short_rows_fit_and_long_rows_share_remaining_bytes(self):
        bodies = ["한" * 1800, "a" * 7000, "b" * 850, "짧은 본문"]
        ids = [f"work/doc{i}" for i in range(len(bodies))]
        for i, body in enumerate(bodies):
            self.doc(f"doc{i}", body)
        out, size = self.on_wire({"ids": ids, "max_bytes": 4000})
        rows = out["items"]
        self.assertEqual([row["id"] for row in rows], ids)
        self.assertEqual([row.get("body_truncated", False) for row in rows], [True, True, False, False])
        self.assertEqual([row["body"] for row in rows[2:]], bodies[2:])
        self.assertLessEqual(abs(len(rows[0]["body"].encode()) - len(rows[1]["body"].encode())), 4)
        self.assertTrue(3997 <= size <= 4000)

    def test_wire_cost_accounts_for_utf8_and_both_json_layers(self):
        for heavy, light in [("한" * 650, "a" * 750), ('"' * 500, "a" * 1100)]:
            with self.subTest(heavy=heavy[0]):
                self.doc("heavy", heavy)
                self.doc("light", light)
                out, size = self.on_wire({"ids": ["work/heavy", "work/light"], "max_bytes": 3000})
                self.assertLessEqual(3000 - size, 4)
                self.assertLessEqual(size, 3000)
                self.assertTrue(out["items"][0]["body_truncated"])
                self.assertEqual(out["items"][1]["body"], light)

    def test_section_reservations_follow_actual_remaining_demand(self):
        self.doc("early", "a" * 5000)
        self.doc("last", "marker")
        out, _ = self.on_wire({"ids": ["work/early"], "query": "marker", "max_bytes": 6500})
        self.assertFalse(out["truncated"])
        self.assertEqual(out["hits"][0]["body"], "marker")
        (self.root / "HORIZON.md").write_text("h" * 5500)
        out, _ = self.on_wire({"orient": True, "query": "marker"})
        self.assertFalse(out["truncated"])
        for tail in [{}, {"ids": ["work/last"]}, {"ids": ["work/missing"]}, {"query": "marker"}]:
            with self.subTest(tail=tail):
                out, size = self.on_wire({"orient": True, "max_bytes": 2000, **tail})
                self.assertTrue(out["orient"]["horizon_truncated"])
                self.assertTrue(1980 <= size <= 2000)
                if "ids" in tail:
                    self.assertEqual([r["id"] for r in out["items"]], tail["ids"])
                if "query" in tail:
                    self.assertEqual(out["hits"][0]["body"], "marker")

    def test_short_map_releases_room_for_domain_metadata(self):
        self.doc("a", "one")
        (self.root / "MAP.md").write_text("# Map\n## work\n- `work/a` [entity]: one\n")
        (self.root / "HORIZON.md").write_text("y" * 7000)
        out, size = self.on_wire({"orient": True, "include_map": True, "max_bytes": 2000})
        self.assertEqual(out["orient"]["domains"][0]["domain"], "work")
        self.assertEqual(out["orient"]["map"], (self.root / "MAP.md").read_text())
        self.assertTrue(1997 <= size <= 2000)

    def test_boundary_errors_list_accepted_values_and_keys(self):
        for mode in ["capture", "rw"]:
            server = EngramMCPServer(self.root, mode=mode, embed_config=EmbedConfig(enabled=False))
            registry = server.handle_message({"id": 1, "method": "tools/list"})["result"]["tools"]
            context_props, capture_props = [t["inputSchema"]["properties"] for t in registry]
            allowed_kinds = ", ".join(sorted(capture_props["kind"]["enum"]))
            self.assertEqual("decision" in allowed_kinds, mode == "rw")
            cases = [("mem_capture", {"kind": "state"}, ValueError, "state", allowed_kinds),
                     ("mem_capture", {"kind": ""}, ValueError, "kind", allowed_kinds),
                     ("mem_capture", {"stakes": "urgent"}, ValueError, "urgent", "high, normal"),
                     ("mem_capture", {"flag": 1}, ValueError, "flag", ", ".join(sorted(capture_props.keys() | {"stakes"}))),
                     ("mem_context", {"kind": "state"}, ValueError, "state", ", ".join(context_props["kind"]["enum"]))]
            if mode == "capture":
                cases.append(("mem_capture", {"kind": "decision"}, PermissionError, "decision", allowed_kinds))
            for tool, args, err, bad, allowed in cases:
                with self.subTest(mode=mode, args=args, tool=tool):
                    with self.assertRaises(err) as caught:
                        server.call_tool(tool, {**({"text": "test"} if tool == "mem_capture" else {}), **args})
                    self.assertIn(bad, str(caught.exception))
                    self.assertIn("Allowed: " + allowed, str(caught.exception))

    def test_rbac_and_strict_inputs(self):
        for mode in ["ro", "capture", "rw"]:
            server = EngramMCPServer(self.root, mode=mode)
            reply = server.handle_message({"id": 1, "method": "tools/list"})["result"]
            self.assertEqual([t["name"] for t in reply["tools"]],
                             ["mem_context"] + ([] if mode == "ro" else ["mem_capture"]))
            self.assertEqual(reply["tools"][0]["inputSchema"]["properties"]["max_bytes"]["default"], 9000)
            for legacy in ("mem_read", "mem_orient", "mem_recall"):
                with self.assertRaises(PermissionError):
                    server.call_tool(legacy, {})
        for args in [{"max_bytes": True}, {"limit": "8"}, {"hops": 3}, {"max_bytes": 1999},
                     {"limit": 31}, {"max_bytes": 32001}, {"ids": ["x"] * 11}, {"ids": "x"},
                     {"ids": [3]}, {"ids": ["../HORIZON"]}, {"ids": ["/outside"]},
                     {"include_pending": 0}, {"domain": 4}, {"kind": "nope"}, {"query": " "},
                     {"query": ["x"]}, {"orient": None}, {"unexpected": "field"}]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.context(args)
        for args in [{"text": {}}, {"text": "x", "entities": "x"}, {"text": "x", "force": "true"}]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.server.call_tool("mem_capture", args)

    def test_pending_recent_order_limit_and_opt_out(self):
        for i in range(1, 20):
            self.capture_file(f"filename{i}", f"cap{i}", day=i)
        orient = self.context({})["orient"]
        self.assertEqual(orient["pending_count"], 19)
        recent = orient["pending_recent"]
        self.assertEqual([r["id"] for r in recent], [f"cap{i}" for i in range(19, 4, -1)])
        self.assertEqual(recent[0], {"id": "cap19", "created_at": "2026-01-19", "actor": "author",
                                     "kind": "fact", "domain": "work", "summary": "새 소식 둘째 줄"})
        self.assertNotIn("pending_recent", self.context({"include_pending": False})["orient"])
        self.assertNotIn("orient", self.context({"query": "새 소식"}))
        self.assertIn("orient", self.context({"query": "새 소식", "orient": True}))

    def test_direct_ids_read_current_files_without_enumerating_unrelated_docs(self):
        path = self.doc("fresh", "This is the old body")
        self.doc("broken", "ignored").write_bytes(b"\xff")
        self.capture_file("direct", "direct")
        path.write_text("This is the current body")
        with patch("engram.context.load_doc", wraps=load_doc) as loader, \
                patch("engram.context.load_index_file", wraps=load_index_file) as capture_loader:
            out = self.context({"ids": ["work/fresh", "direct", "work/missing"]})
        self.assertEqual(loader.call_count, 2)
        self.assertEqual(capture_loader.call_count, 1)
        self.assertEqual([item.get("body") for item in out["items"]], ["This is the current body", "새 소식\n둘째 줄", None])
        self.assertNotIn("scan_errors", out)
        self.assertEqual(self.ro.read({"id": "work/fresh"})["scan_errors"][0]["code"], "BAD_DOC")

    def test_cli_read_parses_one_current_file_and_preserves_first_match(self):
        source = self.doc("same", "first matching node", directory="nodes/models")
        self.doc("same", "later model", directory="models")
        for i in range(12):
            self.doc(f"unrelated{i}", "unchanged")
        cap = self.capture_file("a_import", "samecap")
        self.capture_file("z_import", "samecap").write_text(json.dumps({"capture_id": "samecap", "text": "later"}))
        cold_doc = self.ro.read({"id": "models/same"})
        cold_cap = self.ro.read({"id": "samecap"})
        self.assertEqual(cold_doc["rel_path"], source.relative_to(self.root).as_posix())
        self.assertEqual(cold_cap["rel_path"], cap.relative_to(self.root).as_posix())
        self.server.index.sync(embed_missing=False)
        for target, cold in [("models/same", cold_doc), ("samecap", cold_cap)]:
            with self.subTest(target=target), patch("engram.mcp_server.load_index_file", wraps=load_index_file) as loader:
                self.assertEqual(self.ro.read({"id": target}), cold)
                self.assertEqual(loader.call_count, 1)
                self.assertEqual(loader.call_args.args[1], cold["rel_path"])

    def test_cli_read_includes_changed_unrelated_errors_with_original_scope(self):
        self.doc("active", "valid")
        path = self.doc("damaged", "original")
        self.capture_file("c", "cap")
        self.server.index.sync(embed_missing=False)
        path.write_bytes(b"\xff")
        bad_cap = self.root / "captures/inbox/unreadable.json"
        bad_cap.write_text("broken")
        args = {"id": "work/active"}
        with patch("engram.mcp_server.load_index_file", wraps=load_index_file) as loader:
            doc = self.ro.read(args)
            self.assertEqual([r["code"] for r in doc["scan_errors"]], ["BAD_DOC"])
            self.assertEqual([c.args[1] for c in loader.call_args_list],
                             ["nodes/work/active.md", "nodes/work/damaged.md"])
        cap = self.ro.read({"id": "cap"})
        self.assertEqual([r["code"] for r in cap["scan_errors"]], ["BAD_DOC", "BAD_CAPTURE"])
        with self.assertRaisesRegex(OSError, "BAD_CAPTURE"):
            self.ro.read({"id": "missing"})

    def test_imported_id_uses_verified_path_and_handles_stale_or_missing_index(self):
        path = self.capture_file("renamed", "cap_imported")
        self.assertEqual(self.context({"ids": ["cap_imported"]})["items"][0]["id"], "cap_imported")
        self.server.index.sync(embed_missing=False)
        with patch("engram.context.load_index_file", wraps=load_index_file) as capture_loader:
            self.assertEqual(self.context({"ids": ["cap_imported"]})["items"][0]["body"], "새 소식\n둘째 줄")
        self.assertEqual(capture_loader.call_count, 1)
        path.write_text(json.dumps({"capture_id": "cap_other", "text": "wrong item"}))
        self.assertIn("error", self.context({"ids": ["cap_imported"]})["items"][0])

    def test_models_and_archive_are_history_gated(self):
        self.doc("live", "Active section\n\n## History\nobsolete marker", directory="models")
        self.doc("old", "archived marker", directory="archive/2025")
        args = {"ids": ["models/live", "archive/2025/old"]}
        active = self.context(args)["items"]
        self.assertNotIn("obsolete marker", active[0]["body"])
        self.assertIn("include_history", active[1]["error"])
        full = self.context({**args, "include_history": True})["items"]
        self.assertIn("obsolete marker", full[0]["body"])
        self.assertEqual(full[1]["body"], "archived marker")

    def test_scanned_path_shapes_and_shadowing(self):
        self.doc("same", "node marker", directory="nodes/models")
        self.doc("past", "node archive marker", directory="nodes/archive")
        self.doc("lone", "bare node", directory="nodes")
        self.doc("child", "deep node", directory="nodes/work/team")
        self.doc("nested", "deep model", directory="models/sub")
        self.doc("track", "unqualified archive", directory="archive/2025")

        ids = ["models/same", "archive/past", "nodes/lone", "nodes/work/team/child", "models/sub/nested"]
        self.assertEqual([r["body"] for r in self.context({"ids": ids})["items"]],
                         ["node marker", "node archive marker", "bare node", "deep node", "deep model"])
        archived = self.context({"ids": ["2025/track"], "include_history": True})["items"][0]
        self.assertEqual((archived["id"], archived["body"]), ("archive/2025/track", "unqualified archive"))

        self.doc("same", "model wins", directory="models")
        self.doc("past", "archive wins", directory="archive")
        self.doc("lone", "nested path wins", directory="nodes/nodes")
        full = self.context({"ids": ids[:3], "include_history": True})["items"]
        self.assertEqual([r["body"] for r in full], ["model wins", "archive wins", "nested path wins"])
        self.assertIn("error", self.context({"ids": ["archive/past"]})["items"][0])

    def test_current_duplicate_capture_winner_in_explicit_ids_and_search(self):
        native = self.capture_file("cap_target", "cap_target")
        native.write_text(json.dumps({"capture_id": "cap_target", "text": "needle native"}))
        for i in range(5):
            self.capture_file(f"zz_unrelated{i}", f"unrelated{i}")
        imported = self.capture_file("z_import", "legacy/id")
        self.server.index.sync(embed_missing=False)
        self.assertEqual(self.context({"ids": ["legacy/id"]})["items"][0]["body"], "새 소식\n둘째 줄")

        imported.write_text(json.dumps({"capture_id": "cap_target", "text": "needle current imported"}))
        with patch("engram.context.load_index_file", wraps=load_index_file) as loader:
            item = self.context({"ids": ["cap_target"]})["items"][0]
        self.assertEqual(item["body"], "needle current imported")
        self.assertEqual(loader.call_count, 1)
        self.assertEqual(self.context({"query": "needle"})["hits"][0]["body"], item["body"])

        imported.write_text(json.dumps({"capture_id": "legacy/id", "text": "slashwinner marker"}))
        out = self.context({"ids": ["cap_target", "legacy/id"], "query": "slashwinner"})
        self.assertEqual([r["body"] for r in out["items"]], ["needle native", "slashwinner marker"])
        self.assertEqual(out["hits"][0]["body"], out["items"][1]["body"])

    def test_hydrates_first_three_compacts_others_and_keeps_debug_opt_in(self):
        for i in range(7):
            self.doc(f"book{i}", f"commonneedle section {i}")
        out = self.context({"query": "commonneedle", "limit": 7})
        self.assertEqual(len(out["hits"]), 7)
        self.assertEqual([bool(h.get("body")) for h in out["hits"]], [True] * 3 + [False] * 4)
        self.assertEqual(["snippet" in h for h in out["hits"]], [False] * 3 + [True] * 4)
        self.assertFalse(any("signals" in h for h in out["hits"]))
        debug = self.context({"query": "commonneedle", "debug": True})
        self.assertIn("signals", debug["hits"][0])
        self.assertIn("debug", debug)
        self.assertNotIn("debug", out)

    def test_truncated_hit_preserves_late_matching_passage_without_duplicate_snippet(self):
        for label, prefix, marker, query in [
            ("multiline", "앞부분 " * 4000, "Wednesday\nmeeting", "Wednesday"),
            ("decomposed", unicodedata.normalize("NFD", "앞부분 " * 4000 + "수요일 "), "Wednesday", "Wednesday"),
            ("korean", "앞부분 " * 4000, unicodedata.normalize("NFD", "수요일"), "수요일"),
            ("whitespace", "early " * 4000 + " " * 4000, "Wednesday", "Wednesday"),
        ]:
            with self.subTest(label=label):
                body = prefix + marker + " 끝부분" * 4000
                self.doc("agenda", body)
                hit = self.context({"query": query, "max_bytes": 2000})["hits"][0]
                self.assertIn(marker, hit["body"])
                self.assertIn(hit["body"], body)
                self.assertTrue(hit["body_truncated"])
                self.assertNotIn("snippet", hit)
                exact = self.context({"ids": ["work/agenda"], "max_bytes": 2000})["items"][0]
                self.assertTrue(body.startswith(exact["body"]))

    def test_case_distinct_ids_across_buckets_return_the_exact_body(self):
        self.doc("Case", "node version", directory="nodes/models")
        self.doc("case", "model version", directory="models")
        ids = ["models/Case", "models/case", "models/CASE"]
        rows = self.context({"ids": ids})["items"]
        self.assertEqual([row.get("body") for row in rows], ["node version", "model version", None])
        self.assertIn("error", rows[-1])

    def test_hit_body_and_snippet_share_the_ranked_snapshot(self):
        path = self.doc("snapshot", "needle from the first revision")
        recall = self.ro.recall

        def change_after_search(args, **options):
            result = recall(args, **options)
            path.write_text("body from the next revision")
            return result

        with patch.object(self.ro, "recall", side_effect=change_after_search):
            hit = self.context({"query": "needle", "debug": True})["hits"][0]
        self.assertIn("first revision", hit["snippet"])
        self.assertIn("first revision", hit["body"])
        self.assertIn("next revision", self.context({"ids": ["work/snapshot"]})["items"][0]["body"])

    def test_stdio_wire_budget_includes_nested_escaping_and_unicode(self):
        block = '한글😀"\\\t\n' * 1000
        self.doc("budget", "needle\n" + block)
        (self.root / "HORIZON.md").write_text(block)
        (self.root / "MAP.md").write_text("# Map\n## work\n" + block)
        self.capture_file("pending", "pending")
        args = {"orient": True, "include_map": True, "ids": ["work/budget"], "query": "needle"}
        requests = [{"jsonrpc": "2.0", "id": 'quoted"😀' * 5, "method": "tools/call",
                     "params": {"name": "mem_context", "arguments": args if maximum is None else {**args, "max_bytes": maximum}}}
                    for maximum in (2000, None, 12000, 32000)]
        result = subprocess.run([sys.executable, "-B", "-m", "engram", "--mode", "ro", "--no-embed",
                                 "--vault", str(self.root), "mcp"], check=True, capture_output=True,
                                env={**os.environ, "PYTHONIOENCODING": "ascii"}, input="".join(compact_json(r) + "\n" for r in requests).encode())
        for line, maximum in zip(result.stdout.splitlines(keepends=True), (2000, 9000, 12000, 32000), strict=True):
            self.assertLessEqual(len(line), maximum)
            reply = json.loads(line)["result"]
            self.assertFalse(reply["isError"])
            payload = json.loads(reply["content"][0]["text"])
            self.assertTrue(payload["truncated"])
            self.assertTrue(payload["orient"]["map_truncated"])
            self.assertEqual(payload["orient"]["pending_recent"][0]["id"], "pending")
            self.assertTrue(payload["items"][0]["body_truncated"])
            if maximum >= 9000:
                self.assertTrue(payload["hits"][0]["body"])

    def test_capture_stays_local_and_immediately_searchable(self):
        self.doc("match", "local exact-needle marker")
        server = EngramMCPServer(self.root, embed_config=EmbedConfig(enabled=True))
        with patch.object(GeminiEmbedder, "embed", side_effect=AssertionError("unexpected query embedding")), \
             patch.object(GeminiEmbedder, "embed_batch", side_effect=AssertionError("unexpected document embedding")):
            out = server.call_tool("mem_capture", {"text": "local exact-needle fresh capture"})
        self.assertTrue(out["indexed_immediately"])
        self.assertIn("work/match", [r["id"] for r in out["related_candidates"]])
        hits = self.context({"query": "fresh capture"})["hits"]
        self.assertIn(out["capture_id"], [hit["id"] for hit in hits])
