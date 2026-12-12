from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import sys
import time
from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ._timing import cache_source, measurements, phase
from .context import CONTEXT_TOOL, DEFAULT_MAX_BYTES, build_context, compact_json, normalize_item_id, tool_reply
from .index import _ranking_time, TOKEN_RE, EngramIndex, _passage_stem, _connect_ro, _manifest
from .telemetry import append_telemetry_if_enabled
from .types import RecallResult, MODE_CAPABILITIES, TraceRecord, DocRecord, EmbedConfig, Mode, RecallHit, ScanError
from .vault import (
    VaultBoundaryError,
    _file_stamp,
    _scan_paths,
    is_valid_source_trace_id,
    load_index_file,
    safe_read_text,
    safe_read_text_with_stat,
    scan_traces_with_errors,
    vault_generation_lock,
    validate_capture_input,
    validate_vault_path,
    _publish_validated_trace,
)

SERVER_NAME = "engram"
SERVER_VERSION = "0.1.0"


def _record_dict(record: TraceRecord | RecallHit) -> dict[str, Any]:
    data = asdict(record)
    for optional in ("source_chat", "occurred_on", "superseded_by", "actor", "origin_tier", "stakes"):
        if data.get(optional) is None:
            data.pop(optional, None)
    return data


def _boolean_arg(args: dict[str, Any], key: str) -> bool:
    value = args.get(key, False)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


def _tool_definitions(mode: Mode) -> list[dict[str, Any]]:
    spec = MODE_CAPABILITIES[mode]
    defs: dict[str, dict[str, Any]] = {
        "mem_context": CONTEXT_TOOL,
    }

    if spec.allow_capture:
        props: dict[str, Any] = {
            "text": {
                "type": "string",
                "description": "Atomic observation, fact, preference, thought, decision, or open thread (1-5 concise sentences).",
            },
            "kind": {"type": "string", "enum": spec.capture_kinds},
            "domain": {"type": "string", "description": "Optional domain hint (e.g. life, thinking, projects, planning)."},
            "entities": {
                "type": "array",
                "items": {"type": "string"},
                "description": "For updates, include the exact ID of a known related memory. Other entity names and tickers are optional. Links do not imply approval.",
            },
            "review_by": {
                "type": "string",
                "description": "Optional review date YYYY-MM-DD (recommended for threads and decisions).",
            },
            "source_chat": {
                "type": "string", "minLength": 1, "maxLength": 200,
                "description": "Optional single-line label identifying the originating conversation.",
            },
            "actor": {
                "type": "string",
                "description": "Optional agent name recording this trace (e.g. researcher, writer, planner).",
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
                "Before replying, capture new durable corrections and confirmed changes within your permissions. "
                "Skip one-offs and unchanged facts. Append a fresh trace to traces/fresh/. Immediately searchable by all vault agents "
                "and consolidated during Dreaming. Put event dates in text, never pass occurred_on. "
                "review_by is a review date. Allowed fields: " + ", ".join(sorted(props)) + "."
            ),
            "inputSchema": {
                "type": "object",
                "properties": props,
                "required": ["text"],
                "additionalProperties": False,
            },
        }

    return [defs[name] for name in spec.tools]


_ATLAS_ENTRY_RE = re.compile(r"^- `(.+?)` \[([^\]]+)\](?: \(review_by: (\d{4}-\d{2}-\d{2})\))?: (.*)$")


def _atlas_sections(atlas_text: str):
    """Yield the original lines, keeping the leading Lenses section distinct from a domain named lenses."""
    lines = []
    heading = ""
    is_lenses = False
    for line in atlas_text.splitlines():
        if line.startswith("## "):
            yield heading, is_lenses, lines
            is_lenses = not heading and line.strip().lower() == "## lenses"
            heading = line
            lines = []
        else:
            lines.append(line)
    yield heading, is_lenses, lines


def _atlas_metadata(atlas_text: str):
    """ATLAS omits timestamps. Use its published entry order on a cold vault."""
    for heading, is_lenses, lines in _atlas_sections(atlas_text):
        if heading:
            for line in lines:
                if match := _ATLAS_ENTRY_RE.match(line):
                    item_id, kind, review_by, summary = match.groups()
                    domain = item_id.partition("/")[0]
                    yield item_id, "lens" if is_lenses else "memory", domain, kind, summary, review_by


