from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .index import EngramIndex
from .types import MODE_CAPABILITIES, EmbedConfig, Mode
from .vault import (
    safe_read_text,
    scan_captures_with_errors,
    scan_docs_with_errors,
    vault_generation_lock,
    validate_capture_input,
    validate_vault_path,
    write_capture,
)

SERVER_NAME = "engram"
SERVER_VERSION = "0.1.0"


def _boolean_arg(args: dict[str, Any], key: str) -> bool:
    value = args.get(key, False)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


def _tool_definitions(mode: Mode) -> list[dict[str, Any]]:
    spec = MODE_CAPABILITIES[mode]
    defs: dict[str, dict[str, Any]] = {
        "mem_orient": {
            "name": "mem_orient",
            "description": (
                "Load HORIZON.md (core profile, active focus, due items), mental models list, and compact domain counts. "
                "Full MAP.md is omitted by default to save context; pass domain='<name>' or include_map=true to read MAP entries. "
                "Call at session start or topic shift."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "domain": {
                        "type": "string",
                        "description": "Optional domain section filter (e.g. projects, thinking, life, work, decisions). Automatically includes that domain's MAP entries.",
                    },
                    "include_map": {
                        "type": "boolean",
                        "description": "Include full MAP.md text (default false; automatically true when domain is specified).",
                    },
                },
                "additionalProperties": False,
            },
        },
        "mem_recall": {
            "name": "mem_recall",
            "description": (
                "Hybrid search across active nodes, mental models, and pending real-time captures "
                "(exact ID/title/alias match + spacing-agnostic Korean/English FTS5 + bilingual alias expansion + Gemini semantic vectors). "
                "Defaults to hops=0 for high precision; pass hops=1 or 2 for relational wikilink exploration. "
                "Excludes archived and superseded history by default."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query in Korean or English."},
                    "domain": {"type": "string", "description": "Optional domain filter."},
                    "kind": {
                        "type": "string",
                        "enum": ["entity", "preference", "decision", "thread", "reference", "model", "fact", "thought"],
                    },
                    "include_history": {
                        "type": "boolean",
                        "description": "Include archived docs and superseded History sections (default false).",
                    },
                    "hops": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 2,
                        "description": "Optional wikilink graph expansion hops (default 0; use 1-2 for relational exploration).",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 30,
                        "description": "Max results (default 8).",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
        "mem_read": {
            "name": "mem_read",
            "description": (
                "Read an active canonical node, mental model, or pending capture by its exact ID from MAP.md or mem_recall. "
                "Archived documents and ## History sections require include_history=true."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "Document ID (e.g. projects/api-redesign, models/decision-framework) or capture_id."},
                    "include_history": {
                        "type": "boolean",
                        "description": "Include archived documents and ## History / ## Superseded sections (default false).",
                    },
                },
                "required": ["id"],
                "additionalProperties": False,
            },
        },
    }

    if spec.allow_capture:
        allowed_kinds = (
            ["fact", "decision", "preference", "thought", "thread"]
            if spec.allow_decision_capture
            else ["fact", "preference", "thought", "thread"]
        )
        props: dict[str, Any] = {
            "text": {
                "type": "string",
                "description": "Atomic observation, fact, preference, thought, decision, or open thread (1-5 concise sentences).",
            },
            "kind": {"type": "string", "enum": allowed_kinds},
            "domain": {"type": "string", "description": "Optional domain hint (e.g. life, thinking, projects, planning)."},
            "entities": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional related entity names, tickers, or node IDs.",
            },
            "review_by": {
                "type": "string",
                "description": "Optional review date YYYY-MM-DD (recommended for threads and decisions).",
            },
            "actor": {
                "type": "string",
                "description": "Optional agent name recording this capture (e.g. researcher, writer, planner).",
            },
            "force": {
                "type": "boolean",
                "description": "Set true to bypass duplicate suppression when intentionally recording a fresh update or re-confirmation.",
            },
        }
        if spec.allow_high_stakes:
            props["stakes"] = {
                "type": "string",
                "enum": ["normal", "high"],
                "description": "Set 'high' for major decisions or charter changes that require user confirmation before canonical overwrite.",
            }
        defs["mem_capture"] = {
            "name": "mem_capture",
            "description": (
                "Fast O(1) append-only capture into captures/inbox/. Immediately searchable by all vault agents "
                "and consolidated into canonical nodes/models during Dreaming."
            ),
            "inputSchema": {
                "type": "object",
                "properties": props,
                "required": ["text"],
                "additionalProperties": False,
            },
        }

    return [defs[name] for name in spec.tools]


