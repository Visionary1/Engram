# Working with Engram

- Start a session with `mem_context` to read the overview and recent pending captures. When a topic is known, pass `orient: true` and `query` together. Include a domain to see its map section.
- Search with `query` or pass known record IDs in `ids` to read them together. The default response limit is 9,000 bytes. Search hits include the review date when one is recorded. For a canonical note's full metadata, including its source reference, use `engram --vault "$VAULT" --no-embed read ID` or ask the designated writer to verify it.
- In `capture` or `rw` mode, use `mem_capture` for one lasting observation at a time. Choose `fact`, `preference`, `thread`, `thought`, `workflow`, or (`rw` only) `decision`. Use `rw` for high-stakes records. For repeatable steps use `kind: "workflow"`. When a conversation establishes the record, supply its short, single-line identifier as `source_chat`. Use `source_ref` on canonical notes for file or document evidence. Keep credentials out of captures.
- Leave canonical Markdown edits to the designated Dreaming writer. A capture is searchable while it waits in the inbox.

For a bounded session overview, run `engram --vault "$VAULT" digest`. Check the listed workflow IDs and recent notes before reusing a procedure.