def _summarize_metadata(rows: Iterable) -> dict[str, Any]:
    today = dt.date.today().isoformat()
    lenses = []
    workflows = []
    domains: dict[str, dict[str, Any]] = {}
    total = 0
    for item_id, scope, domain, kind, summary, review_by in rows:
        total += 1
        if kind == "workflow" and len(workflows) < 10:
            workflows.append({"id": item_id, "summary": summary})
        if scope == "lens":
            lenses.append({"id": item_id, "summary": summary})
            continue
        bucket = domains.setdefault(domain, {"domain": domain, "active_memories": 0, "overdue_reviews": 0, "recent": []})
        bucket["active_memories"] += 1
        if review_by and review_by < today:
            bucket["overdue_reviews"] += 1
        if len(bucket["recent"]) < 4:
            bucket["recent"].append(item_id)
    return {"lenses": sorted(lenses, key=lambda m: m["id"]), "workflows": workflows,
            "domains": [domains[name] for name in sorted(domains)], "total_active_memories": total}


def _filter_atlas_domain(atlas_text: str, domain: str) -> str:
    target = domain.strip().lower()
    out: list[str] = []
    for heading, is_lenses, lines in _atlas_sections(atlas_text):
        if not heading:
            out.extend(line for line in lines if line.startswith("# "))
            continue
        # A display title can lose information when Unicode letters change case.
        # The renderer writes the canonical domain in every entry ID.
        if lines and lines[0].startswith("- `") and "/" in lines[0]:
            section_domain = lines[0][3:].partition("/")[0]
        else:
            section_domain = heading[3:].strip()
        if is_lenses or section_domain.lower() == target:
            out.append(heading)
            out.extend(lines)
    return "\n".join(out).strip()


