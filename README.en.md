# Engram

[한국어](README.md)

**Engram lets AI agents save and search shared memories in one folder on your computer.**

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/shared-memory-en-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/shared-memory-en-light.svg">
  <img alt="A planning agent saves Friday as the API draft review date. In a new chat, a coding agent finds the record and answers Friday." src="docs/assets/shared-memory-en-light.svg" width="100%">
</picture>

Connect both agents to the same memory folder, called a vault. The coding agent can then look up the review date saved by the planning agent. Only what you or an agent saves goes into the vault.

- **Search right away.** Find new records by keyword before anyone reviews them.
- **Write in parallel.** Each agent adds a separate file. One designated writer reviews the evidence and updates shared notes.
- **See what changed.** Read reviewed notes as plain Markdown. Use Git to compare or restore committed versions.

---

## What does a memory vault look like?

Keep the Engram source code and your memories in separate folders. The memory folder (`$VAULT`) holds both the **original records** agents save and the **canonical notes** they use as a shared reference after review.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-en-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture-en-light.svg">
  <img alt="The vault holds original records in traces/ and reviewed notes in memories/. COMPASS.md lists current priorities and ATLAS.md indexes active notes." src="docs/assets/architecture-en-light.svg" width="100%">
</picture>

<details>
<summary>See the full vault layout</summary>

```text
$VAULT/
├── COMPASS.md          Current priorities and open questions
├── ATLAS.md            Index of active notes and decision criteria
├── traces/
│   ├── fresh/          Original records awaiting review (JSON)
│   └── settled/        Original records kept after review
├── memories/
│   └── projects/       Example topic folder for canonical notes
├── lenses/             Reusable decision criteria
├── dormant/            Retired notes
├── .index/             Rebuildable search index
└── .git/               History of committed files
```

In a new vault, the quickstart creates empty `projects/`, `fresh/`, and `settled/` folders. The first capture adds a JSON file under `traces/fresh/`. Building the search index creates `.index/engram.db`. Only after review would the writer create a note such as `memories/projects/api-review.md`.

</details>

### How `COMPASS.md` and `ATLAS.md` differ

- **What needs attention?** The designated writer keeps priorities and open questions in `COMPASS.md`. If two records disagree about Friday versus Monday, the writer flags the question here.
- **Where is the reviewed note?** Run `build-atlas` to rebuild `ATLAS.md` from active topic notes and decision criteria. Unreviewed records are searchable but stay out of this index.

---

## How new records become shared notes

When the planning agent saves the API draft review date, Engram adds a file to `traces/fresh/`. The coding agent can find it right away.

During **Dreaming**, one designated agent checks the evidence and decides what belongs in shared notes. Run [the daily Dreaming prompt](templates/dreaming-routine-prompt.md) manually or schedule it in your agent runner.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/dreaming-en-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/dreaming-en-light.svg">
  <img alt="New records are searchable immediately. During Dreaming one agent checks the evidence, updates notes with verified routine information and flags uncertain or high-stakes records for human review." src="docs/assets/dreaming-en-light.svg" width="100%">
</picture>

1. **Check the evidence.** The designated agent compares new records with existing notes to see who set the date and why.
2. **Update the note or flag a question.** If the evidence confirms Friday, the agent adds the date and the original record ID to the project note. Uncertain, conflicting or high-stakes records go under `Needs Confirmation` in `COMPASS.md` for human review.
3. **Keep the originals.** The agent moves reviewed records unchanged from `traces/fresh/` to `traces/settled/`, rebuilds `ATLAS.md`, checks for missing records and commits the originals and updated notes together in Git.

---

## When is Engram a good fit?

Use Engram when you switch between AI tools on one computer and want to carry decisions across chats. You can trace decisions back to their sources and run `lint` to find overdue reviews and broken links. Real-time editing across devices requires a separate sync tool.

<details>
<summary>Compare built-in memory, vector search and direct Markdown editing</summary>

