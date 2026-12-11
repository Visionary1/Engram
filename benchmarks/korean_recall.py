"""Offline Korean recall benchmark. Run from a checkout with Python 3.11 or newer."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
REFERENCE_DATE = dt.date(2033, 4, 17)


def build_vault(vault, fixture):
    domain = fixture["domain"]
    cli = [sys.executable, "-B", "-m", "engram", "--vault", str(vault), "--no-embed"]
    subprocess.run([*cli, "init", "--domains", domain, "--no-git"], cwd=ROOT, check=True, stdout=subprocess.DEVNULL)
    timeline = fixture["timeline"]
    topic = timeline["topic"]
    notes = list(fixture["notes"])
    for i, (slug, value, date) in enumerate(timeline["events"]):
        # An old policy was edited today. File edit order is deliberately independent of enactment.
        notes.append({"slug": slug, "title": topic, "body": f"{topic} 표식은 {value}이다.",
                      "occurred_on": date, "updated": (REFERENCE_DATE - dt.timedelta(days=i)).isoformat()})
    for note in notes:
        folder = "dormant" if note.get("dormant") else "memories"
        path = vault / folder / domain / (note["slug"] + ".md")
        path.parent.mkdir(parents=True, exist_ok=True)
        fields = {"title": note["title"], "kind": "entity", "summary": note["title"],
                  "updated": note.get("updated", "2033-04-01")}
        for key in ("aliases", "occurred_on", "superseded_by"):
            if key in note:
                fields[key] = note[key]
        header = "\n".join(f"{key}: {json.dumps(val, ensure_ascii=False)}" for key, val in fields.items())
        body = note.get("padding", "") * 650 + note["body"]
        path.write_text(f"---\n{header}\n---\n{body}\n", encoding="utf-8")
    for command in ("build-atlas", "reindex"):
        subprocess.run([*cli, command], cwd=ROOT, check=True, stdout=subprocess.DEVNULL)


def serve(vault):
    # Freeze only the benchmark subprocess clock. The normal CLI owns the stdio transport.
    sys.path.insert(0, str(ROOT))
    from engram.cli import main

    class ReferenceDate(dt.date):
        @classmethod
        def today(cls):
            return cls.fromisoformat(REFERENCE_DATE.isoformat())

    with patch.object(dt, "date", ReferenceDate):
        return main(["--vault", str(vault), "--mode", "ro", "--no-embed", "mcp"])


def request(proc, method, params):
    msg = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    start = time.perf_counter_ns()
    proc.stdin.write(json.dumps(msg, ensure_ascii=False).encode() + b"\n")
    proc.stdin.flush()
    raw = proc.stdout.readline()
    elapsed = (time.perf_counter_ns() - start) / 1_000_000
    reply = json.loads(raw)
    if reply.get("id") != 1 or "error" in reply or reply["result"].get("isError"):
        raise RuntimeError(reply)
    return reply["result"], elapsed, len(raw)


def score(domain, case, hits, expected_date=None):
    category, query, slug, evidence, *obsolete = case
    top = hits[:3]
    gold = f"{domain}/{slug}" if slug else None
    def visible(row, sentence):
        return any(sentence in row.get(key, "") for key in ("body", "snippet"))

    matched = [row for row in hits if row["id"] == gold]
    supported = bool(evidence) and any(visible(row, evidence) for row in matched)
    grounded = category == "time" and bool(expected_date) and any(
        row.get("occurred_on") == expected_date and visible(row, evidence) for row in matched
    )
    top_ids = [row["id"] for row in top]
    obsolete_seen = any(visible(row, old) for old in obsolete for row in hits)
    return {"category": category, "query": query, "gold_id": gold, "gold_evidence": evidence,
            "top3": top_ids, "id_hit": gold in top_ids, "evidence": supported,
            **({"gold_occurred_on": expected_date, "time_grounded_evidence": grounded} if category == "time" else {}),
            "top3_evidence": any(row["id"] == gold and visible(row, evidence) for row in top),
            "superseded_only": obsolete_seen and not supported, "false_positive": gold is None and bool(hits)}


def quality(rows):
    answerable = [row for row in rows if row["gold_id"]]
    def rate(population, key):
        return sum(row[key] for row in population) / len(population) if population else None
    return {"top3_id_recall": rate(answerable, "id_hit"), "evidence_included_rate": rate(answerable, "evidence"),
            "top3_evidence_rate": rate(answerable, "top3_evidence"),
            "time_grounded_evidence_rate": rate([row for row in rows if row["category"] == "time"],
                                                "time_grounded_evidence"),
            "evidence_given_hit": rate([row for row in answerable if row["id_hit"]], "evidence"),
            "superseded_only_rate": rate([row for row in rows if row["category"] == "correction"], "superseded_only"),
            "no_answer_fp_rate": rate([row for row in rows if not row["gold_id"]], "false_positive")}


def evaluate(vault, fixture, repeats, details):
    build_vault(vault, fixture)
    event_dates = {slug: date for slug, _, date in fixture["timeline"]["events"]}
    timings, sizes, rows = [], [], []
    with subprocess.Popen([sys.executable, "-B", __file__, "--serve", str(vault)], cwd=ROOT,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        try:
            request(proc, "ping", {})
            for run in range(repeats):
                for index, case in enumerate(fixture["cases"]):
                    reply, ms, size = request(proc, "tools/call", {"name": "mem_context", "arguments": {"query": case[1]}})
                    data = json.loads(reply["content"][0]["text"])
                    if size > 9000 or data.get("scan_errors"):
                        raise RuntimeError(f"Unexpected response: {size} bytes, {data.get('scan_errors')}")
                    expected_date = event_dates[case[2]] if case[0] == "time" else None
                    row = score(fixture["domain"], case, data["hits"], expected_date)
                    if run == 0:
                        rows.append(row)
                    elif rows[index] != row:
                        raise RuntimeError(f"Unstable answer for {case[1]}")
                    timings.append(ms)
                    sizes.append(size)
        finally:
            proc.stdin.close()
    if proc.returncode:
        raise RuntimeError(f"MCP server exited with status {proc.returncode}")
    return {"queries": len(rows), "samples": len(timings), **quality(rows),
            "latency_ms": {"median": statistics.median(timings),
                           "p95": sorted(timings)[math.ceil(len(timings) * .95) - 1],
                           "variance_ms2": statistics.pvariance(timings)},
            "wire_bytes": {"median": statistics.median(sizes), "max": max(sizes)},
            "by_category": {k: quality([r for r in rows if r["category"] == k])
                            for k in sorted({row["category"] for row in rows})}, **({"cases": rows} if details else {})}


def engine_identity():
    # An exported source tree has no commit metadata. Its content digest still identifies the code.
    source = hashlib.sha256()
    for path in sorted((ROOT / "engram").rglob("*.py")):
        source.update(path.relative_to(ROOT).as_posix().encode() + b"\0")
        source.update(hashlib.sha256(path.read_bytes()).digest())
    identity = {"engine_source_sha256": source.hexdigest(), "engine_commit": None, "engine_diff_sha256": None}
    try:
        checkout = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=ROOT, capture_output=True, text=True)
    except FileNotFoundError:
        return identity
    if checkout.returncode == 0 and Path(checkout.stdout.strip()).resolve() == ROOT:
        identity["engine_commit"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        delta = subprocess.check_output(["git", "diff", "--no-ext-diff", "--binary", "HEAD", "--", "engram"], cwd=ROOT)
        if delta:
            identity["engine_diff_sha256"] = hashlib.sha256(delta).hexdigest()
    return identity


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--split", choices=("dev", "holdout", "all"), default="dev")
    parser.add_argument("--details", action="store_true", help="Include per-query gold labels and returned IDs")
    parser.add_argument("--serve", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve:
        return serve(args.serve)
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    fixture_bytes = (HERE / "korean_recall_cases.json").read_bytes()
    fixtures = json.loads(fixture_bytes)
    identity = engine_identity()
    with tempfile.TemporaryDirectory() as directory:
        report = {split: evaluate(Path(directory) / split, fixture, args.repeats, args.details)
                  for split, fixture in fixtures.items() if args.split in (split, "all")}
    command = f"python3 benchmarks/korean_recall.py --split {args.split} --repeats {args.repeats}"
    if args.details:
        command += " --details"
    print(json.dumps({"reference_date": REFERENCE_DATE.isoformat(), "repeats": args.repeats,
                      **identity, "fixture_sha256": hashlib.sha256(fixture_bytes).hexdigest(),
                      "evaluator_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                      "command": command, "splits": report},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    raise SystemExit(main())
