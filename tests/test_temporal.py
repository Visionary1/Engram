import datetime as dt
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from engram.index import _extract_query_date_range
from engram.lint import lint_vault
from engram.mcp_server import EngramMCPServer
from engram.types import EmbedConfig
from engram.vault import init_vault, load_memory, write_atlas


class QueryPeriodTests(unittest.TestCase):
    def test_explicit_and_relative_periods_in_both_languages(self):
        today = dt.date(2024, 3, 1)
        for forms, expected in [
            (["2024-02-29", "2024.02.29", "2024/02/29", "2024년 2월 29일"], ("2024-02-29", "2024-02-29")),
            (["2024-02", "2024년 2월", "지난달", "저번 달", "LAST month"], ("2024-02-01", "2024-02-29")),
            (["이번달에는", "this month"], ("2024-03-01", "2024-03-31")),
            (["작년", "지난해", "last year"], ("2023-01-01", "2023-12-31")),
            (["2024년", "올해", "this year"], ("2024-01-01", "2024-12-31")),
        ]:
            for form in forms:
                with self.subTest(form=form):
                    self.assertEqual(_extract_query_date_range(f"기록 {form} 정책", today), expected)

    def test_year_boundaries_and_absence_of_one_clear_date(self):
        self.assertEqual(_extract_query_date_range("last month", dt.date(2030, 1, 7)),
                         ("2029-12-01", "2029-12-31"))
        self.assertEqual(_extract_query_date_range("this month", dt.date.max), ("9999-12-01", "9999-12-31"))
        for query in ["last month", "last year", "0000년", "2024-00", "2023년 2월 29일", "2024-13-05",
                      "2024/2-03", "2024-02-30", "2024년 14월", "2024-02-290", "key_2024-02",
                      "last monthly", "재작년", "지난달력", "연도 2025", "올해와 작년", "2023-01 및 2024-01"]:
            with self.subTest(query=query):
                self.assertIsNone(_extract_query_date_range(query, dt.date.min))

    def test_ranges_and_comparisons_do_not_resolve_to_one_endpoint(self):
        today = dt.date(2024, 3, 15)
        queries = [
            "교대 2024년 2월부터 3월까지", "2024년 2월과 3월", "2월 및 2024년 3월",
            "2024-02-01..2024-03-01", "..2024-03-01", "2024/03/01..", "2024.03.01 -",
            "지난달보다 이번 달", "올해를 작년과 비교", "지난달에 비해", "2024년 이전", "2024-03 이후",
            "지난달부터", "지난해까지", "since LAST month", "after 2024/03/01",
            "until this year", "last month and earlier", "this year onwards",
            "older than last month", "earlier than 2024-03", "later than 2024-03-11",
            "last month or earlier", "last month or later", "2024-03+",
            "2024년 3월 전후 정책", "2024-03 전후해서", "2024-03 전후는",
            "2024-03 전후에는", "2024-03 전후에도", "2024-03 전후에서",
            "올해와 내년 정책", "올해와 내년초", "올해와 내년보다", "작년과 재작년보다",
            "지난달과 지지난달",
            "this year and next year",
        ]
        for query in queries:
            with self.subTest(query=query):
                self.assertIsNone(_extract_query_date_range(query, today))
        for form, expected in (("지난달을", ("2024-02-01", "2024-02-29")),
                               ("지난달의", ("2024-02-01", "2024-02-29")),
                               ("2024-02에는", ("2024-02-01", "2024-02-29")),
                               ("지난달에도", ("2024-02-01", "2024-02-29")),
                               ("2024년 다음 해결책", ("2024-01-01", "2024-12-31")),
                               ("올해 다음 해외 출장", ("2024-01-01", "2024-12-31")),
                               ("올해 다음 달성 목표", ("2024-01-01", "2024-12-31")),
                               ("지난달 다음 달리기 기록", ("2024-02-01", "2024-02-29"))):
            with self.subTest(form=form):
                self.assertEqual(_extract_query_date_range(form, today), expected)


class TemporalMemoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        init_vault(self.root, ["garden"], init_git=False)
        self.rw = EngramMCPServer(self.root, embed_config=EmbedConfig(enabled=False))
        self.ro = EngramMCPServer(self.root, mode="ro", embed_config=EmbedConfig(enabled=False))

    def note(self, name, fields="", body="등불 교대 규정"):
        path = self.root / "memories" / "garden" / f"{name}.md"
        path.write_text(f"---\ntitle: {name}\nkind: entity\nsummary: {name}\nupdated: 2024-02-29\n"
                        f"{fields}---\n{body}\n", encoding="utf-8")
        return path

    def test_frontmatter_precision_and_wire_contract(self):
        path = self.note("single")
        original_hash = load_memory(self.root, path).content_hash
        for value in ("2024-02-29", '"2024-02"', "2023-02-29", "2024-1", "2024-00", "0000-02",
                      "2024-02-00", "20240229", "2024/02/29", "null", '["2024-02"]', '""',
                      '"2024-02" bad', "2024-02\noccurred_on: 2024-03", "2024-02\n  continuation"):
            self.note("single", f"occurred_on: {value}\n")
            write_atlas(self.root)
            expected = value.strip('"') if value in ("2024-02-29", '"2024-02"') else None
            with self.subTest(value=value):
                self.assertEqual(load_memory(self.root, path).content_hash, original_hash)
                codes = [i.code for i in lint_vault(self.root) if i.severity == "error"]
                self.assertEqual(codes, [] if expected else ["BAD_DATE"])
                out = self.ro.call_tool("mem_context", {"ids": ["garden/single"], "query": "교대"})
                for row in [out["items"][0], out["hits"][0], self.ro.read({"id": "garden/single"})]:
                    self.assertEqual(row.get("occurred_on"), expected)
                    self.assertEqual("occurred_on" in row, expected is not None)

    def test_only_known_event_dates_on_existing_direct_candidates_receive_bounded_bonus(self):
        for slug in ("day", "month", "edited", "other"):
            self.note(slug)
        self.note("linked", body="곁가지")
        self.note("separate", body="조약돌")
        self.note("day", body="등불 교대 규정 [[garden/linked]]")
        def hits(query):
            return self.ro.call_tool("mem_context", {"query": query, "debug": True, "hops": 1})["hits"]

        undated = hits("교대")
        for slug, value in (("day", "2024-02-29"), ("month", "2024-02"), ("other", "2023-02"),
                            ("linked", "2024-02-29"), ("separate", "2024-02-29")):
            body = {"day": "등불 교대 규정 [[garden/linked]]", "linked": "곁가지", "separate": "조약돌"}.get(slug, "등불 교대 규정")
            self.note(slug, f"occurred_on: {value}\n", body)
        self.rw.index.sync()
        after = hits("교대")
        self.assertEqual([{k: v for k, v in row.items() if k != "occurred_on"} for row in after], undated)
        for query, day_bonus in (("교대 2024년 2월 29일", 0.015), ("교대 2024년", 0.010)):
            rows = {row["id"]: row for row in hits(query)}
            self.assertEqual(rows["garden/day"]["signals"]["temporal_match"], day_bonus)
            self.assertEqual(rows["garden/month"]["signals"]["temporal_match"], 0.010)
            self.assertTrue(rows["garden/linked"]["via_graph"])
            for slug in ("linked", "edited", "other"):
                self.assertNotIn("temporal_match", rows["garden/" + slug]["signals"])
            self.assertNotIn("garden/separate", rows)

    def test_ambiguous_range_contributes_no_temporal_score_on_the_wire(self):
        self.note("first", "occurred_on: 2024-02-01\n")
        self.note("last", "occurred_on: 2024-03-01\n")
        for text in ("2024년 2월부터 3월까지", "2024-02-01..2024-03-01", "2024년 2월 이후"):
            with self.subTest(text=text):
                out = self.ro.call_tool("mem_context", {"query": "교대 " + text, "debug": True})
                self.assertEqual({h["id"] for h in out["hits"]}, {"garden/first", "garden/last"})
                self.assertFalse(any("temporal_match" in h["signals"] for h in out["hits"]))

    def test_v6_read_fallback_and_upgrades_preserve_both_caches(self):
        self.note("a", "occurred_on: 2028-03\n")
        db = self.rw.index.db_path
        for rebuild in (False, True):
            with self.subTest(rebuild=rebuild):
                self.rw.index.sync()
                with closing(sqlite3.connect(db)) as conn, conn:
                    index = next(name for _, name, _, _, partial in conn.execute("PRAGMA index_list(memories)") if
                                 partial and conn.execute("SELECT name FROM pragma_index_info(?)", (name,)).fetchall()
                                 == [("occurred_on",)])
                    conn.execute(f'DROP INDEX "{index}"')
                    conn.execute("ALTER TABLE memories DROP COLUMN occurred_on")
                    conn.execute("UPDATE schema_meta SET value='6' WHERE key='schema_version'")
                    conn.execute("INSERT OR REPLACE INTO embedding_cache VALUES ('unused', 'example', 1, X'0000803F')")
                    conn.execute("INSERT OR REPLACE INTO query_embedding_cache VALUES (X'61', 'example', 1, X'0000803F', 17)")
                    caches = [conn.execute(f"SELECT * FROM {t}").fetchall()
                              for t in ("embedding_cache", "query_embedding_cache")]
                before = db.read_bytes()
                row = self.ro.call_tool("mem_context", {"query": "교대 2028년", "debug": True})["hits"][0]
                self.assertEqual((row["occurred_on"], row["signals"]["temporal_match"]), ("2028-03", 0.010))
                self.assertEqual(db.read_bytes(), before)
                self.rw.index.sync(force_rebuild=rebuild)
                with closing(sqlite3.connect(db)) as conn:
                    self.assertEqual(conn.execute("SELECT occurred_on FROM memories").fetchall(), [("2028-03",)])
                    self.assertEqual(conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone(), ("7",))
                    for table, expected in zip(("embedding_cache", "query_embedding_cache"), caches):
                        self.assertEqual(conn.execute(f"SELECT * FROM {table}").fetchall(), expected)

    def test_v5_rebuild_without_query_embedding_cache_preserves_embedding_cache(self):
        self.note("a", "occurred_on: 2028-03\n")
        self.rw.index.sync()
        db = self.rw.index.db_path
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("DROP TABLE query_embedding_cache")
            conn.execute("UPDATE schema_meta SET value='5' WHERE key='schema_version'")
            conn.execute("INSERT OR REPLACE INTO embedding_cache VALUES ('v5hash', 'example', 1, X'0000803F')")
            expected = conn.execute("SELECT * FROM embedding_cache").fetchall()
        self.rw.index.sync(force_rebuild=True)
        with closing(sqlite3.connect(db)) as conn:
            self.assertEqual(conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone(), ("7",))
            self.assertEqual(conn.execute("SELECT * FROM embedding_cache").fetchall(), expected)
            self.assertEqual(conn.execute("SELECT * FROM query_embedding_cache").fetchall(), [])