| Approach | Storage and search | Multi-agent concurrency | History and freshness checks |
| :--- | :--- | :--- | :--- |
| Platform memory | Stored inside a vendor service and viewed in that app | Hard to share memory across tools on different platforms | Inspection, editing, and export vary by service |
| Vector search | Ranks document chunks by embedding similarity | Concurrent writes and canonical merging depend on the implementation | Source retention, versioning, and review deadlines are left to custom code |
| Direct agent Markdown edits | Agents read and edit shared Markdown files directly | Requires custom conflict rules when two agents edit the same file | Git tracks revisions, but deadline and broken-link checks are separate |
| **Engram** | **Searches local Git canonical notes and fresh traces together** (words, trigrams, aliases, links, optional embeddings) | **Agents append separate traces and one designated writer merges canonical notes** | **Git audits and restores history, while `lint` checks review dates, stale notes, and broken links** |

</details>

---

## Five-minute quickstart and first success check

### Requirements

You need macOS or Linux with **Python 3.11 or later**, **Git**, and **SQLite built with FTS5 and the trigram tokenizer**. Pip may fetch build tools during installation, while the installed engine runs on the Python standard library alone.

### Step 1: Install, capture your first trace, and verify search

From the Engram source repository root, save the Friday review and search for it locally. The example disables external embedding requests. Choose a new, empty folder for `$VAULT`.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
VAULT="$HOME/Memory/engram-demo"
engram --vault "$VAULT" --no-embed init --domains projects
engram --vault "$VAULT" --no-embed capture "Review the API draft on Friday" --domain projects
engram --vault "$VAULT" --no-embed recall "API draft"
engram --vault "$VAULT" --no-embed build-atlas
engram --vault "$VAULT" --no-embed lint
```

**Check the first run**

Look for an `id` in the `recall` results matching the `trace_id` from `capture`, with `"source_type": "trace"`. You should find one JSON file under `traces/fresh/`. Both `build-atlas` and `lint` should exit successfully.

If you save the same sentence again and see `"deduped": true`, Engram has recognized a duplicate. It returns the existing record's `matched_id` without writing a second file.

### Step 2: Connect your AI agents (MCP)

MCP (Model Context Protocol) lets AI agents invoke Engram's local read and capture tools directly. Replace both absolute paths below with your virtual environment `engram` executable and vault directory, and set `--mode` to `ro` (read and search), `capture` (add ordinary traces), or `rw` (also record decisions and high-stakes traces).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/mcp-en-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/mcp-en-light.svg">
  <img alt="Planning and coding tools each use a local Engram MCP server to access the same vault." src="docs/assets/mcp-en-light.svg" width="100%">
</picture>

**OpenBot** local MCP server configuration:

```json
{
  "name": "engram",
  "transport": "stdio",
  "command": "/absolute/path/to/.venv/bin/engram",
  "args": ["--vault", "/absolute/path/to/vault", "--mode", "capture", "--no-embed", "mcp"]
}
```

**Codex** user configuration in `config.toml` ([Codex MCP configuration](https://developers.openai.com/codex/mcp/)):

```toml
[mcp_servers.engram]
command = "/absolute/path/to/.venv/bin/engram"
args = ["--vault", "/absolute/path/to/vault", "--mode", "capture", "--no-embed", "mcp"]
```

**Claude Desktop** (`claude_desktop_config.json`) and **Cursor** (`.cursor/mcp.json`) configuration ([Claude Desktop setup](https://py.sdk.modelcontextprotocol.io/get-started/real-host/) / [Cursor setup](https://cursor.com/guides/coding-agent-mcp)):

```json
{
  "mcpServers": {
    "engram": {
      "command": "/absolute/path/to/.venv/bin/engram",
      "args": ["--vault", "/absolute/path/to/vault", "--mode", "capture", "--no-embed", "mcp"]
    }
  }
}
```

After connecting, call `mem_context` with no arguments to confirm the vault overview loads cleanly.

### Step 3: Add daily operations templates

Three ready-to-use templates bring Engram into daily multi-agent workflows:

- **Agent memory rules** ([memory rules](templates/agent-memory-rules.md)): Add to your agents' instructions so they orient with `mem_context`, shortlist with `view: "summary"`, read records by `ids`, page long bodies via `next_cursor` -> `cursor`, and persist durable facts with `mem_capture` (putting an existing canonical ID in `entities` for updates).
- **Daily consolidation (Dreaming)** ([the daily Dreaming prompt](templates/dreaming-routine-prompt.md)): Assign to one designated writer and schedule it in your agent runner. Covers `before`/`after` batch verification, preserving existing evidence and pending items, queueing high-stakes (`stakes: high`) or uncertain records for confirmation, and running a preflight check when backups are configured.
- **Restore-verified backups** ([backup example](templates/backup-example.sh)): Targets three Git repositories under `ENGRAM_MEMORY_ROOT` (`personal`, `work`, and a trusted engine checkout `.engram`). Create an initial commit in each, commit changes except fresh traces, set a separate `ENGRAM_BACKUP_ROOT`, and run the script; it publishes a backup only after restoring and verifying it in a temporary directory.

---

## Permissions, local logs, and external requests

- **MCP modes vs. filesystem access**: `--mode` (`ro`, `capture`, `rw`) limits the operations available through the MCP server. Manage filesystem permissions separately in your host environment so only the designated writer can edit canonical Markdown files.
- **External transmission (optional embeddings)**: By default, if `GEMINI_API_KEY` is present in your environment, search can send queries and `reindex` can send documents and fresh traces needing vectors to the Google Gemini API. To block all embedding requests from Engram, pass `--no-embed` to capture, reindex, search, and every MCP server launch. Opt individual sensitive notes out by adding `no_embed: true` in frontmatter. Tool results still go to your calling AI app, whose own settings govern what reaches its model.
- **Optional MCP local log (off by default)**: Enable local MCP logging either by setting `ENGRAM_TELEMETRY_LOG=1` or by creating `.index/.telemetry_enabled` in the vault. Engram appends entries to `.index/telemetry.jsonl` and keeps the previous rotated file as `.index/telemetry.prev.jsonl`. Beyond performance metrics, logs can record sensitive details from successful calls, including search queries, IDs, and previews of saved bodies. Even an MCP server running in `ro` mode can write to this log if it has write permission to an existing `.index` directory. To stop logging, unset `ENGRAM_TELEMETRY_LOG` and remove `.index/.telemetry_enabled`; existing log files remain on disk. This log stays local under `.index/` and is separate from external API requests above.

---

## Advanced configuration and detailed reference

<details>
<summary>Detailed reading, search, pagination, and verification rules (mem_context, mem_capture)</summary>

### Response budget and call patterns

`mem_context` returns **up to 9,000 bytes per call by default**. Set `max_bytes` to adjust the limit from 2,000 to 32,000 bytes.

| Call pattern | Key arguments | What it returns |
| :--- | :--- | :--- |
| **Orient** | No arguments (`include_atlas`, `domain`, `include_fresh` optional) | Current focus from `COMPASS.md`, lenses (`lenses/`), up to 10 procedures (`workflow`), per-domain document counts (up to 4 recent IDs per domain), and summaries of recent fresh traces |
| **Search** | `query` (`orient: true`, `kind`, `view`, `search` optional) | By default, bodies for up to the top 3 hits plus short snippets for the rest (long bodies center around matching passages). Set `view: "summary"` to shortlist candidates compactly |
| **Direct read** | Up to 10 `ids` (`include_history: true`, `view`, `cursor` optional) | Fresh traces and canonical notes (active notes include up to 3 `related_fresh_ids`), or archived `dormant/` notes and settled traces when `include_history: true`; shortened bodies set `body_truncated` |

- **Orient options**: When no usable index exists, orientation falls back to atlas order. Pass `include_atlas: true` for the full directory (`ATLAS.md`), pass `domain` for one domain's section, or add `orient: true` alongside `query` to get the overview and search hits in one call.
- **Shortlisting and paginated reads**: Use `view: "summary"` to shortlist candidates, then fetch up to 10 records with `ids` alone (without `query`). When a long body is cut short, request that single ID alone in `detail` view without `query` or `orient`. Pass `items[0].next_cursor` unchanged as `cursor` on the next call while keeping the same ID and `include_history` setting, join consecutive `body` segments directly with no separator, stop once `next_cursor` is absent, and restart from the beginning if the record changes. Pass `include_history: true` to read archived `dormant/` notes or settled original traces by ID.
- **Search modes and fresh records**: Search combines word matching, three-character sequences (trigrams), spacing-insensitive lookup, and bilingual aliases listed in frontmatter, and fresh traces are searchable by words and related passages even before `reindex`. When embeddings are enabled, reciprocal rank fusion (RRF) merges lexical and semantic rankings; MCP search still defaults to `search: "auto"`, which skips external calls on some strong local matches. Choose `search: "lexical"` for local matching only, `search: "hybrid"` to request semantic search when configured, or `--no-embed` to block all embedding requests. Pass `--hops 1` to CLI `recall` to traverse document links one hop. When both fresh decisions and canonical notes exist, inspect them together; neither recency nor a link implies automatic approval or unconditional priority over the canonical note.
- **Verification fields and explicit trace links**: Before relying on a note, check `review_by`, `status`, and `superseded_by` (when present); on traces, check `origin_tier` and `stakes`. Including an existing canonical note's exact ID in `mem_capture`'s `entities` surfaces up to 3 unconsolidated related traces in `related_fresh_ids` when reading that active canonical note by ID. Setting `include_fresh: false` omits both those links and fresh overview summaries.

</details>

<details>
<summary>CLI commands (11), MCP tools (2), workflows, index, and lint reference</summary>

### CLI commands (11) and MCP tools (2)

| Interface | Names | Purpose |
| :--- | :--- | :--- |
| CLI | `init`, `orient`, `digest` | Initialize a vault, read overview and directory (`orient --include-atlas`), print bounded session summary |
| CLI | `recall`, `read`, `capture` | Search vault (`--hops 1` follows links), read by ID, append a fresh trace to `traces/fresh/` |
| CLI | `build-atlas`, `reindex`, `lint` | Regenerate `ATLAS.md`, sync or rebuild SQLite index, validate deadlines and structure |
| CLI | `check-embed`, `mcp` | Verify embedding API connectivity and models, run stdio JSON-RPC MCP server |
| MCP | `mem_context`, `mem_capture` | Get an overview, search, read summaries, and page through records (all modes); append fresh traces in `capture` and `rw` modes only |

### Repeatable procedures (`workflow`), session digests (`digest`), and index rebuilds

Save a repeatable checklist and print a compact Markdown summary (default 20 lines, 1,200 bytes; configurable via `--max-lines` and `--max-bytes`) for session-start instructions. In the Python API only, use `build_digest(..., include_fresh_count=False)` to omit the fresh trace count.

```sh
engram --vault "$VAULT" --no-embed capture "Run tests and record the results before release." --kind workflow --source-chat release-meeting
engram --vault "$VAULT" digest --title "Session notes"
```

Rebuild the SQLite index (`.index/engram.db`) from scratch while reusing valid cached embeddings:

```sh
engram --vault "$VAULT" --no-embed reindex --rebuild
```

- **SQLite index schema version 7**: Engram compares file metadata to re-read only changed files. On vaults with an older schema, read-only queries run non-destructively without modifying disk index files or journals and merge pending changes in memory. Upgrading to schema v7 with a write-capable `reindex` preserves both document and query embedding caches. If index updates are deferred during capture, the response reports the reason in `index_error`.

### Provenance, event dates (`occurred_on`), and `lint` checks

- **Provenance**: Record supporting trace IDs in canonical frontmatter such as `source_trace_ids: [trc_example]` (replace with real IDs). If trimmed by budget, `source_trace_ids_omitted` reports how many were left out. Use `source_chat` (a single-line conversation ID up to 200 characters) on traces and `source_ref` on canonical notes for file citations. When merging conclusions, carry forward only still-valid evidence, keep retracted evidence in `History`, and count repeated reports of the same source once.
- **Event-dated recall**: For a note tied to a single calendar day or month, set `occurred_on: 2031-03-12` or `occurred_on: 2031-03` (omit when uncertain or covering multiple events). Queries like "last month gate procedure" boost matching event dates among relevant candidates. Keep `updated` for edits and `review_by` for review deadlines.
- **Vault health checks (`lint`, exits with code `1` on errors)**:
  - Deadlines and structure: overdue or missing required `review_by` dates, broken internal links, malformed frontmatter
  - Staleness: active notes without a review date not updated for more than 90 days (180 days for lenses)
  - Size and duplicates: overlong summaries, `COMPASS.md` exceeding 60 lines, potential duplicates among documents with comparable embeddings
  - Body cap warning: active memories or lenses exceeding 12,000 UTF-8 bytes emit `MEMORY_TOO_LARGE` (excluding `## History`). Keep an overview in the main note and link detailed steps in separate notes. This warning alone does not trigger Dreaming.

