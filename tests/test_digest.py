from __future__ import annotations

import array
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from engram.context import compact_json, tool_reply
from engram.digest import build_digest
from engram.lint import lint_vault
from engram.mcp_server import EngramMCPServer
from engram.types import EmbedConfig
from engram.vault import init_vault, load_index_file, write_atlas


class OrientationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name, "vault")
        init_vault(self.root, ["sample"], init_git=False)
        self.server = EngramMCPServer(self.root, embed_config=EmbedConfig(enabled=False))

    def memory(self, directory, name, *, kind="entity", updated="2020-01-01", status="active", due=""):
        path = self.root / directory / (name + ".md")
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(f"---\ntitle: {name}\nkind: {kind}\nupdated: {updated}\nstatus: {status}\n"
                        f"summary: Sample {name}\nreview_by: {due}\n---\nBody.\n", encoding="utf-8")

    def test_index_recency_active_scope_and_workflow_cap_without_atlas_or_scan(self):
        for i in range(12):
            self.memory("memories/sample", f"book{i:02}", kind="workflow", updated=f"2020-01-{i+1:02}")
        self.memory("memories/sample", "afirst", kind="workflow", updated="2020-01-12", due="2000-01-01")
        self.memory("memories/sample", "old", kind="workflow", updated="2030-01-01", status="dormant")
        self.memory("dormant", "moved", kind="workflow", updated="2030-01-01")
        self.memory("lenses", "base", kind="lens")
        self.server.index.sync(embed_missing=False)
        with patch("engram.index.scan_index_files", side_effect=AssertionError("unexpected scan")), \
                patch("engram.index.scan_memories_with_errors", side_effect=AssertionError("unexpected scan")):
            result = self.server.orient({})
        expected = ["sample/afirst"] + [f"sample/book{i:02}" for i in range(11, 2, -1)]
        self.assertEqual([w["id"] for w in result["workflows"]], expected)
        self.assertEqual(result["workflows"][0]["summary"], "Sample afirst")
        self.assertEqual(result["total_active_memories"], 14)
        self.assertEqual(result["lenses"], [{"id": "lenses/base", "summary": "Sample base"}])
        self.assertEqual(result["domains"], [{"domain": "sample", "active_memories": 13, "overdue_reviews": 1,
                                             "recent": expected[:4]}])
        self.assertEqual(self.server.call_tool("mem_context", {})["orient"]["workflows"], result["workflows"])

    def test_atlas_headings_and_domain_ids_round_trip_before_and_after_indexing(self):
        domains = {"anchors": "Anchors", "long-term": "Long-Term", "long_term": "Long_Term",
                   "lenses": "Lenses", "ßeta": "Sseta"}
        for slug in domains:
            self.memory(f"memories/{slug}", "entry")
        self.memory("lenses", "base", kind="lens")
        atlas = write_atlas(self.root)
        headings = [line for line in atlas.splitlines() if line.startswith("## ")]
        self.assertEqual(headings, ["## Lenses"] + [f"## {domains[slug]}" for slug in sorted(domains)])
        for indexed in (False, True):
            if indexed:
                self.server.index.sync(embed_missing=False)
            self.assertNotIn("ßeta/entry", self.server.orient({"domain": "sseta"})["atlas"])
            for slug, title in domains.items():
                with self.subTest(indexed=indexed, domain=slug):
                    result = self.server.orient({"domain": slug})
                    self.assertEqual([row["domain"] for row in result["domains"]], sorted(domains))
                    self.assertEqual(result["lenses"], [{"id": "lenses/base", "summary": "Sample base"}])
                    self.assertEqual(result["atlas"].splitlines(), [
                        "# Vault Atlas", "## Lenses", "- `lenses/base` [lens]: Sample base", "",
                        f"## {title}", f"- `{slug}/entry` [entity]: Sample entry",
                    ])

    def test_domain_filter_and_cold_metadata_accept_a_backtick_in_the_first_id(self):
        self.memory("memories/ßeta", "a`b")
        self.memory("memories/ßeta", "second")
        write_atlas(self.root)
        cold = self.server.orient({"domain": "ßeta"})
        self.assertIn("## Sseta", cold["atlas"])
        self.assertIn("`ßeta/a`b`", cold["atlas"])
        self.assertEqual(cold["domains"][0]["recent"], ["ßeta/a`b", "ßeta/second"])
        self.server.index.sync(embed_missing=False)
        self.assertEqual(self.server.orient({"domain": "ßeta"}), cold)

    def test_lint_detects_old_heading_until_atlas_is_rebuilt(self):
        self.memory("memories/sample", "entry")
        atlas = write_atlas(self.root)
        (self.root / "ATLAS.md").write_text(atlas.replace("## Sample", "## sample"))
        self.assertEqual([i.code for i in lint_vault(self.root) if i.severity == "error"], ["ATLAS_DRIFT"])
        self.assertEqual(write_atlas(self.root), atlas)
        self.assertEqual([i.code for i in lint_vault(self.root) if i.severity == "error"], [])

    def test_fallback_for_missing_and_unusable_indexes_and_wire_omissions(self):
        for i in range(12):
            self.memory("memories/sample", f"entry{i:02}", kind="workflow")
        self.memory("memories/sample", "ignored", status="dormant")
        write_atlas(self.root)
        cold = self.server.orient({})
        self.assertEqual(cold["domains"][0]["recent"], [f"sample/entry{i:02}" for i in range(4)])
        self.assertEqual([r["id"] for r in cold["workflows"]], [f"sample/entry{i:02}" for i in range(10)])
        self.assertEqual(cold["total_active_memories"], 12)
        self.server.index.sync(embed_missing=False)
        with closing(sqlite3.connect(self.server.index.db_path)) as conn:
            conn.execute("DROP TABLE memories")
            conn.commit()
        self.assertEqual(self.server.orient({}), cold)
        with self.server.index.db_path.open("wb") as out:
            out.write(b"broken")
        self.assertEqual(self.server.orient({}), cold)
        path = self.root / "ATLAS.md"
        path.write_text(path.read_text().replace("Sample entry", "Long text " * 65))
        response = self.server.call_tool("mem_context", {"max_bytes": 2000}, request_id=1)
        orient = response["orient"]
        self.assertTrue(response["truncated"])
        self.assertGreater(orient["workflows_omitted"], 0)
        self.assertEqual(len(orient["workflows"]) + orient["workflows_omitted"], 10)
        self.assertLessEqual(len(compact_json(tool_reply(1, response)).encode()) + 1, 2000)

    def test_atlas_published_after_index_prefers_current_entries_and_preserves_known_recency(self):
        self.memory("memories/sample", "a", kind="workflow", updated="2020-01-01")
        self.memory("memories/sample", "b", kind="workflow", updated="2021-01-01")
        self.memory("lenses", "base", kind="lens")
        self.server.index.sync(embed_missing=False)
        write_atlas(self.root)
        db_mtime = self.server.index.db_path.stat().st_mtime_ns
        os.utime(self.root / "ATLAS.md", ns=(db_mtime + 1, db_mtime + 1))
        self.assertEqual(self.server.orient({})["domains"][0]["recent"], ["sample/b", "sample/a"])
        self.memory("memories/sample", "c", kind="workflow")
        self.memory("memories/sample", "a", kind="workflow", status="dormant")
        write_atlas(self.root)
        os.utime(self.root / "ATLAS.md", ns=(db_mtime + 2, db_mtime + 2))
        result = self.server.orient({})
        self.assertEqual(result["domains"][0]["active_memories"], 2)
        self.assertEqual([r["id"] for r in result["workflows"]], ["sample/b", "sample/c"])

    def test_changed_date_reorders_after_cache_write_and_reads_only_the_edited_document(self):
        self.memory("memories/sample", "first", kind="workflow", updated="2021-01-01")
        self.memory("memories/sample", "second", kind="workflow", updated="2020-01-01")
        write_atlas(self.root)
        self.server.index.sync(embed_missing=False)
        original_atlas = (self.root / "ATLAS.md").read_bytes()
        self.memory("memories/sample", "second", kind="workflow", updated="2022-01-01")
        write_atlas(self.root)
        self.assertEqual(original_atlas, (self.root / "ATLAS.md").read_bytes())
        self.server.index._persist_query_vector((b"example", "sample", 1), array.array("f", [1.0]))
        index_before = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in (self.root / ".index").iterdir()}
        with patch("engram.index.load_index_file", wraps=load_index_file) as load:
            result = self.server.orient({})
        self.assertEqual(index_before, {p.name: (p.stat().st_mtime_ns, p.read_bytes())
                                        for p in (self.root / ".index").iterdir()})
        self.assertEqual([call.args[1] for call in load.call_args_list], ["memories/sample/second.md"])
        ids = ["sample/second", "sample/first"]
        self.assertEqual(result["domains"][0]["recent"], ids)
        self.assertEqual([row["id"] for row in result["workflows"]], ids)
        self.server.index.sync(embed_missing=False)
        with patch("engram.index.scan_index_files", side_effect=AssertionError("unexpected inventory")):
            self.assertEqual(self.server.orient({})["domains"][0]["recent"], ids)

    def test_cli_modes_do_not_write_and_use_exact_stdout_budget(self):
        cap = self.root / "traces/fresh/sample.json"
        cap.write_text(json.dumps({"trace_id": "sample", "text": "A fresh trace."}))
        self.memory("memories/sample", "work", kind="workflow")
        write_atlas(self.root)
        (self.root / "COMPASS.md").write_text("- 검토 [[sample/work]]\n", encoding="utf-8")

        def tree():
            return {p.relative_to(self.root): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                    for p in self.root.rglob("*")}

        for indexed in (False, True):
            if indexed:
                self.server.index.sync(embed_missing=False)
            before = tree()
            reference = None
            for mode in ("rw", "ro", "capture"):
                proc = subprocess.run([sys.executable, "-B", "-m", "engram", "--vault", str(self.root),
                                       "--mode", mode, "digest", "--max-bytes", "230", "--max-lines", "8",
                                       "--title", "오늘 요약"], check=True, capture_output=True,
                                      env={**os.environ, "PYTHONIOENCODING": "ascii"})
                self.assertEqual(reference or proc.stdout, proc.stdout)
                reference = proc.stdout
                self.assertLessEqual(len(proc.stdout), 230)
                out = proc.stdout.decode("utf-8")
                for token in ("오늘 요약", "Active memories: 1", "fresh traces: 1", "[[sample/work]]",
                              "Workflows: sample/work", "sample: 1 active, recent: sample/work"):
                    self.assertIn(token, out)
                self.assertEqual(tree(), before)


