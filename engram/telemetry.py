"""Opt-in local MCP call telemetry stored inside <vault>/.index/telemetry.jsonl."""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import os
import stat
from pathlib import Path
from typing import Any

from .context import compact_json, normalize_item_id
from .vault import open_vault_dir

TELEMETRY_ENV_VAR = "ENGRAM_TELEMETRY_LOG"
TELEMETRY_SENTINEL = ".telemetry_enabled"
TELEMETRY_FILENAME = "telemetry.jsonl"
TELEMETRY_PREV_FILENAME = "telemetry.prev.jsonl"
TELEMETRY_LOCK_FILENAME = ".telemetry.lock"
MAX_TELEMETRY_BYTES = 5 * 1024 * 1024  # 5 MiB active + 5 MiB previous max


def _env_enabled() -> bool:
    return os.environ.get(TELEMETRY_ENV_VAR, "").strip().lower() in {"1", "true", "yes", "on"}


def _truncate_str(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    if not cleaned:
        return None
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1] + "…"


def _safe_ids(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    out: list[str] = []
    for item in value[:10]:
        if isinstance(item, str) and item.strip():
            out.append(normalize_item_id(item)[:160])
    return out or None


def build_telemetry_record(
    *,
    vault_name: str,
    mode: str,
    default_actor: str,
    tool_name: str,
    tool_args: dict[str, Any],
    out: dict[str, Any] | None,
    reply: dict[str, Any],
    elapsed_ms: float,
    ok: bool,
    error_type: str | None = None,
) -> dict[str, Any]:
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    rec: dict[str, Any] = {
        "ts": now,
        "pid": os.getpid(),
        "vault": vault_name[:128],
        "mode": mode,
        "default_actor": default_actor[:80],
        "tool": tool_name[:80],
        "elapsed_ms": round(max(0.0, elapsed_ms), 2),
        "ok": ok,
        "response_bytes": len(compact_json(reply).encode("utf-8")) + 1,
    }
    if not ok:
        # Validation errors may quote the input. Never log rejected payloads.
        rec["error"] = error_type or "Error"
        if tool_name not in {"mem_context", "mem_capture"}:
            rec["tool"] = "unknown"
        if tool_name == "mem_context" and tool_args.get("cursor"):
            rec["continuation"] = True
        return rec

    if tool_name == "mem_context":
        query = _truncate_str(tool_args.get("query"), 400)
        ids = _safe_ids(tool_args.get("ids"))
        raw_orient = tool_args.get("orient")
        effective_orient = raw_orient if isinstance(raw_orient, bool) else not (query or ids)
        rec["orient"] = effective_orient
        if tool_args.get("cursor"):
            rec["continuation"] = True
        if query is not None:
            rec["query"] = query
        if ids is not None:
            rec["ids"] = ids
        for key in ("domain", "kind"):
            val = _truncate_str(tool_args.get(key), 80)
            if val is not None:
                rec[key] = val
        for key in ("include_atlas", "include_fresh", "include_history"):
            if isinstance(tool_args.get(key), bool):
                rec[key] = tool_args[key]
        for key in ("hops", "limit", "max_bytes"):
            if type(tool_args.get(key)) is int:
                rec[key] = tool_args[key]
        if ok and isinstance(out, dict):
            rec["truncated"] = bool(out.get("truncated", False))
            if isinstance(out.get("search_mode"), str):
                rec["search_mode"] = out["search_mode"]
            hits = out.get("hits")
            if isinstance(hits, list):
                rec["hit_count"] = len(hits)
                rec["hit_ids"] = [
                    str(h.get("id"))[:160]
                    for h in hits[:15]
                    if isinstance(h, dict) and h.get("id")
                ]
            if type(out.get("hits_omitted")) is int and out["hits_omitted"] > 0:
                rec["hits_omitted"] = out["hits_omitted"]
            items = out.get("items")
            if isinstance(items, list):
                rec["item_count"] = len(items)
                item_errors = [
                    str(i.get("id"))[:160]
                    for i in items[:10]
                    if isinstance(i, dict) and "error" in i and i.get("id")
                ]
                if item_errors:
                    rec["item_errors"] = item_errors
            orient_obj = out.get("orient")
            if isinstance(orient_obj, dict) and type(orient_obj.get("fresh_count")) is int:
                rec["orient_fresh_count"] = orient_obj["fresh_count"]
            scan_errors = out.get("scan_errors")
            if isinstance(scan_errors, list) and scan_errors:
                rec["scan_error_count"] = len(scan_errors)

    elif tool_name == "mem_capture":
        rec["actor"] = _truncate_str(tool_args.get("actor"), 80) or default_actor[:80]
        rec["kind"] = _truncate_str(tool_args.get("kind"), 40) or "fact"
        for key in ("domain", "stakes", "source_chat"):
            val = _truncate_str(tool_args.get(key), 200)
            if val is not None:
                rec[key] = val
        if isinstance(tool_args.get("force"), bool):
            rec["force"] = tool_args["force"]
        if ok:
            payload = compact_json(dict(sorted(tool_args.items())))
            rec["request_digest"] = hashlib.sha256(payload.encode()).hexdigest()
        preview = _truncate_str(tool_args.get("text"), 500)
        if preview is not None:
            rec["text_preview"] = preview
        if ok and isinstance(out, dict):
            rec["deduped"] = bool(out.get("deduped", False))
            if out.get("reason"):
                rec["dedup_reason"] = _truncate_str(str(out.get("reason")), 80)
            if out.get("matched_id"):
                rec["matched_id"] = _truncate_str(str(out.get("matched_id")), 160)
            if out.get("trace_id"):
                rec["trace_id"] = _truncate_str(str(out.get("trace_id")), 160)
            if isinstance(out.get("indexed_immediately"), bool):
                rec["indexed_immediately"] = out["indexed_immediately"]
            if out.get("embed_error"):
                rec["embed_error"] = _truncate_str(str(out.get("embed_error")), 200)
            if out.get("index_error"):
                rec["index_error"] = _truncate_str(str(out.get("index_error")), 200)
            scan_errors = out.get("scan_errors")
            if isinstance(scan_errors, list) and scan_errors:
                rec["scan_error_count"] = len(scan_errors)

    return rec


def _has_sentinel(dir_fd: int) -> bool:
    try:
        st = os.lstat(TELEMETRY_SENTINEL, dir_fd=dir_fd)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def _rotate_if_needed(dir_fd: int, max_bytes: int) -> None:
    try:
        st = os.lstat(TELEMETRY_FILENAME, dir_fd=dir_fd)
    except OSError:
        return
    if not stat.S_ISREG(st.st_mode) or st.st_size < max_bytes:
        return

    lock_fd = os.open(
        TELEMETRY_LOCK_FILENAME,
        os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
        dir_fd=dir_fd,
    )
    try:
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            return
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        try:
            st_after = os.lstat(TELEMETRY_FILENAME, dir_fd=dir_fd)
            if not stat.S_ISREG(st_after.st_mode) or st_after.st_size < max_bytes:
                return
            try:
                prev_st = os.lstat(TELEMETRY_PREV_FILENAME, dir_fd=dir_fd)
                if not stat.S_ISREG(prev_st.st_mode):
                    return
            except FileNotFoundError:
                pass
            os.replace(
                TELEMETRY_FILENAME,
                TELEMETRY_PREV_FILENAME,
                src_dir_fd=dir_fd,
                dst_dir_fd=dir_fd,
            )
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


def append_telemetry_if_enabled(
    vault_path: Path,
    *,
    mode: str,
    default_actor: str,
    tool_name: str,
    tool_args: dict[str, Any],
    out: dict[str, Any] | None,
    reply: dict[str, Any],
    elapsed_ms: float,
    ok: bool,
    error_type: str | None = None,
    metrics: dict | None = None,
    max_bytes: int = MAX_TELEMETRY_BYTES,
) -> bool:
    """Append one JSONL record inside <vault>/.index/telemetry.jsonl when opted in.

    Returns True if written, False if disabled or skipped. Never raises.
    """
    try:
        env_on = _env_enabled()
        index_dir = vault_path / ".index"
        create_index = env_on and mode != "ro"
        with open_vault_dir(vault_path, index_dir, create=create_index) as dir_fd:
            if not env_on and not _has_sentinel(dir_fd):
                return False
            _rotate_if_needed(dir_fd, max_bytes=max_bytes)
            record = build_telemetry_record(
                vault_name=vault_path.name,
                mode=mode,
                default_actor=default_actor,
                tool_name=tool_name,
                tool_args=tool_args,
                out=out,
                reply=reply,
                elapsed_ms=elapsed_ms,
                ok=ok,
                error_type=error_type,
            )
            if ok and tool_name == "mem_context":
                if metrics:
                    record["stages"] = metrics
                for field in ("search", "view"):
                    if field in tool_args and isinstance(tool_args[field], str):
                        record[field] = tool_args[field][:16]
            payload = (compact_json(record) + "\n").encode("utf-8")
            fd = os.open(
                TELEMETRY_FILENAME,
                os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o600,
                dir_fd=dir_fd,
            )
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    return False
                view = memoryview(payload)
                written = 0
                while written < len(view):
                    n = os.write(fd, view[written:])
                    if n <= 0:
                        return False
                    written += n
            finally:
                os.close(fd)
        return True
    except Exception:
        return False
