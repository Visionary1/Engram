# Engram

[한국어](README.md)

**A local-first, Git-backed, single-writer memory system shared by multiple AI agents without losing context or clobbering notes.**

With Engram, a decision you make with one agent yesterday is immediately searchable by another today. Durable knowledge stays on your computer as plain Markdown files, with Git tracking every revision transparently.

- **Local Git canonical vault**: Plain Markdown notes you can read, edit, diff, and roll back yourself.
- **Multi-agent sharing without canonical clobbering**: Agents append isolated trace files, while one designated writer consolidates canonical notes.
- **Zero third-party runtime dependencies**: After installation, runtime needs only the Python standard library, Git, and SQLite.

## What is Engram?

Working with AI agents regularly surfaces three recurring failures.

- **Context lost across sessions**: Rules, preferences, or project decisions agreed yesterday vanish the moment you open a new chat.
- **Conflicting memories across agents**: Once you run a coding assistant, research helper, and planner together, their memories drift apart or concurrent edits overwrite earlier notes.
- **Platform lock-in**: Built-in platform memory differs by vendor in how you inspect, edit, or export records, making provenance and migration hard.

An **AI memory system** is a shared notebook that agents consult before starting work and update with durable decisions. **Engram** separates capture from curation cleanly. Multiple agents append fresh traces during work, and one designated writer checks the evidence before updating the **canonical notes** (the authoritative Markdown documents future sessions rely on).

## How does it work?

Engram runs a **three-stage split read/write lifecycle (CQRS)**.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-en-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture-en-light.svg">
  <img alt="Agents search fresh traces alongside canonical notes in Engram. One writer checks evidence, updates notes and flags uncertain records for review. Readers can page through long records. Optional backups are tested by restoring them." src="docs/assets/architecture-en-light.svg" width="100%">
</picture>

### Capture and consolidation lifecycle

1. **Append-only capture during work (`traces/fresh/`)**: When an agent records a new fact, Engram writes one JSON file per observation into `traces/fresh/` without touching canonical notes. Concurrent captures do not overwrite one another.
2. **Immediate local search before consolidation (`.index/engram.db`)**: Fresh traces enter the local full-text search index immediately so you can search them by words and related passages even before `reindex` or overnight curation. Semantic embeddings for new traces are generated later when you run `reindex`. If index updates are deferred, the capture response reports the reason in `index_error`.
3. **Overnight single-writer consolidation (Dreaming)**: On a schedule, one designated writer verifies evidence from fresh traces and updates topic memories (`memories/`) and reasoning frameworks called **lenses** (`lenses/`). Reviewed traces move to `traces/settled/` and commit to Git alongside the edits. Retired canonical notes move to `dormant/`. This pairs append-only ingestion with scheduled compaction (LSM-Tree Compaction). You configure the writer and schedule with the templates below.

### Progressive context loading (`mem_context`)

Dumping every note into a prompt drowns relevant facts in noise. Engram's `mem_context` MCP tool returns **up to 9,000 bytes per call by default**. Set `max_bytes` to adjust the limit from 2,000 to 32,000 bytes. Shortlist records by summary, fetch the IDs you need, and read longer records one page at a time.

| Call pattern | Key arguments | What it returns |
| :--- | :--- | :--- |
| **Orient** | No arguments (`include_atlas`, `domain`, `include_fresh` optional) | Current focus from `COMPASS.md`, lenses, up to 10 procedures (`workflow`), per-domain document counts (with up to 4 recent IDs per domain), and summaries of recent fresh traces |
| **Search** | `query` (`orient: true`, `kind`, `view`, `search` optional) | By default, bodies for up to the top 3 hits plus short snippets for the rest (long bodies center around matching passages). Set `view: "summary"` to shortlist candidates compactly |
| **Direct read** | Up to 10 `ids` (`include_history: true`, `view`, `cursor` optional) | Fresh traces and canonical notes (active notes include up to 3 `related_fresh_ids`), or archived `dormant/` notes and settled traces when `include_history: true`; shortened bodies set `body_truncated` |

