# Engram

[한국어](README.md)

With Engram, one AI agent can look up a decision you made with another yesterday. They share a memory vault on your computer. Long-lived notes are Markdown files, and Git keeps their history.

## Why do AI agents need a memory system?

If you work with AI regularly, two problems show up fast.

- You agree on a rule, preference, or project decision yesterday, and a brand-new chat forgets it today.
- Once you run more than one AI agent (a coding assistant, a research helper, a daily planner), their memories drift apart or they edit the same note files at the same time and clobber each other's work.

An **AI memory system** is a shared notebook that agents consult before starting work. In Engram, each agent leaves a short record. One designated writer checks the evidence and updates the canonical note, the document future sessions will consult.

## How Engram works at a glance

```mermaid
flowchart LR
    agents["AI Agents"] --> mcp["MCP Server (ro / capture / rw)"]
    mcp --> fresh["Fresh traces (traces/fresh/)"]
    fresh --> idx["SQLite Index (.index/engram.db)"]
    fresh --> writer["1 Dreaming Writer (Overnight)"]
    writer --> vault["Canonical Markdown in Git (memories/, lenses/)"]
    vault --> idx
    idx --> mcp
    idx -.-> embed["Optional Gemini embeddings"]
```

The lifecycle stays deliberately simple:

1. **Capture a fact during work.** Each observation becomes a trace with its own JSON file in `traces/fresh/`.
2. **Search before consolidation.** Engram adds a fresh trace to the local full-text index immediately. Run `reindex` later to generate its embedding. If the update is deferred, the command result reports the reason in `index_error`.
3. **Update the canonical notes on a schedule.** One designated writer checks fresh traces and updates topic memories in `memories/` or reasoning frameworks in `lenses/`. The writer moves the reviewed traces to `traces/settled/` and commits them with the edits. Canonical notes that are no longer active belong in `dormant/`. This routine is called Dreaming. The templates below help you set up the writer and schedule.

## Six ways agents share memory

### 1. Agents can record facts without editing the same note

Two agents can record different decisions from the same meeting. Each writes a separate file. The writer checks both records before editing the canonical note.

### 2. People can read the source and inspect its history

Open a canonical note in a text editor. Compare or restore committed revisions with Git. SQLite holds the search index in `.index/engram.db`. Engram compares file metadata and rereads changed files. In read-only mode, it queries a usable disk index directly and merges outstanding changes in memory. The canonical documents and fresh traces are the inputs for rebuilding the index.

### 3. Give each agent the tools it needs

MCP is a protocol through which an agent asks a local program to perform a task. Start the Engram MCP server in one of three modes:

- `ro`: read and search.
- `capture`: read, search and add ordinary traces.
- `rw`: also add decisions (`decision`) and high-stakes records (`stakes: high`).

These settings govern the MCP tools. Configure separate filesystem access in the host so only the designated writer can edit canonical notes.

### 4. Find records due for review

Active decisions and open threads require a review date (`review_by`). Run `lint` to check for:

- Overdue or missing required dates, broken internal links and malformed notes.
- Active notes without a review date whose last update was more than 90 days ago, or more than 180 days for lenses.
- Overlong summaries, a `COMPASS.md` longer than 60 lines, and potential duplicates among documents with comparable embeddings.

An active memory or lens over 12,000 UTF-8 bytes triggers a `MEMORY_TOO_LARGE` warning. The count excludes its `## History` section. Keep an overview in the original note and link to separate notes for detailed steps. This warning alone does not wake the Dreaming writer.

A `stakes: high` trace retains its importance marker. The designated writer can flag a decision for human review during consolidation.

### 5. Read the overview before opening individual notes

An agent can get the overview and relevant records in one `mem_context` call. The response defaults to a 9,000-byte limit.

1. Call it without arguments for the current overview from `COMPASS.md`, lenses, up to ten procedures (`workflow`), document counts by domain, and summaries of recent fresh traces. Each domain also lists up to four recent document IDs. With no usable index, the list follows atlas order. When requesting the overview, add `include_atlas: true` for the full directory or a `domain` for just its section. Set `include_fresh: false` to omit recent trace summaries.
2. Pass a `query` to search. Up to three top hits include their bodies. Other hits carry short snippets. If a long body must be shortened, Engram shows the passage around a matching term when available. Add `orient: true` to get the overview in the same response.
3. When you know the record IDs, pass up to ten in `ids` to read them together. A shortened body is marked `body_truncated`.

From the CLI, use `orient --include-atlas` to read the overview and directory together. Use `recall` to search, `read` for a known ID and `capture` to record a trace.