class DigestTests(unittest.TestCase):
    def setUp(self):
        self.source = {"total_active_memories": 2, "fresh_count": 1, "lenses": [{"id": "lenses/m"}],
                       "workflows": [{"id": "area/w", "summary": "irrelevant"}],
                       "domains": [{"domain": "area", "active_memories": 1, "recent": ["area/w"]}],
                       "compass": "- 검토 [[area/w]]\n"}

    def test_safe_compass_preserves_meaningful_text_and_intact_wikilinks(self):
        private = "/" + "Users/" + "example/Private Folder/Private File.md"
        forbidden = "".join(map(chr, (0x2013, 0x2014, 0x00B7, 0x318D, 0x30FB)))
        self.source["compass"] = (f"- Focus [[area/w]] {private} [[lenses/m]]\n"
                                  f"- Read `{private}` before review\n"
                                  f"- Verify {forbidden} today\n"
                                  f"- [[{private}|Private alias]]\n"
                                  "<!--\n- Hidden note\n-->\n```\n- Hidden example\n```\n")
        out = build_digest(self.source, title="Report " + forbidden)
        for token in ("Focus [[area/w]] [[lenses/m]]", "Read before review", "Verify", "today"):
            self.assertIn(token, out)
        for token in ("Private", "example", "Hidden", *forbidden):
            self.assertNotIn(token, out)
        self.assertEqual(build_digest(self.source, title="Report " + forbidden), out)

    def test_static_map_is_stable_and_preserves_ranges(self):
        self.source["compass"] = "## Active Focus\n- 1~3 days"
        before = build_digest(self.source, include_fresh_count=False)
        self.source["fresh_count"] = 200
        self.assertEqual(before, build_digest(self.source, include_fresh_count=False))
        self.assertIn("1~3 days", before)
        self.assertNotIn("fresh traces", before)
        self.assertIn("fresh traces: 200", build_digest(self.source))

    def test_only_active_focus_in_structured_compass_and_long_bullet_fits(self):
        self.source["compass"] = ("# Compass\n- Introductory note\n## Identity\n- Identity note\n"
                                  "## Active Focus (max 7)\n- [x] Closed note\n- 검토 [[area/w]] " + "긴 문장 " * 500
                                  + "\n## Due & Resurfaced\n- Deadline note\n## Needs Confirmation\n- Question note")
        out = build_digest(self.source)
        self.assertIn("검토 [[area/w]] 긴 문장", out)
        for label in ("Introductory", "Identity", "Closed", "Deadline", "Question"):
            self.assertNotIn(label, out)
        self.assertIn("area: 1 active", out)
        self.assertLessEqual(len(out.encode("utf-8")), 1200)
        self.assertEqual(out.count("[["), out.count("]]"))

    def test_ordered_focus_paths_markdown_labels_and_unchanged_wikilink_targets(self):
        roots = ("/" + "Users/demo/", "/" + "home/demo/", chr(126) + "/")
        path = "Documents/Private Folder/checklist.md"
        alternative = "[[sample/week" + chr(0x2013) + "one]]"
        self.source["compass"] = ("## Identity\n1. Other note\n## Active Focus (max 7)\n"
                                  f"1. **Review** [checklist]({roots[0]}{path}) before release\n"
                                  f"2) Open `{roots[1]}{path}` and [[area/w]]\n"
                                  f"3. Inspect {roots[2]}{path} [[lenses/m]]\n"
                                  f"4) Use {alternative} carefully\n5) [x] Finished note")
        out = build_digest(self.source)
        for text in ("**Review** checklist before release", "Open and [[area/w]]", "Inspect [[lenses/m]]",
                     "Use sample/week-one carefully"):
            self.assertIn(text, out)
        for text in ("Other note", "Finished note", "Private", "checklist.md", "[[sample/week-one]]", *roots):
            self.assertNotIn(text, out)

    def test_external_home_url_and_safe_target_survive_sanitizing(self):
        link = "[public checklist](https://docs.example/home/teams/checks)"
        self.source["compass"] = f"- Read {link} before approval and [[area/w|ops{chr(0x2013)}day]]."
        out = build_digest(self.source, title="제" * 2000)
        for text in (link + " before approval", "[[area/w|ops-day]]", "Workflows: area/w", "recent: area/w"):
            self.assertIn(text, out)
        self.assertLessEqual(len(out.encode()), 1200)

    def test_title_cannot_displace_header_counts(self):
        for budget in (40, 89, 1200):
            out = build_digest(self.source, title="a" * (budget - 1), max_bytes=budget)
            self.assertIn("Active memories: 2, fresh traces: 1", out)
            self.assertLessEqual(len(out.encode()), budget)
        self.assertIn("fresh traces: 1", build_digest(self.source, max_lines=1))

    def test_utf8_and_lf_are_charged_at_every_small_budget(self):
        for lines in (0, 1, 2, 5, 20):
            for size in range(160):
                result = build_digest(self.source, max_bytes=size, max_lines=lines, title="요약")
                self.assertLessEqual(len(result.encode("utf-8")), size)
                self.assertLessEqual(len(result.splitlines()), lines)
                self.assertEqual(result.count("[["), result.count("]]"))
                self.assertTrue(not result or result.endswith("\n"))
        with self.assertRaises(ValueError):
            build_digest(self.source, max_bytes=-1)