- When no usable index exists, orientation falls back to atlas order. Pass `include_atlas: true` for the full directory (`ATLAS.md`), pass `domain` for one domain's section, or add `orient: true` alongside `query` to get the overview and search hits in one call.
- **Shortlisting and paginated reads**: Use `view: "summary"` to shortlist candidates, then fetch up to 10 records with `ids` alone (without `query`). When a long body is cut short, request that single ID alone in `detail` view without `query` or `orient`. Pass `items[0].next_cursor` unchanged as `cursor` on the next call while keeping the same ID and `include_history` setting, join consecutive `body` segments directly with no separator, stop once `next_cursor` is absent, and restart from the beginning if the record changes. Pass `include_history: true` to read archived `dormant/` notes or settled original traces by ID.
- **Search modes and fresh records**: Search combines word matching, three-character sequences (trigrams), spacing-insensitive lookup, and bilingual aliases listed in frontmatter, and fresh traces are searchable by words and related passages even before `reindex`. When embeddings are enabled, reciprocal rank fusion (RRF) merges lexical and semantic rankings; MCP search still defaults to `search: "auto"`, which skips external calls on some strong local matches. Choose `search: "lexical"` for local matching only, `search: "hybrid"` to request semantic search when configured, or `--no-embed` to block all embedding requests. Pass `--hops 1` to CLI `recall` to traverse document links one hop. When both fresh decisions and canonical notes exist, inspect them together; neither recency nor a link implies automatic approval or unconditional priority over the canonical note.
- **Verification fields and explicit trace links**: Before relying on a note, check `review_by`, `status`, and `superseded_by` (when present); on traces, check `origin_tier` and `stakes`. Including an existing canonical note's exact ID in `mem_capture`'s `entities` surfaces up to 3 unconsolidated related traces in `related_fresh_ids` when reading that active canonical note by ID. Setting `include_fresh: false` omits both those links and fresh overview summaries.

## How Engram compares

| Approach | Storage and search | Multi-agent concurrency | History and freshness checks |
| :--- | :--- | :--- | :--- |
| Platform memory | Stored inside a vendor service and viewed in that app | Hard to share memory across tools on different platforms | Inspection, editing, and export vary by service |
| Vector retrieval (RAG) | Ranks document chunks by embedding similarity | Concurrent writes and canonical merging depend on the implementation | Source retention, versioning, and review deadlines are left to custom code |
| Direct agent Markdown edits | Agents read and edit shared Markdown files directly | Requires custom conflict rules when two agents edit the same file | Git tracks revisions, but deadline and broken-link checks are separate |
| **Engram** | **Searches local Git canonical notes and fresh traces together** (words, trigrams, aliases, links, optional embeddings) | **Agents append separate traces and one designated writer merges canonical notes** | **Git audits and restores history, while `lint` checks review dates, stale notes, and broken links** |

### Seven core design principles

#### 1. Single-writer principle prevents concurrent canonical clobbering
When multiple agents edit the same note simultaneously, edits collide or silently vanish. In Engram, two agents recording different decisions from the same meeting each create separate files under `traces/fresh/`. One designated writer inspects both records before editing the canonical note once.

#### 2. Plain Git Markdown source paired with a rebuildable SQLite index (Derived Materialized Index)
Canonical notes are ordinary Markdown files you can open in any editor and inspect or restore with Git. Fast search lives in a derived SQLite index (`.index/engram.db`) built from canonical notes and fresh traces. Engram compares file metadata to re-read only changed files; in read-only mode it queries a usable disk index directly and merges pending changes in memory. If the index is ever corrupted or deleted, it rebuilds cleanly from canonical notes and traces using only the Python standard library.

#### 3. Three-tier least-privilege MCP modes (Capability-Based Access Control)
MCP (Model Context Protocol) lets an agent call local tools without raw filesystem access. Start the Engram MCP server in the mode that fits each agent's role:

- `ro`: Read and search (`mem_context`)
- `capture`: Read, search, and append ordinary traces (`mem_context`, `mem_capture`)
- `rw`: Also record decisions (`decision`) and high-stakes observations (`stakes: high`) (`mem_context`, `mem_capture`)

