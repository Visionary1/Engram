from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from .digest import build_digest
from .embeddings import EmbeddingError, GeminiEmbedder
from .index import EngramIndex
from .lint import lint_vault
from .mcp_server import EngramMCPServer
from .types import EmbedConfig, Mode
from .vault import init_vault, write_capture, write_map


def _embed_config_from_args(args: argparse.Namespace) -> EmbedConfig:
    return EmbedConfig(
        model=args.embed_model,
        dim=args.embed_dim,
        api_key_file=args.api_key_file,
        enabled=not args.no_embed,
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="engram", description="Engram local Markdown+SQLite memory engine")
    p.add_argument("--vault", required=True, help="Path to vault directory")
    p.add_argument("--mode", choices=["ro", "capture", "rw"], default="rw")
    p.add_argument("--embed-model", default="gemini-embedding-2")
    p.add_argument("--embed-dim", type=int, default=768)
    p.add_argument("--api-key-file", default=None, help="Path to file containing GEMINI_API_KEY")
    p.add_argument("--no-embed", action="store_true", help="Disable semantic embeddings (lexical + graph only)")
    p.add_argument("--actor", default="agent", help="Default actor name for captures")

    sub = p.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize a vault")
    p_init.add_argument("--domains", nargs="*", default=["life", "thinking", "projects", "planning"])
    p_init.add_argument("--no-git", action="store_true")

    p_orient = sub.add_parser("orient", help="Load HORIZON.md, domain summary, and optional MAP.md")
    p_orient.add_argument("--domain", default=None)
    p_orient.add_argument("--include-map", action="store_true")

    p_digest = sub.add_parser("digest", help="Print a bounded, read-only vault summary")
    p_digest.add_argument("--max-lines", type=int, default=20)
    p_digest.add_argument("--max-bytes", type=int, default=1200)
    p_digest.add_argument("--title", default="Engram digest")

    p_recall = sub.add_parser("recall", help="Search vault")
    p_recall.add_argument("query")
    p_recall.add_argument("--domain", default=None)
    p_recall.add_argument("--kind", default=None)
    p_recall.add_argument("--include-history", action="store_true")
    p_recall.add_argument("--hops", type=int, default=0)
    p_recall.add_argument("--limit", type=int, default=8)

    p_read = sub.add_parser("read", help="Read a node/model/capture by ID")
    p_read.add_argument("id")
    p_read.add_argument("--include-history", action="store_true")

    p_cap = sub.add_parser("capture", help="Append an atomic capture to inbox")
    p_cap.add_argument("text")
    p_cap.add_argument("--kind", default="fact")
    p_cap.add_argument("--domain", default=None)
    p_cap.add_argument("--entities", nargs="*", default=[])
    p_cap.add_argument("--review-by", default=None)
    p_cap.add_argument("--source-chat", help="Short label identifying the originating conversation")
    p_cap.add_argument("--stakes", default="normal")
    p_cap.add_argument("--force", action="store_true")

    sub.add_parser("build-map", help="Regenerate MAP.md from active docs")

    p_re = sub.add_parser("reindex", help="Sync or rebuild disposable SQLite index")
    p_re.add_argument("--rebuild", action="store_true")

    p_lint = sub.add_parser("lint", help="Validate vault structure, frontmatter, links, and caps")
    p_lint.add_argument("--today", default=None)

    p_ce = sub.add_parser("check-embed", help="Live-test Gemini embedding API and list available embedding models")
    p_ce.add_argument("--sample", default="문서 검토 일정과 변경 이력")

    sub.add_parser("mcp", help="Run stdio JSON-RPC 2.0 MCP server")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    vault_path = Path(args.vault).expanduser().absolute()
    embed_cfg = _embed_config_from_args(args)
    mode: Mode = args.mode

    if args.cmd in {"init", "build-map", "reindex"} and mode != "rw":
        parser.error(f"{args.cmd} requires --mode rw")
    if args.cmd == "check-embed" and args.no_embed:
        parser.error("check-embed requires embeddings to be enabled")

    if args.cmd == "digest":
        if args.max_lines < 0 or args.max_bytes < 0:
            parser.error("digest limits must be non-negative")
        server = EngramMCPServer(vault_path, mode="ro")
        result = build_digest(server.orient({}), max_lines=args.max_lines, max_bytes=args.max_bytes, title=args.title)
        sys.stdout.buffer.write(result.encode("utf-8"))
        return 0

    if args.cmd == "init":
        init_vault(vault_path, args.domains, init_git=not args.no_git)
        print(json.dumps({"status": "initialized", "vault": str(vault_path)}, ensure_ascii=False))
        return 0

    if args.cmd == "build-map":
        write_map(vault_path)
        print(json.dumps({"status": "updated", "path": str(vault_path / "MAP.md")}, ensure_ascii=False))
        return 0

    if args.cmd == "reindex":
        idx = EngramIndex(vault_path, embed_cfg)
        info = idx.sync(force_rebuild=args.rebuild, embed_missing=True)
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 1 if info["embed_error"] or info["scan_errors"] else 0

    if args.cmd == "lint":
        issues = lint_vault(vault_path, today=args.today)
        errors = [i for i in issues if i.severity == "error"]
        warnings = [i for i in issues if i.severity == "warning"]
        print(
            json.dumps(
                {
                    "ok": len(errors) == 0,
                    "error_count": len(errors),
                    "warning_count": len(warnings),
                    "issues": [asdict(i) for i in issues],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0 if not errors else 1

    if args.cmd == "check-embed":
        emb = GeminiEmbedder(embed_cfg)
        out: dict[str, object] = {
            "model": embed_cfg.model,
            "dim": embed_cfg.dim,
            "key_present": False,
        }
        try:
            out["key_present"] = emb.api_key() is not None
        except EmbeddingError as exc:
            out.update(embed_ok=False, embed_error=exc.reason)
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 1
        try:
            out["available_embedding_models"] = emb.list_embedding_models()
        except EmbeddingError as exc:
            out["list_models_error"] = exc.reason
        try:
            vec = emb.embed(args.sample)
            out["embed_ok"] = True
            out["vector_len"] = len(vec)
        except EmbeddingError as exc:
            out["embed_ok"] = False
            out["embed_error"] = exc.reason
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if out.get("embed_ok") else 1

    if args.cmd == "mcp":
        server = EngramMCPServer(vault_path, mode=mode, embed_config=embed_cfg, default_actor=args.actor)
        server.serve_stdio()
        return 0

    server = EngramMCPServer(vault_path, mode=mode, embed_config=embed_cfg, default_actor=args.actor)
    if args.cmd == "orient":
        res = server.orient({"domain": args.domain, "include_map": args.include_map})
    elif args.cmd == "recall":
        res = server.recall(
            {
                "query": args.query,
                "domain": args.domain,
                "kind": args.kind,
                "include_history": args.include_history,
                "hops": args.hops,
                "limit": args.limit,
            },
        )
    elif args.cmd == "read":
        res = server.read({"id": args.id, "include_history": args.include_history})
    elif args.cmd == "capture":
        res = server.capture(
            {
                "text": args.text,
                "kind": args.kind,
                "domain": args.domain,
                "entities": args.entities,
                "review_by": args.review_by,
                "stakes": args.stakes,
                "actor": args.actor,
                "force": args.force,
                **({"source_chat": args.source_chat} if args.source_chat is not None else {}),
            },
        )
    else:
        parser.error(f"Unhandled command: {args.cmd}")
        return 2

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