</details>

<details>
<summary>Optional semantic search (embeddings) and custom providers</summary>

Enable semantic embeddings when you want to find conceptually related records even when exact wording differs. Cached query vectors are reused without repeat API calls, and read-only servers read the existing cache.

### Start locally without embeddings
Place the global `--no-embed` flag before the subcommand in CLI and MCP arguments. Word search, trigrams, spacing-insensitive matching, bilingual aliases, and link hops (`--hops`) all work offline with no API key.

### Enable the built-in Gemini adapter
The built-in adapter (`engram/embeddings.py`, `GeminiEmbedder`) targets the Google Gemini API. Supply `GEMINI_API_KEY` via your secret manager or pass a key file with `--api-key-file`, and verify on a sample vault first:

```sh
engram --vault "$VAULT" check-embed
engram --vault "$VAULT" reindex
engram --vault "$VAULT" recall "API review schedule"
```

Override the model or dimensions with `--embed-model` and `--embed-dim`. Semantic embeddings for new traces are generated when you run `reindex`.

### Connect OpenAI, Ollama, or another provider
Using another embedding provider requires replacing the Python adapter that converts text into normalized vectors.

1. Following `GeminiEmbedder` in `engram/embeddings.py`, write an adapter taking `EmbedConfig` with `embed(text)` for single queries and `embed_batch(texts, *, batch_size=20)` for records. Return one vector per input in order, validate dimension and non-zero finite values, normalize with `normalize_vector`, return `array.array("f")`, and raise `EmbeddingError` on failure.
2. Wire your adapter into `EngramIndex` in `engram/index.py`. Because `check-embed` constructs its adapter separately in `engram/cli.py` and calls `api_key()`, `list_embedding_models()`, and `embed(text)`, wire it there too if you want diagnostics to match.
3. Document vectors are cached under `(content_hash, model, dim)` without a separate provider field. Use a distinct model identifier per provider and revision, map it inside your adapter, and run `reindex` with matching `--embed-model` and `--embed-dim` flags so old vectors are not reused.

