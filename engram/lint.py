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
from .types import REVIEW_REQUIRED_KINDS, VALID_NODE_KINDS, LintIssue
from .vault import (
    ALLOWED_ROOT_DIRS,
    ALLOWED_ROOT_FILES,
    extract_wikilinks,
    is_valid_date,
    normalize_source_chat,
    parse_frontmatter,
    render_map,
    safe_read_text,
    scan_captures_with_errors,
    scan_docs_with_errors,
    vault_generation_lock,
    walk_vault_entries,
)

MAX_HORIZON_LINES = 60
MAX_SUMMARY_LEN = 100
MAX_ARCHIVED_SUMMARY_LEN = 140
MAX_ACTIVE_NODE_BYTES = 12_000
STALE_NODE_DAYS = 90
MODEL_REVIEW_DAYS = 180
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
    stale_node_days: int = STALE_NODE_DAYS,
    model_review_days: int = MODEL_REVIEW_DAYS,
    duplicate_threshold: float = NEAR_DUPLICATE_THRESHOLD,
    check_duplicates: bool = True,
    max_node_bytes: int = MAX_ACTIVE_NODE_BYTES,
) -> list[LintIssue]:
    with ExitStack() as stack:
        try:
            stack.enter_context(vault_generation_lock(vault_path))
        except FileNotFoundError:
            return [LintIssue("error", "VAULT_MISSING", str(vault_path), "Vault directory does not exist")]
        except OSError as exc:
            return [LintIssue("error", "INSPECTION_BLOCKED", ".", f"Could not inspect vault root: {exc}")]
        return _lint_generation(vault_path, today, stale_node_days, model_review_days, duplicate_threshold,
                                check_duplicates, max_node_bytes)


