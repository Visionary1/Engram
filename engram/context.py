"""Compose context from canonical files. Account for both JSON layers on the MCP wire."""

from __future__ import annotations

from collections.abc import Iterator
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ._timing import phase
from .index import _ranking_time, TRACE_PARSER_STAMP, _connect_ro, body_match_offset, passage_terms
from .types import VALID_CAPTURE_KINDS, VALID_MEMORY_KINDS, TraceRecord, ScanError
from .vault import (
    _file_stamp,
    _scan_paths,
    is_valid_source_trace_id,
    scan_traces_with_errors,
    memory_id_from_rel_path,
    load_memory,
    load_index_file,
    vault_generation_lock,
)

if TYPE_CHECKING:
    from .mcp_server import EngramMCPServer

DEFAULT_MAX_BYTES = 9000
CURSOR_PATTERN = r"^[0-9a-f]{48}$"

CONTEXT_PROPERTIES = {
    "query": {"type": "string", "minLength": 1},
    "view": {"type": "string", "enum": ["detail", "summary"], "default": "detail",
             "description": "summary returns short records. Read selected ids in detail for full evidence."},
    "search": {"type": "string", "enum": ["auto", "hybrid", "lexical"], "default": "auto",
               "description": "auto uses strong local matches first. hybrid requests semantic expansion. lexical stays local."},
    "ids": {"type": "array", "description": "Known IDs (up to 10). Omit query for fast direct reads.", "items": {"type": "string", "minLength": 1}, "maxItems": 10},
    "cursor": {"type": "string", "pattern": CURSOR_PATTERN,
               "description": "Pass items[0].next_cursor unchanged to continue one detail ID. "
                              "Repeat the same ids and include_history without query or orientation. "
                              "Join body segments directly until next_cursor is absent. Restart if the record changes."},
    "orient": {"type": "boolean", "description": "Use once per vault and topic. Omit on follow-up queries and ID reads unless refreshing the overview. Defaults on without query or ids."},
    "domain": {"type": "string", "minLength": 1},
    "kind": {"type": "string", "enum": sorted(VALID_MEMORY_KINDS | VALID_CAPTURE_KINDS | {"lens"})},
    "include_atlas": {"type": "boolean", "default": False},
    "include_fresh": {"type": "boolean", "default": True, "description": "List recent traces in orientation and explicit related_fresh_ids on direct memory reads."},
    "include_history": {"type": "boolean", "default": False},
    "hops": {"type": "integer", "minimum": 0, "maximum": 2, "default": 0},
    "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 8},
    "max_bytes": {"type": "integer", "minimum": 2000, "maximum": 32000, "default": DEFAULT_MAX_BYTES,
                  "description": "2000 to 32000 bytes inclusive, default 9000. Omit unless needed."},
    "debug": {"type": "boolean", "default": False},
}
CONTEXT_TOOL = {
    "name": "mem_context",
    "description": "Orient to the vault, search by query, or read exact ids in one bounded response. "
                   "For known IDs use ids alone. max_bytes 2000 to 32000 (default 9000). "
                   "Use view=summary to select records, then ids for detail. Use orient=true at session or topic start. Reuse the overview on follow-ups. "
                   "Read related_fresh_ids for pending changes. A link, high stakes or direct origin alone does not imply approval. "
                   "Dormant material requires include_history. For long bodies read one detail ID at a time "
                   "and pass items[0].next_cursor as cursor on the next call.",
    "inputSchema": {"type": "object", "properties": CONTEXT_PROPERTIES, "additionalProperties": False},
}


def compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "backslashreplace").decode()


def tool_reply(request_id: Any, payload: dict, *, error: bool = False) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": {
        "content": [{"type": "text", "text": compact_json(payload)}], "isError": error,
    }}


def normalize_item_id(value: str) -> str:
    target = value.strip()
    return target.removesuffix(".md") if "/" in target else target


