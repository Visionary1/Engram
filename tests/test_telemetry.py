from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from engram.mcp_server import EngramMCPServer
from engram.telemetry import (
    TELEMETRY_ENV_VAR,
    TELEMETRY_FILENAME,
    TELEMETRY_PREV_FILENAME,
    TELEMETRY_SENTINEL,
    append_telemetry_if_enabled,
)
from engram.types import EmbedConfig
from engram.vault import init_vault, write_atlas


def _write_memory(vault: Path, domain: str, slug: str, title: str, body: str) -> None:
    p = vault / "memories" / domain / f"{slug}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        f"---\nid: {domain}/{slug}\ntitle: {title}\nkind: entity\ndomain: {domain}\n"
        f"summary: {title}\nstatus: active\nupdated: 2026-12-10\n---\n\n{body}\n",
        encoding="utf-8",
    )


class TelemetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self.tmp.name) / "vault"
        init_vault(self.vault, ["life", "projects"], init_git=False)
        _write_memory(self.vault, "projects", "orchid", "Orchid rollout", "Deployment checklist and monitoring.")
        write_atlas(self.vault)
        self.no_embed = EmbedConfig(enabled=False)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _call(self, server: EngramMCPServer, tool: str, args: dict, req_id: int = 1) -> dict:
        resp = server.handle_message({
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": tool, "arguments": args},
        })
        assert resp is not None
        return resp

    def test_track_continuations_without_storing_tokens_and_distinguish_capture_origins(self):
        server = EngramMCPServer(self.vault, mode="rw", embed_config=self.no_embed)
        server.index.sync()
        (self.vault / ".index" / TELEMETRY_SENTINEL).write_text("1")
        for day in ("2030-04-02", "2030-04-03"):
            self._call(server, "mem_capture", {"text": "same observation", "review_by": day})
        token = "a" * 48
        self._call(server, "mem_context", {"ids": ["projects/orchid"], "cursor": token})
        log = (self.vault / ".index" / TELEMETRY_FILENAME).read_text()
        a, b, page = map(json.loads, log.splitlines())
        self.assertNotEqual(a["request_digest"], b["request_digest"])
        self.assertTrue(page["continuation"])
        self.assertNotIn(token, log)

    def test_failed_calls_never_log_payloads_or_error_details(self):
        marker = "rejected-content"
        directory = self.vault / ".index"
        (directory / TELEMETRY_SENTINEL).touch()
        for mode, tool, args in (
            ("ro", "mem_capture", {"text": marker}),
            ("capture", "mem_capture", {"text": marker, "kind": "decision", "source_chat": marker}),
            ("rw", "mem_context", {"query": marker, "view": marker, "search": marker}),
            ("rw", marker, {"text": marker}),
        ):
            server = EngramMCPServer(self.vault, mode=mode, embed_config=self.no_embed)
            self.assertTrue(self._call(server, tool, args)["result"]["isError"])
        contents = (directory / TELEMETRY_FILENAME).read_text()
        self.assertNotIn(marker, contents)
        rows = [json.loads(line) for line in contents.splitlines()]
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(not row["ok"] and row["error"] for row in rows))
        self.assertFalse(list((self.vault / "traces/fresh").iterdir()))

    def test_disabled_by_default_creates_no_log(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(TELEMETRY_ENV_VAR, None)
            server = EngramMCPServer(self.vault, mode="rw", embed_config=self.no_embed, default_actor="tester")
            server.index.sync(embed_missing=False)
            resp = self._call(server, "mem_context", {"query": "Orchid"})
            self.assertFalse(resp["result"]["isError"])
            self.assertFalse((self.vault / ".index" / TELEMETRY_FILENAME).exists())

    def test_sentinel_logs_context_capture_and_errors(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(TELEMETRY_ENV_VAR, None)
            server = EngramMCPServer(self.vault, mode="rw", embed_config=self.no_embed, default_actor="tester")
            server.index.sync(embed_missing=False)
            (self.vault / ".index" / TELEMETRY_SENTINEL).write_text("1\n", encoding="utf-8")

            r1 = self._call(server, "mem_context", {"query": "Orchid", "orient": True}, req_id=1)
            self.assertFalse(r1["result"]["isError"])

            r2 = self._call(server, "mem_context", {"ids": ["projects/orchid", "projects/missing"]}, req_id=2)
            self.assertFalse(r2["result"]["isError"])

            r3 = self._call(
                server,
                "mem_capture",
                {
                    "text": "Orchid release schedule checked in chat.",
                    "domain": "projects",
                    "kind": "fact",
                    "source_chat": "example-session",
                },
                req_id=3,
            )
            self.assertFalse(r3["result"]["isError"])

            # Duplicate capture
            r4 = self._call(
                server,
                "mem_capture",
                {"text": "Orchid release schedule checked in chat.", "domain": "projects", "kind": "fact"},
                req_id=4,
            )
            self.assertFalse(r4["result"]["isError"])

            # Malformed call error
            r5 = self._call(server, "mem_context", {"orient": "yes", "ids": 123}, req_id=5)
            self.assertTrue(r5["result"]["isError"])

            log_path = self.vault / ".index" / TELEMETRY_FILENAME
            self.assertTrue(log_path.exists())
            rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 5)

            self.assertEqual(rows[0]["tool"], "mem_context")
            self.assertTrue(rows[0]["ok"])
            self.assertEqual(rows[0]["query"], "Orchid")
            self.assertTrue(rows[0]["orient"])
            self.assertEqual(rows[0]["hit_count"], 1)
            self.assertEqual(rows[0]["hit_ids"], ["projects/orchid"])
            self.assertGreaterEqual(rows[0]["elapsed_ms"], 0.0)
            self.assertGreater(rows[0]["response_bytes"], 20)

            self.assertEqual(rows[1]["ids"], ["projects/orchid", "projects/missing"])
            self.assertEqual(rows[1]["item_count"], 2)
            self.assertEqual(rows[1]["item_errors"], ["projects/missing"])

            self.assertEqual(rows[2]["tool"], "mem_capture")
            self.assertTrue(rows[2]["ok"])
            self.assertFalse(rows[2]["deduped"])
            self.assertEqual(rows[2]["source_chat"], "example-session")
            self.assertIn("release schedule", rows[2]["text_preview"])
            self.assertTrue(rows[2]["indexed_immediately"])

            self.assertTrue(rows[3]["deduped"])

            self.assertFalse(rows[4]["ok"])
            self.assertIn("ValueError", rows[4]["error"])

    def test_env_opt_in_does_not_create_index_in_ro_mode(self) -> None:
        index_dir = self.vault / ".index"
        if index_dir.exists():
            for child in index_dir.iterdir():
                child.unlink()
            index_dir.rmdir()
        with mock.patch.dict(os.environ, {TELEMETRY_ENV_VAR: "1"}, clear=False):
            self.assertFalse(index_dir.exists())
            ro_server = EngramMCPServer(self.vault, mode="ro", embed_config=self.no_embed)
            resp = self._call(ro_server, "mem_context", {"orient": True})
            self.assertFalse(resp["result"]["isError"])
            self.assertFalse(index_dir.exists())

    def test_symlink_sentinel_and_symlink_log_rejected(self) -> None:
        server = EngramMCPServer(self.vault, mode="rw", embed_config=self.no_embed)
        server.index.sync(embed_missing=False)
        outside = Path(self.tmp.name) / "outside.txt"
        outside.write_text("secret", encoding="utf-8")

        # Symlink sentinel must NOT enable telemetry
        (self.vault / ".index" / TELEMETRY_SENTINEL).symlink_to(outside)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(TELEMETRY_ENV_VAR, None)
            resp = self._call(server, "mem_context", {"query": "Orchid"})
            self.assertFalse(resp["result"]["isError"])
            self.assertFalse((self.vault / ".index" / TELEMETRY_FILENAME).exists())

        # Replace sentinel with real file, make telemetry.jsonl a symlink -> must not write outside
        (self.vault / ".index" / TELEMETRY_SENTINEL).unlink()
        (self.vault / ".index" / TELEMETRY_SENTINEL).write_text("1\n", encoding="utf-8")
        (self.vault / ".index" / TELEMETRY_FILENAME).symlink_to(outside)
        resp = self._call(server, "mem_context", {"query": "Orchid"})
        self.assertFalse(resp["result"]["isError"])
        self.assertEqual(outside.read_text(encoding="utf-8"), "secret")

    def test_readonly_index_dir_does_not_break_mcp_call(self) -> None:
        server = EngramMCPServer(self.vault, mode="rw", embed_config=self.no_embed)
        server.index.sync(embed_missing=False)
        index_dir = self.vault / ".index"
        (index_dir / TELEMETRY_SENTINEL).write_text("1\n", encoding="utf-8")
        ro_server = EngramMCPServer(self.vault, mode="ro", embed_config=self.no_embed)
        os.chmod(index_dir, stat.S_IRUSR | stat.S_IXUSR)
        try:
            resp = self._call(ro_server, "mem_context", {"query": "Orchid"})
            self.assertFalse(resp["result"]["isError"])
        finally:
            os.chmod(index_dir, stat.S_IRWXU)

    def test_rotation_at_size_cap(self) -> None:
        server = EngramMCPServer(self.vault, mode="rw", embed_config=self.no_embed)
        server.index.sync(embed_missing=False)
        index_dir = self.vault / ".index"
        (index_dir / TELEMETRY_SENTINEL).write_text("1\n", encoding="utf-8")

        for idx in range(4):
            wrote = append_telemetry_if_enabled(
                self.vault,
                mode="rw",
                default_actor="tester",
                tool_name="mem_context",
                tool_args={"query": f"q-{idx}"},
                out={"truncated": False, "hits": []},
                reply={"jsonrpc": "2.0", "id": idx, "result": {"content": [{"type": "text", "text": "{}"}]}},
                elapsed_ms=1.5,
                ok=True,
                max_bytes=200,
            )
            self.assertTrue(wrote)

        self.assertTrue((index_dir / TELEMETRY_PREV_FILENAME).exists())
        self.assertTrue((index_dir / TELEMETRY_FILENAME).exists())
        cur_rows = [json.loads(l) for l in (index_dir / TELEMETRY_FILENAME).read_text(encoding="utf-8").splitlines()]
        self.assertGreaterEqual(len(cur_rows), 1)
        self.assertEqual(cur_rows[-1]["query"], "q-3")

    def test_fifo_at_telemetry_path_does_not_block(self) -> None:
        server = EngramMCPServer(self.vault, mode="rw", embed_config=self.no_embed)
        server.index.sync(embed_missing=False)
        index_dir = self.vault / ".index"
        (index_dir / TELEMETRY_SENTINEL).write_text("1\n", encoding="utf-8")
        os.mkfifo(index_dir / TELEMETRY_FILENAME)
        wrote = append_telemetry_if_enabled(
            self.vault,
            mode="rw",
            default_actor="tester",
            tool_name="mem_context",
            tool_args={"query": "fifo"},
            out={"truncated": False, "hits": []},
            reply={"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "{}"}]}},
            elapsed_ms=1.0,
            ok=True,
        )
        self.assertFalse(wrote)


    def test_stage_timings_are_request_local_and_cache_source_is_honest(self):
        from array import array
        from engram.embeddings import GeminiEmbedder
        server = EngramMCPServer(self.vault, embed_config=EmbedConfig(dim=2))
        server.index.sync()
        index = self.vault / ".index"
        (index / TELEMETRY_SENTINEL).write_text("1")
        with mock.patch.object(GeminiEmbedder, "embed", return_value=array("f", [1, 0])) as embed:
            for _ in range(2):
                self._call(server, "mem_context", {"query": "deployment"})
            ro = EngramMCPServer(self.vault, mode="ro", embed_config=EmbedConfig(dim=2))
            self._call(ro, "mem_context", {"query": "deployment"})
            self._call(ro, "mem_context", {"ids": ["projects/orchid"], "view": "summary"})
            self._call(ro, "mem_context", {"query": "projects/orchid"})
            embed.assert_called_once()
        rows = [json.loads(line) for line in (index / TELEMETRY_FILENAME).read_text().splitlines()]
        self.assertTrue(all(row["ok"] for row in rows))
        self.assertEqual([r["stages"].get("query_cache") for r in rows], ["miss", "memory", "disk", None, "bypass"])
        self.assertGreaterEqual(rows[0]["stages"]["vector_ms"], rows[0]["stages"]["embed_ms"])
        self.assertNotIn("embed_ms", rows[1]["stages"])
        self.assertNotIn("recall_ms", rows[-2]["stages"])
        self.assertEqual(rows[-2]["view"], "summary")


if __name__ == "__main__":
    unittest.main()