Search uses words and three-character sequences (trigrams), accounts for differences in spacing, and can match Korean and English names when a document lists them as aliases. Optional embeddings add a ranking by meaning. Reciprocal rank fusion (RRF) combines the ranks from the result lists. Use `--hops 1` with `recall` to follow a document link one step.

For a new material decision or correction, a canonical note can list its supporting trace IDs in frontmatter, for example `source_trace_ids: [trc_example]`. Replace the example with a real ID. Reading the note by ID returns these references. If the response budget limits the list, the reply includes its prefix and reports the remaining count in `source_trace_ids_omitted`. To read a settled source, pass its ID and `include_history: true` to `mem_context`. When merging conclusions, carry forward only sources that still support the combined claim. Keep the evidence for a retracted claim in its History. Count repeated reports of one source as one piece of evidence.

When a note covers a single dated event, set `occurred_on` to a calendar day or month, for example `2031-03-12` or `2031-03`. Omit it for uncertain dates and notes covering multiple events. A query such as “last month gate procedure” gives matching event dates a small boost among relevant results. Keep `updated` for the edit date and `review_by` for the review deadline.

Use the `workflow` kind for a repeatable procedure, such as a release checklist. To find procedures later, pass `kind: "workflow"` to `mem_context` with a query. In the example below, `source_chat` identifies the conversation where the team agreed on the steps. Give the conversation identifier on one line, up to 200 characters. Use `source_ref` on a canonical note for a file or document citation.

```sh
engram --vault "$VAULT" --no-embed capture "Run tests and record the results before release." --kind workflow --source-chat release-meeting
engram --vault "$VAULT" digest --title "Session notes"
```

The `digest` command prints a short Markdown overview for session-start instructions. It includes the current focus, lenses, procedures and recent documents by domain. The default limits are 20 lines and 1,200 bytes. Adjust them with `--max-lines` and `--max-bytes`.

### 6. Search locally and verify backups by restoring them

With `--no-embed`, search works without an external account or network connection. The backup tool restores the Git repositories and fresh traces to a temporary directory, then checks the indexes and documents before publishing the new backup.

## How Engram compares

| Memory approach | Where you look for a record | How you manage changes and aging information |
| :--- | :--- | :--- |
| Platform memory | The service's memory view or conversation | Inspection, editing and export depend on the service. |
| Vector retrieval | Document passages ranked by similarity to a query | Source retention, versioning and review dates depend on the implementation. |
| Agents edit Markdown directly | Notes in a shared folder | Git can keep revisions. Editors need their own rules for concurrent changes. |
| Engram | Search covers fresh traces and canonical Git notes | Agents append traces, one writer merges them, and `lint` checks review dates. |

## Where Engram fits

Engram suits one workstation where several agents share notes and a person wants to inspect what they remember. Real-time collaborative editing across devices requires a separate synchronization tool.

## Five-minute quickstart

Use macOS or Linux with **Python 3.11 or later**, **Git**, and **SQLite built with FTS5 and the trigram tokenizer**. Pip may download build tools during installation. The installed engine needs only the Python standard library at runtime. From the repository root:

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

A successful `capture` returns a `trace_id`. Look for the same ID and `source_type: trace` in the `recall` output. `build-atlas` generates the canonical directory (`ATLAS.md`), and `lint` checks vault integrity (returning exit code `1` on errors). Fresh traces are searchable immediately, even before Dreaming consolidates them.

Run the following command to rebuild the SQLite index (`.index/engram.db`) from your notes and fresh traces. It reuses valid cached embeddings. For an existing vault, migrate the files to the v6 layout before running `reindex` with write access. Upgrading a version 5 index to version 6 preserves both the document and query embedding caches.

```sh
engram --vault "$VAULT" --no-embed reindex --rebuild
```

## Search by meaning with optional embeddings

Semantic vector search helps match conceptually related notes even when exact wording differs. The default configuration attempts Gemini embeddings. With a key, search can send a query to Gemini, and `reindex` can send documents and fresh traces that need embeddings. Repeated queries reuse cached vectors when available. Read-only servers can also read the existing cache. To stop Engram from sending embedding requests to Gemini, set `--no-embed` on capture, reindex and search commands and in each MCP server launch. The requesting AI app still receives tool results. Its settings determine what it shares with its model.

### 1. Start immediately without embeddings
Place the global `--no-embed` option before the subcommand in CLI and MCP arguments to search locally without an API key. Word search, trigram matching, spacing-agnostic lookup, bilingual alias expansion, and wikilink graph traversal (`--hops`) all work without any external service.

