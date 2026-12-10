# Daily consolidation

Run this prompt once per day with one designated writer that can edit the vault and use Git. Supply the vault path and the review date.

1. Read HORIZON.md, inspect the pending JSON files in captures/inbox/ and check the current Git changes. Work on a fixed batch of capture IDs so new arrivals remain pending.
2. For each item, search for related notes. Merge supported facts into the matching Markdown under nodes/ or models/. Record the source, updated date and any review deadline. Preserve conflicting evidence and mark decisions needing confirmation.
3. Update HORIZON.md when priorities change. Regenerate MAP.md with `engram --vault "$VAULT" --no-embed build-map` and check `engram --vault "$VAULT" --no-embed lint`.
4. After validation, move only the captures covered by the edits into captures/processed/. Stage the intended notes, map and processed records together. Review the diff and commit to the vault. If interrupted, reconcile the capture IDs and Git status before retrying.