def validate_args(args: dict) -> None:
    for name, value in args.items():
        spec = CONTEXT_PROPERTIES.get(name)
        if spec is None:
            raise ValueError(f"Unknown context argument: {name[:64]!r}. Allowed: {', '.join(sorted(CONTEXT_PROPERTIES))}")
        kind = spec["type"]
        if kind == "integer":
            if type(value) is not int or not spec["minimum"] <= value <= spec["maximum"]:
                raise ValueError(f"{name} must be an integer from {spec['minimum']} to {spec['maximum']}")
        elif kind == "boolean" and type(value) is not bool:
            raise ValueError(f"{name} must be a boolean")
        elif kind == "string":
            if "enum" in spec and value not in spec["enum"]:
                detail = f": {value[:64]!r}" if isinstance(value, str) and value else ""
                raise ValueError(f"Invalid value for {name}{detail}. Allowed: {', '.join(spec['enum'])}")
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Invalid value for {name}")
        elif kind == "array":
            if not isinstance(value, list) or len(value) > 10:
                raise ValueError("ids must be an array of at most 10 strings")
            for item in value:
                if not isinstance(item, str) or not item.strip():
                    raise ValueError("ids must contain non-empty strings")
                target = normalize_item_id(item)
                if is_valid_source_trace_id(target):
                    continue
                parts = target.split("/")
                if any(not part or part.startswith(".") or "\\" in part or "\x00" in part for part in parts):
                    raise ValueError("Invalid memory ID")
    if "cursor" in args:
        if (len(args.get("ids", [])) != 1 or "query" in args or args.get("orient")
                or args.get("view") == "summary"):
            raise ValueError("cursor requires one detail ID without query or orientation")
        if not re.fullmatch(CURSOR_PATTERN, args["cursor"]):
            raise ValueError("Invalid cursor")


class ItemReader:
    """Resolve IDs against current files using the same winner order as a full index build."""

    def __init__(self, server: EngramMCPServer, history: bool):
        self.server = server
        self.root = server.vault_path
        self.history = history
        self.trace_files: dict[Path, str] | None = None
        self.trace_manifest: dict[str, tuple[str, str]] = {}
        self.loaded: dict[str, TraceRecord | None] = {}
        self.fresh_complete = True
        self.settled: dict[str, TraceRecord] | None = None
        self.settled_complete = False
        self.errors = []

    def fresh_records(self, target: str | None = None) -> Iterator[TraceRecord]:
        if self.trace_files is None:
            # An edited import can supersede even a generated file bearing the exact requested ID.
            # Probe only fresh metadata; unchanged unrelated files never need parsing.
            files, errors = _scan_paths(self.root, self.root / "traces/fresh", ".json", recursive=False)
            self.errors.extend(errors)
            self.fresh_complete = not errors
            self.trace_files = {p.relative_to(self.root): _file_stamp(st) for p, st in files.items()}
            try:
                with _connect_ro(self.root, self.server.index.db_path) as conn:
                    rows = conn.execute("SELECT rel_path, stamp, record_id FROM file_manifest "
                                        "WHERE rel_path GLOB 'traces/fresh/*'")
                    self.trace_manifest = {path: (stamp.removeprefix(TRACE_PARSER_STAMP), item_id)
                                           for path, stamp, item_id in rows if stamp.startswith(TRACE_PARSER_STAMP)}
            except (OSError, sqlite3.Error):
                pass  # Cold vault or unavailable cache. Canonical JSON still resolves imported IDs.

        for path in reversed(self.trace_files):
            rel = path.as_posix()
            stamp = self.trace_files[path]
            known = self.trace_manifest.get(rel)
            if target is not None and known and known[0] == stamp and known[1] != target:
                continue
            if rel not in self.loaded:
                record, error = load_index_file(self.root, rel, expected_stamp=stamp)
                if error:
                    self.fresh_complete = False
                    self.errors.append(error)
                self.loaded[rel] = record if isinstance(record, TraceRecord) else None
            record = self.loaded[rel]
            if record and (target is None or record.trace_id == target):
                yield record

    def trace(self, target: str) -> TraceRecord | None:
        current = next(self.fresh_records(target), None)
        if current is not None:
            return current
        if self.history and is_valid_source_trace_id(target):
            if not self.fresh_complete:
                raise OSError("Fresh trace scan incomplete")
            if self.settled is None:
                records, errors = scan_traces_with_errors(self.root, settled=True)
                self.errors.extend(errors)
                self.settled_complete = not errors
                self.settled = {r.trace_id: r for r in records} if not errors else {}
            if not self.settled_complete:
                raise OSError("Settled trace scan incomplete")
            return self.settled.get(target)
        return None

    def document(self, target: str) -> dict | None:
        parts = target.split("/")
        candidates = []
        if len(parts) == 2:
            candidates.append(Path("memories") / (target + ".md"))
        if len(parts) >= 2 and parts[0] in {"memories", "lenses", "dormant"}:
            candidates.append(Path(target + ".md"))

        # Full scans visit memories, then lenses, then dormant; each bucket sorts its paths.
        bucket_order = {"memories": 0, "lenses": 1, "dormant": 2}
        for path in sorted(candidates, key=lambda p: (bucket_order[p.parts[0]], p), reverse=True):
            if memory_id_from_rel_path(path)[0] != target:
                continue
            try:
                memory = load_memory(self.root, self.root / path, exact_spelling=True)
            except FileNotFoundError:
                continue
            except (UnicodeDecodeError, OSError) as exc:
                code = "BAD_MEMORY" if isinstance(exc, UnicodeDecodeError) else "INSPECTION_BLOCKED"
                self.errors.append(ScanError(path=path.as_posix(), detail=f"{type(exc).__name__}: {exc}", code=code))
                continue
            if memory.status == "dormant" and not self.history:
                return {"id": target, "error": "Dormant document requires include_history=true"}
            body = memory.active_body
            if self.history and memory.history_body:
                body = (body + "\n\n" + memory.history_body).strip()
            return {"id": memory.id, "source_type": "memory", "title": memory.title, "kind": memory.kind,
                    "domain": memory.domain, "updated": memory.updated, "summary": memory.summary, "body": body,
                    "review_by": memory.review_by, "status": memory.status,
                    **({"superseded_by": memory.superseded_by} if memory.superseded_by else {}),
                    **({"occurred_on": memory.occurred_on} if memory.occurred_on else {}),
                    **({"source_trace_ids": list(memory.source_trace_ids)} if memory.source_trace_ids else {}),
                    **({"source_chat": memory.source_chat} if memory.source_chat is not None else {})}
        return None

    def get(self, target: str) -> dict:
        memory = self.document(target)
        if memory is not None:
            return memory
        cap = self.trace(target)
        if cap:
            return {"id": target, "source_type": "trace", "kind": cap.kind, "domain": cap.domain,
                    "updated": cap.created_at, "actor": cap.actor, "body": cap.text,
                    "origin_tier": cap.origin_tier, "stakes": cap.stakes, "review_by": cap.review_by,
                    **({"source_chat": cap.source_chat} if cap.source_chat is not None else {})}
        if self.history and not target.startswith(("dormant/", ".")):
            memory = self.document("dormant/" + target)
            if memory is not None:
                return memory
        return {"id": target, "error": "Memory item not found"}