### 2. Built-in adapter targets the Gemini API
The current built-in adapter (`engram/embeddings.py`, `GeminiEmbedder`) connects to the Google Gemini API. Supply `GEMINI_API_KEY` through your secret manager or pass a key file with the global `--api-key-file` option, and verify against a sample vault first:

```sh
engram --vault "$VAULT" check-embed
engram --vault "$VAULT" reindex
engram --vault "$VAULT" recall "API review schedule"
```

You can override the model and dimensions with the global `--embed-model` and `--embed-dim` flags. Note that enabling embeddings can send vault content and search queries to Gemini. Mark individual sensitive notes with `no_embed: true` in frontmatter to opt them out, or use `--no-embed` to exclude individual traces and queries from Gemini embedding requests as well.

### 3. Switching to OpenAI, local Ollama, or another provider
Gemini is the adapter included with Engram. Using OpenAI or Ollama requires a source change. An adapter turns text into a numeric vector that search can compare.

1. Use `GeminiEmbedder` in `engram/embeddings.py` as the reference for an adapter that accepts `EmbedConfig`. Implement `embed(text)` for a query and `embed_batch(texts, *, batch_size=20)` for records. Return one vector per input in input order. Check the dimension and reject non-finite or zero-norm vectors. Normalize with `normalize_vector` and return `array.array("f")` values. Raise `EmbeddingError` on request failure.
2. Connect the new class where `EngramIndex` constructs its adapter in `engram/index.py`. The `check-embed` diagnostic separately constructs an adapter in `engram/cli.py` and calls `api_key()`, `list_embedding_models()` and `embed(text)`. To support that command too, wire it to the new provider's authentication and model lookup.
3. The document vector cache key is `(content_hash, model, dim)`. It has no separate provider field. Use a distinct model identifier for each provider and model revision, map it to the actual model name in your adapter, and run `reindex` with matching `--embed-model` and `--embed-dim` options. Reusing an identifier and dimension can select vectors from the previous provider.

## Connect an MCP client

MCP (Model Context Protocol) lets an AI agent invoke tools in a local process without giving it raw access to your files. Replace both absolute paths below with your virtual environment executable and vault path.

Every mode offers `mem_context` for reading memory. Only `capture` and `rw` offer `mem_capture` to record a new observation. Pick `--mode` according to each agent's role (`ro`, `capture`, or `rw`). Canonical Markdown edits remain with the separate Dreaming writer that has filesystem access.

**OpenBot** accepts these fields for a local MCP server:

```json
{
  "name": "engram",
  "transport": "stdio",
  "command": "/absolute/path/to/.venv/bin/engram",
  "args": ["--vault", "/absolute/path/to/vault", "--mode", "capture", "--no-embed", "mcp"]
}
```

**Codex** reads this table in its user configuration file, `config.toml`. [Codex MCP configuration](https://developers.openai.com/codex/mcp/)

```toml
[mcp_servers.engram]
command = "/absolute/path/to/.venv/bin/engram"
args = ["--vault", "/absolute/path/to/vault", "--mode", "capture", "--no-embed", "mcp"]
```

**Claude Desktop** uses `claude_desktop_config.json`, and **Cursor** uses the project file `.cursor/mcp.json`. Both accept the following JSON. Call `mem_context` without arguments after connecting to verify the vault. [Claude Desktop setup](https://py.sdk.modelcontextprotocol.io/get-started/real-host/) / [Cursor setup](https://cursor.com/guides/coding-agent-mcp)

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

## Daily operations: rules, consolidation, and backups

Three ready-to-use templates are included to run Engram smoothly in daily practice:

- **Agent memory rules**: Add the [memory rules](templates/agent-memory-rules.md) to your agents' instructions so they check recent records with `mem_context` at session start and use `mem_capture` for lasting facts.
- **Daily consolidation (Dreaming)**: Give one designated writer the [daily Dreaming prompt](templates/dreaming-routine-prompt.md) and schedule it in your preferred runner.
- **Restore-verified backups**: The [backup example](templates/backup-example.sh) targets three Git repositories under `ENGRAM_MEMORY_ROOT`: `personal`, `work`, and a trusted engine checkout named `.engram`. Make an initial commit in each and commit all changes except fresh traces, then set a separate `ENGRAM_BACKUP_ROOT` and run the script. It restores into a temporary directory and checks both vaults before publishing the backup.

## Tests and license

Run the test suite from the repository root as a regular user:

```sh
python3 -m unittest discover -s tests
```

Licensed under the [MIT license](LICENSE).