def _strong_local_match(query: str, terms: set[str], result: RecallResult) -> bool:
    if result.scan_errors or not result.hits:
        return False
    first = result.hits[0]
    if first.id == query:
        return True
    if len(terms) < 3 or len(terms) > 24:
        return False
    passage = " ".join((first.title, first.summary, first.snippet)).lower()
    tokens = TOKEN_RE.findall(passage)
    if first.source_type == "trace":
        if first.origin_tier != "direct" or first.stakes != "normal":
            return False
        if "direct_passage" in first.signals:
            stems = set(map(_passage_stem, terms))
            if len(stems) >= 3 and stems.issubset(map(_passage_stem, tokens)):
                return True
    matches = len(terms.intersection(tokens))
    return matches >= 3 and 2 * matches >= len(terms)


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

    def call_tool(self, name: str, args: dict[str, Any], *, request_id: Any = None) -> dict[str, Any]:
        if name not in self.spec.tools:
            raise PermissionError(f"Tool '{name}' is not enabled in mode '{self.mode}'")
        validate_vault_path(self.vault_path, self.vault_path)

        if name == "mem_context":
            return build_context(self, args, request_id=request_id)
        string_keys = {"text", "actor", "domain", "kind", "review_by", "stakes", "source_chat"}
        for key, value in args.items():
            if key in string_keys:
                if not isinstance(value, str):
                    raise ValueError(f"{key} must be a string")
            elif key == "entities":
                if not isinstance(value, list) or any(not isinstance(e, str) for e in value):
                    raise ValueError("entities must be an array of strings")
            elif key != "force":
                allowed = ", ".join(sorted(string_keys | {"entities", "force"}))
                hint = "" if self.spec.allow_high_stakes else " This mode records all traces with normal stakes."
                if key == "occurred_on":
                    hint += " Put the event date in text. review_by is only for a future review."
                raise ValueError(f"Unknown capture argument: {key}. Allowed: {allowed}.{hint}")
        return self.capture(args)

    def orient(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._orient(args, fresh_recent=False)

    def _orient(self, args: dict[str, Any], *, fresh_recent: bool) -> dict[str, Any]:
        validate_vault_path(self.vault_path, self.vault_path)
        with vault_generation_lock(self.vault_path):
            compass_path = self.vault_path / "COMPASS.md"
            atlas_path = self.vault_path / "ATLAS.md"
            try:
                compass = safe_read_text(self.vault_path, compass_path)
            except FileNotFoundError:
                compass = ""
            try:
                atlas_text, atlas_stat = safe_read_text_with_stat(self.vault_path, atlas_path)
            except FileNotFoundError:
                atlas_text, atlas_stat = "", None
            raw_domain = args.get("domain")
            domain = str(raw_domain).strip() or None if raw_domain is not None else None
            include_atlas = _boolean_arg(args, "include_atlas") or bool(domain)
            # Read metadata from the published generation without refreshing the index.
            try:
                with _connect_ro(self.index.vault_path, self.index.db_path) as conn:
                    if atlas_stat and self.index._indexed_atlas_stamp(conn) != _file_stamp(atlas_stat):
                        # build-atlas may publish an updated date without changing any ATLAS entry.
                        # Stat the manifest once and hydrate only changed files in a private overlay.
                        self.index._apply_readonly_changes(conn, documents_only=True)
                    rows = conn.execute(
                        "SELECT id, scope, domain, kind, COALESCE(NULLIF(summary, ''), title), review_by "
                        "FROM memories WHERE status = 'active' AND scope IN ('memory', 'lens') "
                        "ORDER BY updated DESC, id ASC"
                    )
                    metadata = _summarize_metadata(rows)
            except VaultBoundaryError:
                raise
            except (OSError, sqlite3.Error):
                metadata = _summarize_metadata(_atlas_metadata(atlas_text))
            atlas_bytes = len(atlas_text.encode("utf-8"))
            returned_atlas = ""
            if include_atlas:
                returned_atlas = _filter_atlas_domain(atlas_text, str(domain)) if domain else atlas_text
            fresh, scan_errors = scan_traces_with_errors(self.vault_path)
            by_id = {}
            for trace in fresh:
                if trace.trace_id in by_id:
                    scan_errors.append(ScanError(path=trace.rel_path, code="DUPLICATE_TRACE_ID",
                                                 detail="Multiple fresh records share an ID"))
                by_id[trace.trace_id] = trace
            fresh = list(by_id.values())
            out: dict[str, Any] = {
                "vault": self.vault_path.name,
                "mode": self.mode,
                "fresh_count": len(fresh),
                **metadata,
                "atlas_included": include_atlas,
                "atlas_bytes": atlas_bytes,
                "scan_errors": [asdict(e) for e in scan_errors],
                "compass": compass,
                "atlas": returned_atlas,
            }
            if fresh_recent:
                recent = sorted(fresh, key=lambda c: (_ranking_time(c.created_at), c.trace_id), reverse=True)[:15]
                out["fresh_recent"] = [
                    {"id": c.trace_id, "created_at": c.created_at[:10], "actor": c.actor,
                     "origin_tier": c.origin_tier, "stakes": c.stakes, "review_by": c.review_by,
                     "kind": c.kind, "domain": c.domain, "summary": " ".join(c.text.split())[:100],
                     **({"source_chat": c.source_chat} if c.source_chat is not None else {})}
                    for c in recent
                ]
            if not include_atlas:
                out["atlas_hint"] = "Pass domain='<name>' or include_atlas=true to load ATLAS.md entries."
            return out

    def recall(self, args: dict[str, Any], *, inline_bodies: bool = False) -> dict[str, Any]:
        validate_vault_path(self.vault_path, self.vault_path)
        query = str(args.get("query") or "").strip()
        if not query:
            raise ValueError("query must not be empty")
        options = dict(
            domain=args.get("domain"),
            kind=args.get("kind"),
            include_history=_boolean_arg(args, "include_history"),
            hops=int(args.get("hops", 0)),
            limit=int(args.get("limit", 8)),
            inline_bodies=inline_bodies,
        )
        strategy = args.get("search", "auto")
        terms = {t for t in TOKEN_RE.findall(query.lower()) if len(t) >= 2}
        probe = (strategy == "auto" and self.index.embedder is not None and not options["hops"]
                 and not options["include_history"] and (3 <= len(terms) <= 24 or "/" in query))
        with phase("recall"):
            res = self.index.recall(query, **options, lexical_only=probe or strategy == "lexical")
            if probe and not _strong_local_match(query, terms, res):
                res = self.index.recall(query, **options)
            elif probe or strategy == "lexical":
                cache_source("bypass")
        hits = [_record_dict(hit) for hit in res.hits]
        for hit, body in zip(hits, res.inline_bodies):
            hit["body"] = body
        return {
            **({"inline_search_terms": res.inline_search_terms} if inline_bodies else {}),
            "query": res.query,
            "search_mode": res.search_mode,
            "embed_model": res.embed_model,
            "embed_error": res.embed_error,
            "total_memories": res.total_memories,
            "fresh_traces": res.fresh_traces,
            "hits": hits,
            "scan_errors": [asdict(e) for e in res.scan_errors],
        }

    def read(self, args: dict[str, Any]) -> dict[str, Any]:
        validate_vault_path(self.vault_path, self.vault_path)
        with vault_generation_lock(self.vault_path):
            target_id = normalize_item_id(str(args.get("id") or ""))
            include_history = _boolean_arg(args, "include_history")
            if not target_id:
                raise ValueError("id must not be empty")
            try:
                with _connect_ro(self.vault_path, self.index.db_path) as conn:
                    manifest = _manifest(conn)
            except (OSError, sqlite3.Error):
                manifest = {}  # Cold or unusable cache: inspect each canonical file as before.

            def first_match(buckets: tuple[str, ...]) -> tuple[DocRecord | TraceRecord | None, list[ScanError]]:
                first = None
                errors = []
                for bucket in buckets:
                    fresh = bucket == "traces/fresh"
                    paths, blocked = _scan_paths(self.vault_path, self.vault_path / bucket,
                                                 ".json" if fresh else ".md", recursive=not fresh)
                    errors.extend(blocked)
                    for path, st in paths.items():
                        rel = path.relative_to(self.vault_path).as_posix()
                        stamp = _file_stamp(st)
                        known = manifest.get(rel)
                        if known and known[0] == stamp and (known[1] != target_id or first is not None):
                            continue
                        # A new or changed unrelated file may add a scan error, even after a match.
                        record, error = load_index_file(self.vault_path, rel, expected_stamp=stamp)
                        if error:
                            errors.append(error)
                        elif first is None and record is not None:
                            item_id = record.id if isinstance(record, DocRecord) else record.trace_id
                            if item_id == target_id:
                                first = record
                return first, errors

            memory, memory_errors = first_match(("memories", "lenses", "dormant"))
            if isinstance(memory, DocRecord):
                if memory.status == "dormant" and not include_history:
                    raise ValueError(
                        f"Document '{target_id}' is dormant; pass include_history=true to read dormant history"
                    )
                body = memory.active_body
                if include_history and memory.history_body:
                    body = f"{body}\n\n{memory.history_body}".strip()
                return {
                    "source_type": "memory",
                    "id": memory.id,
                    "rel_path": memory.rel_path,
                    "title": memory.title,
                    "aliases": list(memory.aliases),
                    "no_embed": memory.no_embed,
                    "kind": memory.kind,
                    "domain": memory.domain,
                    "summary": memory.summary,
                    "status": memory.status,
                    "updated": memory.updated,
                    "review_by": memory.review_by,
                    "superseded_by": memory.superseded_by,
                    "source_ref": memory.source_ref,
                    **({"occurred_on": memory.occurred_on} if memory.occurred_on else {}),
                    **({"source_trace_ids": list(memory.source_trace_ids)} if memory.source_trace_ids else {}),
                    **({"source_chat": memory.source_chat} if memory.source_chat is not None else {}),
                    "links": list(memory.links),
                    "has_history": bool(memory.history_body),
                    "body": body,
                    "scan_errors": [asdict(e) for e in memory_errors],
                }
            cap, cap_errors = first_match(("traces/fresh",))
            if cap is None and include_history and not cap_errors and is_valid_source_trace_id(target_id):
                settled, cap_errors = scan_traces_with_errors(self.vault_path, settled=True)
                if not cap_errors:
                    cap = next((r for r in reversed(settled) if r.trace_id == target_id), None)
            if isinstance(cap, TraceRecord):
                return {"source_type": "trace", **_record_dict(cap),
                        "scan_errors": [asdict(e) for e in (*memory_errors, *cap_errors)]}
            if memory_errors or cap_errors:
                errors = [asdict(e) for e in (*memory_errors, *cap_errors)]
                raise OSError(f"Scan incomplete for '{target_id}': {json.dumps(errors, ensure_ascii=False)}")
            raise FileNotFoundError(f"Memory item not found: {target_id}")

    def capture(self, args: dict[str, Any]) -> dict[str, Any]:
        validate_vault_path(self.vault_path, self.vault_path)
        text = str(args.get("text") or "")
        actor = str(args.get("actor") or self.default_actor)
        kind = args.get("kind", "fact")
        domain = args.get("domain")
        entities = args.get("entities")
        review_by = args.get("review_by")
        stakes = args.get("stakes", "normal")
        force = _boolean_arg(args, "force")

        origin = {"source_chat": args["source_chat"]} if "source_chat" in args else {}
        validated = validate_capture_input(
            mode=self.mode,
            text=text,
            actor=actor,
            kind=kind,
            domain=domain,
            entities=entities,
            review_by=review_by,
            stakes=stakes,
            **origin,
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
                    source_chat=validated["source_chat"],
                )
            if dup is None:
                rec = _publish_validated_trace(self.vault_path, validated, kind=kind, review_by=review_by)

        if dup is not None:
            related = self.index.find_related_memories(
                validated["cleaned_text"],
                content_hash=validated["content_hash"],
                limit=3,
            )
            matched_memory = dup.get("matched_memory")
            if isinstance(matched_memory, dict) and not any(
                r.get("id") == matched_memory.get("id") for r in related
            ):
                related = [matched_memory, *related[:2]]
            return {
                "deduped": True,
                "reason": dup["reason"],
                "matched_source": dup["matched_source"],
                "matched_id": dup["matched_id"],
                "cosine": dup["cosine"],
                "trace_id": None,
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
            sync_info = self.index.sync(embed_missing=False)
            embed_error = sync_info["embed_error"]
            scan_errors = sync_info["scan_errors"]
            if scan_errors:
                index_error = "Incomplete vault scan; index update deferred"
            else:
                indexed_immediately = True
                related = self.index.find_related_memories(rec.text, content_hash=rec.content_hash, limit=3)
        except (sqlite3.Error, OSError) as exc:
            index_error = f"{type(exc).__name__}: {exc}"

        return {
            "deduped": False,
            "trace_id": rec.trace_id,
            "rel_path": rec.rel_path,
            "origin_tier": rec.origin_tier,
            "kind": rec.kind,
            **({"source_chat": rec.source_chat} if rec.source_chat is not None else {}),
            "stakes": rec.stakes,
            "indexed_immediately": indexed_immediately,
            "embed_error": embed_error,
            "index_error": index_error,
            "scan_errors": scan_errors,
            "related_candidates": related,
        }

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
            t0 = time.perf_counter()
            out: dict[str, Any] | None = None
            error_type: str | None = None
            ok = False
            try:
                with measurements() as metrics:
                    out = self.call_tool(tool_name, tool_args, request_id=req_id)
                reply = tool_reply(req_id, out)
                ok = True
            except Exception as exc:
                error_type = type(exc).__name__
                err_msg = f"{error_type}: {exc}"
                if tool_name == "mem_context":
                    maximum = tool_args.get("max_bytes", DEFAULT_MAX_BYTES)
                    if type(maximum) is not int or not 2000 <= maximum <= 32000:
                        maximum = DEFAULT_MAX_BYTES
                    reply = tool_reply(req_id, {"error": err_msg[:512]}, error=True)
                    if len(compact_json(reply).encode()) + 1 > maximum:
                        reply = tool_reply(req_id, {"error": "Context request exceeds the response budget"}, error=True)
                        if len(compact_json(reply).encode()) + 1 > maximum:
                            reply = {"jsonrpc": "2.0", "id": None,
                                     "error": {"code": -32600, "message": "Request ID exceeds the response budget"}}
                else:
                    reply = tool_reply(req_id, {"error": err_msg}, error=True)
            append_telemetry_if_enabled(
                self.vault_path,
                mode=self.mode,
                default_actor=self.default_actor,
                tool_name=tool_name,
                tool_args=tool_args,
                out=out,
                reply=reply,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                ok=ok,
                error_type=error_type,
                metrics=metrics,
            )
            return reply

        if req_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve_stdio(self) -> None:
        for raw_line in sys.stdin.buffer:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line.decode("utf-8"))
                resp = self.handle_message(msg)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                resp = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
            if resp is not None:
                sys.stdout.buffer.write((compact_json(resp) + "\n").encode("utf-8"))
                sys.stdout.buffer.flush()
