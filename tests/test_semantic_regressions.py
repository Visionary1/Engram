import array
import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engram.embeddings import EmbeddingError, GeminiEmbedder
from engram.index import EngramIndex
from engram.lint import lint_vault
from engram.mcp_server import EngramMCPServer
from engram.types import EmbedConfig
from engram.vault import init_vault


class SemanticRegressionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.vault = Path(tmp.name) / "vault"
        init_vault(self.vault, ["life"], init_git=False)
        self.server = EngramMCPServer(self.vault, mode="rw", embed_config=EmbedConfig(enabled=False))

    def capture(self, text, **kwargs):
        return self.server.call_tool("mem_capture", {"text": text, **kwargs})

    def memory(self, slug, summary, body):
        path = self.vault / "memories" / "life" / f"{slug}.md"
        path.write_text(
            f"---\ntitle: {slug}\nkind: entity\nsummary: {summary}\nupdated: 2026-12-10\n---\n{body}\n",
            encoding="utf-8",
        )

    def test_exact_capture_preserves_meaningful_characters(self):
        for first, second in [
            ("dose mg", "dose Mg"),
            ("1. Priority", "2. Priority"),
            ("1) Choice", "Choice"),
            ("- 5 degrees", "5 degrees"),
            ("[group]", "group"),
            ("Release ready?", "Release ready!"),
            ("Threshold 1.", "Threshold 1"),
            ("-- flag", "flag"),
            ("- x", "x"),
            ("cos theta", "- cos theta"),
            ("sin theta", "* sin theta"),
            ("rate + fee", "- rate + fee"),
            ("total/net changes", "- total/net changes"),
            ("profit less(tax)", "* profit less(tax)"),
            ("host service.local.", "host service.local"),
            ("*", "**"),
        ]:
            with self.subTest(first=first, second=second):
                self.assertFalse(self.capture(first)["deduped"])
                self.assertFalse(self.capture(second)["deduped"])
                self.assertTrue(self.capture(first)["deduped"])
                self.assertTrue(self.capture(second)["deduped"])

    def test_list_structure_is_specific_to_markdown_body(self):
        self.memory("formula", "- summary expression", "## Current\n- - cos alpha\n* positive value\n- * sin beta")
        for text in ("summary expression", "cos alpha", "- positive value", "sin beta"):
            self.assertFalse(self.capture(text)["deduped"], text)
        for text in ("- summary expression", "- cos alpha", "positive value", "* sin beta"):
            self.assertEqual(self.capture(text)["matched_source"], "memory", text)

    def test_mixed_markdown_lists_include_first_and_indented_items(self):
        self.memory("mixed", "Mixed note", (
            "- First item\n## Current\nAn ordinary paragraph\n"
            "| Name | Score |\n| ---- | ----- |\n| Vega | 7 |\n"
            "* Parent item\n  - Nested item\n\t*\tNested tab item\n"
            "- - cos alpha\n- --dry-run\n-no-space"
        ))
        for text in ("First item", "An ordinary paragraph", "| Vega | 7 |", "Parent item",
                     "Nested item", "Nested tab item", "- cos alpha", "--dry-run", "-no-space"):
            with self.subTest(text=text):
                self.assertEqual(self.capture(text)["matched_source"], "memory")
        for text in ("cos alpha", "dry-run", "no-space", "Vega", "First"):
            with self.subTest(text=text):
                self.assertFalse(self.capture(text)["deduped"])

    def test_fenced_examples_do_not_supply_facts(self):
        self.memory("code", "Code examples", (
            "```text\n- cos delta\n\x7e\x7e\x7e\nPlain example\n```\n"
            "  \x7e\x7e\x7etext\n* sin gamma\n```\nAnother example\n  \x7e\x7e\x7e\n- Outside fact\n"
            "```\nUnclosed example"
        ))
        for text in ("cos delta", "- cos delta", "Plain example", "sin gamma",
                     "* sin gamma", "Another example", "Unclosed example", "```text", "\x7e\x7e\x7e"):
            with self.subTest(text=text):
                self.assertFalse(self.capture(text)["deduped"])
        self.assertEqual(self.capture("Outside fact")["matched_source"], "memory")

    def test_long_fences_protect_examples_and_history_headings(self):
        for char, slug in (("`", "backticks"), ("\x7e", "tildes")):
            with self.subTest(char=char):
                body = (
                    f"{char * 4}text\n{char * 3}\n- {slug} short fence example\n"
                    f"## History inside code\n{char * 4} text\n- {slug} suffix example\n"
                    f"{char * 5} \t\n- {slug} outside fact\n"
                    f"## History\n{char * 4}\n{char * 3}\n## Misleading heading\n"
                    f"{char * 4}\n- {slug} historical fact\n## Current\n- {slug} current fact"
                )
                self.memory(slug, "Fence examples", body)
                active = self.server.read({"id": f"life/{slug}"})["body"]
                self.assertIn("## History inside code", active)
                self.assertNotIn("Misleading heading", active)
                self.assertNotIn(f"{slug} historical fact", active)
                for suffix in ("short fence example", "suffix example", "historical fact"):
                    self.assertFalse(self.capture(f"{slug} {suffix}")["deduped"])
                for suffix in ("outside fact", "current fact"):
                    self.assertEqual(self.capture(f"{slug} {suffix}")["matched_source"], "memory")

    def test_fences_opened_by_list_items_keep_following_facts(self):
        cases = (
            ("list", "- ", "  ", "```"),
            ("nested", "  - * ", "      ", "\x7e\x7e\x7e"),
            ("ordered", "1. ", "   ", "```"),
            ("quoted", "> - ", ">   ", "\x7e\x7e\x7e"),
            ("list-quote", "- > ", "  > ", "```"),
            ("double-quote", "> - > 1) ", ">   >    ", "```"),
        )
        for slug, prefix, continuation, marker in cases:
            with self.subTest(slug=slug):
                example = f"{slug} code example"
                outside = f"{slug} outside fact"
                self.memory(slug, "Fence examples", (
                    f"{prefix}{marker}text\n{continuation}- {marker}\n"
                    f"{continuation}> {marker}\n{continuation}- {example}\n"
                    f"{continuation}{marker}\n- ```inline code```\n- {outside}"
                ))
                index = EngramIndex(self.vault, EmbedConfig(enabled=False))
                self.assertIsNone(index.check_capture_duplicate(f"{continuation}{marker}"))
                for text in (example, f"{continuation}- {example}"):
                    self.assertFalse(self.capture(text)["deduped"])
                self.assertEqual(self.capture(outside)["matched_source"], "memory")

    def test_unclosed_fence_stops_at_end_of_its_list_or_quote(self):
        cases = (
            ("list", "- ```text\n  - example\n- Outside fact"),
            ("quote", "> ```text\n> example\n\n## Current\n- Outside fact"),
            ("quote-heading", "> ```text\n> example\n## Current\n- Outside fact"),
            ("nested", "- Parent\n  * ```text\n    example\n  * Outside fact"),
            ("quotes-and-list", "> - > ```text\n>   > example\n> - Sibling\n- Outside fact"),
            ("continuation", "- Parent\n  ```text\n  example\n- Outside fact"),
        )
        for slug, body in cases:
            with self.subTest(slug=slug):
                self.memory(slug, slug, body.replace("example", f"{slug} example")
                         .replace("Outside fact", f"{slug} outside fact"))
                self.assertFalse(self.capture(f"{slug} example")["deduped"])
                self.assertEqual(self.capture(f"{slug} outside fact")["matched_source"], "memory")
        self.memory("root", "Root example", "```text\n\n## Current\n- Root example detail")
        self.assertFalse(self.capture("Root example detail")["deduped"])

    def test_indented_code_and_display_math_do_not_supply_facts(self):
        self.memory("literal", "Literal examples", (
            "Text\n\n    - signed design example\n\nOutside\n\n"
            "$$\n- x + y\n## History in math\n$$\n\n- Parent\n    - Nested list fact"
        ))
        self.memory("first-code", "Code first", "    - signed first example\n\n- Next fact")
        for text in ("signed design example", "x + y", "signed first example"):
            with self.subTest(text=text):
                self.assertFalse(self.capture(text)["deduped"])
        for text in ("Outside", "Nested list fact", "Next fact"):
            with self.subTest(text=text):
                self.assertEqual(self.capture(text)["matched_source"], "memory")

    def test_html_code_blocks_end_at_their_matching_tag(self):
        self.memory("html", "HTML examples", (
            "<PrE class='sample'><CODE title='</pre>'>\n"
            "<![unknown declaration]>\n- negative example\n"
            "</code>\n## History inside pre\n- still preformatted\n</PRE>\n- After pre\n"
            "<CoDe data-value='>'>\n- code example\n</codec>\n- still code\n</cOdE>\n"
            "<pre><code>one line</code></pre>\n- After one line\n"
            "<prelude>\n- After prelude\n<code-block>\n- After code-block\n"
            "The string `<pre>` is an example.\n- After inline example"
        ))
        for text in ("negative example", "still preformatted", "code example", "still code"):
            with self.subTest(text=text):
                self.assertFalse(self.capture(text)["deduped"])
        for text in ("After pre", "After one line", "After prelude", "After code-block",
                     "After inline example"):
            with self.subTest(text=text):
                self.assertEqual(self.capture(text)["matched_source"], "memory")

    def test_unclosed_html_raw_text_example_keeps_next_fact_and_history(self):
        for outer, inner in (("pre", "script"), ("code", "style"),
                             ("pre", "textarea"), ("code", "plaintext")):
            with self.subTest(outer=outer, inner=inner):
                fact = f"Current fact after {inner}"
                old = f"Old fact after {inner}"
                self.memory(inner, "HTML example", (
                    f"<{outer}>\n<{inner}>\n</{outer}>\n- {fact}\n## History\n- {old}"
                ))
                args = {"id": f"life/{inner}"}
                active = self.server.read(args)
                self.assertTrue(active["has_history"])
                self.assertNotIn(old, active["body"])
                full = self.server.read({**args, "include_history": True})
                self.assertIn(f"## History\n- {old}", full["body"])
                self.assertEqual(self.capture(fact)["matched_source"], "memory")

    def test_entity_coverage_is_local_to_matching_fact(self):
        self.memory("record", "The bill is paid.", "- Orion is retired.\n- Lyra is active.")
        cases = [
            ("The bill is paid.", ["Orion"], False),
            ("Orion is retired.", ["Lyra"], False),
            ("Lyra is active.", ["Lyra"], True),
            ("Lyra is active.", ["lyra"], False),
        ]
        for text, entities, covered in cases:
            with self.subTest(text=text, entities=entities):
                result = self.capture(text, entities=entities)
                self.assertEqual(result["deduped"], covered)
                if covered:
                    self.assertEqual(result["matched_source"], "memory")

    def test_punctuation_can_be_part_of_the_entity_name(self):
        self.memory("languages", "C++ is enabled.", "service.local is active.")
        for fact, part, whole in [
            ("C++ is enabled.", "C", "C++"),
            ("service.local is active.", "local", "service.local"),
        ]:
            self.assertFalse(self.capture(fact, entities=[part])["deduped"])
            self.assertEqual(self.capture(fact, entities=[whole])["matched_source"], "memory")

    def test_duplicate_reports_errors_from_scanned_sources(self):
        self.capture("Fresh match")
        self.memory("record", "Memory match", "Some details")
        (self.vault / "memories/life/bad.md").write_bytes(b"\xff")
        (self.vault / "traces/fresh/bad.json").write_text("{")
        index = EngramIndex(self.vault, EmbedConfig(enabled=False))
        for text, paths in [
            ("Fresh match", {"traces/fresh/bad.json"}),
            ("Memory match", {"traces/fresh/bad.json", "memories/life/bad.md"}),
        ]:
            match = index.check_capture_duplicate(text)
            self.assertEqual({e["path"] for e in match["scan_errors"]}, paths)

    def test_model_discovery_validates_response_shape(self):
        embedder = GeminiEmbedder(EmbedConfig())
        def discover(payload):
            response = io.BytesIO(json.dumps(payload).encode())
            with patch.object(embedder, "api_key", return_value="offline"), patch(
                "urllib.request.urlopen", return_value=response,
            ):
                return embedder.list_embedding_models()
        for payload in [
            None, [], {}, {"models": "one"}, {"models": [None]}, {"models": [{}]},
            {"models": [{"name": 1}]}, {"models": [{"name": "m", "supportedGenerationMethods": "embedContent"}]},
            {"models": [{"name": "m", "supportedGenerationMethods": [None]}]},
        ]:
            with self.subTest(payload=payload), self.assertRaises(EmbeddingError):
                discover(payload)
        self.assertEqual(discover({"models": []}), [])
        self.assertEqual(discover({"models": [
            {"name": "models" + "/embedding-b"}, {"name": "models" + "/other"},
            {"name": "models" + "/a", "supportedGenerationMethods": ["embedContent"]},
        ]}), ["a", "embedding-b"])

    def test_invalid_embedding_response_is_typed_for_single_and_batch(self):
        embedder = GeminiEmbedder(EmbedConfig(dim=2))
        invalid_entries = [None, "bad", {}, {"values": {}}, {"values": []}, {"values": [1]},
                           {"values": ["1", 1]}, {"values": [True, 1]}, {"values": [1e300, 1]},
                           {"values": [float("nan"), 1]}, {"values": [float("inf"), 1]},
                           {"values": [10**500, 1]}, {"values": [0, -0.0]},
                           {"values": [1e-100, 0]}]
        for batch in (False, True):
            good = {"values": [3, 4]}
            def call(payload):
                response = io.BytesIO(json.dumps(payload).encode())
                with patch("urllib.request.urlopen", return_value=response):
                    return embedder.embed_batch(["one", "two"]) if batch else [embedder.embed("one")]
            def payload(entry):
                return {"embeddings": [good, entry]} if batch else {"embedding": entry}
            with patch.object(embedder, "api_key", return_value="offline"):
                for invalid in [None, [], {}, *(payload(entry) for entry in invalid_entries)]:
                    with self.subTest(batch=batch, invalid=invalid), self.assertRaises(EmbeddingError):
                        call(invalid)
                for vec in call(payload(good)):
                    self.assertAlmostEqual(vec[0], 0.6, places=6)
                    self.assertAlmostEqual(vec[1], 0.8, places=6)

    def test_zero_document_and_query_embeddings_allow_lexical_recall(self):
        self.memory("weather", "Weather report", "Rainfall forecast")
        index = EngramIndex(self.vault, EmbedConfig(dim=2))
        responses = [
            io.BytesIO(b'{"embedding":{"values":[0,0]}}'),
            io.BytesIO(b'{"embedding":{"values":[1,0]}}'),
            io.BytesIO(b'{"embedding":{"values":[0,0]}}'),
        ]
        with patch.object(index.embedder, "api_key", return_value="offline"), patch(
            "urllib.request.urlopen", side_effect=responses,
        ):
            rejected = index.sync(embed_missing=True)
            self.assertEqual(rejected["embedded_now"], 0)
            self.assertIn("Zero-norm", rejected["embed_error"])
            self.assertEqual(index.sync(embed_missing=True)["embedded_now"], 1)
            result = index.recall("Rainfall")
        self.assertEqual(result.search_mode, "lexical_fallback")
        self.assertIn("Zero-norm", result.embed_error)
        self.assertEqual(result.hits[0].id, "life/weather")
        self.assertNotIn("semantic", result.hits[0].signals)

    def test_capture_returns_durable_id_and_defers_embedding_errors(self):
        self.server = EngramMCPServer(self.vault, mode="rw", embed_config=EmbedConfig(dim=2))
        with patch.object(GeminiEmbedder, "api_key", return_value="offline"), patch(
            "urllib.request.urlopen", side_effect=lambda *a, **k: io.BytesIO(b'{"embedding":{"values":[{},0]}}')
        ) as transport:
            result = self.capture("Weather observation")
            transport.assert_not_called()
            self.assertTrue(self.server.index.sync(embed_missing=True)["embed_error"])
        self.assertTrue(result["indexed_immediately"])
        self.assertIsNone(result["embed_error"])
        saved = json.loads((self.vault / result["rel_path"]).read_text(encoding="utf-8"))
        self.assertEqual(saved["trace_id"], result["trace_id"])
        self.assertEqual(saved["text"], "Weather observation")

    def test_lint_checks_all_comparable_groups_once_and_reports_nonfinite(self):
        for slug in ("a", "b", "c", "d", "e"):
            self.memory(slug, f"Summary {slug}", f"Fact {slug}")
        EngramIndex(self.vault, EmbedConfig(enabled=False)).sync()
        with contextlib.closing(sqlite3.connect(self.vault / ".index" / "engram.db")) as conn, conn:
            hashes = dict(conn.execute("SELECT title, content_hash FROM memories"))
            groups = [
                ("one", {"a": [1, 0], "b": [1, 0], "e": [0, 1]}),
                ("two", {"a": [1, 0], "b": [1, 0]}),
                ("one", {"c": [1, 0, 0], "d": [1, 0, 0]}),
                ("bad", {"a": [float("inf"), 0], "b": [1, 0], "c": [float("nan"), 0]}),
            ]
            for model, items in groups:
                for slug, values in items.items():
                    conn.execute("INSERT INTO embedding_cache VALUES (?, ?, ?, ?)",
                                 (hashes[slug], model, len(values), array.array("f", values).tobytes()))
            conn.execute("INSERT INTO embedding_cache VALUES (?, ?, ?, ?)",
                         (hashes["a"], "bad-dim", float("inf"), array.array("f", [1, 0]).tobytes()))
        issues = lint_vault(self.vault)
        near = [i for i in issues if i.code == "NEAR_DUPLICATE"]
        self.assertEqual(len(near), 2)
        for first, second in (("a", "b"), ("c", "d")):
            self.assertTrue(any(i.path == f"memories/life/{first}.md" and f"life/{second}" in i.message for i in near))
        corrupt = [i for i in issues if i.code == "CORRUPT_EMBEDDING_CACHE"]
        self.assertEqual(len(corrupt), 1)
        self.assertIn("3 corrupted", corrupt[0].message)

    def test_recall_default_hops_zero_and_non_inverting_graph_expansion(self):
        # Create 6 memories sharing a common term, where rank-6 links back to seeds, plus a pure linked memory.
        self.memory("target-alpha", "Alpha decision summary", "Exact target alpha policy. [[life/linked-only]] [[life/neighbor-six]]")
        for i in range(2, 6):
            self.memory(f"seed-{i}", f"Seed {i} summary", f"target alpha context {i} [[life/neighbor-six]]")
        self.memory("neighbor-six", "Neighbor six summary", "Mention of alpha once in passing.")
        self.memory("linked-only", "Pure graph neighbor", "Completely unrelated vocabulary.")
        idx = EngramIndex(self.vault, EmbedConfig(enabled=False))
        idx.sync()

        # Default hops=0 returns exact title #1 and does not pull linked-only
        res_default = idx.recall("target-alpha", limit=8)
        self.assertEqual(res_default.hits[0].id, "life/target-alpha")
        self.assertIn("exact_match", res_default.hits[0].signals)
        self.assertFalse(any(h.via_graph for h in res_default.hits))

        # Explicit hops=1 still keeps exact title #1 (no neighbor inversion) and surfaces pure linked neighbor
        res_hops = idx.recall("target-alpha", hops=1, limit=8)
        self.assertEqual(res_hops.hits[0].id, "life/target-alpha")
        linked = [h for h in res_hops.hits if h.id == "life/linked-only"]
        self.assertEqual(len(linked), 1)
        self.assertTrue(linked[0].via_graph)
        # Neighbor-six must never outrank the #1 exact seed
        ids = [h.id for h in res_hops.hits]
        self.assertLess(ids.index("life/target-alpha"), ids.index("life/neighbor-six"))

    def test_spacing_agnostic_and_bilingual_alias_cross_memory_recall(self):
        # Aliased memory with YAML block list + separate memory mentioning only English spaced form
        (self.vault / "memories" / "life" / "docreview-policy.md").write_text(
            "---\n"
            "title: 검토 일정 개편 정책\n"
            "aliases:\n"
            "  - 문서검토\n"
            "  - Memory Review\n"
            "  - DocReview\n"
            "kind: entity\n"
            "summary: 검토 일정 개편 핵심 규칙\n"
            "updated: 2026-12-10\n"
            "---\n"
            "첫 검토 이후에는 기본 일정을 유지한다.\n",
            encoding="utf-8",
        )
        self.memory("dynamic-pricing", "Dynamic pricing notes", "Memory Review schedule follows the release cycle.")
        idx = EngramIndex(self.vault, EmbedConfig(enabled=False))
        idx.sync()

        for q in ("문서검토", "문서 검토", "Memory Review", "DocReview"):
            with self.subTest(query=q):
                res = idx.recall(q, limit=5)
                ids = [h.id for h in res.hits]
                self.assertEqual(ids[0], "life/docreview-policy")
                self.assertIn("life/dynamic-pricing", ids[:3])

        # Invalid non-list aliases is flagged by lint
        (self.vault / "memories" / "life" / "bad-alias.md").write_text(
            "---\ntitle: Bad\naliases: not-a-list\nkind: entity\nsummary: Bad alias memory\nupdated: 2026-12-10\n---\nBody\n",
            encoding="utf-8",
        )
        codes = {(i.code, i.path) for i in lint_vault(self.vault) if i.severity == "error"}
        self.assertIn(("BAD_FRONTMATTER", "memories/life/bad-alias.md"), codes)

    def test_mem_orient_lightweight_default_and_on_demand_map(self):
        self.memory("alpha", "Alpha summary", "Alpha body")
        (self.vault / "lenses" / "core-lens.md").write_text(
            "---\ntitle: Core Model\nkind: lens\nsummary: Model summary\nupdated: 2026-12-10\n---\nModel body\n",
            encoding="utf-8",
        )
        from engram.vault import write_atlas
        write_atlas(self.vault)

        default_out = self.server.orient({})
        self.assertFalse(default_out["atlas_included"])
        self.assertEqual(default_out["atlas"], "")
        self.assertEqual(default_out["total_active_memories"], 2)
        self.assertEqual([m["id"] for m in default_out["lenses"]], ["lenses/core-lens"])
        self.assertEqual(default_out["domains"], [{"domain": "life", "active_memories": 1, "overdue_reviews": 0,
                                               "recent": ["life/alpha"]}])
        self.assertIn("atlas_hint", default_out)

        domain_out = self.server.orient({"domain": "life"})
        self.assertTrue(domain_out["atlas_included"])
        self.assertIn("life/alpha", domain_out["atlas"])

        full_out = self.server.orient({"include_atlas": True})
        self.assertTrue(full_out["atlas_included"])
        self.assertIn("lenses/core-lens", full_out["atlas"])
        self.assertIn("life/alpha", full_out["atlas"])

    def test_no_embed_opt_out_skips_api_and_purges_cache_on_rebuild(self):
        self.memory("public-note", "Public summary", "Public fact")
        priv = self.vault / "memories" / "life" / "private-note.md"
        priv.write_text(
            "---\ntitle: Private Note\nkind: entity\nsummary: Private summary\nupdated: 2026-12-10\nno_embed: true\n---\nSensitive secretless note.\n",
            encoding="utf-8",
        )
        seen_texts: list[str] = []

        def fake_embed_batch(self_emb, texts, *, batch_size=20):
            seen_texts.extend(texts)
            return [array.array("f", [1.0, 0.0]) for _ in texts]

        idx = EngramIndex(self.vault, EmbedConfig(dim=2, enabled=True))
        with patch.object(GeminiEmbedder, "embed_batch", fake_embed_batch), patch.object(
            GeminiEmbedder, "embed", return_value=array.array("f", [1.0, 0.0])
        ):
            info = idx.sync(embed_missing=True)
            self.assertEqual(info["embedded_now"], 1)
            self.assertEqual(len(seen_texts), 1)
            self.assertNotIn("Sensitive", seen_texts[0])

            # Lexical recall still finds private-note, without semantic signal
            res = idx.recall("Sensitive")
            self.assertEqual(res.hits[0].id, "life/private-note")
            self.assertNotIn("semantic", res.hits[0].signals)

            # Rebuilding preserves only non-no_embed cache rows
            with contextlib.closing(sqlite3.connect(self.vault / ".index" / "engram.db")) as conn, conn:
                priv_hash = conn.execute("SELECT content_hash FROM memories WHERE id = 'life/private-note'").fetchone()[0]
                conn.execute(
                    "INSERT INTO embedding_cache VALUES (?, ?, ?, ?)",
                    (priv_hash, idx.embed_config.model, 2, array.array("f", [1.0, 0.0]).tobytes()),
                )
            idx.sync(force_rebuild=True, embed_missing=True)
            with contextlib.closing(sqlite3.connect(self.vault / ".index" / "engram.db")) as conn:
                remaining = {r[0] for r in conn.execute("SELECT content_hash FROM embedding_cache")}
            self.assertNotIn(priv_hash, remaining)

        # Invalid no_embed value is caught by lint
        priv.write_text(
            "---\ntitle: Private Note\nkind: entity\nsummary: Private summary\nupdated: 2026-12-10\nno_embed: maybe\n---\nBody\n",
            encoding="utf-8",
        )
        codes = {(i.code, i.path) for i in lint_vault(self.vault) if i.severity == "error"}
        self.assertIn(("BAD_FRONTMATTER", "memories/life/private-note.md"), codes)

    def test_schema_v1_to_v2_upgrade_preserves_embedding_cache(self):
        self.memory("legacy", "Legacy summary", "Legacy body")
        db_path = self.vault / ".index" / "engram.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        from engram.vault import scan_memories
        memory_hash = scan_memories(self.vault)[0].content_hash
        # Create minimal v1 DB without schema_meta, aliases_json, no_embed, or compact_text
        with contextlib.closing(sqlite3.connect(db_path)) as conn, conn:
            conn.executescript(
                """
                CREATE TABLE memories (id TEXT PRIMARY KEY, rel_path TEXT, scope TEXT, domain TEXT, kind TEXT,
                    title TEXT, summary TEXT, updated TEXT, review_by TEXT, status TEXT, superseded_by TEXT,
                    source_ref TEXT, active_body TEXT, history_body TEXT, content_hash TEXT, mtime_ns INTEGER);
                CREATE TABLE embedding_cache (content_hash TEXT, model TEXT, dim INTEGER, vec BLOB,
                    PRIMARY KEY (content_hash, model, dim));
                """
            )
            conn.execute(
                "INSERT INTO embedding_cache VALUES (?, ?, ?, ?)",
                (memory_hash, "gemini-embedding-2", 2, array.array("f", [1.0, 0.0]).tobytes()),
            )
        idx = EngramIndex(self.vault, EmbedConfig(model="gemini-embedding-2", dim=2, enabled=True))
        with patch.object(GeminiEmbedder, "embed_batch", side_effect=AssertionError("should reuse cached vector")):
            info = idx.sync(embed_missing=True)
        self.assertEqual(info["embedded_now"], 0)
        self.assertEqual(info["total_memories"], 1)
        self.assertEqual(idx.recall("Legacy").hits[0].id, "life/legacy")

    def test_pending_capture_direct_recall_surfaces_in_top_hits(self):
        for i in range(6):
            self.memory(f"bg-{i}", f"Background {i}", "문서 검토 관련 참고 배경 문서")
        cap = self.capture("문서검토 첫 검토 이후 변경 방지 정책을 금주 리뷰하기로 확정함")
        res = self.server.recall({"query": "문서 검토 첫 검토 이후 변경 방지 정책을 금주 리뷰"})
        ids = [h["id"] for h in res["hits"]]
        self.assertIn(cap["trace_id"], ids[:2])

    def test_no_embed_excluded_from_related_memories_and_lint_and_aliases_searchable(self):
        self.memory("pub", "Public memory", "Regular content")
        (self.vault / "memories" / "life" / "priv.md").write_text(
            "---\ntitle: Private\naliases: [\"문서검토\", \"Memory Review\"]\nkind: entity\nsummary: Private summary\nupdated: 2026-12-10\nno_embed: true\n---\nUnrelated words.\n",
            encoding="utf-8",
        )
        idx = EngramIndex(self.vault, EmbedConfig(dim=2, enabled=True))
        idx.sync()
        with contextlib.closing(sqlite3.connect(self.vault / ".index" / "engram.db")) as conn, conn:
            hashes = dict(conn.execute("SELECT id, content_hash FROM memories"))
            vec = array.array("f", [1.0, 0.0]).tobytes()
            for h in (hashes["life/pub"], hashes["life/priv"], "cap_hash"):
                conn.execute("INSERT OR REPLACE INTO embedding_cache VALUES (?, ?, ?, ?)", (h, idx.embed_config.model, 2, vec))
        related = idx.find_related_memories("zeta quartz nebula", content_hash="cap_hash", min_cosine=0.5)
        self.assertEqual([r["id"] for r in related], ["life/pub"])
        self.assertEqual(related[0].get("cosine"), 1.0)
        near = [i for i in lint_vault(self.vault) if i.code == "NEAR_DUPLICATE"]
        self.assertEqual(near, [])
        # Lexical find_related_memories still finds via aliases
        alias_related = idx.find_related_memories("문서검토", limit=3)
        self.assertEqual([r["id"] for r in alias_related], ["life/priv"])

    def test_alias_compact_expansion_preserves_multiword_aliases_without_cross_pairs(self):
        from engram.index import _fts_compact_terms_query
        q = _fts_compact_terms_query(("Request Queue Length", "대기열수", "정렬", "sorting", "건조", "dry rate"))
        self.assertIsNotNone(q)
        assert q is not None
        for expected in ('"requestqueuelength"', '"대기열수"', '"sorting"', '"dryrate"'):
            self.assertIn(expected, q)
        for junk in ('"length대기열수"', '"대기열수정렬"', '"정렬sorting"'):
            self.assertNotIn(junk, q)

    def test_frontmatter_comments_quoted_commas_empty_item_and_orient_whitespace_domain(self):
        from engram.vault import parse_frontmatter, write_atlas
        meta, _ = parse_frontmatter(
            "---\n"
            "title: Sample\n"
            "aliases: # bilingual terms\n"
            "  - 문서검토 # korean\n"
            "  - \"Memory Review\"\n"
            "kind: entity\n"
            "summary: Sample summary\n"
            "updated: 2026-12-10\n"
            "---\nBody\n"
        )
        self.assertEqual(meta["aliases"], ["문서검토", "Memory Review"])
        meta_inline, _ = parse_frontmatter(
            "---\n"
            "title: Inline\n"
            "aliases: [\"Foo, Bar\", \"Baz\"]\n"
            "kind: entity\n"
            "summary: Inline summary\n"
            "updated: 2026-12-10\n"
            "---\nBody\n"
        )
        self.assertEqual(meta_inline["aliases"], ["Foo, Bar", "Baz"])

        (self.vault / "memories" / "life" / "empty-alias.md").write_text(
            "---\ntitle: Empty\naliases:\n  - \"\"\nkind: entity\nsummary: Empty alias item\nupdated: 2026-12-10\n---\nBody\n",
            encoding="utf-8",
        )
        codes = {(i.code, i.path) for i in lint_vault(self.vault) if i.severity == "error"}
        self.assertIn(("BAD_FRONTMATTER", "memories/life/empty-alias.md"), codes)

        (self.vault / "memories" / "life" / "empty-alias.md").unlink()
        self.memory("alpha", "Alpha summary", "Alpha body")
        write_atlas(self.vault)
        orient = self.server.orient({"domain": "   "})
        self.assertFalse(orient["atlas_included"])
        self.assertEqual(orient["atlas"], "")

    def test_frontmatter_mid_token_apostrophes_and_escaped_quotes(self):
        from engram.vault import parse_frontmatter
        m1, _ = parse_frontmatter("---\naliases: [O'Reilly, Packt]\n---\n")
        self.assertEqual(m1["aliases"], ["O'Reilly", "Packt"])
        m2, _ = parse_frontmatter("---\naliases: [O'Reilly, Packt] # books\n---\n")
        self.assertEqual(m2["aliases"], ["O'Reilly", "Packt"])
        m3, _ = parse_frontmatter("---\nsummary: Buffett's moat # note\n---\n")
        self.assertEqual(m3["summary"], "Buffett's moat")
        m4, _ = parse_frontmatter('---\ntitle: "5\\" # screen"\n---\n')
        self.assertEqual(m4["title"], '5" # screen')
        m5, _ = parse_frontmatter('---\naliases: ["a \\"b, c\\"", "d"]\n---\n')
        self.assertEqual(m5["aliases"], ['a "b, c"', "d"])