</details>

<details>
<summary>Offline Korean one-turn recall benchmark details (occurred_on experiment)</summary>

To evaluate the effect of `occurred_on`, we ran an offline Korean one-turn recall benchmark with embeddings off (`--no-embed`, default 9,000-byte budget). Full methodology and raw metrics live in [Korean one-turn recall results](benchmarks/korean-recall-results.md) (Korean).

| Stage | Split | Top-3 answer recall | Temporal top-3 recall | Temporal evidence and date | Median latency |
| :--- | :--- | ---: | ---: | ---: | ---: |
| Baseline (before `occurred_on`) | dev | 7/11 | 2/6 | 0/6 | 1.243ms |
| Baseline (before `occurred_on`) | holdout | 8/11 | 3/6 | 0/6 | 1.314ms |
| After `occurred_on` (P2) | dev | **11/11** | **6/6** | **6/6** | **1.280ms** |
| After `occurred_on` (P2) | holdout | **11/11** | **6/6** | **6/6** | **1.270ms** |

In that experiment, adding `occurred_on` raised temporal top-3 recall from `2/6` and `3/6` to `6/6` on both splits, lifted overall top-3 recall to `11/11`, and held median latency around `1.28ms` (p95 `2.089-2.177ms`). These figures are scoped strictly to that offline `occurred_on` experiment on small synthetic vaults with 14 questions per split (11 answerable, 6 temporal); they do not benchmark later features and should not be generalized directly to large production vaults or networked embedding latency.

</details>

---

## Tests and license

Run the full test suite from the repository root as a regular user:

```sh
python3 -m unittest discover -s tests
```

Licensed under the [MIT license](LICENSE).
