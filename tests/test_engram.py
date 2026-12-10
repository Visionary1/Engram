from __future__ import annotations

import array
import contextlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch


from engram.embeddings import EmbeddingError, GeminiEmbedder, normalize_vector
from engram.index import EngramIndex
from engram.lint import lint_vault
from engram.mcp_server import EngramMCPServer
from engram.types import EmbedConfig
from engram.vault import init_vault, write_trace, write_atlas


def _write_memory(vault: Path, rel: str, content: str) -> Path:
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content.lstrip("\n"), encoding="utf-8")
    return path


class EngramBehavioralTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self.tmp.name) / "vault"
        init_vault(self.vault, ["life", "thinking", "projects", "planning"], init_git=False)

        _write_memory(
            self.vault,
            "lenses/decision-framework.md",
            """
---
title: 변경 검토와 설계 기준
kind: lens
summary: 변경 요청을 평가하는 설계 기준
updated: 2026-12-10
---

## Core Thesis
- 설계 기준을 적용해 문서마다 같은 순서로 변경을 검토한다.
""",
        )
        _write_memory(
            self.vault,
            "memories/projects/api-redesign.md",
            """
---
title: Atlas API 설계안
kind: decision
summary: 변환기 입력 규칙과 출력 형식의 검증 기준
updated: 2026-12-10
review_by: 2027-03-10
---

## Current
- 예제의 평균 통과율 74.2% 변환기 규율이 핵심 규칙임.
- 예제 요청의 허용 크기는 8-16바이트다.
- 연결: [[lenses/decision-framework]]

## History
- (superseded 2026-12-06) 구버전폐기키워드999 시범 기능에서 정식 지원으로 변경.
""",
        )
        _write_memory(
            self.vault,
            "dormant/2026/old-project.md",
            """
---
title: 종료된 옛 프로젝트
kind: thread
summary: 이미 완료되어 아카이브된 옛 작업
updated: 2026-06-01
status: dormant
superseded_by: projects/api-redesign
---

## Current
- 만료된옛프로젝트알파 세부 기록.
""",
        )
        write_atlas(self.vault)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_rbac_modes_enforce_boundary(self) -> None:
        ro = EngramMCPServer(self.vault, mode="ro", embed_config=EmbedConfig(enabled=False))
        ro_tools = [t["name"] for t in ro.handle_message({"id": 1, "method": "tools/list"})["result"]["tools"]]
        self.assertEqual(ro_tools, ["mem_context"])
        with self.assertRaises(PermissionError):
            ro.call_tool("mem_capture", {"text": "blocked"})

        cap = EngramMCPServer(self.vault, mode="capture", embed_config=EmbedConfig(enabled=False))
        cap_schema = next(
            t for t in cap.handle_message({"id": 2, "method": "tools/list"})["result"]["tools"]
            if t["name"] == "mem_capture"
        )["inputSchema"]
        self.assertNotIn("decision", cap_schema["properties"]["kind"]["enum"])
        self.assertNotIn("stakes", cap_schema["properties"])
        with self.assertRaises(PermissionError):
            cap.call_tool("mem_capture", {"text": "전략 확정", "kind": "decision"})

        out = cap.call_tool("mem_capture", {"text": "예제 채널에서 일정 변경 감지", "kind": "fact", "stakes": "high", "actor": "planner"})
        self.assertEqual(out["origin_tier"], "radar")
        self.assertEqual(out["stakes"], "normal")

        rw = EngramMCPServer(self.vault, mode="rw", embed_config=EmbedConfig(enabled=False))
        rw_out = rw.call_tool("mem_capture", {"text": "핵심 설계 결정", "kind": "decision", "stakes": "high", "actor": "researcher"})
        self.assertEqual(rw_out["origin_tier"], "direct")
        self.assertEqual(rw_out["stakes"], "high")

    def test_realtime_pending_capture_recall_and_history_isolation(self) -> None:
        rw = EngramMCPServer(self.vault, mode="rw", embed_config=EmbedConfig(enabled=False))
        rw.call_tool("mem_capture", {"text": "공용 회의실 다음 주 예약 필요", "kind": "thread", "domain": "life", "actor": "writer"})

        live = rw.recall({"query": "회의실 예약"})
        self.assertEqual(live["search_mode"], "lexical")
        self.assertTrue(any(h["source_type"] == "trace" and h["status"] == "fresh" for h in live["hits"]))

        default_hist = rw.recall({"query": "구버전폐기키워드999"})
        self.assertEqual(default_hist["hits"], [])
        with_hist = rw.recall({"query": "구버전폐기키워드999", "include_history": True})
        self.assertTrue(any(h["id"] == "projects/api-redesign" for h in with_hist["hits"]))

        default_arch = rw.recall({"query": "만료된옛프로젝트알파"})
        self.assertEqual(default_arch["hits"], [])
        with_arch = rw.recall({"query": "만료된옛프로젝트알파", "include_history": True})
        self.assertTrue(any(h["id"] == "dormant/2026/old-project" for h in with_arch["hits"]))

        memory_no_hist = rw.read({"id": "projects/api-redesign", "include_history": False})
        self.assertNotIn("구버전폐기키워드999", memory_no_hist["body"])
        self.assertTrue(memory_no_hist["has_history"])
        memory_with_hist = rw.read({"id": "projects/api-redesign", "include_history": True})
        self.assertIn("구버전폐기키워드999", memory_with_hist["body"])

    def test_wikilink_graph_expansion_and_special_char_queries(self) -> None:
        rw = EngramMCPServer(self.vault, mode="rw", embed_config=EmbedConfig(enabled=False))
        res = rw.recall({"query": "통과율 74.2% (API: \"변환기\" - 정상화)", "hops": 1})
        hit_ids = [h["id"] for h in res["hits"]]
        self.assertIn("projects/api-redesign", hit_ids)
        self.assertIn("lenses/decision-framework", hit_ids)
        lens_hit = next(h for h in res["hits"] if h["id"] == "lenses/decision-framework")
        self.assertTrue(lens_hit["via_graph"])

    def test_semantic_hybrid_caching_and_honest_fallback(self) -> None:
        calls: list[str] = []

        def fake_embed(self_emb: GeminiEmbedder, text: str) -> array.array:
            calls.append(text)
            if "Atlas" in text or "변환기" in text or "interface contract" in text:
                return normalize_vector([1.0, 0.0, 0.0, 0.0])
            if "설계 기준" in text:
                return normalize_vector([0.2, 0.98, 0.0, 0.0])
            return normalize_vector([0.0, 0.0, 1.0, 0.0])

        cfg = EmbedConfig(model="gemini-embedding-2", dim=4, enabled=True)
        idx = EngramIndex(self.vault, cfg)

        def fake_embed_batch(self_emb: GeminiEmbedder, texts: list[str], *, batch_size: int = 20) -> list[array.array]:
            return [fake_embed(self_emb, t) for t in texts]

        with patch.object(GeminiEmbedder, "embed", fake_embed), patch.object(
            GeminiEmbedder, "embed_batch", fake_embed_batch
        ):
            info1 = idx.sync(embed_missing=True)
            self.assertEqual(info1["embedded_now"], 3)
            calls.clear()
            info2 = idx.sync(embed_missing=True)
            self.assertEqual(info2["embedded_now"], 0)
            self.assertEqual(len(calls), 0)

            # Pure semantic query with ZERO lexical overlap with Korean Atlas note
            res = idx.recall("interface contract", hops=0)
            self.assertEqual(res.search_mode, "hybrid")
            self.assertIsNone(res.embed_error)
            self.assertEqual(res.hits[0].id, "projects/api-redesign")
            self.assertIn("semantic", res.hits[0].signals)

        # Simulate billing/API failure -> honest fallback without leaking secret
        def failing_embed(self_emb: GeminiEmbedder, text: str) -> array.array:
            raise EmbeddingError(403, "HTTP 403: billing disabled")

        def failing_batch(self_emb: GeminiEmbedder, texts: list[str], *, batch_size: int = 20) -> list[array.array]:
            raise EmbeddingError(403, "HTTP 403: billing disabled")

        with patch.object(GeminiEmbedder, "embed", failing_embed), patch.object(
            GeminiEmbedder, "embed_batch", failing_batch
        ):
            res_fb = idx.recall("변환기")
            self.assertEqual(res_fb.search_mode, "lexical_fallback")
            self.assertIn("403", res_fb.embed_error or "")
            self.assertTrue(any(h.id == "projects/api-redesign" for h in res_fb.hits))

    def test_linter_catches_structural_violations(self) -> None:
        clean = lint_vault(self.vault, today="2026-12-10")
        self.assertEqual([i for i in clean if i.severity == "error"], [])

        # Introduce violations
        (self.vault / "COMPASS.md").write_text(
            "[[missing-compass-link]]\n" + "\n".join(f"line {i}" for i in range(65)) + "\n",
            encoding="utf-8",
        )
        (self.vault / "stray.txt").write_text("oops", encoding="utf-8")
        _write_memory(
            self.vault,
            "memories/projects/deep/bad.md",
            """
---
title: Bad depth & missing review_by & broken link
kind: decision
summary: test
updated: 2026-12-10
---
[[does-not-exist]]
""",
        )
        issues = lint_vault(self.vault, today="2026-12-10")
        codes = {i.code for i in issues}
        self.assertTrue(
            {"COMPASS_TOO_LONG", "STRAY_ROOT_FILE", "INVALID_DEPTH", "MISSING_REVIEW_BY", "BROKEN_LINK", "ATLAS_DRIFT"}.issubset(codes)
        )
        self.assertTrue(
            any(i.code == "BROKEN_LINK" and i.path == "COMPASS.md" for i in issues)
        )

    def test_disposable_index_rebuild_idempotency(self) -> None:
        idx = EngramIndex(self.vault, EmbedConfig(enabled=False))
        r1 = idx.recall("변환기")
        idx.db_path.unlink()
        idx.sync(force_rebuild=True)
        r2 = idx.recall("변환기")
        self.assertEqual([h.id for h in r1.hits], [h.id for h in r2.hits])

    def test_stdio_mcp_subprocess_roundtrip(self) -> None:
        invalid_capture = self.vault / "traces/fresh/incomplete.json"
        invalid_capture.write_text("{", encoding="utf-8")
        with subprocess.Popen(
            [
                sys.executable,
                "-m",
                "engram",
                "--vault",
                str(self.vault),
                "--mode",
                "capture",
                "--no-embed",
                "--actor",
                "planner",
                "mcp",
            ],
            cwd=Path(__file__).resolve().parents[1],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc:
            messages = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "mem_context", "arguments": {}}},
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "mem_capture", "arguments": {"text": "샘플 주간 마일스톤 변경 포착", "kind": "fact"}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "mem_context", "arguments": {"query": "마일스톤"}},
                },
            ]
            stdin_payload = "\n".join(json.dumps(m, ensure_ascii=False) for m in messages) + "\n"
            stdout_text, _ = proc.communicate(stdin_payload, timeout=5)
            out_lines = [json.loads(line) for line in stdout_text.splitlines() if line.strip()]
            self.assertEqual(proc.returncode, 0)
        self.assertEqual([r["id"] for r in out_lines], [1, 2, 3, 4, 5])
        self.assertEqual(out_lines[0]["result"]["protocolVersion"], "2025-03-26")
        recall_payload = json.loads(out_lines[4]["result"]["content"][0]["text"])
        orient_payload = json.loads(out_lines[2]["result"]["content"][0]["text"])
        capture_payload = json.loads(out_lines[3]["result"]["content"][0]["text"])
        self.assertTrue((self.vault / capture_payload["rel_path"]).is_file())
        self.assertFalse(capture_payload["indexed_immediately"])
        self.assertTrue(capture_payload["index_error"])
        for payload in (orient_payload, capture_payload, recall_payload):
            self.assertEqual([(e["code"], e["path"]) for e in payload["scan_errors"]],
                             [("BAD_TRACE", "traces/fresh/incomplete.json")])
        self.assertTrue(any(h["source_type"] == "trace" for h in recall_payload["hits"]))

    def test_mem_read_distinguishes_incomplete_scan_from_absent_item(self) -> None:
        server = EngramMCPServer(self.vault, mode="ro", embed_config=EmbedConfig(enabled=False))
        args = {"id": "projects/api-redesign"}
        path = self.vault / "memories/projects/api-redesign.md"
        path.write_bytes(b"\xff")
        with self.assertRaisesRegex(OSError, "BAD_MEMORY") as failure:
            server.read(args)
        self.assertNotIsInstance(failure.exception, FileNotFoundError)
        found = server.read({"id": "lenses/decision-framework"})
        self.assertEqual(found["source_type"], "memory")
        self.assertEqual([(e["code"], e["path"]) for e in found["scan_errors"]],
                         [("BAD_MEMORY", "memories/projects/api-redesign.md")])
        path.unlink()
        with self.assertRaises(FileNotFoundError):
            server.read(args)

    def test_graph_expansion_respects_domain_and_kind_filters(self) -> None:
        rw = EngramMCPServer(self.vault, mode="rw", embed_config=EmbedConfig(enabled=False))
        by_domain = rw.recall({"query": "통과율", "domain": "projects", "hops": 1})
        self.assertTrue(by_domain["hits"])
        self.assertTrue(all(h["domain"] == "projects" for h in by_domain["hits"]))

        by_kind = rw.recall({"query": "통과율", "kind": "decision", "hops": 1})
        self.assertTrue(by_kind["hits"])
        self.assertTrue(all(h["kind"] == "decision" for h in by_kind["hits"]))

    def test_malformed_traces_do_not_crash_scan_or_lint(self) -> None:
        fresh = self.vault / "traces" / "fresh"
        (fresh / "bad_list.json").write_text("[]", encoding="utf-8")
        (fresh / "bad_entities.json").write_text('{"text":"ok","entities":123}', encoding="utf-8")
        (fresh / "bad_utf8.json").write_bytes(b"\xff\xfe\x00")
        (fresh / "bad_kind_list.json").write_text('{"text":"ok","kind":[]}', encoding="utf-8")
        idx = EngramIndex(self.vault, EmbedConfig(enabled=False))
        idx.sync()
        issues = lint_vault(self.vault, today="2026-12-10")
        bad_caps = [i for i in issues if i.code == "BAD_TRACE"]
        self.assertEqual(len(bad_caps), 3)

    def test_missing_vault_raises_and_ro_never_creates_dirs(self) -> None:
        missing = Path(self.tmp.name) / "does-not-exist"
        ro = EngramMCPServer(missing, mode="ro", embed_config=EmbedConfig(enabled=False))
        with self.assertRaises(FileNotFoundError):
            ro.orient({})
        with self.assertRaises(FileNotFoundError):
            ro.recall({"query": "test"})
        self.assertFalse(missing.exists())

    def test_symlink_escape_is_ignored_by_scan_and_flagged_by_lint(self) -> None:
        outside = Path(self.tmp.name) / "secret_outside.md"
        outside.write_text("---\ntitle: Secret\nkind: entity\nsummary: s\nupdated: 2026-12-10\n---\nTOPSECRETTOKEN\n", encoding="utf-8")
        link_path = self.vault / "memories" / "life" / "escaped.md"
        link_path.symlink_to(outside)
        rw = EngramMCPServer(self.vault, mode="rw", embed_config=EmbedConfig(enabled=False))
        res = rw.recall({"query": "TOPSECRETTOKEN"})
        self.assertEqual(res["hits"], [])
        issues = lint_vault(self.vault, today="2026-12-10")
        self.assertTrue(any(i.code == "SYMLINK_ESCAPE" for i in issues))

    def test_unreadable_api_key_file_falls_back_honestly(self) -> None:
        key_file = Path(self.tmp.name) / "unreadable_key"
        key_file.write_text("dummy", encoding="utf-8")
        key_file.chmod(0o000)
        try:
            idx = EngramIndex(self.vault, EmbedConfig(model="gemini-embedding-2", dim=4, api_key_file=str(key_file), enabled=True))
            res = idx.recall("변환기")
            self.assertEqual(res.search_mode, "lexical_fallback")
            self.assertIsNotNone(res.embed_error)
            self.assertTrue(any(h.id == "projects/api-redesign" for h in res.hits))
        finally:
            key_file.chmod(0o600)

    def test_embed_batch_chunks_normalizes_and_sanitizes_errors(self) -> None:
        key_file = Path(self.tmp.name) / "fake_key"
        key_file.write_text("SECRET_TEST_KEY_999", encoding="utf-8")
        emb = GeminiEmbedder(EmbedConfig(model="gemini-embedding-2", dim=2, api_key_file=str(key_file), enabled=True))

        seen_sizes: list[int] = []

        class _FakeResp:
            def __init__(self, n: int) -> None:
                self._payload = json.dumps({"embeddings": [{"values": [3.0, 4.0]} for _ in range(n)]}).encode("utf-8")

            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self) -> bytes:
                return self._payload

        def fake_urlopen(req: object, timeout: float = 15.0) -> _FakeResp:
            body = json.loads(req.data.decode("utf-8"))  # type: ignore[attr-defined]
            seen_sizes.append(len(body["requests"]))
            return _FakeResp(len(body["requests"]))

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            vecs = emb.embed_batch(["a", "b", "c", "d", "e"], batch_size=2)
        self.assertEqual(seen_sizes, [2, 2, 1])
        self.assertEqual(len(vecs), 5)
        self.assertAlmostEqual(vecs[0][0], 0.6, places=5)
        self.assertAlmostEqual(vecs[0][1], 0.8, places=5)

        def bad_urlopen(req: object, timeout: float = 15.0) -> object:
            raise RuntimeError("boom with SECRET_TEST_KEY_999 leaked")

        with patch("urllib.request.urlopen", side_effect=bad_urlopen):
            with self.assertRaises(EmbeddingError) as ctx:
                emb.embed_batch(["a", "b"], batch_size=2)
        self.assertNotIn("SECRET_TEST_KEY_999", ctx.exception.reason)
        self.assertIn("[REDACTED]", ctx.exception.reason)

    def test_stale_memory_lens_review_and_source_ref_lint_rules(self) -> None:
        existing_file = Path(self.tmp.name) / "existing_memo.md"
        existing_file.write_text("# memo\n", encoding="utf-8")
        missing_file = Path(self.tmp.name) / "deleted_memo.md"

        _write_memory(
            self.vault,
            "memories/life/old-pref.md",
            f"""
---
title: 오래된 선호
kind: preference
summary: 91일 지난 선호
updated: 2026-09-10
source_ref: {existing_file}
---
- 검증 필요
""",
        )
        _write_memory(
            self.vault,
            "memories/life/extended-pref.md",
            """
---
title: 연장된 선호
kind: preference
summary: review_by가 미래로 연장된 선호
updated: 2026-06-01
review_by: 2027-02-01
---
- 미래 만기라 STALE_MEMORY 제외
""",
        )
        _write_memory(
            self.vault,
            "memories/projects/broken-ref.md",
            f"""
---
title: 깨진 소스 참조
kind: entity
summary: 삭제된 로컬 메모를 가리킴
updated: 2026-12-09
source_ref: {missing_file}
---
- 포인터 검증
""",
        )
        _write_memory(
            self.vault,
            "memories/projects/text-ref.md",
            """
---
title: 비경로 소스 참조
kind: reference
summary: 채팅 설명 문자열은 경로 에러 아님
updated: 2026-12-09
source_ref: Chat #example 2026-12-09
---
- 정상
""",
        )
        _write_memory(
            self.vault,
            "lenses/old-lens.md",
            """
---
title: 오래된 멘탈 모델
kind: lens
summary: 181일 지난 모델
updated: 2026-06-12
---
- 반증 검토 필요
""",
        )
        write_atlas(self.vault)

        # At 2026-12-09: old-pref is 90d (clean), old-lens is 180d (clean)
        issues_exact = lint_vault(self.vault, today="2026-12-09")
        self.assertFalse(any(i.code == "STALE_MEMORY" and i.path.endswith("old-pref.md") for i in issues_exact))
        self.assertFalse(any(i.code == "LENS_REVIEW_DUE" and i.path.endswith("old-lens.md") for i in issues_exact))

        # At 2026-12-10: old-pref is 91d (STALE_MEMORY), old-lens is 181d (LENS_REVIEW_DUE)
        issues = lint_vault(self.vault, today="2026-12-10")
        self.assertTrue(any(i.code == "STALE_MEMORY" and i.path.endswith("old-pref.md") for i in issues))
        self.assertFalse(any(i.code == "STALE_MEMORY" and i.path.endswith("extended-pref.md") for i in issues))
        self.assertTrue(any(i.code == "LENS_REVIEW_DUE" and i.path.endswith("old-lens.md") for i in issues))
        broken = [i for i in issues if i.code == "BROKEN_SOURCE_REF"]
        self.assertEqual(len(broken), 1)
        self.assertTrue(broken[0].path.endswith("broken-ref.md"))

    def test_near_duplicate_detection_and_capture_related_candidates_zero_extra_api(self) -> None:
        _write_memory(
            self.vault,
            "memories/projects/api-dup.md",
            """
---
title: 아틀라스 설계 중복 노트
kind: entity
summary: 아틀라스 변환기 규율 요약
updated: 2026-12-10
---
- 아틀라스 통과율과 변환기 규칙 중복 기록.
""",
        )
        write_atlas(self.vault)

        # Verify lint never creates .index/engram.db when missing
        self.assertFalse((self.vault / ".index" / "engram.db").exists())
        lint_vault(self.vault, today="2026-12-10")
        self.assertFalse((self.vault / ".index" / "engram.db").exists())

        calls: list[str] = []

        def fake_embed_batch(self_emb: GeminiEmbedder, texts: list[str], *, batch_size: int = 20) -> list[array.array]:
            out = []
            for t in texts:
                calls.append(t)
                if "Atlas" in t or "아틀라스" in t or "변환기" in t:
                    out.append(normalize_vector([0.99, 0.14, 0.0, 0.0]))
                else:
                    out.append(normalize_vector([0.0, 0.0, 1.0, 0.0]))
            return out

        cfg = EmbedConfig(model="gemini-embedding-2", dim=4, enabled=True)
        with patch.object(GeminiEmbedder, "embed_batch", fake_embed_batch):
            idx = EngramIndex(self.vault, cfg)
            idx.sync(embed_missing=True)
            issues = lint_vault(self.vault, today="2026-12-10")
            dups = [i for i in issues if i.code == "NEAR_DUPLICATE"]
            self.assertEqual(len(dups), 1)
            self.assertIn("projects/api-dup", dups[0].message + dups[0].path)

            # Capture returns lexical candidates without embedding requests.
            calls.clear()
            rw = EngramMCPServer(self.vault, mode="rw", embed_config=cfg)
            cap_res = rw.call_tool(
                "mem_capture",
                {"text": "아틀라스 변환기 규율 업데이트 확인", "kind": "fact", "domain": "projects", "actor": "researcher"},
            )
            self.assertEqual(len(calls), 0)
            cand_ids = [c["id"] for c in cap_res["related_candidates"]]
            self.assertIn("projects/api-redesign", cand_ids)

    def test_lint_permission_boundary_source_ref_and_readonly_wal_db(self) -> None:
        locked_dir = Path(self.tmp.name) / "locked_dir"
        locked_dir.mkdir()
        locked_file = locked_dir / "memo.md"
        locked_file.write_text("# secret\n", encoding="utf-8")

        _write_memory(
            self.vault,
            "memories/projects/locked-ref.md",
            f"""
---
title: 권한 제한 소스 참조
kind: reference
summary: 접근 제한 디렉토리의 로컬 메모 포인터
updated: 2026-12-10
source_ref: {locked_file}
---
- 권한 제한 환경에서 오탐 에러 방지 검증.
""",
        )
        _write_memory(
            self.vault,
            "memories/projects/api-dup2.md",
            """
---
title: 아틀라스 중복 검증용
kind: entity
summary: 아틀라스 변환기 규율 중복
updated: 2026-12-10
---
- 아틀라스 통과율과 변환기 규칙 중복 기록.
""",
        )
        write_atlas(self.vault)

        def fake_embed_batch(self_emb: GeminiEmbedder, texts: list[str], *, batch_size: int = 20) -> list[array.array]:
            out = []
            for t in texts:
                if "Atlas" in t or "아틀라스" in t:
                    out.append(normalize_vector([0.99, 0.14, 0.0, 0.0]))
                else:
                    out.append(normalize_vector([0.0, 0.0, 1.0, 0.0]))
            return out

        cfg = EmbedConfig(model="gemini-embedding-2", dim=4, enabled=True)
        with patch.object(GeminiEmbedder, "embed_batch", fake_embed_batch):
            EngramIndex(self.vault, cfg).sync(embed_missing=True)

        index_dir = self.vault / ".index"
        db_file = index_dir / "engram.db"
        try:
            locked_dir.chmod(0o000)
            db_file.chmod(0o444)
            index_dir.chmod(0o555)
            issues = lint_vault(self.vault, today="2026-12-10")
            # 1) Permission-blocked source_ref emits warning UNVERIFIED_SOURCE_REF, NOT error BROKEN_SOURCE_REF
            self.assertFalse(any(i.code == "BROKEN_SOURCE_REF" and i.path.endswith("locked-ref.md") for i in issues))
            self.assertTrue(any(i.severity == "warning" and i.code == "UNVERIFIED_SOURCE_REF" and i.path.endswith("locked-ref.md") for i in issues))
            # 2) Read-only WAL DB still detects NEAR_DUPLICATE via immutable=1 fallback
            self.assertTrue(any(i.code == "NEAR_DUPLICATE" for i in issues))

            # 3) Truly unreadable DB or .index/ dir emits DUPLICATE_CHECK_SKIPPED warning instead of silent skip
            index_dir.chmod(0o755)
            db_file.chmod(0o000)
            issues_unreadable = lint_vault(self.vault, today="2026-12-10")
            self.assertTrue(any(i.severity == "warning" and i.code == "DUPLICATE_CHECK_SKIPPED" for i in issues_unreadable))
            db_file.chmod(0o644)
            index_dir.chmod(0o000)
            issues_dir_locked = lint_vault(self.vault, today="2026-12-10")
            self.assertTrue(any(i.severity == "warning" and i.code == "DUPLICATE_CHECK_SKIPPED" for i in issues_dir_locked))
        finally:
            locked_dir.chmod(0o755)
            index_dir.chmod(0o755)
            db_file.chmod(0o644)

    def test_capture_dedup_firewall_exact_only_and_safety_guards(self) -> None:
        calls: list[str] = []

        def fake_embed_batch(self_emb: GeminiEmbedder, texts: list[str], *, batch_size: int = 20) -> list[array.array]:
            out = []
            for t in texts:
                calls.append(t)
                if "표 형식" in t or "발표" in t or "sample" in t or "개선율" in t or "2026-" in t or "alpha" in t.lower():
                    out.append(normalize_vector([0.99, 0.14, 0.0, 0.0]))
                elif "아틀라스" in t or "Atlas" in t or "변환기" in t:
                    out.append(normalize_vector([0.0, 0.0, 0.99, 0.14]))
                else:
                    out.append(normalize_vector([0.0, 1.0, 0.0, 0.0]))
            return out

        cfg = EmbedConfig(model="gemini-embedding-2", dim=4, enabled=True)
        with patch.object(GeminiEmbedder, "embed_batch", fake_embed_batch):
            EngramIndex(self.vault, cfg).sync(embed_missing=True)
            calls.clear()

            rw = EngramMCPServer(self.vault, mode="rw", embed_config=cfg)

            # 1) First capture is indexed locally without an embedding request.
            c1 = rw.call_tool(
                "mem_capture",
                {"text": "예제 팀은 4월 12일 발표 예정이며 표 형식을 선호한다.", "kind": "preference", "domain": "life"},
            )
            self.assertFalse(c1["deduped"])
            self.assertIsNotNone(c1["trace_id"])
            self.assertEqual(len(calls), 0)
            self.assertEqual(len(list((self.vault / "traces" / "fresh").glob("*.json"))), 1)

            # A leading ASCII sign is literal in free input, including before Korean prose.
            signed = {"text": "- 예제 팀은 4월 12일   발표 예정이며 표 형식을 선호한다", "kind": "preference", "domain": "life"}
            self.assertFalse(rw.call_tool("mem_capture", signed)["deduped"])

            # 2) Exact repeat and typographic bullet -> 0 API calls and no additional file
            calls.clear()
            self.assertTrue(rw.call_tool("mem_capture", signed)["deduped"])
            c2 = rw.call_tool(
                "mem_capture",
                {"text": "• 예제 팀은 4월 12일   발표 예정이며 표 형식을 선호한다", "kind": "preference", "domain": "life"},
            )
            self.assertTrue(c2["deduped"])
            self.assertEqual(c2["reason"], "exact_match")
            self.assertEqual(c2["matched_source"], "fresh")
            self.assertEqual(len(calls), 0)
            self.assertEqual(len(list((self.vault / "traces" / "fresh").glob("*.json"))), 2)

            # 3) Metadata enrichment (new review_by or different kind/entities) MUST NOT be suppressed
            c2_enriched = rw.call_tool(
                "mem_capture",
                {
                    "text": "예제 팀은 4월 12일 발표 예정이며 표 형식을 선호한다.",
                    "kind": "preference",
                    "domain": "life",
                    "review_by": "2027-01-15",
                },
            )
            self.assertFalse(c2_enriched["deduped"])

            # 4) Non-exact / contradictory pairs under cosine=1.0 MUST NEVER be silently dropped
            contradictory_pairs = [
                (".5 mg per sample", "5 mg per sample"),
                ("목표 개선율 +5% 유지", "목표 개선율 -5% 유지"),
                ("start 2026-01-01 end 2026-12-31", "start 2026-12-31 end 2026-01-01"),
                ("Never use Alpha, prefer Beta", "Never use Beta, prefer Alpha"),
                ("Alpha는 안 쓰고 Beta를 쓴다", "Beta는 안 쓰고 Alpha를 쓴다"),
            ]
            for first_txt, second_txt in contradictory_pairs:
                r1 = rw.call_tool("mem_capture", {"text": first_txt, "kind": "fact", "domain": "life"})
                r2 = rw.call_tool("mem_capture", {"text": second_txt, "kind": "fact", "domain": "life"})
                self.assertFalse(r1["deduped"], f"First item wrongly deduped: {first_txt}")
                self.assertFalse(r2["deduped"], f"Second distinct/contradictory item wrongly deduped: {second_txt}")

            # 5) Exact duplicate against active canonical memory (History is NOT treated as active)
            calls.clear()
            c6 = rw.call_tool(
                "mem_capture",
                {"text": "변환기 입력 규칙과 출력 형식의 검증 기준", "kind": "fact", "domain": "projects"},
            )
            self.assertTrue(c6["deduped"])
            self.assertEqual(c6["reason"], "exact_match")
            self.assertEqual(c6["matched_source"], "memory")
            self.assertEqual(c6["matched_id"], "projects/api-redesign")
            self.assertEqual(len(calls), 0)

            c6_hist = rw.call_tool(
                "mem_capture",
                {"text": "구버전폐기키워드999 시범 기능에서 정식 지원으로 변경", "kind": "fact", "domain": "projects"},
            )
            self.assertFalse(c6_hist["deduped"])

            # 6) Non-exact paraphrase against canonical memory is preserved and returns related_candidates
            c7 = rw.call_tool(
                "mem_capture",
                {"text": "Atlas 통과율과 변환기 규율 핵심 규칙", "kind": "fact", "domain": "projects"},
            )
            self.assertFalse(c7["deduped"])
            self.assertTrue(any(c["id"] == "projects/api-redesign" for c in c7["related_candidates"]))

            # 7) stakes="high" bypasses exact dedup so Dreaming Needs Confirmation gate still fires
            c8 = rw.call_tool(
                "mem_capture",
                {"text": "변환기 입력 규칙과 출력 형식의 검증 기준", "kind": "decision", "domain": "projects", "stakes": "high"},
            )
            self.assertFalse(c8["deduped"])
            self.assertEqual(c8["stakes"], "high")

            # 8) force=True bypasses exact match dedup
            c9 = rw.call_tool(
                "mem_capture",
                {"text": "변환기 입력 규칙과 출력 형식의 검증 기준", "kind": "fact", "domain": "projects", "force": True},
            )
            self.assertFalse(c9["deduped"])
            self.assertIsNotNone(c9["trace_id"])

            # 9) Permission check still fires BEFORE dedup in capture mode
            cap_srv = EngramMCPServer(self.vault, mode="capture", embed_config=cfg)
            with self.assertRaises(PermissionError):
                cap_srv.call_tool(
                    "mem_capture",
                    {"text": "변환기 입력 규칙과 출력 형식의 검증 기준", "kind": "decision"},
                )

    def test_capture_dedup_authority_promotion_numeric_prefix_and_cli_force(self) -> None:
        from engram.cli import main as cli_main

        _write_memory(
            self.vault,
            "memories/life/rules-memory.md",
            """
---
title: 운영 및 배포 규칙
kind: preference
summary: 배포 금지 및 비중 제한 규칙
updated: 2026-12-10
---

## Current
- Do not deploy to production on Fridays.
- 최대 캐시 비중은 25%가 아니라 10%로 제한한다.
""",
        )
        _write_memory(
            self.vault,
            "memories/life/risk-thread.md",
            """
---
title: 리스크 검토 스레드
kind: thread
summary: 5% 오류과 04.12 일정 검토 스레드
updated: 2026-12-10
review_by: 2027-03-10
---

## Current
- 5% 오류 기준을 적용한다.
- 5% 목표 개선율로 설정한다.
- 04.12 발표 예정.
""",
        )
        _write_memory(
            self.vault,
            "memories/life/profile-entity.md",
            """
---
title: 표 서식 노트
kind: entity
summary: 일반 서식 예시
updated: 2026-12-10
---

## Current
- Prefers compact tables.
""",
        )
        write_atlas(self.vault)

        # 1) Unsynced vault: exact_match still populates related_candidates
        self.assertFalse((self.vault / ".index" / "engram.db").exists())
        rw = EngramMCPServer(self.vault, mode="rw", embed_config=EmbedConfig(enabled=False))
        exact_unsynced = rw.call_tool(
            "mem_capture",
            {"text": "Do not deploy to production on Fridays.", "kind": "preference", "domain": "life"},
        )
        self.assertTrue(exact_unsynced["deduped"])
        self.assertEqual(exact_unsynced["matched_id"], "life/rules-memory")
        self.assertTrue(any(c["id"] == "life/rules-memory" for c in exact_unsynced["related_candidates"]))

        # 1b) Metadata enrichment (new entities) and kind promotions (entity -> preference/thread) MUST NOT be deduped
        for enriched in (
            {"text": "Prefers compact tables.", "kind": "fact", "domain": "life", "entities": ["example-layout"]},
            {"text": "Prefers compact tables.", "kind": "preference", "domain": "life"},
            {"text": "Prefers compact tables.", "kind": "thread", "domain": "life"},
        ):
            r_enr = rw.call_tool("mem_capture", enriched)
            self.assertFalse(r_enr["deduped"], f"Enriched/promoted capture wrongly deduped: {enriched}")

        # 2) Substring and numeric prefix differences MUST NOT trigger exact_match
        for distinct in (
            "- Do not deploy to production on Fridays.",
            "Deploy to production on Fridays.",
            "최대 캐시 비중은 25%",
            "-5% 오류 기준을 적용한다.",
            "+5% 오류 기준을 적용한다.",
            "10.5% 목표 개선율로 설정한다.",
            "2026.04.12 발표 예정.",
        ):
            res = rw.call_tool("mem_capture", {"text": distinct, "kind": "fact", "domain": "life"})
            self.assertFalse(res["deduped"], f"Unexpected exact_match dedup for: {distinct}")

        # 3) Authority promotion: thread -> decision and radar/fact -> direct/decision MUST NOT be suppressed
        promo_memory = rw.call_tool(
            "mem_capture",
            {"text": "5% 오류 기준을 적용한다.", "kind": "decision", "domain": "life", "stakes": "normal"},
        )
        self.assertFalse(promo_memory["deduped"])

        cap_srv = EngramMCPServer(self.vault, mode="capture", embed_config=EmbedConfig(enabled=False))
        radar = cap_srv.call_tool("mem_capture", {"text": "예제 문서 변경 정책 확정", "kind": "fact"})
        self.assertFalse(radar["deduped"])
        promoted = rw.call_tool("mem_capture", {"text": "예제 문서 변경 정책 확정", "kind": "decision", "stakes": "normal"})
        self.assertFalse(promoted["deduped"])

        # 4) CLI `engram capture --force` support
        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(
                [
                    "--vault",
                    str(self.vault),
                    "--no-embed",
                    "capture",
                    "Do not deploy to production on Fridays.",
                    "--kind",
                    "preference",
                    "--force",
                ]
            )
        self.assertEqual(rc, 0)
        cli_out = json.loads(buf.getvalue())
        self.assertFalse(cli_out["deduped"])
        self.assertIsNotNone(cli_out["trace_id"])

    def test_ro_recall_never_writes_db_and_survives_readonly_index_dir(self) -> None:
        db_file = self.vault / ".index" / "engram.db"
        index_dir = self.vault / ".index"
        self.assertFalse(db_file.exists())

        ro = EngramMCPServer(self.vault, mode="ro", embed_config=EmbedConfig(enabled=False))
        res = ro.recall({"query": "변환기"})
        self.assertFalse(db_file.exists(), "ro mem_recall must never create engram.db on disk")
        self.assertTrue(any(h["id"] == "projects/api-redesign" for h in res["hits"]))

        index_dir.chmod(0o555)
        try:
            res_ro_dir = ro.recall({"query": "변환기"})
            self.assertTrue(any(h["id"] == "projects/api-redesign" for h in res_ro_dir["hits"]))
        finally:
            index_dir.chmod(0o755)

    def test_vault_boundary_blocks_root_fresh_and_index_symlinks(self) -> None:
        outside_md = Path(self.tmp.name) / "outside_secret.md"
        outside_md.write_text("OUTSIDE_SECRET_DATA\n", encoding="utf-8")
        outside_dir = Path(self.tmp.name) / "outside_dir"
        outside_dir.mkdir()

        # Symlink COMPASS.md -> blocked by mem_orient & flagged by lint
        compass = self.vault / "COMPASS.md"
        compass.unlink()
        compass.symlink_to(outside_md)
        ro = EngramMCPServer(self.vault, mode="ro", embed_config=EmbedConfig(enabled=False))
        with self.assertRaises(PermissionError):
            ro.orient({})
        issues = lint_vault(self.vault, today="2026-12-10")
        self.assertTrue(any(i.code == "SYMLINK_ESCAPE" and i.path == "COMPASS.md" for i in issues))
        compass.unlink()
        compass.write_text("# Compass\n", encoding="utf-8")

        # Symlink traces/fresh -> blocked by write_trace
        fresh = self.vault / "traces" / "fresh"
        fresh.rmdir()
        fresh.symlink_to(outside_dir)
        with self.assertRaises(PermissionError):
            write_trace(self.vault, mode="rw", text="must not escape")
        fresh.unlink()
        fresh.mkdir()

        # Symlink .index/engram.db -> blocked by EngramIndex.sync
        db_link = self.vault / ".index" / "engram.db"
        db_link.symlink_to(outside_dir / "escaped.db")
        idx = EngramIndex(self.vault, EmbedConfig(enabled=False))
        with self.assertRaises(PermissionError):
            idx.sync()
        db_link.unlink()

    def test_unreadable_memories_and_fresh_emit_inspection_blocked_and_preserve_index(self) -> None:
        rw = EngramMCPServer(self.vault, mode="rw", embed_config=EmbedConfig(enabled=False))
        c1 = rw.call_tool("mem_capture", {"text": "읽기 권한 테스트 캡처", "kind": "fact", "domain": "life"})
        self.assertFalse(c1["deduped"])

        locked_memory = _write_memory(
            self.vault,
            "memories/life/locked-memory.md",
            "---\ntitle: 잠긴 노드\nkind: entity\nsummary: 권한 테스트\nupdated: 2026-12-10\n---\n- 내용\n",
        )
        write_atlas(self.vault)
        EngramIndex(self.vault, EmbedConfig(enabled=False)).sync()

        fresh = self.vault / "traces" / "fresh"
        try:
            locked_memory.chmod(0o000)
            fresh.chmod(0o000)

            issues = lint_vault(self.vault, today="2026-12-10")
            blocked = {i.path for i in issues if i.code == "INSPECTION_BLOCKED"}
            self.assertIn("memories/life/locked-memory.md", blocked)
            self.assertIn("traces/fresh", blocked)

            # Partial blocked sync MUST NOT erase existing indexed memories/traces
            sync_info = EngramIndex(self.vault, EmbedConfig(enabled=False)).sync()
            self.assertTrue(sync_info["scan_errors"])
            with contextlib.closing(sqlite3.connect(self.vault / ".index" / "engram.db")) as conn:
                memory_ids = {r[0] for r in conn.execute("SELECT id FROM memories")}
                cap_ids = {r[0] for r in conn.execute("SELECT trace_id FROM traces")}
            self.assertIn("life/locked-memory", memory_ids)
            self.assertIn(c1["trace_id"], cap_ids)

            # Dreaming gate script MUST wakeAgent=True when fresh is unreadable
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m", "engram.dreaming_check",
                    str(self.vault),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            gate = json.loads(proc.stdout)
            self.assertTrue(gate["wakeAgent"])
            self.assertGreater(gate["scan_errors"], 0)
            self.assertGreater(gate["lint_errors"], 0)
        finally:
            locked_memory.chmod(0o644)
            fresh.chmod(0o755)

    def test_concurrent_capture_embeddings_and_indexing_failure_isolation(self) -> None:
        # 1) Delayed network embedding does NOT lock DB for concurrent second capture
        started = threading.Event()
        release = threading.Event()

        def slow_embed_batch(self_emb: GeminiEmbedder, texts: list[str], *, batch_size: int = 20) -> list[array.array]:
            if any("slow-capture-one" in t for t in texts):
                started.set()
                release.wait(timeout=3.0)
            return [normalize_vector([1.0, 0.0, 0.0, 0.0]) for _ in texts]

        cfg = EmbedConfig(model="gemini-embedding-2", dim=4, enabled=True)
        with patch.object(GeminiEmbedder, "embed_batch", slow_embed_batch):
            EngramIndex(self.vault, cfg).sync(embed_missing=True)
            srv1 = EngramMCPServer(self.vault, mode="rw", embed_config=cfg)
            srv2 = EngramMCPServer(self.vault, mode="rw", embed_config=cfg)
            res1_holder: list[dict[str, object]] = []

            def run_first() -> None:
                res1_holder.append(srv1.call_tool("mem_capture", {"text": "slow-capture-one", "kind": "fact"}))
                srv1.index.sync(embed_missing=True)

            t1 = threading.Thread(target=run_first)
            t1.start()
            self.assertTrue(started.wait(timeout=3.0))
            res2 = srv2.call_tool("mem_capture", {"text": "fast-capture-two", "kind": "fact"})
            release.set()
            t1.join(timeout=5.0)
            self.assertFalse(res2["deduped"])
            self.assertTrue(res2["indexed_immediately"])
            self.assertIsNone(res2["index_error"])
            self.assertEqual(len(res1_holder), 1)
            self.assertTrue(res1_holder[0]["indexed_immediately"])

        # 2) Post-write indexing SQLite error returns durable trace_id + indexed_immediately=False
        rw_plain = EngramMCPServer(self.vault, mode="rw", embed_config=EmbedConfig(enabled=False))
        with patch.object(EngramIndex, "sync", side_effect=sqlite3.OperationalError("database is locked")):
            out = rw_plain.call_tool("mem_capture", {"text": "durable-despite-db-lock", "kind": "fact"})
        self.assertFalse(out["deduped"])
        self.assertIsNotNone(out["trace_id"])
        self.assertFalse(out["indexed_immediately"])
        self.assertIn("database is locked", out["index_error"])
        self.assertTrue((self.vault / str(out["rel_path"])).is_file())

        # 3) Concurrent identical mem_capture calls serialize into 1 file + 1 deduped response
        barrier = threading.Barrier(2)
        results: list[dict[str, object]] = []

        def concurrent_dup() -> None:
            srv = EngramMCPServer(self.vault, mode="rw", embed_config=EmbedConfig(enabled=False))
            barrier.wait()
            results.append(srv.call_tool("mem_capture", {"text": "concurrent-identical-fact", "kind": "fact"}))

        ta = threading.Thread(target=concurrent_dup)
        tb = threading.Thread(target=concurrent_dup)
        ta.start()
        tb.start()
        ta.join(timeout=5.0)
        tb.join(timeout=5.0)
        self.assertEqual(len(results), 2)
        self.assertEqual(sum(1 for r in results if not r["deduped"]), 1)
        self.assertEqual(sum(1 for r in results if r["deduped"]), 1)

        # 4) Concurrent syncs serialize scan + DB update so an older sync cannot wipe a newer capture (M1)
        from engram import index as index_mod

        real_scan_files = index_mod.scan_index_files
        sync1_entered = threading.Event()
        release_sync1 = threading.Event()
        first_call_flag = [True]

        def slow_first_scan(vp: Path):
            if first_call_flag[0]:
                first_call_flag[0] = False
                sync1_entered.set()
                release_sync1.wait(timeout=3.0)
            return real_scan_files(vp)

        with patch.object(index_mod, "scan_index_files", side_effect=slow_first_scan):
            t_sync1 = threading.Thread(target=lambda: EngramIndex(self.vault, EmbedConfig(enabled=False)).sync())
            t_sync1.start()
            self.assertTrue(sync1_entered.wait(timeout=3.0))
            rec_new = write_trace(self.vault, mode="rw", text="newer-capture-during-sync1", kind="fact")
            t_sync2 = threading.Thread(target=lambda: EngramIndex(self.vault, EmbedConfig(enabled=False)).sync())
            t_sync2.start()
            time.sleep(0.05)
            release_sync1.set()
            t_sync1.join(timeout=5.0)
            t_sync2.join(timeout=5.0)

        with contextlib.closing(sqlite3.connect(self.vault / ".index" / "engram.db")) as conn:
            cap_ids = {r[0] for r in conn.execute("SELECT trace_id FROM traces")}
        self.assertIn(rec_new.trace_id, cap_ids)

    def test_sql_domain_filter_before_limit_and_dormant_mem_read_contract(self) -> None:
        # 61 memories in domain life + 1 memory in domain planning sharing same token -> domain='planning' must find it
        for i in range(61):
            _write_memory(
                self.vault,
                f"memories/life/bulk-{i:02d}.md",
                f"---\ntitle: 공통토큰알파 {i}\nkind: entity\nsummary: 공통토큰알파 대량 문서 {i}\nupdated: 2026-12-10\n---\n공통토큰알파 본문 {i}\n",
            )
        _write_memory(
            self.vault,
            "memories/planning/needle.md",
            "---\ntitle: 기획 바늘\nkind: entity\nsummary: 공통토큰알파 기획 단건\nupdated: 2026-12-10\n---\n공통토큰알파 기획 기록\n",
        )
        write_atlas(self.vault)

        rw = EngramMCPServer(self.vault, mode="rw", embed_config=EmbedConfig(enabled=False))
        res = rw.recall({"query": "공통토큰알파", "domain": "planning", "hops": 0})
        self.assertEqual([h["id"] for h in res["hits"]], ["planning/needle"])

        # Dormant direct mem_read requires include_history=True
        with self.assertRaises(ValueError):
            rw.read({"id": "dormant/2026/old-project"})
        arch_ok = rw.read({"id": "dormant/2026/old-project", "include_history": True})
        self.assertEqual(arch_ok["status"], "dormant")
        self.assertIn("만료된옛프로젝트알파", arch_ok["body"])

    def test_lint_cache_model_selection_corrupt_blob_and_migration_safety(self) -> None:
        _write_memory(
            self.vault,
            "memories/projects/api-dup-m4.md",
            "---\ntitle: 아틀라스 중복 M4\nkind: entity\nsummary: 아틀라스 변환기 규율\nupdated: 2026-12-10\n---\n- 아틀라스 통과율\n",
        )
        write_atlas(self.vault)

        def fake_embed_batch(self_emb: GeminiEmbedder, texts: list[str], *, batch_size: int = 20) -> list[array.array]:
            return [
                normalize_vector([0.99, 0.14, 0.0, 0.0]) if ("Atlas" in t or "아틀라스" in t) else normalize_vector([0.0, 0.0, 1.0, 0.0])
                for t in texts
            ]

        cfg = EmbedConfig(model="gemini-embedding-2", dim=4, enabled=True)
        with patch.object(GeminiEmbedder, "embed_batch", fake_embed_batch):
            EngramIndex(self.vault, cfg).sync(embed_missing=True)

        # Inject 5 stale old-lens rows + 1 corrupted odd-length BLOB row
        with contextlib.closing(sqlite3.connect(self.vault / ".index" / "engram.db")) as conn:
            with conn:
                dummy_vec = normalize_vector([1.0, 0.0, 0.0, 0.0]).tobytes()
                for k in range(5):
                    conn.execute(
                        "INSERT INTO embedding_cache (content_hash, model, dim, vec) VALUES (?, ?, ?, ?)",
                        (f"stale-hash-{k}", "legacy-embed-0", 4, dummy_vec),
                    )
                conn.execute(
                    "INSERT INTO embedding_cache (content_hash, model, dim, vec) VALUES (?, ?, ?, ?)",
                    ("corrupt-hash", "gemini-embedding-2", 4, b"\x00\x01\x02"),
                )

        issues = lint_vault(self.vault, today="2026-12-10")
        codes = {i.code for i in issues}
        self.assertIn("NEAR_DUPLICATE", codes)
        self.assertIn("CORRUPT_EMBEDDING_CACHE", codes)

        # Migration safety: empty source or existing live vault without allow_overwrite MUST NOT wipe memories
        from tests import publication_fixture as mig

        empty_src = Path(self.tmp.name) / "empty_src"
        empty_src.mkdir()
        with self.assertRaises(ValueError):
            mig.migrate(empty_src, self.vault, init_git=False)
        self.assertTrue((self.vault / "memories/projects/api-redesign.md").is_file())

        mini_src = Path(self.tmp.name) / "mini_src"
        (mini_src / "entities").mkdir(parents=True)
        (mini_src / "entities" / "sample.md").write_text("# Sample\n\nBody text.\n", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            mig.migrate(mini_src, self.vault, init_git=False)
        self.assertTrue((self.vault / "memories/projects/api-redesign.md").is_file())

    def test_ro_empty_db_special_uri_chars_partial_scan_atlas_safety_and_migration_perm(self) -> None:
        # 1) Empty/uninitialized engram.db must NOT crash _connect_ro with RuntimeError
        empty_db = self.vault / ".index" / "engram.db"
        with contextlib.closing(sqlite3.connect(empty_db)):
            pass
        idx = EngramIndex(self.vault, EmbedConfig(enabled=False))
        self.assertEqual(idx.find_related_memories("변환기"), [])
        ro = EngramMCPServer(self.vault, mode="ro", embed_config=EmbedConfig(model="gemini-embedding-2", dim=4, enabled=True))
        with patch.object(GeminiEmbedder, "embed", return_value=normalize_vector([1.0, 0.0, 0.0, 0.0])):
            res_empty = ro.recall({"query": "변환기"})
        self.assertTrue(any(h["id"] == "projects/api-redesign" for h in res_empty["hits"]))
        empty_db.unlink()

        # 2) Vault paths containing ?, #, % must work cleanly in _connect_ro and lint without creating stray files
        sp_root = Path(self.tmp.name) / "special_uri_root"
        sp_root.mkdir()
        for name in ("vault?q=1", "vault#frag", "vault%20pct"):
            sp_vault = sp_root / name
            init_vault(sp_vault, ["life"], init_git=False)
            _write_memory(
                sp_vault,
                "memories/life/a.md",
                "---\ntitle: 특수경로 A\nkind: entity\nsummary: 특수경로 테스트\nupdated: 2026-12-10\n---\n본문\n",
            )
            write_atlas(sp_vault)
            sp_idx = EngramIndex(sp_vault, EmbedConfig(enabled=False))
            sp_idx.sync()
            self.assertTrue(sp_idx.find_related_memories("특수경로"))
            sp_issues = lint_vault(sp_vault, today="2026-12-10")
            self.assertEqual([i for i in sp_issues if i.severity == "error"], [])
        self.assertFalse((sp_root / "vault").exists(), "Unescaped SQLite URI created stray file outside vault")

        # 3) chmod 0o400 subdir emits INSPECTION_BLOCKED only (not SYMLINK_ESCAPE, ATLAS_DRIFT, or BROKEN_LINK)
        #    and write_atlas fails closed instead of erasing unreadable memories from ATLAS.md
        (self.vault / "COMPASS.md").write_text("# Compass\n- [[life/perm-memory]]\n", encoding="utf-8")
        _write_memory(
            self.vault,
            "memories/life/perm-memory.md",
            "---\ntitle: 권한 노드\nkind: entity\nsummary: 권한 경계\nupdated: 2026-12-10\n---\n본문\n",
        )
        write_atlas(self.vault)
        atlas_before = (self.vault / "ATLAS.md").read_text(encoding="utf-8")
        life_dir = self.vault / "memories" / "life"
        life_dir.chmod(0o400)
        try:
            issues = lint_vault(self.vault, today="2026-12-10")
            codes = {i.code for i in issues}
            self.assertIn("INSPECTION_BLOCKED", codes)
            self.assertNotIn("SYMLINK_ESCAPE", codes)
            self.assertNotIn("ATLAS_DRIFT", codes)
            self.assertNotIn("BROKEN_LINK", codes)
            with self.assertRaises(PermissionError):
                write_atlas(self.vault)
            self.assertEqual((self.vault / "ATLAS.md").read_text(encoding="utf-8"), atlas_before)
        finally:
            life_dir.chmod(0o755)

        # 4) Migration fails fast with PermissionError when dst_vault/memories is unreadable
        from tests import publication_fixture as mig

        mini_src = Path(self.tmp.name) / "mini_src_perm"
        (mini_src / "entities").mkdir(parents=True)
        (mini_src / "entities" / "sample.md").write_text("# Sample\n\nBody.\n", encoding="utf-8")
        memories_dir = self.vault / "memories"
        memories_dir.chmod(0o000)
        try:
            with self.assertRaises(PermissionError):
                mig.migrate(mini_src, self.vault, init_git=False, allow_overwrite=False)
        finally:
            memories_dir.chmod(0o755)

        # 5) .index replaced by a regular file must NOT crash lint_vault with NotADirectoryError
        file_idx_vault = Path(self.tmp.name) / "file_index_vault"
        init_vault(file_idx_vault, ["life"], init_git=False)
        (file_idx_vault / ".index").rmdir()
        (file_idx_vault / ".index").write_text("not a dir", encoding="utf-8")
        file_idx_issues = lint_vault(file_idx_vault, today="2026-12-10")
        self.assertIsInstance(file_idx_issues, list)

        # 6) Entity coverage check in memory dedup uses token/ID boundaries, not raw substring matching
        _write_memory(
            self.vault,
            "memories/life/rain-note.md",
            "---\ntitle: 날씨 요약\nkind: entity\nsummary: Daily rain forecast summary\nupdated: 2026-12-10\n---\nPaid in full on schedule.\n",
        )
        write_atlas(self.vault)
        rw_ent = EngramMCPServer(self.vault, mode="rw", embed_config=EmbedConfig(enabled=False))
        for ent_val in ("ai", "life/r"):
            r_sub = rw_ent.call_tool(
                "mem_capture",
                {"text": "Paid in full on schedule.", "kind": "fact", "domain": "life", "entities": [ent_val]},
            )
            self.assertFalse(r_sub["deduped"], f"Substring entity wrongly treated as covered: {ent_val}")

    def test_lint_enforces_active_summary_hygiene_and_preserves_dormant_cap(self) -> None:
        _write_memory(
            self.vault,
            "memories/life/too-long.md",
            f"---\ntitle: 긴 요약\nkind: entity\nsummary: {'가' * 101}\nupdated: 2026-12-10\n---\n본문\n",
        )
        _write_memory(
            self.vault,
            "memories/life/truncated-dots.md",
            "---\ntitle: 끊긴 요약\nkind: entity\nsummary: 중간에 끊긴 문장...\nupdated: 2026-12-10\n---\n본문\n",
        )
        _write_memory(
            self.vault,
            "memories/life/truncated-unicode.md",
            "---\ntitle: 유니코드 말줄임\nkind: entity\nsummary: 유니코드 말줄임표…\nupdated: 2026-12-10\n---\n본문\n",
        )
        _write_memory(
            self.vault,
            "memories/life/meta-source.md",
            "---\ntitle: 출처 잡음\nkind: entity\nsummary: \"요약 문장 [Source: #channel ts=1700000000]\"\nupdated: 2026-12-10\n---\n본문\n",
        )
        _write_memory(
            self.vault,
            "memories/life/clean-boundary.md",
            f"---\ntitle: 경계 정상\nkind: entity\nsummary: {'나' * 100}\nupdated: 2026-12-10\n---\n본문\n",
        )
        _write_memory(
            self.vault,
            "dormant/2026/legacy-dormant.md",
            f"---\ntitle: 과거 아카이브\nkind: entity\nstatus: dormant\nsummary: \"{'다' * 120} [Source: old]...\"\nupdated: 2026-12-10\n---\n본문\n",
        )
        _write_memory(
            self.vault,
            "dormant/2026/overlong-dormant.md",
            f"---\ntitle: 초과 아카이브\nkind: entity\nstatus: dormant\nsummary: {'라' * 141}\nupdated: 2026-12-10\n---\n본문\n",
        )
        write_atlas(self.vault)

        issues = lint_vault(self.vault, today="2026-12-10")
        by_path_code = {(i.path, i.code, i.severity) for i in issues}
        self.assertIn(("memories/life/too-long.md", "SUMMARY_TOO_LONG", "error"), by_path_code)
        self.assertIn(("memories/life/truncated-dots.md", "TRUNCATED_SUMMARY", "error"), by_path_code)
        self.assertIn(("memories/life/truncated-unicode.md", "TRUNCATED_SUMMARY", "error"), by_path_code)
        self.assertIn(("memories/life/meta-source.md", "SUMMARY_META_NOISE", "error"), by_path_code)
        self.assertFalse(any(i.path == "memories/life/clean-boundary.md" for i in issues))
        self.assertFalse(any(i.path == "dormant/2026/legacy-dormant.md" for i in issues))
        self.assertIn(("dormant/2026/overlong-dormant.md", "SUMMARY_TOO_LONG", "error"), by_path_code)

    def test_alias_expansion_span_anchored_phrase_and_non_stacking(self) -> None:
        # 1) Cross-word and mid-word substrings must NOT trigger alias expansion
        _write_memory(
            self.vault,
            "memories/life/studio.md",
            '---\ntitle: Open Studio 패키지\naliases: ["Open Studio", "오픈스튜디오", "오스"]\nkind: entity\nsummary: 오픈스튜디오 패키지\nupdated: 2026-12-10\n---\nOpen Studio 기간 한정.\n',
        )
        _write_memory(
            self.vault,
            "memories/life/data-proc.md",
            "---\ntitle: 전시 오디오 스피커 구성\nkind: entity\nsummary: 전시 오디오 스피커 구성 정의\nupdated: 2026-12-10\n---\n전시 오디오 스피커 구성 문서.\n",
        )
        _write_memory(
            self.vault,
            "memories/life/grid.md",
            '---\ntitle: GRID 자동화\naliases: ["GRID", "그리드"]\nkind: entity\nsummary: GRID 운영 자동화\nupdated: 2026-12-10\n---\nGRID 자동화.\n',
        )
        # 2) Shared entity alias owner must NOT hijack sibling query via double-stacked self-boost
        _write_memory(
            self.vault,
            "memories/life/owner.md",
            '---\ntitle: 팀 소개\naliases: ["예제팀", "sampleteam", "Example Team"]\nkind: entity\nsummary: 예제팀 팀 개요\nupdated: 2026-12-10\n---\n이름: 예제팀(sampleteam).\n',
        )
        _write_memory(
            self.vault,
            "memories/life/tooling.md",
            '---\ntitle: 도구 관리 이력\naliases: ["문서 렌더링", "Rendering"]\nkind: entity\nsummary: 문서 렌더링 관리\nupdated: 2026-12-10\n---\n도구함 문서 렌더링 기록.\n',
        )
        # 3) Multi-word alias expansion must stay phrase-level (never split "페이퍼 키트" into "페이퍼" OR "키트")
        _write_memory(
            self.vault,
            "memories/life/paper-kit.md",
            '---\ntitle: PAPER KIT 보상\naliases: ["Paper Kit", "페이퍼 키트"]\nkind: entity\nsummary: PAPER KIT 보상 연계\nupdated: 2026-12-10\n---\nPAPER KIT 보상.\n',
        )
        _write_memory(
            self.vault,
            "memories/life/paper-noise.md",
            "---\ntitle: 페이퍼 일반 공지\nkind: entity\nsummary: 페이퍼 일반 운영 공지\nupdated: 2026-12-10\n---\n페이퍼 운영 일반 공지.\n",
        )
        # 4) Bilingual bridge + Korean particle stripping still work for positive queries
        _write_memory(
            self.vault,
            "memories/life/review.md",
            '---\ntitle: Memory Review 개편\naliases: ["문서검토", "Memory Review"]\nkind: decision\nsummary: Memory Review 비용 개편\nupdated: 2026-12-10\nreview_by: 2027-03-31\n---\nDoc Review 비용 개편 결정.\n',
        )
        _write_memory(
            self.vault,
            "memories/life/review-english-only.md",
            "---\ntitle: Pricing Renovation\nkind: entity\nsummary: Memory Review pricing renovation\nupdated: 2026-12-10\n---\nDoc Review pricing renovation details.\n",
        )
        write_atlas(self.vault)

        idx = EngramIndex(self.vault, embed_config=EmbedConfig(enabled=False))
        idx.sync()

        # False substring trigger checks
        r_table = idx.recall("전시 오디오 스피커 구성", limit=3)
        self.assertEqual(r_table.hits[0].id, "life/data-proc")
        self.assertNotIn("alias_bridge", r_table.hits[0].signals)

        r_grid = idx.recall("Agridata schema", limit=3)
        self.assertFalse(any("alias_bridge" in h.signals for h in r_grid.hits))

        # Sibling query must not be hijacked by owner's own alias metadata
        r_tool = idx.recall("예제팀 도구함 문서 렌더링", limit=3)
        self.assertEqual(r_tool.hits[0].id, "life/tooling")

        # Multi-word alias phrase must not boost unrelated "페이퍼" memory
        r_kit = idx.recall("PAPER KIT 출시 승인", limit=5)
        noise_hit = next((h for h in r_kit.hits if h.id == "life/paper-noise"), None)
        self.assertIsNone(noise_hit)

        # Positive bilingual bridge & Korean particle stripping ("문서검토의", "문 서검토", "docReview")
        for q in ("문서검토", "문 서검토", "문서검토의", "docReview"):
            r_sf = idx.recall(q, limit=3)
            ids = [h.id for h in r_sf.hits[:2]]
            self.assertEqual(ids[0], "life/review", f"query={q}")
            self.assertIn("life/review-english-only", ids, f"query={q} missed English-only bridged memory")

        # Control-char safety: NUL byte inside alias must never raise FTS5 OperationalError
        from engram.index import _fts_phrase_tri_query
        self.assertEqual(_fts_phrase_tri_query(("ab\x00cd",), "{title}"), '{title}: ("ab cd")')

    def test_document_embedding_policy_is_top_level_and_fails_closed(self):
        from engram.vault import load_memory
        path = self.vault / "memories/life/example.md"
        for metadata, blocked, invalid in (
            ("no_embed: true\nmetadata:\n  no_embed: false", True, False),
            ("no_embed: false\nmetadata:\n  no_embed: true", False, False),
            ('no_embed: true\n"no_embed": false', True, True),
            ("no_embed: false\nno_embed: false", True, True),
            ("no_embed:", True, True), ("no_embed: null", True, True),
            ("no_embed: maybe", True, True), ('no_embed: "false"', True, True),
        ):
            with self.subTest(metadata=metadata):
                _write_memory(self.vault, "memories/life/example.md",
                           f"---\ntitle: Policy probe\nkind: entity\nsummary: Probe\nupdated: 2026-12-10\n{metadata}\n---\nBody")
                memory = load_memory(self.vault, path)
                self.assertEqual(memory.no_embed, blocked)
                self.assertEqual(any(i.path == memory.rel_path and i.code == "BAD_FRONTMATTER"
                                     for i in lint_vault(self.vault)), invalid)
                idx = EngramIndex(self.vault, EmbedConfig(enabled=True, dim=2))
                with patch.object(GeminiEmbedder, "embed_batch",
                                  side_effect=lambda texts, **kw: [array.array("f", [1, 0]) for _ in texts]) as batch:
                    idx.sync(force_rebuild=True, embed_missing=True)
                submitted = [text for call in batch.call_args_list for text in call.args[0]]
                if blocked:
                    self.assertFalse(any("Policy probe" in text for text in submitted))

    def test_document_opt_out_scope_for_traces_and_queries(self):
        _write_memory(self.vault, "memories/life/optout.md",
                   "---\ntitle: PrivateDocMarker\nno_embed: true\n---\nPrivateDocBody")
        EngramMCPServer(self.vault, embed_config=EmbedConfig(enabled=False)).call_tool("mem_capture", {"text": "IndependentCaptureMarker"})
        index = EngramIndex(self.vault, EmbedConfig(enabled=True, dim=2))
        with patch.object(GeminiEmbedder, "embed_batch",
                          side_effect=lambda texts, **kw: [array.array("f", [1, 0]) for _ in texts]) as batch, \
             patch.object(GeminiEmbedder, "embed", return_value=array.array("f", [1, 0])) as query:
            index.recall("IndependentQueryMarker")
            batch.assert_not_called()
            index.sync(embed_missing=True)
        texts = [text for call in batch.call_args_list for text in call.args[0]]
        self.assertIn("IndependentCaptureMarker", texts)
        self.assertFalse(any("PrivateDoc" in text for text in texts))
        query.assert_called_once_with("IndependentQueryMarker")

    def test_history_compact_and_nfc_recall(self):
        import unicodedata
        long_body = ("A" * 280) + " 여기서 문서검토 개편 핵심 결론이 나옴 " + ("B" * 100)
        for slug, body in (("history", "Current\n## History\nDoc Review"), ("active", long_body)):
            _write_memory(self.vault, f"memories/life/normal-{slug}.md", f"---\ntitle: Neutral\n---\n{body}")
        idx = EngramIndex(self.vault)
        def ids(q, **kw):
            return [h.id for h in idx.recall(q, **kw).hits]
        self.assertNotIn("life/normal-history", ids("docreview"))
        self.assertIn("life/normal-history", ids("docreview", include_history=True))
        nfd = unicodedata.normalize("NFD", "문서검토")
        nfc_res = idx.recall("문서검토")
        nfd_res = idx.recall(nfd)
        self.assertEqual([h.id for h in nfd_res.hits], [h.id for h in nfc_res.hits])
        self.assertEqual(nfd_res.hits[0].snippet, nfc_res.hits[0].snippet)
        self.assertIn("문서검토 개편 핵심 결론", nfd_res.hits[0].snippet)
        _write_memory(self.vault, "memories/life/normal-active.md",
                   f"---\ntitle: Neutral\n---\n{unicodedata.normalize('NFD', long_body)}")
        nfd_memory_res = idx.recall("문서검토")
        self.assertIn("life/normal-active", [h.id for h in nfd_memory_res.hits])
        self.assertIn("문서검토 개편 핵심 결론", nfd_memory_res.hits[0].snippet)

    def test_legacy_schema_upgrade_preserves_embedding_cache(self):
        import sqlite3
        _write_memory(self.vault, "memories/life/v2-memory.md", "---\ntitle: LegacyV2\n---\nCurrent\n## History\nDoc Review")
        idx = EngramIndex(self.vault)
        idx.sync()
        db_path = self.vault / ".index" / "engram.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("DROP TABLE memories_fts_tri")
            conn.execute(
                "CREATE VIRTUAL TABLE memories_fts_tri USING fts5("
                "id UNINDEXED, title, aliases, summary, active_body, history_body, compact_text, tokenize='trigram')"
            )
            conn.execute("UPDATE schema_meta SET value = '2' WHERE key = 'schema_version'")
            conn.execute(
                "INSERT OR REPLACE INTO embedding_cache(content_hash, model, dim, vec) "
                "VALUES ('deadbeef', 'gemini-embedding-2', 2, ?)",
                (array.array("f", [0.5, 0.5]).tobytes(),),
            )
            conn.commit()
        finally:
            conn.close()
        res = idx.recall("docreview", include_history=True)
        self.assertIn("life/v2-memory", [h.id for h in res.hits])
        conn = sqlite3.connect(str(db_path))
        try:
            ver = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()[0]
            cached = conn.execute("SELECT content_hash FROM embedding_cache WHERE content_hash = 'deadbeef'").fetchone()
            self.assertEqual(ver, "6")
            self.assertIsNotNone(cached)
        finally:
            conn.close()

    def test_short_noun_does_not_expand_as_a_particle(self):
        from engram.index import _expand_alias_terms
        vocab = {"burn": ("건조", "drying"), "object": ("문서검토", "Memory Review")}
        self.assertEqual(_expand_alias_terms("건조로", vocab), ())
        self.assertIn("Memory Review", _expand_alias_terms("문서검토의", vocab))

    def test_maintenance_requires_rw_and_disabled_diagnostic_is_offline(self):
        import io
        from engram.cli import main
        untouched = Path(self.tmp.name) / "untouched"
        for mode in ("ro", "capture"):
            for command in ("init", "build-atlas", "reindex"):
                with self.subTest(mode=mode, command=command), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as stopped:
                        main(["--vault", str(untouched), "--mode", mode, command])
                    self.assertEqual(stopped.exception.code, 2)
                    self.assertFalse(untouched.exists())
        with patch.object(GeminiEmbedder, "api_key") as key, patch("urllib.request.urlopen") as http:
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                main(["--vault", str(self.vault), "--no-embed", "check-embed"])
            with self.assertRaises(EmbeddingError):
                GeminiEmbedder(EmbedConfig(enabled=False)).list_embedding_models()
            key.assert_not_called()
            http.assert_not_called()
        stream = io.StringIO()
        invalid_key_file = Path(self.tmp.name) / "invalid-utf8"
        invalid_key_file.write_bytes(b"\xff")
        with contextlib.redirect_stdout(stream), patch("urllib.request.urlopen") as http:
            self.assertEqual(main(["--vault", str(self.vault), "--api-key-file",
                                   str(invalid_key_file), "check-embed"]), 1)
            http.assert_not_called()
        self.assertFalse(json.loads(stream.getvalue())["embed_ok"])

    def test_stdio_invalid_message_does_not_interrupt_next_request(self):
        messages = [None, {"method": "initialize", "params": ["wrong"], "id": 1},
                    {"method": "tools/call", "params": {"arguments": []}, "id": 2},
                    {"method": "tools/call", "params": {"name": "mem_context"}},
                    {"method": "ping", "id": 3}]
        proc = subprocess.run([sys.executable, "-B", "-m", "engram", "--vault", str(self.vault),
                               "--no-embed", "mcp"], text=True, capture_output=True, check=True,
                              input="".join(json.dumps(m) + "\n" for m in messages))
        replies = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual([r["error"]["code"] for r in replies[:-1]], [-32600, -32602, -32602])
        self.assertEqual(replies[-1], {"id": 3, "jsonrpc": "2.0", "result": {}})

    def test_false_text_cannot_enable_boolean_options(self):
        server = EngramMCPServer(self.vault, embed_config=EmbedConfig(enabled=False))
        for tool, args in [("mem_context", {"include_atlas": "false"}),
                           ("mem_context", {"ids": ["test"], "include_history": "false"}),
                           ("mem_context", {"query": "test", "include_history": 1}),
                           ("mem_capture", {"text": "new", "force": "false"})]:
            with self.subTest(tool=tool), self.assertRaisesRegex(ValueError, "boolean"):
                server.call_tool(tool, args)
        self.assertEqual(list((self.vault / "traces/fresh").glob("*.json")), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
