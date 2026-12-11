from __future__ import annotations

import array
from contextlib import ExitStack
import datetime as dt
import json
import os
import re
import sqlite3
import stat
from itertools import combinations
from pathlib import Path

from .embeddings import dot_product
from .index import _connect_ro, _decode_vec
from .types import REVIEW_REQUIRED_KINDS, VALID_MEMORY_KINDS, LintIssue
from .vault import (
    ALLOWED_ROOT_DIRS,
    ALLOWED_ROOT_FILES,
    extract_wikilinks,
    is_valid_date,
    normalize_source_chat,
    is_valid_source_trace_id,
    parse_frontmatter,
    render_atlas,
    safe_read_text,
    scan_traces_with_errors,
    scan_memories_with_errors,
    vault_generation_lock,
    walk_vault_entries,
)

MAX_COMPASS_LINES = 60
MAX_SUMMARY_LEN = 100
MAX_DORMANT_SUMMARY_LEN = 140
MAX_ACTIVE_MEMORY_BYTES = 12_000
STALE_MEMORY_DAYS = 90
LENS_REVIEW_DAYS = 180
NEAR_DUPLICATE_THRESHOLD = 0.92
SUMMARY_META_NOISE_RE = re.compile(r"\[Source:|(?<!\w)ts=\d+", re.IGNORECASE)


def _load_cached_vectors_ro(
    vault_path: Path,
    active_hashes: set[str],
) -> tuple[dict[tuple[str, int], dict[str, array.array]], str | None, int]:
    db_path = vault_path / ".index" / "engram.db"
    try:
        with _connect_ro(vault_path, db_path) as conn:
            groups: dict[tuple[str, int], dict[str, array.array]] = {}
            corrupt_rows = 0
            for row in conn.execute("SELECT model, dim, content_hash, vec FROM embedding_cache"):
                dim = row["dim"]
                if not isinstance(dim, int):
                    corrupt_rows += 1
                    continue
                vec = _decode_vec(row["vec"], dim)
                if vec is None:
                    corrupt_rows += 1
                    continue
                content_hash = row["content_hash"]
                if content_hash in active_hashes:
                    key = (row["model"], dim)
                    groups.setdefault(key, {})[content_hash] = vec
            return groups, None, corrupt_rows
    except FileNotFoundError:
        return {}, None, 0
    except (OSError, sqlite3.Error) as exc:
        return {}, f"{type(exc).__name__}: {exc}", 0


def lint_vault(
    vault_path: Path,
    *,
    today: str | None = None,
    stale_memory_days: int = STALE_MEMORY_DAYS,
    lens_review_days: int = LENS_REVIEW_DAYS,
    duplicate_threshold: float = NEAR_DUPLICATE_THRESHOLD,
    check_duplicates: bool = True,
    max_memory_bytes: int = MAX_ACTIVE_MEMORY_BYTES,
) -> list[LintIssue]:
    with ExitStack() as stack:
        try:
            stack.enter_context(vault_generation_lock(vault_path))
        except FileNotFoundError:
            return [LintIssue("error", "VAULT_MISSING", str(vault_path), "Vault directory does not exist")]
        except OSError as exc:
            return [LintIssue("error", "INSPECTION_BLOCKED", ".", f"Could not inspect vault root: {exc}")]
        return _lint_generation(vault_path, today, stale_memory_days, lens_review_days, duplicate_threshold,
                                check_duplicates, max_memory_bytes)


