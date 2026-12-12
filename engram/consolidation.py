"""Read-only Dreaming batch checks. Candidate pairs are leads for review only."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
from collections import Counter, defaultdict
from heapq import nsmallest
from pathlib import Path

from .dreaming_check import _oldest_fresh_hours
from .types import DocRecord, TraceRecord
from .vault import (
    extract_wikilinks, is_valid_source_trace_id, iter_markdown_lines, iter_markdown_segments,
    open_vault_dir, open_vault_file, parse_frontmatter,
    safe_read_text, scan_memories_with_errors, scan_traces_with_errors, vault_generation_lock,
)


PAIR_LIMIT = 50


class CheckError(Exception):
    pass


def _validate_ids(ids: list[str]) -> None:
    if any(not is_valid_source_trace_id(i) or not re.fullmatch(r"\w[\w.-]*", i) for i in ids):
        raise CheckError("invalid trace ID")
    if len(ids) != len(set(ids)):
        raise CheckError("duplicate trace ID")


def _unique_fields(pairs: list[tuple]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise CheckError("duplicate trace field")
    return fields


def _signals(item: TraceRecord | DocRecord):
    if isinstance(item, TraceRecord):
        text = item.text
        entities = (*item.entities, *extract_wikilinks(text))
    else:
        text = item.active_body
        entities = (item.id, *item.links)
    words = re.findall(r"\w+", text.casefold())
    keys = {("entity", name.strip().casefold()) for name in entities}
    keys.add(("exact", text.strip()))
    for left, right in zip(words, words[1:]):
        if len(left) >= 2 and len(right) >= 2 and left.isalpha() and right.isalpha():
            keys.add(("phrase", left, right))
    return keys, len(words) <= 12


def _ranked_pairs(fresh: list[TraceRecord], active: list[DocRecord]):
    # Store postings only for keys seen in this batch. Bound working pairs to one trace.
    rows = [*fresh, *active]
    postings = defaultdict(list)
    batch_keys, short = [], []
    for index, row in enumerate(rows):
        keys, brief = _signals(row)
        short.append(brief)
        if index < len(fresh):
            batch_keys.append(keys)
        for key in keys:
            if index < len(fresh) or key in postings:
                postings[key].append(index)

    for i, keys in enumerate(batch_keys):
        matches = defaultdict(Counter)
        for key in keys:
            # Ignore repeated boilerplate, even across many long documents.
            if key[0] == "phrase" and len(postings[key]) > max(3, len(rows) // 10):
                continue
            for j in postings[key]:
                if j > i:
                    matches[j][key[0]] += 1
        for j, counts in matches.items():
            other = rows[j]
            memory = isinstance(other, DocRecord)
            exact = bool(counts["exact"])
            link = memory and ("entity", other.id.casefold()) in keys
            shared = bool(counts["entity"])
            high = fresh[i].stakes == "high" or (not memory and other.stakes == "high")
            overlap = counts["phrase"]
            if not (exact or shared) and overlap < (1 if short[i] and short[j] else 4):
                continue
            basis = "exact" if exact else "link" if link else "entity" if shared else "phrase"
            rank = (not exact, not link, not high, not shared, -overlap, i, j)
            yield rank, {
                "basis": basis,
                "traces": [fresh[i].trace_id] if memory else [fresh[i].trace_id, other.trace_id],
                "memories": [other.id] if memory else [],
            }


def _before(fresh: list[TraceRecord], active: list[DocRecord]) -> dict:
    pairs = nsmallest(PAIR_LIMIT + 1, _ranked_pairs(fresh, active)) if fresh else []
    candidates = [pair for _, pair in pairs]
    return {
        "ids": [t.trace_id for t in fresh],
        "direct": [t.trace_id for t in fresh if t.origin_tier == "direct"],
        "radar": [t.trace_id for t in fresh if t.origin_tier == "radar"],
        "high": [t.trace_id for t in fresh if t.stakes == "high"],
        "candidates": candidates[:PAIR_LIMIT], "truncated": len(candidates) > PAIR_LIMIT,
    }


def _pending(compass: str) -> Counter:
    pending = Counter()
    inside = False
    for line, literal in iter_markdown_lines(compass):
        if literal:
            continue
        if re.match(r"^ {0,3}#{1,6}(?:\s|$)", line):
            inside = line.strip().casefold() == "## needs confirmation"
        elif inside:
            match = re.fullmatch(r" {0,3}[-*+]\s+(\S+)\s+(.+)", line.rstrip())
            if not match:
                continue
            reason = "".join(s for s, hidden in iter_markdown_segments(match[2]) if not hidden).strip()
            if re.search(r"\w", reason) and reason.casefold() not in {"none", "(none)"}:
                pending[match[1]] += 1
    return pending


def _after(root: Path, ids: list[str], active: list[DocRecord], compass: str) -> dict:
    pending = _pending(compass)
    linked = defaultdict(list)
    batch = set(ids)
    for doc in active:
        matches = batch.intersection(doc.source_trace_ids)
        if not matches:
            continue
        # load_memory normalizes unknown status and drops repeated source IDs.
        meta, _ = parse_frontmatter(safe_read_text(root, root / doc.rel_path))
        if (meta.get("status", "active") != "active" or
                meta.get("source_trace_ids") != list(doc.source_trace_ids)):
            raise CheckError(f"invalid active source metadata in {doc.rel_path}")
        for trace_id in sorted(matches):
            linked[trace_id].append(doc.id)
    for trace_id in ids:
        if pending[trace_id] + int(trace_id in linked) != 1:
            raise CheckError(f"missing or ambiguous outcome for {trace_id}")
    return {"linked": dict(linked), "pending": [i for i in ids if pending[i]]}


def _fingerprint(root: Path, traces: list[TraceRecord], previous: list[TraceRecord],
                 active: list[DocRecord], compass: str) -> str:
    _oldest_fresh_hours(traces, dt.datetime.now(dt.timezone.utc))
    batch = {t.trace_id for t in traces}
    links = sorted((d.id, key) for d in active for key in d.source_trace_ids if key not in batch)
    pending = sorted((key, n) for key, n in _pending(compass).items() if key not in batch)
    digest = hashlib.sha256(json.dumps([links, pending]).encode())
    for old in sorted(previous, key=lambda t: t.trace_id):
        with open_vault_file(root, root / old.rel_path) as fh:
            digest.update(hashlib.sha256(fh.read()).digest())
    digest.update(b"\0batch\0")
    for t in sorted(traces, key=lambda trace: trace.trace_id):
        with open_vault_file(root, root / t.rel_path) as fh:
            payload = fh.read()
        # The search reader tolerates missing IDs and unknown origin tiers.
        raw = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_fields)
        if (not isinstance(raw, dict) or raw.get("trace_id") != t.trace_id
                or "unknown" in (t.origin_tier, t.stakes)
                or raw.get("origin_tier") != t.origin_tier or raw.get("stakes") != t.stakes
                or raw.get("entities", []) != list(t.entities)
                or not isinstance(raw.get("text"), str) or raw["text"].strip() != t.text):
            raise CheckError(f"invalid trace metadata in {t.rel_path}")
        digest.update(t.trace_id.encode("utf-8") + b"\0" + hashlib.sha256(payload).digest())
    return digest.hexdigest()


def check(root: Path, ids: list[str] | None, fingerprint: str | None) -> dict:
    _validate_ids(ids or [])
    with vault_generation_lock(root):
        for bucket in ("memories", "traces/fresh", "traces/settled"):
            with open_vault_dir(root, root / bucket):
                pass
        compass = safe_read_text(root, root / "COMPASS.md")
        memories, errors = scan_memories_with_errors(root)
        fresh, new_errors = scan_traces_with_errors(root)
        settled, old_errors = scan_traces_with_errors(root, settled=True)
        for error in errors + new_errors + old_errors:
            raise CheckError(f"{error.code} in {error.path}")
        active = [d for d in memories if d.status == "active"]
        fresh.sort(key=lambda t: t.trace_id)
        batch = set(ids) if ids is not None else {t.trace_id for t in fresh}
        archived = [t for t in settled if t.trace_id in batch]
        _validate_ids([t.trace_id for t in fresh + settled])
        if ids is None:
            if batch.intersection(_pending(compass)) or any(batch.intersection(d.source_trace_ids) for d in active):
                raise CheckError("fresh batch already has recorded outcomes")
            return {"fingerprint": _fingerprint(root, fresh, settled, active, compass), **_before(fresh, active)}
        missing = batch.difference(t.trace_id for t in archived)
        if missing:
            raise CheckError("not settled: " + ", ".join(sorted(missing)))
        previous = [t for t in settled if t.trace_id not in batch]
        if _fingerprint(root, archived, previous, active, compass) != fingerprint:
            raise CheckError("batch fingerprint mismatch")
        result = _after(root, ids, active, compass)
        for trace in archived:
            if trace.stakes == "high" and trace.trace_id not in result["pending"]:
                raise CheckError(f"high stakes require confirmation for {trace.trace_id}")
        return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    before = commands.add_parser("before", help="inspect fresh IDs and possible overlaps")
    before.set_defaults(ids=None, fingerprint=None)
    after = commands.add_parser("after", help="verify the same batch after consolidation")
    after.add_argument("--fingerprint", required=True, help="SHA-256 fingerprint returned by before")
    after.add_argument("--ids", nargs="+", required=True, action="extend",
                       help="all IDs from before, space-separated")
    for command in (before, after):
        command.add_argument("--vault", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = check(args.vault, args.ids, args.fingerprint)
    except CheckError as exc:
        result = {"ok": False, "error": str(exc)}
    except (OSError, ValueError, RecursionError) as exc:
        result = {"ok": False, "error": f"vault scan failed ({type(exc).__name__})"}
    else:
        result["ok"] = True
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