These limits govern MCP tools. Manage filesystem permissions separately in your host environment so only the designated writer can edit canonical Markdown files.

#### 4. Automated decay and integrity checks with `lint`
Unchecked memory goes stale fast. Active decisions and open threads carry a review deadline (`review_by`), and `lint` checks vault health (exiting with code `1` on errors):

- **Deadlines and structure**: Overdue or missing required `review_by` dates, broken internal links, and malformed frontmatter
- **Staleness checks**: Active notes without a review date not updated for more than 90 days (180 days for lenses)
- **Size and duplicates**: Overlong summaries, `COMPASS.md` exceeding 60 lines, and potential duplicates among documents with comparable embeddings
- **Body cap warning**: Active memories or lenses exceeding 12,000 UTF-8 bytes emit `MEMORY_TOO_LARGE` (excluding `## History`). Keep an overview in the main note and link detailed steps in separate notes. This warning alone does not trigger Dreaming.

Marking a record `stakes: high` preserves its importance so the designated writer can flag decisions for human review.

#### 5. Evidence provenance, dated event recall, procedures, and `digest`
- **Provenance (`source_trace_ids`, `include_history: true`)**: New material decisions or corrections can record supporting trace IDs in frontmatter, such as `source_trace_ids: [trc_example]` (replace with real IDs). Reading a note by ID returns these references; if trimmed by budget, `source_trace_ids_omitted` reports how many were left out. Pass an archived `dormant/` note or settled trace ID with `include_history: true` to read the original. When merging conclusions, carry forward only still-valid evidence, keep retracted evidence in `History`, and count repeated reports of the same source once.
- **Event-dated recall (`occurred_on`)**: For a note tied to a single calendar day or month, set `occurred_on: 2031-03-12` or `occurred_on: 2031-03` (omit when uncertain or covering multiple events). Queries like "last month gate procedure" give matching event dates a boost among relevant candidates. Keep `updated` for edits and `review_by` for review deadlines.
- **Procedures (`workflow`) and `digest`**: Store repeatable checklists with `kind: "workflow"` and look them up later with `kind: "workflow"` in `mem_context`. Use `source_chat` (a single-line conversation ID up to 200 characters) on traces and `source_ref` on canonical notes for file citations. Run `digest` to emit a compact Markdown summary (default 20 lines, 1,200 bytes; configurable via `--max-lines` and `--max-bytes`) suitable for session-start instructions. In the Python API only, use `build_digest(..., include_fresh_count=False)` to omit the fresh trace count.

#### 6. Offline Korean one-turn recall benchmark
To evaluate the effect of `occurred_on`, we ran an offline Korean one-turn recall benchmark with embeddings off (`--no-embed`, default 9,000-byte budget). Full methodology and raw metrics live in [Korean one-turn recall results](benchmarks/korean-recall-results.md) (Korean).

| Stage | Split | Top-3 answer recall | Temporal top-3 recall | Temporal evidence and date | Median latency |
| :--- | :--- | ---: | ---: | ---: | ---: |
| Baseline (before `occurred_on`) | dev | 7/11 | 2/6 | 0/6 | 1.243ms |
| Baseline (before `occurred_on`) | holdout | 8/11 | 3/6 | 0/6 | 1.314ms |
| After `occurred_on` (P2) | dev | **11/11** | **6/6** | **6/6** | **1.280ms** |
| After `occurred_on` (P2) | holdout | **11/11** | **6/6** | **6/6** | **1.270ms** |

In that experiment, adding `occurred_on` raised temporal top-3 recall from `2/6` and `3/6` to `6/6` on both splits, lifted overall top-3 recall to `11/11`, and held median latency around `1.28ms` (p95 `2.089-2.177ms`). These figures are scoped strictly to that offline `occurred_on` experiment on small synthetic vaults with 14 questions per split (11 answerable, 6 temporal); they do not benchmark later features and should not be generalized directly to large production vaults or networked embedding latency.