def _lint_generation(vault_path: Path, today: str | None, stale_memory_days: int, lens_review_days: int,
                     duplicate_threshold: float, check_duplicates: bool, max_memory_bytes: int) -> list[LintIssue]:
    issues: list[LintIssue] = []
    today_str = today or dt.date.today().isoformat()
    today_date = dt.date.fromisoformat(today_str) if is_valid_date(today_str) else dt.date.today()

    blocked_paths: set[str] = set()

    def record_blocked(path: Path, exc: Exception) -> None:
        rel = path.relative_to(vault_path).as_posix()
        if rel not in blocked_paths:
            blocked_paths.add(rel)
            issues.append(LintIssue("error", "INSPECTION_BLOCKED", rel, f"Could not inspect {rel} ({type(exc).__name__}): {exc}"))

    try:
        root_entries = dict(walk_vault_entries(vault_path, vault_path, recursive=False,
                                               include_hidden=True, on_error=record_blocked))
    except FileNotFoundError:
        return [LintIssue("error", "VAULT_MISSING", str(vault_path), "Vault directory does not exist")]
    except OSError as exc:
        record_blocked(vault_path, exc)
        return issues
    if "." in blocked_paths:
        return issues

    symlink_flagged: set[str] = set()
    for entry, entry_stat in root_entries.items():
        if entry.name.startswith(".tmp.") or entry.name == ".DS_Store":
            continue
        if stat.S_ISLNK(entry_stat.st_mode):
            symlink_flagged.add(entry.name)
            issues.append(
                LintIssue("error", "SYMLINK_ESCAPE", entry.name, f"Symlink not allowed at vault root: {entry.name}")
            )
            continue
        if stat.S_ISDIR(entry_stat.st_mode):
            if entry.name not in ALLOWED_ROOT_DIRS:
                issues.append(
                    LintIssue(
                        "error",
                        "STRAY_ROOT_DIR",
                        entry.name,
                        f"Unexpected root directory '{entry.name}' (allowed: {sorted(ALLOWED_ROOT_DIRS)})",
                    )
                )
        else:
            if entry.name not in ALLOWED_ROOT_FILES:
                issues.append(
                    LintIssue(
                        "error",
                        "STRAY_ROOT_FILE",
                        entry.name,
                        f"Unexpected root file '{entry.name}' (allowed: {sorted(ALLOWED_ROOT_FILES)})",
                    )
                )

    compass = vault_path / "COMPASS.md"
    compass_text: str | None = None
    if "COMPASS.md" not in symlink_flagged and "COMPASS.md" not in blocked_paths:
        if compass not in root_entries:
            issues.append(LintIssue("error", "COMPASS_MISSING", "COMPASS.md", "COMPASS.md is required"))
        else:
            try:
                compass_text = safe_read_text(vault_path, compass)
            except (OSError, PermissionError, UnicodeDecodeError) as exc:
                issues.append(
                    LintIssue(
                        "error",
                        "INSPECTION_BLOCKED",
                        "COMPASS.md",
                        f"Could not read COMPASS.md ({type(exc).__name__}): {exc}",
                    )
                )
            else:
                line_count = len(compass_text.splitlines())
                if line_count > MAX_COMPASS_LINES:
                    issues.append(
                        LintIssue(
                            "error",
                            "COMPASS_TOO_LONG",
                            "COMPASS.md",
                            f"COMPASS.md has {line_count} lines (max {MAX_COMPASS_LINES})",
                        )
                    )

    for name in ("memories", "lenses", "dormant", "traces", ".index"):
        subdir = vault_path / name
        entry_stat = root_entries.get(subdir)
        if entry_stat is None or not stat.S_ISDIR(entry_stat.st_mode):
            continue
        try:
            for child, child_stat in walk_vault_entries(vault_path, subdir, include_hidden=True,
                                                        on_error=record_blocked):
                if stat.S_ISLNK(child_stat.st_mode):
                    rel = child.relative_to(vault_path).as_posix()
                    issues.append(LintIssue("error", "SYMLINK_ESCAPE", rel, f"Symlink not allowed inside vault: {rel}"))
        except OSError as exc:
            record_blocked(subdir, exc)

    memories, memory_errors = scan_memories_with_errors(vault_path)
    for err in memory_errors:
        if err.code == "INSPECTION_BLOCKED":
            if err.path not in blocked_paths:
                blocked_paths.add(err.path)
                issues.append(LintIssue("error", err.code, err.path, err.detail))
        else:
            issues.append(LintIssue("error", err.code, err.path, err.detail))

    for d in memories:
        rel_parts = Path(d.rel_path).parts
        if d.rel_path.startswith("memories/") and len(rel_parts) != 3:
            issues.append(
                LintIssue(
                    "error",
                    "INVALID_DEPTH",
                    d.rel_path,
                    f"Memory must live at memories/<domain>/<slug>.md (depth 2), got {d.rel_path}",
                )
            )
        elif d.rel_path.startswith("lenses/") and len(rel_parts) != 2:
            issues.append(
                LintIssue(
                    "error",
                    "INVALID_DEPTH",
                    d.rel_path,
                    f"Lens must live at lenses/<slug>.md (depth 1), got {d.rel_path}",
                )
            )

    all_ids = {d.id for d in memories}
    blocked_roots = {path.partition("/")[0] for path in blocked_paths}
    memory_scan_blocked = bool(memory_errors or blocked_roots & {"memories", "lenses", "dormant"})
    # Only errors known to be in dormant can be ignored when comparing the active atlas.
    atlas_scan_blocked = bool(blocked_roots & {"memories", "lenses"}) or any(
        error.path.partition("/")[0] != "dormant" for error in memory_errors
    )

    if compass_text is not None and not memory_scan_blocked:
        for target in extract_wikilinks(compass_text):
            if target not in all_ids:
                issues.append(
                    LintIssue(
                        "error",
                        "BROKEN_LINK",
                        "COMPASS.md",
                        f"Broken wikilink [[{target}]] in COMPASS.md (not found in vault)",
                    )
                )

    for d in memories:
        if d.status == "active" and d.scope in {"memory", "lens"}:
            active_bytes = len(d.active_body.encode("utf-8"))
            if active_bytes > max_memory_bytes:
                issues.append(LintIssue(
                    "warning", "MEMORY_TOO_LARGE", d.rel_path,
                    f"active_body is {active_bytes} bytes (> {max_memory_bytes}); "
                    "split into a hub memory and focused child memories linked via [[...]]",
                ))
        full_path = vault_path / d.rel_path
        try:
            meta, _ = parse_frontmatter(safe_read_text(vault_path, full_path))
        except (OSError, PermissionError, UnicodeDecodeError) as exc:
            record_blocked(full_path, exc)
            continue
        for field_name in ("title", "kind", "summary", "updated"):
            if not str(meta.get(field_name) or "").strip():
                issues.append(
                    LintIssue(
                        "error",
                        "BAD_FRONTMATTER",
                        d.rel_path,
                        f"Missing required frontmatter field '{field_name}'",
                    )
                )
        if d.scope == "memory" and d.kind not in VALID_MEMORY_KINDS:
            issues.append(
                LintIssue(
                    "error",
                    "BAD_FRONTMATTER",
                    d.rel_path,
                    f"Invalid memory kind '{d.kind}' (allowed: {sorted(VALID_MEMORY_KINDS)})",
                )
            )
        if d.scope == "lens" and d.kind != "lens":
            issues.append(
                LintIssue(
                    "error",
                    "BAD_FRONTMATTER",
                    d.rel_path,
                    f"Lens file must have kind: lens, got '{d.kind}'",
                )
            )
        summary_limit = MAX_SUMMARY_LEN if d.status == "active" else MAX_DORMANT_SUMMARY_LEN
        if len(d.summary) > summary_limit:
            issues.append(
                LintIssue(
                    "error",
                    "SUMMARY_TOO_LONG",
                    d.rel_path,
                    f"Summary length {len(d.summary)} exceeds max {summary_limit}",
                )
            )
        if d.status == "active":
            if d.summary.rstrip().endswith(("...", "…")):
                issues.append(
                    LintIssue(
                        "error",
                        "TRUNCATED_SUMMARY",
                        d.rel_path,
                        "Active summary ends with ellipsis; write a complete single-line summary",
                    )
                )
            if SUMMARY_META_NOISE_RE.search(d.summary):
                issues.append(
                    LintIssue(
                        "error",
                        "SUMMARY_META_NOISE",
                        d.rel_path,
                        "Active summary contains raw source/timestamp metadata; move references to body",
                    )
                )
        if "occurred_on" in meta and d.occurred_on is None:
            issues.append(LintIssue("error", "BAD_DATE", d.rel_path,
                                    "occurred_on must be a valid YYYY-MM or YYYY-MM-DD"))
        if d.updated and not is_valid_date(d.updated):
            issues.append(
                LintIssue(
                    "error",
                    "BAD_DATE",
                    d.rel_path,
                    f"updated must be YYYY-MM-DD, got '{d.updated}'",
                )
            )
        if d.review_by and not is_valid_date(d.review_by):
            issues.append(
                LintIssue(
                    "error",
                    "BAD_DATE",
                    d.rel_path,
                    f"review_by must be YYYY-MM-DD, got '{d.review_by}'",
                )
            )
        if meta.get("source_chat") not in (None, ""):
            try:
                normalize_source_chat(meta["source_chat"])
            except ValueError as exc:
                issues.append(LintIssue("error", "BAD_FRONTMATTER", d.rel_path, str(exc)))
        if "source_trace_ids" in meta:
            ids = meta["source_trace_ids"]
            if (not isinstance(ids, list) or not all(is_valid_source_trace_id(v) for v in ids)
                    or len(set(ids)) != len(ids)):
                issues.append(LintIssue("error", "BAD_FRONTMATTER", d.rel_path,
                                        "source_trace_ids must be a list of unique, non-empty trace IDs without paths, whitespace or controls"))
        if "aliases" in meta and meta["aliases"] not in (None, ""):
            raw_aliases = meta["aliases"]
            if not isinstance(raw_aliases, list) or any(
                not isinstance(item, str) or not item.strip() for item in raw_aliases
            ):
                issues.append(
                    LintIssue(
                        "error",
                        "BAD_FRONTMATTER",
                        d.rel_path,
                        "aliases must be a list of non-empty strings",
                    )
                )
        if "no_embed" in meta and not isinstance(meta["no_embed"], bool):
            issues.append(LintIssue("error", "BAD_FRONTMATTER", d.rel_path,
                                    "no_embed must occur once with an unquoted true or false value"))
        if d.status == "active" and d.kind in REVIEW_REQUIRED_KINDS and not d.review_by:
            issues.append(
                LintIssue(
                    "error",
                    "MISSING_REVIEW_BY",
                    d.rel_path,
                    f"Active '{d.kind}' memory requires review_by (YYYY-MM-DD)",
                )
            )
        if d.status == "active" and is_valid_date(d.review_by) and d.review_by < today_str:
            issues.append(
                LintIssue(
                    "warning",
                    "OVERDUE_REVIEW",
                    d.rel_path,
                    f"review_by {d.review_by} is past {today_str}; resurface in COMPASS.md or update",
                )
            )
        if d.status == "active" and not d.review_by and d.kind not in REVIEW_REQUIRED_KINDS and is_valid_date(d.updated):
            age_days = (today_date - dt.date.fromisoformat(d.updated)).days
            if d.scope == "lens" and age_days > lens_review_days:
                issues.append(
                    LintIssue(
                        "warning",
                        "LENS_REVIEW_DUE",
                        d.rel_path,
                        f"lens updated {d.updated} ({age_days}d ago > {lens_review_days}d); review or confirm still valid",
                    )
                )
            elif d.scope != "lens" and age_days > stale_memory_days:
                issues.append(
                    LintIssue(
                        "warning",
                        "STALE_MEMORY",
                        d.rel_path,
                        f"{d.kind} updated {d.updated} ({age_days}d ago > {stale_memory_days}d); verify, refresh, or dormant",
                    )
                )
        if d.status == "active" and d.source_ref and d.source_ref.startswith("/"):
            try:
                os.stat(d.source_ref)
            except (FileNotFoundError, NotADirectoryError):
                issues.append(
                    LintIssue(
                        "error",
                        "BROKEN_SOURCE_REF",
                        d.rel_path,
                        f"source_ref local path does not exist: {d.source_ref}",
                    )
                )
            except OSError as exc:
                issues.append(
                    LintIssue(
                        "warning",
                        "UNVERIFIED_SOURCE_REF",
                        d.rel_path,
                        f"source_ref could not be verified ({type(exc).__name__}): {d.source_ref}",
                    )
                )
        if not memory_scan_blocked:
            for target in d.links:
                if target not in all_ids:
                    issues.append(
                        LintIssue(
                            "error",
                            "BROKEN_LINK",
                            d.rel_path,
                            f"Broken wikilink [[{target}]] (not found in vault)",
                        )
                    )

    atlas_path = vault_path / "ATLAS.md"
    expected_atlas = render_atlas(memories)
    if "ATLAS.md" not in symlink_flagged and "ATLAS.md" not in blocked_paths:
        if atlas_path not in root_entries:
            issues.append(LintIssue("error", "ATLAS_MISSING", "ATLAS.md", "ATLAS.md is missing (run build-atlas)"))
        else:
            try:
                actual_atlas = safe_read_text(vault_path, atlas_path)
            except (OSError, PermissionError, UnicodeDecodeError) as exc:
                record_blocked(atlas_path, exc)
            else:
                if not atlas_scan_blocked and actual_atlas != expected_atlas:
                    issues.append(LintIssue("error", "ATLAS_DRIFT", "ATLAS.md", "ATLAS.md is out of sync (run build-atlas)"))

    traces, cap_errors = scan_traces_with_errors(vault_path)
    referenced = [d for d in memories if d.status == "active" and d.source_trace_ids]
    if referenced:
        settled, settled_errors = scan_traces_with_errors(vault_path, settled=True)
        cap_errors = [*cap_errors, *settled_errors]
        known_ids = {r.trace_id for r in traces}
        known_ids.update(r.trace_id for r in settled)
        trace_scan_blocked = bool(cap_errors) or any(
            path in {"traces", "traces/fresh", "traces/settled"} or path.startswith(("traces/fresh/", "traces/settled/"))
            for path in blocked_paths
        )
        if not trace_scan_blocked:
            for memory in referenced:
                for trace_id in memory.source_trace_ids:
                    if trace_id not in known_ids:
                        issues.append(LintIssue("error", "BROKEN_SOURCE_TRACE", memory.rel_path,
                                                f"Unknown source trace ID: {trace_id}"))
    reported_cap_paths: set[str] = set()
    for err in cap_errors:
        reported_cap_paths.add(err.path)
        if err.code == "INSPECTION_BLOCKED":
            if err.path not in blocked_paths:
                blocked_paths.add(err.path)
                issues.append(LintIssue("error", err.code, err.path, err.detail))
        else:
            issues.append(LintIssue("error", err.code, err.path, err.detail))

    for cap in traces:
        if cap.rel_path in reported_cap_paths:
            continue
        cpath = vault_path / cap.rel_path
        try:
            data = json.loads(safe_read_text(vault_path, cpath))
        except (OSError, PermissionError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            record_blocked(cpath, exc)
            continue
        if isinstance(data, dict) and "entities" in data and data["entities"] is not None and not isinstance(data["entities"], list):
            issues.append(LintIssue("error", "BAD_TRACE", cap.rel_path, "Capture entities must be a list"))

    if check_duplicates:
        active_memories = [d for d in memories if d.status == "active" and not d.no_embed]
        active_hashes = {d.content_hash for d in active_memories}
        groups, vec_err, corrupt_rows = _load_cached_vectors_ro(vault_path, active_hashes)
        if corrupt_rows > 0:
            issues.append(
                LintIssue(
                    "warning",
                    "CORRUPT_EMBEDDING_CACHE",
                    ".index/engram.db",
                    f"Skipped {corrupt_rows} corrupted embedding cache row(s); run reindex --rebuild to clean",
                )
            )
        if vec_err:
            issues.append(
                LintIssue(
                    "warning",
                    "DUPLICATE_CHECK_SKIPPED",
                    ".index/engram.db",
                    f"Could not read cached embeddings for near-duplicate check: {vec_err}",
                )
            )
        else:
            matches: dict[tuple[str, str], float] = {}
            for vec_map in groups.values():
                comparable = [d for d in active_memories if d.content_hash in vec_map]
                for di, dj in combinations(comparable, 2):
                    if dj.id in di.links or di.id in dj.links:
                        continue
                    if di.superseded_by == dj.id or dj.superseded_by == di.id:
                        continue
                    sim = dot_product(vec_map[di.content_hash], vec_map[dj.content_hash])
                    if sim >= duplicate_threshold:
                        pair = (di.rel_path, dj.id)
                        matches[pair] = max(sim, matches.get(pair, sim))
            for (path, other_id), sim in sorted(matches.items()):
                issues.append(
                    LintIssue(
                        "warning",
                        "NEAR_DUPLICATE",
                        path,
                        f"High semantic overlap ({sim:.3f}) with {other_id}; consider merging or linking",
                    )
                )

    return issues