def _lint_generation(vault_path: Path, today: str | None, stale_node_days: int, model_review_days: int,
                     duplicate_threshold: float, check_duplicates: bool, max_node_bytes: int) -> list[LintIssue]:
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

    horizon = vault_path / "HORIZON.md"
    horizon_text: str | None = None
    if "HORIZON.md" not in symlink_flagged and "HORIZON.md" not in blocked_paths:
        if horizon not in root_entries:
            issues.append(LintIssue("error", "HORIZON_MISSING", "HORIZON.md", "HORIZON.md is required"))
        else:
            try:
                horizon_text = safe_read_text(vault_path, horizon)
            except (OSError, PermissionError, UnicodeDecodeError) as exc:
                issues.append(
                    LintIssue(
                        "error",
                        "INSPECTION_BLOCKED",
                        "HORIZON.md",
                        f"Could not read HORIZON.md ({type(exc).__name__}): {exc}",
                    )
                )
            else:
                line_count = len(horizon_text.splitlines())
                if line_count > MAX_HORIZON_LINES:
                    issues.append(
                        LintIssue(
                            "error",
                            "HORIZON_TOO_LONG",
                            "HORIZON.md",
                            f"HORIZON.md has {line_count} lines (max {MAX_HORIZON_LINES})",
                        )
                    )

    for name in ("nodes", "models", "archive", "captures", ".index"):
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

    docs, doc_errors = scan_docs_with_errors(vault_path)
    for err in doc_errors:
        if err.code == "INSPECTION_BLOCKED":
            if err.path not in blocked_paths:
                blocked_paths.add(err.path)
                issues.append(LintIssue("error", err.code, err.path, err.detail))
        else:
            issues.append(LintIssue("error", err.code, err.path, err.detail))

    for d in docs:
        rel_parts = Path(d.rel_path).parts
        if d.rel_path.startswith("nodes/") and len(rel_parts) != 3:
            issues.append(
                LintIssue(
                    "error",
                    "INVALID_DEPTH",
                    d.rel_path,
                    f"Node must live at nodes/<domain>/<slug>.md (depth 2), got {d.rel_path}",
                )
            )
        elif d.rel_path.startswith("models/") and len(rel_parts) != 2:
            issues.append(
                LintIssue(
                    "error",
                    "INVALID_DEPTH",
                    d.rel_path,
                    f"Model must live at models/<slug>.md (depth 1), got {d.rel_path}",
                )
            )

    all_ids = {d.id for d in docs}
    doc_scan_blocked = any(e.code == "INSPECTION_BLOCKED" for e in doc_errors) or any(
        p in {"nodes", "models", "archive"} or p.startswith(("nodes/", "models/", "archive/"))
        for p in blocked_paths
    )

    if horizon_text is not None and not doc_scan_blocked:
        for target in extract_wikilinks(horizon_text):
            if target not in all_ids:
                issues.append(
                    LintIssue(
                        "error",
                        "BROKEN_WIKILINK",
                        "HORIZON.md",
                        f"Broken wikilink [[{target}]] in HORIZON.md (not found in vault)",
                    )
                )

    for d in docs:
        if d.status == "active" and d.scope in {"node", "model"}:
            active_bytes = len(d.active_body.encode("utf-8"))
            if active_bytes > max_node_bytes:
                issues.append(LintIssue(
                    "warning", "NODE_TOO_LARGE", d.rel_path,
                    f"active_body is {active_bytes} bytes (> {max_node_bytes}); "
                    "split into a hub node and focused child nodes linked via [[...]]",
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
        if d.scope == "node" and d.kind not in VALID_NODE_KINDS:
            issues.append(
                LintIssue(
                    "error",
                    "BAD_FRONTMATTER",
                    d.rel_path,
                    f"Invalid node kind '{d.kind}' (allowed: {sorted(VALID_NODE_KINDS)})",
                )
            )
        if d.scope == "model" and d.kind != "model":
            issues.append(
                LintIssue(
                    "error",
                    "BAD_FRONTMATTER",
                    d.rel_path,
                    f"Model file must have kind: model, got '{d.kind}'",
                )
            )
        summary_limit = MAX_SUMMARY_LEN if d.status == "active" else MAX_ARCHIVED_SUMMARY_LEN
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
                    f"Active '{d.kind}' node requires review_by (YYYY-MM-DD)",
                )
            )
        if d.status == "active" and is_valid_date(d.review_by) and d.review_by < today_str:
            issues.append(
                LintIssue(
                    "warning",
                    "OVERDUE_REVIEW",
                    d.rel_path,
                    f"review_by {d.review_by} is past {today_str}; resurface in HORIZON.md or update",
                )
            )
        if d.status == "active" and not d.review_by and d.kind not in REVIEW_REQUIRED_KINDS and is_valid_date(d.updated):
            age_days = (today_date - dt.date.fromisoformat(d.updated)).days
            if d.scope == "model" and age_days > model_review_days:
                issues.append(
                    LintIssue(
                        "warning",
                        "MODEL_REVIEW_DUE",
                        d.rel_path,
                        f"model updated {d.updated} ({age_days}d ago > {model_review_days}d); review or confirm still valid",
                    )
                )
            elif d.scope != "model" and age_days > stale_node_days:
                issues.append(
                    LintIssue(
                        "warning",
                        "STALE_NODE",
                        d.rel_path,
                        f"{d.kind} updated {d.updated} ({age_days}d ago > {stale_node_days}d); verify, refresh, or archive",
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
        if not doc_scan_blocked:
            for target in d.links:
                if target not in all_ids:
                    issues.append(
                        LintIssue(
                            "error",
                            "BROKEN_WIKILINK",
                            d.rel_path,
                            f"Broken wikilink [[{target}]] (not found in vault)",
                        )
                    )

    map_path = vault_path / "MAP.md"
    expected_map = render_map(docs)
    if "MAP.md" not in symlink_flagged and "MAP.md" not in blocked_paths:
        if map_path not in root_entries:
            issues.append(LintIssue("error", "MAP_MISSING", "MAP.md", "MAP.md is missing (run build-map)"))
        else:
            try:
                actual_map = safe_read_text(vault_path, map_path)
            except (OSError, PermissionError, UnicodeDecodeError) as exc:
                record_blocked(map_path, exc)
            else:
                if not doc_scan_blocked and actual_map != expected_map:
                    issues.append(LintIssue("error", "MAP_DRIFT", "MAP.md", "MAP.md is out of sync (run build-map)"))

    captures, cap_errors = scan_captures_with_errors(vault_path)
    reported_cap_paths: set[str] = set()
    for err in cap_errors:
        reported_cap_paths.add(err.path)
        if err.code == "INSPECTION_BLOCKED":
            if err.path not in blocked_paths:
                blocked_paths.add(err.path)
                issues.append(LintIssue("error", err.code, err.path, err.detail))
        else:
            issues.append(LintIssue("error", err.code, err.path, err.detail))

    for cap in captures:
        if cap.rel_path in reported_cap_paths:
            continue
        cpath = vault_path / cap.rel_path
        try:
            data = json.loads(safe_read_text(vault_path, cpath))
        except (OSError, PermissionError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            record_blocked(cpath, exc)
            continue
        if isinstance(data, dict) and "entities" in data and data["entities"] is not None and not isinstance(data["entities"], list):
            issues.append(LintIssue("error", "BAD_CAPTURE", cap.rel_path, "Capture entities must be a list"))

    if check_duplicates:
        active_docs = [d for d in docs if d.status == "active" and not d.no_embed]
        active_hashes = {d.content_hash for d in active_docs}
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
                comparable = [d for d in active_docs if d.content_hash in vec_map]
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