#### 7. Local-first operation and restore-verified backups
Your vault stays on your own computer. With `--no-embed`, search requires no external account or network access. The bundled backup example restores Git repositories and fresh traces into a temporary directory and checks both indexes and documents before promoting a backup to latest.

### Where Engram fits (and where it does not)

- **Best fit**: One workstation where multiple AI agents share memory and you want to inspect, audit, and version-control what they remember.
- **Limitation**: Real-time collaborative editing across multiple devices requires a separate synchronization layer.

## How to use Engram

### 1. Five-minute quickstart

You need macOS or Linux with **Python 3.11 or later**, **Git**, and **SQLite built with FTS5 and the trigram tokenizer**. Pip may fetch build tools during installation, while the installed engine runs on the Python standard library alone.

From the repository root:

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

- Check that the `trace_id` returned by `capture` shows up in `recall` with `source_type: trace`. Fresh traces are searchable immediately, before `reindex` or overnight Dreaming runs.
- `build-atlas` refreshes the canonical directory (`ATLAS.md`), and `lint` validates structure and links (returning exit code `1` on errors).

To save a repeatable procedure and render a short session-start digest:

```sh
engram --vault "$VAULT" --no-embed capture "Run tests and record the results before release." --kind workflow --source-chat release-meeting
engram --vault "$VAULT" digest --title "Session notes"
```

To rebuild the SQLite index (`.index/engram.db`) from scratch while reusing valid cached embeddings:

```sh
engram --vault "$VAULT" --no-embed reindex --rebuild
```

The current SQLite index schema is **version 7**. On vaults with an older schema, read-only queries run non-destructively without modifying disk index files or journals. Upgrading to schema v7 with a write-capable `reindex` preserves both document and query embedding caches.

#### CLI commands (11) and MCP tools (2) at a glance

| Interface | Names | Purpose |
| :--- | :--- | :--- |
| CLI | `init`, `orient`, `digest` | Initialize a vault, read overview and directory (`orient --include-atlas`), print bounded session summary |
| CLI | `recall`, `read`, `capture` | Search vault (`--hops 1` follows links), read by ID, append a fresh trace to `traces/fresh/` |
| CLI | `build-atlas`, `reindex`, `lint` | Regenerate `ATLAS.md`, sync or rebuild SQLite index, validate deadlines and structure |
| CLI | `check-embed`, `mcp` | Verify embedding API connectivity and models, run stdio JSON-RPC MCP server |
| MCP | `mem_context`, `mem_capture` | Get an overview, search, read summaries and page through records (all modes). Append fresh traces in `capture` and `rw` modes only |

### 2. Connect an MCP client

Connecting over MCP lets agents invoke `mem_context` and `mem_capture` directly. Replace both absolute paths below with your virtual environment `engram` executable and vault directory, and set `--mode` to `ro`, `capture`, or `rw`. Keep canonical Markdown writes restricted to your designated Dreaming writer.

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

