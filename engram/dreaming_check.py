from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

from .backup import DEFAULT_BACKUP_ROOT, DEFAULT_MEMORY_ROOT, DEFAULT_REPOS, backup_health, preflight_error
from .lint import lint_vault
from .vault import safe_read_text, scan_traces_with_errors

DEFAULT_VAULT = DEFAULT_MEMORY_ROOT / "personal"
BACKUP_ROOT = DEFAULT_BACKUP_ROOT
TZ = dt.timezone.utc


def _oldest_fresh_hours(traces, now_utc: dt.datetime) -> float:
    oldest = now_utc
    for cap in traces:
        raw = (cap.created_at or "").strip()
        ts = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if ts.tzinfo is None or ts > now_utc:
            raise ValueError("invalid trace creation time")
        oldest = min(ts, oldest)
    return round((now_utc - oldest).total_seconds() / 3600.0, 1)


def _count_needs_confirmation(vault_path: Path) -> int:
    try:
        text = safe_read_text(vault_path, vault_path / "COMPASS.md")
    except OSError:
        return 0
    in_section = False
    count = 0
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("## "):
            in_section = stripped.lower() == "## needs confirmation"
            continue
        if in_section and stripped.startswith("- "):
            item = stripped[2:].strip().lower()
            if item and item not in {"(none)", "none"}:
                count += 1
    return count


def check_vault(vault_path: Path, *, backup_repos: dict[str, Path] | None = None) -> int:
    now_utc = dt.datetime.now(dt.timezone.utc)
    now = now_utc.astimezone(TZ)
    today = now.date().isoformat()
    is_sunday = now.weekday() == 6

    try:
        if not vault_path.is_dir():
            print(json.dumps({"wakeAgent": True, "vault": vault_path.name, "reason": "vault_missing"}))
            return 0

        traces, cap_errors = scan_traces_with_errors(vault_path)
        fresh = len(traces)
        scan_errors = len(cap_errors)
        try:
            oldest_fresh_hours = _oldest_fresh_hours(traces, now_utc)
        except ValueError:
            oldest_fresh_hours = None
            scan_errors += 1
        needs_confirmation = _count_needs_confirmation(vault_path)
        backup = backup_health(BACKUP_ROOT, now_utc)
        if backup_repos is None and vault_path in (DEFAULT_REPOS["personal"], DEFAULT_REPOS["work"]):
            backup_repos = DEFAULT_REPOS
        blocked = preflight_error(backup_repos) if backup_repos is not None else None
        issues = lint_vault(vault_path, today=today)
        errors = sum(1 for i in issues if i.severity == "error")
        overdue = sum(1 for i in issues if i.code == "OVERDUE_REVIEW")
        stale_memories = sum(1 for i in issues if i.code in {"STALE_MEMORY", "LENS_REVIEW_DUE"})
        near_duplicates = sum(1 for i in issues if i.code == "NEAR_DUPLICATE")

        wake = (fresh > 0) or (overdue > 0) or (errors > 0) or (scan_errors > 0) or bool(backup["backup_error"] or blocked) or is_sunday
        print(
            json.dumps(
                {
                    "wakeAgent": wake,
                    "vault": vault_path.name,
                    "date": today,
                    "fresh_traces": fresh,
                    "oldest_fresh_hours": oldest_fresh_hours,
                    "needs_confirmation_count": needs_confirmation,
                    **backup,
                    "backup_preflight_error": blocked,
                    "scan_errors": scan_errors,
                    "overdue_reviews": overdue,
                    "stale_memories": stale_memories,
                    "oversized_memories": sum(i.code == "MEMORY_TOO_LARGE" for i in issues),
                    "near_duplicates": near_duplicates,
                    "lint_errors": errors,
                    "weekly_sweep": is_sunday,
                },
                ensure_ascii=False,
            )
        )
        return 0
    except Exception as exc:
        print(
            json.dumps(
                {
                    "wakeAgent": True,
                    "vault": vault_path.name,
                    "date": today,
                    "reason": "check_error",
                    "detail": f"{type(exc).__name__}: {exc}"[:240],
                },
                ensure_ascii=False,
            )
        )
        return 0


def main() -> int:
    vault = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_VAULT
    return check_vault(vault)


if __name__ == "__main__":
    raise SystemExit(main())