class Budget:
    def __init__(self, request_id: Any, maximum: int):
        self.request_id = request_id
        self.maximum = maximum
        self.out: dict[str, Any] = {"truncated": False}
        if self.size() > maximum:
            raise ValueError("Request ID exceeds the response budget")

    def size(self) -> int:
        return 1 + len(compact_json(tool_reply(self.request_id, self.out)).encode("utf-8"))

    def append(self, rows: list, row: dict, ceiling: int) -> bool:
        rows.append(row)
        if self.size() <= ceiling:
            return True
        rows.pop()
        self.out["truncated"] = True
        return False

    def text(self, row: dict, key: str, value: str, ceiling: int, *, search_terms: tuple[str, ...] = ()) -> None:
        # Even a single escaped codepoint takes at least one byte. Bound each trial before encoding.
        maximum = min(len(value), self.maximum)
        row.pop(key + "_truncated", None)
        row[key] = value[:maximum]
        if maximum == len(value) and self.size() <= ceiling:
            return
        self.out["truncated"] = True
        row[key + "_truncated"] = True
        anchor = body_match_offset(value, search_terms)

        def window(length: int) -> str:
            start = max(0, min(anchor - length // 4, len(value) - length))
            return value[start:start + length]

        lo, hi = 0, maximum
        while lo < hi:
            mid = (lo + hi + 1) // 2
            row[key] = window(mid)
            if self.size() <= ceiling:
                lo = mid
            else:
                hi = mid - 1
        row[key] = window(lo)
        if self.size() > ceiling:
            del row[key]
            if self.size() > ceiling:
                del row[key + "_truncated"]


def _wire_bytes(value: Any) -> int:
    # The MCP text field embeds compact JSON in another JSON string.
    inner = compact_json(value)
    return len(inner.encode("utf-8")) + inner.count('"') + inner.count("\\")


def _row_demand(rows: list[dict], limit: int) -> int:
    """Cost of filling an existing empty array, up to the reservation limit."""
    used = 0
    for i, row in enumerate(rows):
        if any(isinstance(v, str) and len(v) >= limit - used for v in row.values()):
            return limit
        used += bool(i) + _wire_bytes(row)
        if used >= limit:
            return limit
    return used


def _orientation_reserve(source: dict, arrays: tuple[str, ...], texts: tuple[str, ...], limit: int) -> int:
    used = 0
    for field in arrays:
        used += _row_demand(source[field], limit - used)
    for field in texts:
        if field == "atlas" and not source["atlas_included"]:
            continue
        value = source[field]
        # A full atlas replaces the provisional truncation marker.
        credit = _wire_bytes({"atlas_truncated": True}) - 1 if field == "atlas" else 0
        if len(value) >= limit - used + credit:
            return limit
        used += _wire_bytes({field: value}) - 1 - credit
    return max(0, min(limit, used))


def _orientation(budget: Budget, source: dict, ceiling: int) -> None:
    orient = budget.out["orient"] = {
        key: source[key] for key in ("mode", "fresh_count", "total_active_memories", "atlas_included", "atlas_bytes")
    }
    orient["vault"] = source["vault"][:128]
    if "atlas_hint" in source:
        orient["atlas_hint"] = source["atlas_hint"]
    for field in ("lenses", "workflows", "domains", "fresh_recent"):
        if field in source:
            orient[field] = []
    # A small complete orientation should use every available byte before resorting to quotas.
    fields = ["domains", "lenses", "workflows", "compass"]
    if source["atlas_included"]:
        fields.append("atlas")
    if "fresh_recent" in source:
        fields.append("fresh_recent")
    if all(len(source[key]) <= ceiling for key in fields):
        complete = {**orient, **{k: source[k] for k in fields}}
        budget.out["orient"] = complete
        if budget.size() <= ceiling:
            return
        budget.out["orient"] = orient

    # Reserve room for the compass and recent observations before an unusually large atlas.
    for field in ("fresh_recent", "domains", "lenses", "workflows"):
        if source.get(field):
            orient[field + "_omitted"] = len(source[field])
    if source["atlas_included"]:
        orient["atlas_truncated"] = True
    remaining = ceiling - budget.size()
    if source.get("fresh_recent"):
        # Allow one complete provenance row up to half the remaining orientation budget.
        first = _row_demand(source["fresh_recent"][:1], remaining // 2)
        reserve = _orientation_reserve(source, ("workflows", "domains", "lenses"), ("compass", "atlas"),
                                       remaining - max(first, remaining // 3))
        bound = ceiling - reserve
        for row in source["fresh_recent"]:
            if not budget.append(orient["fresh_recent"], row, bound):
                break
        orient["fresh_recent_omitted"] -= len(orient["fresh_recent"])
    remaining = ceiling - budget.size()
    reserve = _orientation_reserve(source, ("workflows", "domains", "lenses"), ("atlas",),
                                   remaining - remaining * 3 // 5)
    budget.text(orient, "compass", source["compass"], ceiling - reserve)
    atlas_reserve = _orientation_reserve(source, (), ("atlas",), 128)
    for field in ("workflows", "domains", "lenses"):
        for row in source[field]:
            if not budget.append(orient[field], row, ceiling - atlas_reserve):
                break
        if source[field]:
            orient[field + "_omitted"] -= len(orient[field])
    if source["atlas_included"]:
        budget.text(orient, "atlas", source["atlas"], ceiling)


def _compact_items(budget: Budget, rows: list[dict], *, debug: bool = False) -> list[dict]:
    complete = []
    for row in rows:
        item = {k: (v[:180] if k in {"title", "summary", "snippet", "error"} else v)
                for k, v in row.items() if k != "snippet" or "body" not in row or debug}
        if any(item[k] != row[k] for k in item):
            budget.out["truncated"] = True
        complete.append(item)
    return complete


def _items(budget: Budget, rows: list[dict], key: str, ceiling: int, *,
           search_terms: tuple[str, ...] = (), query: str = ""):
    # Temporary truncation markers need no reservation when every row fits as-is.
    room = ceiling - budget.size()
    if room >= 0 and _row_demand(rows, room + 1) <= room:
        budget.out[key] = rows
        return
    out = budget.out[key]
    bodies = []
    source_lists = []
    omitted = key + "_omitted"
    budget.out[omitted] = len(rows)
    body_count = sum("body" in row for row in rows)
    # Leave room for hydrated text, even when a long result list has verbose titles or summaries.
    body_reserve = min(sum(len(row.get("body", "")) * 2 for row in rows),
                       max(0, ceiling - budget.size()) // 3) if body_count else 0
    for row in rows:
        compact = {k: v for k, v in row.items() if k != "body"}
        if (key == "hits" and "body" not in row and "snippet" in row and "signals" not in row
                and row.get("summary") and budget.size() + _wire_bytes(compact) + 1 > ceiling - body_reserve):
            compact.pop("snippet")
            compact["snippet_omitted"] = True
            budget.out["truncated"] = True
        sources = compact.get("source_trace_ids")
        if sources:
            compact.update(source_trace_ids=[], source_trace_ids_omitted=len(sources))
        if "body" in row:
            compact.update(body="", body_truncated=True)
            if "next_cursor" in row:
                # Give body text room to advance before repeating a long title or summary.
                room = ceiling - budget.size()
                for field in ("summary", "title"):
                    if _wire_bytes(compact) <= room - body_reserve:
                        break
                    if field in compact and _wire_bytes(compact[field]) > _wire_bytes(True) + len("_omitted"):
                        del compact[field]
                        compact[field + "_omitted"] = True
                        budget.out["truncated"] = True
                body_reserve = min(body_reserve, max(0, room - _wire_bytes(compact)))
        if not budget.append(out, compact, ceiling - body_reserve):
            break
        if sources:
            source_lists.append((compact, sources))
        if "body" in row:
            bodies.append((compact, row["body"]))
    budget.out[omitted] -= len(out)
    if not budget.out[omitted]:
        del budget.out[omitted]
    # Keep each document readable even when its evidence list exceeds the whole reply.
    for item, sources in source_lists:
        available = ceiling - body_reserve - budget.size()
        visible = item["source_trace_ids"]
        for source_id in sources:
            cost = _wire_bytes(source_id) + bool(visible)
            if cost > available:
                break
            visible.append(source_id)
            available -= cost
        if len(visible) == len(sources):
            del item["source_trace_ids_omitted"]
        else:
            item["source_trace_ids_omitted"] = len(sources) - len(visible)
            budget.out["truncated"] = True
    # Mutate the existing rows in place so hydration never changes result order.
    def body_cost(pair: tuple[dict, str]) -> int:
        body = pair[1]
        return ceiling if len(body) >= ceiling else min(ceiling, _wire_bytes(body))

    ordered = sorted(bodies, key=body_cost)
    for i, (item, body) in enumerate(ordered):
        size = budget.size()
        share = max(0, ceiling - size) // (len(ordered) - i)
        budget.text(item, "body", body, size + share, search_terms=passage_terms(query, search_terms, body))


def _detail_page(budget: Budget, item: dict, target: str, history: bool, cursor: str | None) -> None:
    """Page the canonical body by Unicode character, accounting for both JSON layers."""
    if "body" not in item:
        raise ValueError("Cannot resume cursor. Read the ID again.")
    body = item["body"]
    room = budget.maximum - budget.size()
    if not cursor and _row_demand([item], room + 1) <= room:
        budget.out["items"] = [item]
        return

    metadata = {k: v for k, v in item.items() if k != "body"}
    record = hashlib.blake2b(digest_size=16)
    record.update(compact_json([target, history, metadata]).encode())
    record.update(body.encode("utf-8", "surrogatepass"))

    def token(offset: int) -> str:
        position = offset.to_bytes(8, "big")
        checksum = record.copy()
        checksum.update(position)
        return (position + checksum.digest()).hex()

    start = 0
    if cursor:
        start = int(cursor[:16], 16)
        if not 0 < start < len(body) or token(start) != cursor:
            raise ValueError("Invalid or stale cursor. Read the ID again.")
    segment = body[start:start + budget.maximum]
    row = dict(metadata, body=segment)
    if cursor and _row_demand([row], room + 1) <= room:
        budget.out["items"] = [row]
        return
    # A fixed-width placeholder costs exactly as much as the final cursor.
    row["next_cursor"] = token(start)
    _items(budget, [row], "items", budget.maximum)
    if not budget.out["items"]:
        raise ValueError("Insufficient max_bytes for item metadata. Increase max_bytes.")
    page = budget.out["items"][0]
    end = start + len(page.get("body", ""))
    if end == len(body):
        del page["next_cursor"]
    elif end == start:
        raise ValueError("Insufficient max_bytes for body continuation. Increase max_bytes.")
    else:
        page["next_cursor"] = token(end)


def _summary(row: dict) -> dict:
    if "error" in row:
        return row
    result = {k: v for k, v in row.items() if k not in {"body", "snippet"}}
    if not result.get("summary"):
        result["summary"] = (row.get("body") or row.get("snippet") or "")[:180]
    return result


def build_context(server: EngramMCPServer, args: dict, *, request_id: Any) -> dict:
    validate_args(args)
    query = args.get("query", "").strip()
    ids = [normalize_item_id(value) for value in args.get("ids", [])]
    want_orient = args.get("orient", not (query or ids))
    budget = Budget(request_id, args.get("max_bytes", DEFAULT_MAX_BYTES))
    out = budget.out
    reader = ItemReader(server, args.get("include_history", False))
    if want_orient:
        out["orient"] = {}
    if ids:
        out["items"] = []
    if query:
        out["hits"] = []
    errors = []
    orientation = None
    if want_orient:
        with phase("orient"):
            orientation = server._orient(args, fresh_recent=args.get("include_fresh", True))
        errors.extend(orientation["scan_errors"])

    hits = []
    if query:
        recall = server.recall(args, inline_bodies=True)
        out["search_mode"] = recall["search_mode"]
        errors.extend(recall["scan_errors"])
        if args.get("debug"):
            out["debug"] = {k: (recall[k][:240] if isinstance(recall[k], str) else recall[k])
                            for k in ("embed_model", "embed_error", "total_memories", "fresh_traces")}
        for hit in recall["hits"]:
            row = {k: hit[k] for k in ("id", "source_type", "title", "summary", "domain", "kind",
                                       "updated", "review_by", "snippet")}
            for optional in ("source_chat", "occurred_on", "status", "superseded_by", "actor", "origin_tier", "stakes"):
                if optional in hit:
                    row[optional] = hit[optional]
            if "body" in hit:
                row["body"] = hit["body"]
            if args.get("debug"):
                row.update({k: hit[k] for k in ("score", "signals", "via_graph")})
            hits.append(row)

    with vault_generation_lock(server.vault_path):
        def read(target: str) -> dict:
            try:
                return reader.get(target)
            except (OSError, ValueError) as exc:
                return {"id": target, "error": f"{type(exc).__name__}: {exc}"}

        with phase("ids"):
            items = [read(target) for target in ids]
            docs = [row for row in items if row.get("status") == "active"]
            if docs and args.get("include_fresh", True):
                current = {}
                for trace in reader.fresh_records():
                    current.setdefault(trace.trace_id, trace)
                ordered = sorted(current.values(), key=lambda t: (_ranking_time(t.created_at), t.trace_id), reverse=True)
                for doc in docs:
                    links = [t.trace_id for t in ordered if doc["id"] in t.entities]
                    if links:
                        visible = [key for key in links
                                   if is_valid_source_trace_id(key) and _wire_bytes(key) <= 140][:3]
                        doc["related_fresh_ids"] = visible
                        if len(links) > len(visible):
                            doc["related_fresh_ids_omitted"] = len(links) - len(visible)
                            out["truncated"] = True
        errors.extend({"code": e.code, "path": e.path, "detail": e.detail} for e in reader.errors)

    if errors:
        out["scan_errors"] = []
        seen = set()
        for error in errors:
            identity = (error["code"], error["path"])
            if identity in seen:
                continue
            seen.add(identity)
            if not budget.append(out["scan_errors"], error, budget.maximum // 3):
                break
    if args.get("view") == "summary":
        out["view"] = "summary"
        items = [_summary(row) for row in items]
        hits = [_summary(row) for row in hits]
    items = _compact_items(budget, items)
    hits = _compact_items(budget, hits, debug=args.get("debug", False))
    if orientation is not None:
        limit = max(0, budget.maximum - budget.size())
        # Leave more room for evidence on combined calls with a large orientation.
        capacity = limit * 2 // 3 if limit >= 3000 and not args.get("include_atlas") else limit - limit // 2
        reserve = _row_demand(items, capacity)
        reserve += _row_demand(hits, capacity - reserve)
        _orientation(budget, orientation, budget.maximum - reserve)
    if ("cursor" in args or (len(items) == 1 and "body" in items[0] and not query and not want_orient)):
        _detail_page(budget, items[0], ids[0], reader.history, args.get("cursor"))
    elif items:
        limit = max(0, budget.maximum - budget.size())
        reserve = _row_demand(hits, limit - limit * 2 // 3)
        share = budget.maximum - reserve
        _items(budget, items, "items", share)
    if hits:
        _items(budget, hits, "hits", budget.maximum,
               search_terms=recall["inline_search_terms"], query=query)
    if budget.size() > budget.maximum:
        # An exceptionally long transport ID can leave too little room for even section metadata.
        return {"truncated": True}
    return out