**Claude Desktop** (`claude_desktop_config.json`) and **Cursor** (`.cursor/mcp.json`) configuration ([Claude Desktop setup](https://py.sdk.modelcontextprotocol.io/get-started/real-host/) / [Cursor setup](https://cursor.com/guides/coding-agent-mcp)). After connecting, call `mem_context` without arguments to verify the vault loads cleanly.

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

#### Optional MCP local log (off by default)
Optional local MCP logging is disabled by default. Enable it either by setting `ENGRAM_TELEMETRY_LOG=1` or by creating `.index/.telemetry_enabled` in the vault. Engram appends entries to `.index/telemetry.jsonl`. When the log rotates, Engram keeps the previous file as `.index/telemetry.prev.jsonl`.

- **Sensitive data warning**: Beyond performance metrics, logs can record sensitive details from successful calls, including search queries, IDs, and previews of saved bodies.
- **Read-only (`ro`) mode caveat**: Even an MCP server running in `ro` mode can write to this log if the process has write permission to an existing `.index` directory.
- **Disabling and existing files**: To stop logging, unset `ENGRAM_TELEMETRY_LOG` and remove `.index/.telemetry_enabled`. Existing log files remain on disk.
- **Separate from external requests**: This log stays local under `.index/` and is distinct from external API traffic such as optional Gemini embeddings below.

### 3. Optional embeddings (semantic search)

Enable semantic embeddings when you want to find conceptually related records even when exact wording differs.

By default, Engram attempts Gemini embeddings when a key is present: search can send queries, and `reindex` can send documents and fresh traces that need vectors. Even with embeddings enabled, MCP `mem_context` defaults to `search: "auto"`, which skips external calls on some strong local matches; pass `search: "lexical"` for local matching only or `search: "hybrid"` to request semantic search when configured. Cached query vectors are reused without repeat API calls, and read-only servers read the existing cache. To block all embedding requests from Engram, pass `--no-embed` to capture, reindex, search, and every MCP server launch. Tool results still go to your calling AI app, whose own settings govern what reaches its model. External embedding calls are separate from the local MCP log described above.

#### Start locally without embeddings
Place the global `--no-embed` flag before the subcommand in CLI and MCP arguments. Word search, trigrams, spacing-insensitive matching, bilingual aliases, and link hops (`--hops`) all work offline with no API key.

#### Enable the built-in Gemini adapter
The built-in adapter (`engram/embeddings.py`, `GeminiEmbedder`) targets the Google Gemini API. Supply `GEMINI_API_KEY` via your secret manager or pass a key file with `--api-key-file`, and verify on a sample vault first:

```sh
engram --vault "$VAULT" check-embed
engram --vault "$VAULT" reindex
engram --vault "$VAULT" recall "API review schedule"
```

Override the model or dimensions with `--embed-model` and `--embed-dim`. Opt individual sensitive notes out by adding `no_embed: true` to frontmatter, or keep `--no-embed` to prevent sending traces and queries to Gemini.

#### Connect OpenAI, Ollama, or another provider
Using another embedding provider requires replacing the Python adapter that converts text into normalized vectors.

1. Following `GeminiEmbedder` in `engram/embeddings.py`, write an adapter taking `EmbedConfig` with `embed(text)` for single queries and `embed_batch(texts, *, batch_size=20)` for records. Return one vector per input in order, validate dimension and non-zero finite values, normalize with `normalize_vector`, return `array.array("f")`, and raise `EmbeddingError` on failure.
2. Wire your adapter into `EngramIndex` in `engram/index.py`. Because `check-embed` constructs its adapter separately in `engram/cli.py` and calls `api_key()`, `list_embedding_models()`, and `embed(text)`, wire it there too if you want diagnostics to match.
3. Document vectors are cached under `(content_hash, model, dim)` without a separate provider field. Use a distinct model identifier per provider and revision, map it inside your adapter, and run `reindex` with matching `--embed-model` and `--embed-dim` flags so old vectors are not reused.

### 4. Daily operations, tests, and license

Three templates help bring Engram into daily multi-agent use:

- **Agent memory rules**: Add [memory rules](templates/agent-memory-rules.md) to your agents' instructions so they orient with `mem_context`, shortlist with `view: "summary"`, read records by `ids`, pass `next_cursor` as `cursor` to continue, and persist durable facts with `mem_capture` (linking canonical IDs in `entities` for updates).
- **Daily consolidation (Dreaming)**: Assign [the daily Dreaming prompt](templates/dreaming-routine-prompt.md) to one designated writer and schedule it in your agent runner. The template covers `before`/`after` batch verification, preserving existing evidence, queueing high-stakes or uncertain records for confirmation, and running a preflight check when backups are configured.
- **Restore-verified backups**: The [backup example](templates/backup-example.sh) targets three Git repositories under `ENGRAM_MEMORY_ROOT` (`personal`, `work`, and a trusted engine checkout `.engram`). Create an initial commit in each, commit all changes except fresh traces, set a separate `ENGRAM_BACKUP_ROOT`, and run the script. It verifies restored vaults in a temporary directory before publishing.

Run the full test suite from the repository root as a regular user:

```sh
python3 -m unittest discover -s tests
```

Licensed under the [MIT license](LICENSE).
