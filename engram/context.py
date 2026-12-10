"""Compose context from canonical files. Account for both JSON layers on the MCP wire."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .index import _connect_ro, body_match_offset
from .types import VALID_CAPTURE_KINDS, VALID_NODE_KINDS, CaptureRecord, ScanError
from .vault import (
    _file_stamp,
    _scan_paths,
    doc_id_from_rel_path,
    load_doc,
    load_index_file,
    vault_generation_lock,
)

if TYPE_CHECKING:
    from .mcp_server import EngramMCPServer

DEFAULT_MAX_BYTES = 9000

CONTEXT_PROPERTIES = {
    "query": {"type": "string", "minLength": 1},
    "ids": {"type": "array", "items": {"type": "string", "minLength": 1}, "maxItems": 10},
    "orient": {"type": "boolean", "description": "Include orientation. Defaults on when query and ids are absent."},
    "domain": {"type": "string", "minLength": 1},
    "kind": {"type": "string", "enum": sorted(VALID_NODE_KINDS | VALID_CAPTURE_KINDS | {"model"})},
    "include_map": {"type": "boolean", "default": False},
    "include_pending": {"type": "boolean", "default": True, "description": "List recent captures in orientation."},
    "include_history": {"type": "boolean", "default": False},
    "hops": {"type": "integer", "minimum": 0, "maximum": 2, "default": 0},
    "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 8},
    "max_bytes": {"type": "integer", "minimum": 2000, "maximum": 32000, "default": DEFAULT_MAX_BYTES},
    "debug": {"type": "boolean", "default": False},
}
CONTEXT_TOOL = {
    "name": "mem_context",
    "description": "Orient to the vault, search by query, or read exact ids in one bounded response. "
                   "Use orient=true to combine orientation with retrieval. Archived material requires include_history.",
    "inputSchema": {"type": "object", "properties": CONTEXT_PROPERTIES, "additionalProperties": False},
}


def compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "backslashreplace").decode()


def tool_reply(request_id: Any, payload: dict, *, error: bool = False) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": {
        "content": [{"type": "text", "text": compact_json(payload)}], "isError": error,
    }}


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
                parts = item.strip().removesuffix(".md").split("/")
                if any(not part or part.startswith(".") or "\\" in part or "\x00" in part for part in parts):
                    raise ValueError("Invalid memory ID")


class ItemReader:
    """Resolve IDs against current files using the same winner order as a full index build."""

    def __init__(self, server: EngramMCPServer, history: bool):
        self.server = server
        self.root = server.vault_path
        self.history = history
        self.capture_files: dict[Path, str] | None = None
        self.capture_manifest: dict[str, tuple[str, str]] = {}
        self.loaded: dict[str, CaptureRecord | None] = {}
        self.errors = []

    def capture(self, target: str) -> CaptureRecord | None:
        if self.capture_files is None:
            # An edited import can supersede even a generated file bearing the exact requested ID.
            # Probe only inbox metadata; unchanged unrelated files never need parsing.
            files, errors = _scan_paths(self.root, self.root / "captures/inbox", ".json", recursive=False)
            self.errors.extend(errors)
            self.capture_files = {p.relative_to(self.root): _file_stamp(st) for p, st in files.items()}
            try:
                with _connect_ro(self.root, self.server.index.db_path, immutable=True) as conn:
                    rows = conn.execute("SELECT rel_path, stamp, record_id FROM file_manifest "
                                        "WHERE rel_path GLOB 'captures/inbox/*'")
                    self.capture_manifest = {path: (stamp, item_id) for path, stamp, item_id in rows}
            except (OSError, sqlite3.Error):
                pass  # Cold vault or unavailable cache. Canonical JSON still resolves imported IDs.

        for path in reversed(self.capture_files):
            rel = path.as_posix()
            stamp = self.capture_files[path]
            known = self.capture_manifest.get(rel)
            if known and known[0] == stamp and known[1] != target:
                continue
            if rel not in self.loaded:
                record, error = load_index_file(self.root, rel, expected_stamp=stamp)
                if error:
                    self.errors.append(error)
                self.loaded[rel] = record if isinstance(record, CaptureRecord) else None
            record = self.loaded[rel]
            if record and record.capture_id == target:
                return record
        return None

    def document(self, target: str) -> dict | None:
        parts = target.split("/")
        candidates = []
        if len(parts) == 2:
            candidates.append(Path("nodes") / (target + ".md"))
        if len(parts) >= 2 and parts[0] in {"nodes", "models", "archive"}:
            candidates.append(Path(target + ".md"))

        # Full scans visit nodes, then models, then archive; each bucket sorts its paths.
        bucket_order = {"nodes": 0, "models": 1, "archive": 2}
        for path in sorted(candidates, key=lambda p: (bucket_order[p.parts[0]], p), reverse=True):
            if doc_id_from_rel_path(path)[0] != target:
                continue
            try:
                doc = load_doc(self.root, self.root / path, exact_spelling=True)
            except FileNotFoundError:
                continue
            except (UnicodeDecodeError, OSError) as exc:
                code = "BAD_DOC" if isinstance(exc, UnicodeDecodeError) else "INSPECTION_BLOCKED"
                self.errors.append(ScanError(path=path.as_posix(), detail=f"{type(exc).__name__}: {exc}", code=code))
                continue
            if doc.status == "archived" and not self.history:
                return {"id": target, "error": "Archived document requires include_history=true"}
            body = doc.active_body
            if self.history and doc.history_body:
                body = (body + "\n\n" + doc.history_body).strip()
            return {"id": doc.id, "source_type": "doc", "title": doc.title, "kind": doc.kind,
                    "domain": doc.domain, "updated": doc.updated, "summary": doc.summary, "body": body,
                    **({"source_chat": doc.source_chat} if doc.source_chat is not None else {})}
        return None

    def get(self, target: str) -> dict:
        doc = self.document(target)
        if doc is not None:
            return doc
        cap = self.capture(target)
        if cap:
            return {"id": target, "source_type": "capture", "kind": cap.kind, "domain": cap.domain,
                    "updated": cap.created_at, "actor": cap.actor, "body": cap.text,
                    **({"source_chat": cap.source_chat} if cap.source_chat is not None else {})}
        if self.history and not target.startswith("archive/"):
            doc = self.document("archive/" + target)
            if doc is not None:
                return doc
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
        if field == "map" and not source["map_included"]:
            continue
        value = source[field]
        # A full map replaces the provisional truncation marker.
        credit = _wire_bytes({"map_truncated": True}) - 1 if field == "map" else 0
        if len(value) >= limit - used + credit:
            return limit
        used += _wire_bytes({field: value}) - 1 - credit
    return max(0, min(limit, used))


def _orientation(budget: Budget, source: dict, ceiling: int) -> None:
    orient = budget.out["orient"] = {
        key: source[key] for key in ("mode", "pending_count", "total_active_docs", "map_included", "map_bytes")
    }
    orient["vault"] = source["vault"][:128]
    for field in ("models", "workflows", "domains", "pending_recent"):
        if field in source:
            orient[field] = []
    # A small complete orientation should use every available byte before resorting to quotas.
    fields = ["domains", "models", "workflows", "horizon"]
    if source["map_included"]:
        fields.append("map")
    if "pending_recent" in source:
        fields.append("pending_recent")
    if all(len(source[key]) <= ceiling for key in fields):
        complete = {**orient, **{k: source[k] for k in fields}}
        budget.out["orient"] = complete
        if budget.size() <= ceiling:
            return
        budget.out["orient"] = orient

    # Reserve room for the horizon and recent observations before an unusually large map.
    for field in ("pending_recent", "domains", "models", "workflows"):
        if source.get(field):
            orient[field + "_omitted"] = len(source[field])
    if source["map_included"]:
        orient["map_truncated"] = True
    remaining = ceiling - budget.size()
    if source.get("pending_recent"):
        reserve = _orientation_reserve(source, ("workflows", "domains", "models"), ("horizon", "map"),
                                       remaining - remaining // 3)
        bound = ceiling - reserve
        for row in source["pending_recent"]:
            if not budget.append(orient["pending_recent"], row, bound):
                break
        orient["pending_recent_omitted"] -= len(orient["pending_recent"])
    remaining = ceiling - budget.size()
    reserve = _orientation_reserve(source, ("workflows", "domains", "models"), ("map",),
                                   remaining - remaining * 3 // 5)
    budget.text(orient, "horizon", source["horizon"], ceiling - reserve)
    map_reserve = _orientation_reserve(source, (), ("map",), 128)
    for field in ("workflows", "domains", "models"):
        for row in source[field]:
            if not budget.append(orient[field], row, ceiling - map_reserve):
                break
        if source[field]:
            orient[field + "_omitted"] -= len(orient[field])
    if source["map_included"]:
        budget.text(orient, "map", source["map"], ceiling)


def _compact_items(budget: Budget, rows: list[dict], *, debug: bool = False) -> list[dict]:
    complete = []
    for row in rows:
        item = {k: (v[:180] if isinstance(v, str) and k not in {"id", "body", "source_chat"} else v)
                for k, v in row.items() if k != "snippet" or "body" not in row or debug}
        if any(item[k] != row[k] for k in item):
            budget.out["truncated"] = True
        complete.append(item)
    return complete


def _items(budget: Budget, rows: list[dict], key: str, ceiling: int, *,
           search_terms: tuple[str, ...] = ()):
    # Temporary truncation markers need no reservation when every row fits as-is.
    room = ceiling - budget.size()
    if room >= 0 and _row_demand(rows, room + 1) <= room:
        budget.out[key] = rows
        return
    out = budget.out[key]
    bodies = []
    omitted = key + "_omitted"
    budget.out[omitted] = len(rows)
    body_count = sum("body" in row for row in rows)
    # Leave room for hydrated text, even when a long result list has verbose titles or summaries.
    body_reserve = min(sum(len(row.get("body", "")) * 2 for row in rows),
                       max(0, ceiling - budget.size()) // 3) if body_count else 0
    for row in rows:
        compact = {k: v for k, v in row.items() if k != "body"}
        if "body" in row:
            compact.update(body="", body_truncated=True)
        if not budget.append(out, compact, ceiling - body_reserve):
            break
        if "body" in row:
            bodies.append((compact, row["body"]))
    budget.out[omitted] -= len(out)
    if not budget.out[omitted]:
        del budget.out[omitted]
    # Mutate the existing rows in place so hydration never changes result order.
    def body_cost(pair: tuple[dict, str]) -> int:
        body = pair[1]
        return ceiling if len(body) >= ceiling else min(ceiling, _wire_bytes(body))

    ordered = sorted(bodies, key=body_cost)
    for i, (item, body) in enumerate(ordered):
        size = budget.size()
        share = max(0, ceiling - size) // (len(ordered) - i)
        budget.text(item, "body", body, size + share, search_terms=search_terms)


def build_context(server: EngramMCPServer, args: dict, *, request_id: Any) -> dict:
    validate_args(args)
    query = args.get("query", "").strip()
    ids = [value.strip().removesuffix(".md") for value in args.get("ids", [])]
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
        orientation = server._orient(args, pending_recent=args.get("include_pending", True))
        errors.extend(orientation["scan_errors"])

    hits = []
    if query:
        recall = server.recall(args, inline_bodies=True)
        out["search_mode"] = recall["search_mode"]
        errors.extend(recall["scan_errors"])
        if args.get("debug"):
            out["debug"] = {k: (recall[k][:240] if isinstance(recall[k], str) else recall[k])
                            for k in ("embed_model", "embed_error", "total_docs", "pending_captures")}
        for hit in recall["hits"]:
            row = {k: hit[k] for k in ("id", "source_type", "title", "summary", "domain", "kind",
                                       "updated", "review_by", "snippet")}
            if "source_chat" in hit:
                row["source_chat"] = hit["source_chat"]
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

        items = [read(target) for target in ids]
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
    items = _compact_items(budget, items)
    hits = _compact_items(budget, hits, debug=args.get("debug", False))
    if orientation is not None:
        limit = max(0, budget.maximum - budget.size())
        reserve = _row_demand(items, limit - limit // 2)
        reserve += _row_demand(hits, limit - limit // 2 - reserve)
        _orientation(budget, orientation, budget.maximum - reserve)
    if items:
        limit = max(0, budget.maximum - budget.size())
        reserve = _row_demand(hits, limit - limit * 2 // 3)
        share = budget.maximum - reserve
        _items(budget, items, "items", share)
    if hits:
        _items(budget, hits, "hits", budget.maximum,
               search_terms=recall["inline_search_terms"])
    if budget.size() > budget.maximum:
        # An exceptionally long transport ID can leave too little room for even section metadata.
        return {"truncated": True}
    return out
