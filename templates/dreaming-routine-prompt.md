# Daily consolidation

Run this prompt once per day with one designated writer that can edit the vault and use Git. Supply the vault path and the review date.

1. Read `COMPASS.md`, inspect the JSON files in `traces/fresh/` and check the current Git changes. Record the `trace_id` of each trace in this batch so later arrivals stay fresh.
2. For each item, search for related notes. Merge supported facts into the matching memory under `memories/` or lens under `lenses/`. Record the source, updated date and any review deadline. Preserve conflicting evidence and mark decisions needing confirmation. For a new material decision or correction, optionally list the supporting trace IDs in the note’s YAML `source_trace_ids`. Carry still-valid sources into a merged conclusion. When retracting a claim, keep its evidence in History and cite the evidence for the replacement separately. Repeated reports from one source count once.
3. Update `COMPASS.md` when priorities change. Regenerate `ATLAS.md` with `engram --vault "$VAULT" --no-embed build-atlas` and check `engram --vault "$VAULT" --no-embed lint`.
4. After validation, move only the traces covered by the edits into `traces/settled/`. Stage the intended notes, atlas and settled traces together. Review the diff and commit to the vault. If interrupted, reconcile the trace IDs and Git status before retrying.