_MAP_ENTRY_RE = re.compile(r"^- `([^`]+)` \[([^\]]+)\](?: \(review_by: (\d{4}-\d{2}-\d{2})\))?: (.*)$")


def _summarize_map(map_text: str, *, today: str | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    today_str = today or dt.date.today().isoformat()
    current_section: str | None = None
    models: list[dict[str, Any]] = []
    domain_stats: dict[str, dict[str, int]] = {}

    for line in map_text.splitlines():
        if line.startswith("## "):
            current_section = line[3:].strip()
            continue
        if not current_section or not line.startswith("- `"):
            continue
        match = _MAP_ENTRY_RE.match(line)
        if not match:
            continue
        item_id, _kind, review_by, summary = match.groups()
        if current_section.lower() == "models":
            models.append({"id": item_id, "summary": summary})
        else:
            bucket = domain_stats.setdefault(current_section, {"active_docs": 0, "overdue_reviews": 0})
            bucket["active_docs"] += 1
            if review_by and review_by < today_str:
                bucket["overdue_reviews"] += 1

    domains = [
        {"domain": name, "active_docs": stats["active_docs"], "overdue_reviews": stats["overdue_reviews"]}
        for name, stats in sorted(domain_stats.items())
    ]
    total_active = len(models) + sum(d["active_docs"] for d in domains)
    return models, domains, total_active


def _filter_map_domain(map_text: str, domain: str) -> str:
    target = f"## {domain.strip().lower()}"
    lines = map_text.splitlines()
    out: list[str] = []
    keep = False
    for line in lines:
        if line.startswith("## "):
            header = line.strip().lower()
            keep = header in {"## models", target}
        if keep or line.startswith("# "):
            out.append(line)
    return "\n".join(out).strip()


class EngramMCPServer:
    def __init__(
        self,
        vault_path: Path,
        *,
        mode: Mode = "rw",
        embed_config: EmbedConfig | None = None,
        default_actor: str = "agent",
    ) -> None:
        self.vault_path = vault_path
        self.mode = mode
        self.spec = MODE_CAPABILITIES[mode]
        self.default_actor = default_actor
        self.index = EngramIndex(vault_path, embed_config, read_only=(mode == "ro"))

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name not in self.spec.tools:
            raise PermissionError(f"Tool '{name}' is not enabled in mode '{self.mode}'")
        validate_vault_path(self.vault_path, self.vault_path)

        if name == "mem_orient":
            with vault_generation_lock(self.vault_path):
                horizon_path = self.vault_path / "HORIZON.md"
                map_path = self.vault_path / "MAP.md"
                try:
                    horizon = safe_read_text(self.vault_path, horizon_path)
                except FileNotFoundError:
                    horizon = ""
                try:
                    map_text = safe_read_text(self.vault_path, map_path)
                except FileNotFoundError:
                    map_text = ""
                raw_domain = args.get("domain")
                domain = str(raw_domain).strip() or None if raw_domain is not None else None
                include_map = _boolean_arg(args, "include_map") or bool(domain)
                models, domains, total_active = _summarize_map(map_text)
                map_bytes = len(map_text.encode("utf-8"))
                returned_map = ""
                if include_map:
                    returned_map = _filter_map_domain(map_text, str(domain)) if domain else map_text
                pending, scan_errors = scan_captures_with_errors(self.vault_path)
                out: dict[str, Any] = {
                    "vault": self.vault_path.name,
                    "mode": self.mode,
                    "pending_count": len(pending),
                    "total_active_docs": total_active,
                    "models": models,
                    "domains": domains,
                    "map_included": include_map,
                    "map_bytes": map_bytes,
                    "scan_errors": [asdict(e) for e in scan_errors],
                    "horizon": horizon,
                    "map": returned_map,
                }
                if not include_map:
                    out["map_hint"] = "Pass domain='<name>' or include_map=true to load MAP.md entries."
                return out

        if name == "mem_recall":
            query = str(args.get("query") or "").strip()
            if not query:
                raise ValueError("query must not be empty")
            res = self.index.recall(
                query,
                domain=args.get("domain"),
                kind=args.get("kind"),
                include_history=_boolean_arg(args, "include_history"),
                hops=int(args.get("hops", 0)),
                limit=int(args.get("limit", 8)),
            )
            return {
                "query": res.query,
                "search_mode": res.search_mode,
                "embed_model": res.embed_model,
                "embed_error": res.embed_error,
                "total_docs": res.total_docs,
                "pending_captures": res.pending_captures,
                "hits": [asdict(h) for h in res.hits],
                "scan_errors": [asdict(e) for e in res.scan_errors],
            }

        if name == "mem_read":
            with vault_generation_lock(self.vault_path):
                target_id = str(args.get("id") or "").strip().removesuffix(".md")
                include_history = _boolean_arg(args, "include_history")
                if not target_id:
                    raise ValueError("id must not be empty")
                docs, doc_errors = scan_docs_with_errors(self.vault_path)
                for doc in docs:
                    if doc.id == target_id:
                        if doc.status == "archived" and not include_history:
                            raise ValueError(
                                f"Document '{target_id}' is archived; pass include_history=true to read archived history"
                            )
                        body = doc.active_body
                        if include_history and doc.history_body:
                            body = f"{body}\n\n{doc.history_body}".strip()
                        return {
                            "source_type": "doc",
                            "id": doc.id,
                            "rel_path": doc.rel_path,
                            "title": doc.title,
                            "aliases": list(doc.aliases),
                            "no_embed": doc.no_embed,
                            "kind": doc.kind,
                            "domain": doc.domain,
                            "summary": doc.summary,
                            "status": doc.status,
                            "updated": doc.updated,
                            "review_by": doc.review_by,
                            "superseded_by": doc.superseded_by,
                            "source_ref": doc.source_ref,
                            "links": list(doc.links),
                            "has_history": bool(doc.history_body),
                            "body": body,
                            "scan_errors": [asdict(e) for e in doc_errors],
                        }
                captures, cap_errors = scan_captures_with_errors(self.vault_path)
                for cap in captures:
                    if cap.capture_id == target_id:
                        return {"source_type": "capture", **asdict(cap),
                                "scan_errors": [asdict(e) for e in (*doc_errors, *cap_errors)]}
                if doc_errors or cap_errors:
                    errors = [asdict(e) for e in (*doc_errors, *cap_errors)]
                    raise OSError(f"Scan incomplete for '{target_id}': {json.dumps(errors, ensure_ascii=False)}")
                raise FileNotFoundError(f"Memory item not found: {target_id}")

        if name == "mem_capture":
            text = str(args.get("text") or "")
            actor = str(args.get("actor") or self.default_actor)
            kind = args.get("kind") or "fact"
            domain = args.get("domain")
            entities = args.get("entities")
            review_by = args.get("review_by")
            stakes = args.get("stakes") or "normal"
            force = _boolean_arg(args, "force")

            validated = validate_capture_input(
                mode=self.mode,
                text=text,
                actor=actor,
                kind=kind,
                domain=domain,
                entities=entities,
                review_by=review_by,
                stakes=stakes,
            )

            dup: dict[str, object] | None = None
            rec = None
            with vault_generation_lock(self.vault_path), self.index.capture_lock():
                if not force:
                    dup = self.index.check_capture_duplicate(
                        validated["cleaned_text"],
                        origin_tier=validated["spec"].origin_tier,
                        kind=kind,
                        stakes=validated["effective_stakes"],
                        domain=validated["clean_domain"],
                        review_by=review_by,
                        entities=validated["clean_entities"],
                    )
                if dup is None:
                    rec = write_capture(
                        self.vault_path,
                        mode=self.mode,
                        text=text,
                        actor=actor,
                        kind=kind,
                        domain=domain,
                        entities=entities,
                        review_by=review_by,
                        stakes=stakes,
                    )

            if dup is not None:
                related = self.index.find_related_docs(
                    validated["cleaned_text"],
                    content_hash=validated["content_hash"],
                    limit=3,
                )
                matched_doc = dup.get("matched_doc")
                if isinstance(matched_doc, dict) and not any(
                    r.get("id") == matched_doc.get("id") for r in related
                ):
                    related = [matched_doc, *related[:2]]
                return {
                    "deduped": True,
                    "reason": dup["reason"],
                    "matched_source": dup["matched_source"],
                    "matched_id": dup["matched_id"],
                    "cosine": dup["cosine"],
                    "capture_id": None,
                    "rel_path": None,
                    "origin_tier": validated["spec"].origin_tier,
                    "kind": kind,
                    "stakes": validated["effective_stakes"],
                    "indexed_immediately": False,
                    "embed_error": None,
                    "index_error": None,
                    "scan_errors": dup.get("scan_errors", []),
                    "related_candidates": related,
                }

            assert rec is not None
            indexed_immediately = False
            scan_errors: list[dict[str, str]] = []
            embed_error: str | None = None
            index_error: str | None = None
            related: list[dict[str, object]] = []
            try:
                sync_info = self.index.sync()
                embed_error = sync_info["embed_error"]
                scan_errors = sync_info["scan_errors"]
                if scan_errors:
                    index_error = "Incomplete vault scan; index update deferred"
                else:
                    indexed_immediately = True
                    related = self.index.find_related_docs(rec.text, content_hash=rec.content_hash, limit=3)
            except (sqlite3.Error, OSError) as exc:
                index_error = f"{type(exc).__name__}: {exc}"

            return {
                "deduped": False,
                "capture_id": rec.capture_id,
                "rel_path": rec.rel_path,
                "origin_tier": rec.origin_tier,
                "kind": rec.kind,
                "stakes": rec.stakes,
                "indexed_immediately": indexed_immediately,
                "embed_error": embed_error,
                "index_error": index_error,
                "scan_errors": scan_errors,
                "related_candidates": related,
            }

        raise ValueError(f"Unknown tool: {name}")

    def handle_message(self, msg: object) -> dict[str, Any] | None:
        if not isinstance(msg, dict) or not isinstance(msg.get("method"), str):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
        method = msg["method"]
        if "id" not in msg:
            return None
        req_id = msg["id"]
        params = msg.get("params", {})
        if not isinstance(params, dict):
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "Expected object params"}}

        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or "2024-11-05")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": client_proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": _tool_definitions(self.mode)},
            }

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments", {})
            if not isinstance(tool_args, dict):
                return {"jsonrpc": "2.0", "id": req_id,
                        "error": {"code": -32602, "message": "Expected object arguments"}}
            try:
                out = self.call_tool(tool_name, tool_args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": json.dumps(out, ensure_ascii=False, indent=2)}
                        ],
                        "isError": False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {"error": f"{type(exc).__name__}: {exc}"},
                                    ensure_ascii=False,
                                ),
                            }
                        ],
                        "isError": True,
                    },
                }

        if req_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve_stdio(self) -> None:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
                sys.stdout.write(json.dumps(resp, ensure_ascii=True) + "\n")
                sys.stdout.flush()
                continue
            resp = self.handle_message(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=True) + "\n")
                sys.stdout.flush()
