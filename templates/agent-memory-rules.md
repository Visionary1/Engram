# Working with Engram

- Start a session with `mem_context` to read the overview and summaries of fresh traces. When a topic is known, pass `orient: true` and `query` together. Pass `domain` for its atlas section or `include_atlas: true` for the full atlas. Pass `include_fresh: false` to skip the summaries.
- Search with `query` or pass known record IDs in `ids` to read them together. A result's `source_type` identifies a canonical `memory` or a `trace`. The default response limit is 9,000 bytes. Search hits include the review date when one is recorded. For a canonical note's full metadata, including its source reference, use `engram --vault "$VAULT" --no-embed read ID` or ask the designated writer to verify it.
- In `capture` or `rw` mode, use `mem_capture` for one lasting observation at a time. Choose `fact`, `preference`, `thread`, `thought`, `workflow`, or (`rw` only) `decision`. Use `rw` for high-stakes records. For repeatable steps use `kind: "workflow"`. When a conversation establishes the record, supply its short, single-line identifier as `source_chat`. Use `source_ref` on canonical notes for file or document evidence. Keep credentials out of traces.
- Leave canonical Markdown edits to the designated Dreaming writer. A fresh trace is searchable in `traces/fresh/` before consolidation.

For a bounded session overview, run `engram --vault "$VAULT" digest`. Check the listed workflow IDs and recent notes before reusing a procedure.
