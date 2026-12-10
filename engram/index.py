from __future__ import annotations

import array
import contextlib
import datetime as dt
import fcntl
import json
import math
import os
import re
import sqlite3
import stat
import unicodedata
import uuid
from dataclasses import asdict
from pathlib import Path

from .embeddings import EmbeddingError, GeminiEmbedder, dot_product
from .types import CaptureRecord, DocRecord, EmbedConfig, RecallHit, RecallResult, ScanError, SyncResult
from .vault import (
    VaultBoundaryError,
    iter_markdown_lines,
    open_vault_dir,
    is_valid_date,
    scan_captures_with_errors,
    scan_docs_with_errors,
    validate_vault_path,
    vault_generation_lock,
)

TOKEN_RE = re.compile(r"[0-9A-Za-z가-힣_]+")
COMPACT_SEP_RE = re.compile(r"[^0-9A-Za-z가-힣]+")
SCHEMA_VERSION = "3"
RRF_K = 40.0
_FLOAT_ITEMSIZE = array.array("f").itemsize


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _compact_key(text: str) -> str:
    return COMPACT_SEP_RE.sub("", _nfc(text)).lower()


def _compact_lines(text: str) -> str:
    out: list[str] = []
    for line in text.splitlines():
        compact = _compact_key(line)
        if compact:
            out.append(compact)
    return " ".join(out)

# A free-text capture or summary has no Markdown list structure. Its ASCII signs
# are literal, even when the following words also look like ordinary prose.
_DEDUP_PROSE_RE = re.compile(r"[^\W\d_]{2,}(?:\s+[^\W_]+)+\.?")
_DEDUP_UNICODE_BULLET_RE = re.compile(r"^•[ \t]+(?=\S)")
_DEDUP_SENTENCE_PERIOD_RE = re.compile(r"(\s[^\W\d_]{2,})\.$")
_MARKDOWN_LIST_ITEM_RE = re.compile(r"^\s*[-*][ \t]+(?=\S)")


def _decode_vec(blob: object, expected_dim: int) -> array.array | None:
    if expected_dim <= 0 or not isinstance(blob, (bytes, bytearray, memoryview)):
        return None
    if len(blob) != expected_dim * _FLOAT_ITEMSIZE:
        return None
    vec = array.array("f")
    try:
        vec.frombytes(blob)
    except ValueError:
        return None
    return vec if len(vec) == expected_dim and all(map(math.isfinite, vec)) else None


def _normalize_for_dedup(text: str) -> str:
    """Ignore whitespace, a typographic bullet and a plain prose sentence period."""
    lines = [_DEDUP_UNICODE_BULLET_RE.sub("", line.strip()) for line in text.splitlines()]
    joined = " ".join(" ".join(lines).split())
    return _DEDUP_SENTENCE_PERIOD_RE.sub(r"\1", joined) if _DEDUP_PROSE_RE.fullmatch(joined) else joined


def _node_facts_for_dedup(doc: DocRecord):
    yield doc.summary
    for line, literal in iter_markdown_lines(doc.active_body):
        if not literal:
            yield _MARKDOWN_LIST_ITEM_RE.sub("", line, count=1)


def _capture_covered_by_inbox(
    existing: CaptureRecord,
    *,
    origin_tier: str,
    kind: str,
    stakes: str,
    domain: str | None,
    review_by: str | None,
    entities: tuple[str, ...],
) -> bool:
    if existing.origin_tier == "radar" and origin_tier == "direct":
        return False
    if existing.kind != kind:
        return False
    if existing.stakes != "high" and stakes == "high":
        return False
    if domain is not None and existing.domain != domain:
        return False
    if review_by is not None and existing.review_by != review_by:
        return False
    if entities and not set(entities).issubset(set(existing.entities)):
        return False
    return True


def _capture_covered_by_node(
    doc: DocRecord,
    *,
    kind: str,
    domain: str | None,
    review_by: str | None,
    entities: tuple[str, ...],
    fact: str,
) -> bool:
    if kind != "fact" and doc.kind != kind:
        return False
    if domain is not None and doc.domain != domain:
        return False
    if review_by is not None and doc.review_by != review_by:
        return False
    # Entities may contain any punctuation, including operators. Only whitespace
    # or the ends of the fact prove that a name is a complete literal span.
    return all(re.search(rf"(?<!\S){re.escape(entity)}(?!\S)", fact) for entity in entities)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS docs (
    id TEXT PRIMARY KEY,
    rel_path TEXT NOT NULL,
    scope TEXT NOT NULL,
    domain TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    aliases_json TEXT NOT NULL DEFAULT '[]',
    no_embed INTEGER NOT NULL DEFAULT 0,
    summary TEXT NOT NULL,
    updated TEXT NOT NULL,
    review_by TEXT,
    status TEXT NOT NULL,
    superseded_by TEXT,
    source_ref TEXT,
    active_body TEXT NOT NULL,
    history_body TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts_word USING fts5(
    id UNINDEXED,
    title,
    aliases,
    summary,
    active_body,
    history_body,
    tokenize='unicode61'
);

CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts_tri USING fts5(
    id UNINDEXED,
    title,
    aliases,
    summary,
    active_body,
    history_body,
    compact_text,
    history_compact,
    tokenize='trigram'
);

CREATE TABLE IF NOT EXISTS links (
    src_id TEXT NOT NULL,
    dst_id TEXT NOT NULL,
    PRIMARY KEY (src_id, dst_id)
);

CREATE TABLE IF NOT EXISTS captures (
    capture_id TEXT PRIMARY KEY,
    rel_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    actor TEXT NOT NULL,
    origin_tier TEXT NOT NULL,
    kind TEXT NOT NULL,
    domain TEXT,
    stakes TEXT NOT NULL,
    review_by TEXT,
    entities_json TEXT NOT NULL,
    text TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS captures_fts_word USING fts5(
    capture_id UNINDEXED,
    text,
    entities,
    tokenize='unicode61'
);

CREATE VIRTUAL TABLE IF NOT EXISTS captures_fts_tri USING fts5(
    capture_id UNINDEXED,
    text,
    entities,
    compact_text,
    tokenize='trigram'
);

CREATE TABLE IF NOT EXISTS embedding_cache (
    content_hash TEXT NOT NULL,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vec BLOB NOT NULL,
    PRIMARY KEY (content_hash, model, dim)
);
"""


def _ensure_schema(conn: sqlite3.Connection) -> None:
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    current_ver: str | None = None
    if "schema_meta" in tables:
        row = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
        if row is not None:
            current_ver = str(row[0])
    if "docs" in tables and current_ver != SCHEMA_VERSION:
        # Upgrade derived index tables in place while preserving embedding_cache.
        for tbl in (
            "docs",
            "docs_fts_word",
            "docs_fts_tri",
            "links",
            "captures",
            "captures_fts_word",
            "captures_fts_tri",
        ):
            conn.execute(f"DROP TABLE IF EXISTS {tbl}")
    conn.executescript(SCHEMA_SQL)
    conn.execute(
        "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', ?)",
        (SCHEMA_VERSION,),
    )


_DB_SUFFIXES = ("", "-wal", "-shm", "-journal")


def _regular_entry(directory_fd: int, name: str) -> os.stat_result | None:
    try:
        entry = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
        raise VaultBoundaryError(f"Expected a single-link regular index file: {name}")
    return entry


@contextlib.contextmanager
def _database_target(vault_path: Path, db_path: Path):
    # sqlite3 opens its own filenames. Pin and check the parent and every SQLite
    # sidecar immediately before connect; Python's SQLite binding has no openat API.
    if db_path.parent != vault_path / ".index" or not (
        db_path.name == "engram.db" or re.fullmatch(r"\.rebuild-[0-9a-f]{32}\.db", db_path.name)
    ):
        raise VaultBoundaryError(f"Unexpected index location: {db_path}")
    with open_vault_dir(vault_path, db_path.parent) as directory_fd:
        entries = {suffix: _regular_entry(directory_fd, db_path.name + suffix) for suffix in _DB_SUFFIXES}
        yield directory_fd, entries


@contextlib.contextmanager
def _vault_lock(vault_path: Path, lock_name: str, *, shared: bool = False):
    with open_vault_dir(vault_path, vault_path / ".index", create=not shared) as directory_fd:
        _regular_entry(directory_fd, lock_name)
        flags = os.O_RDONLY if shared else os.O_CREAT | os.O_RDWR
        try:
            fd = os.open(lock_name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory_fd)
        except FileNotFoundError:
            if shared and _regular_entry(directory_fd, "engram.db") is not None:
                raise sqlite3.OperationalError("Index snapshot lock is unavailable") from None
            raise
        try:
            entry = os.fstat(fd)
            if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
                raise VaultBoundaryError(f"Unsafe index lock file: {lock_name}")
            fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


def _retire_legacy_wal(conn: sqlite3.Connection, *, required: bool) -> None:
    if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
        return
    # Don't stall ordinary capture/sync to wait for an external WAL reader.
    conn.execute("PRAGMA busy_timeout=0")
    try:
        busy, _, _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if not busy and conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete":
            return
    except sqlite3.OperationalError as exc:
        # Another handle can pin WAL mode even after a successful checkpoint.
        code = getattr(exc, "sqlite_errorcode", 0) & 0xff
        if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
    if required:
        raise sqlite3.OperationalError("Close active WAL connections before rebuilding")


@contextlib.contextmanager
def _connect(vault_path: Path, db_path: Path):
    with _database_target(vault_path, db_path):
        conn = sqlite3.connect(str(db_path), timeout=15.0)
        try:
            conn.row_factory = sqlite3.Row
            _retire_legacy_wal(conn, required=False)
            conn.execute("PRAGMA busy_timeout=15000")
            conn.execute("PRAGMA synchronous=NORMAL")
            with conn:
                _ensure_schema(conn)
                yield conn
        finally:
            conn.close()


def _check_readonly_rebuild_source(expected: os.stat_result, entries) -> None:
    if any(entries[suffix] is not None for suffix in ("-wal", "-shm", "-journal")):
        raise sqlite3.OperationalError("Cannot replace a read-only index with journal sidecars")
    current = entries[""]
    if current is None or not os.path.samestat(expected, current):
        raise VaultBoundaryError("Index file changed during rebuild")
    if (expected.st_ctime_ns, expected.st_mtime_ns, expected.st_size) != (
        current.st_ctime_ns, current.st_mtime_ns, current.st_size
    ):
        raise sqlite3.OperationalError("Read-only index changed during rebuild")


@contextlib.contextmanager
def _rebuild_destination(vault_path: Path, db_path: Path, directory_fd: int, entries):
    if entries[""] is None:
        yield None, False
        return
    if not os.access(db_path.name, os.W_OK, dir_fd=directory_fd):
        # An unwritable cache in a writable directory can be replaced. Reject
        # even empty sidecars. Opening a read-only WAL handle to check its mode
        # could itself create -shm/-wal, so inspect the file format first.
        _check_readonly_rebuild_source(entries[""], entries)
        if entries[""].st_mode & 0o222:
            raise sqlite3.OperationalError("Another user may write the read-only index")
        fd = os.open(db_path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
        with os.fdopen(fd, "rb") as source:
            if not os.path.samestat(os.fstat(fd), entries[""]):
                raise VaultBoundaryError("Index file changed during rebuild")
            header = source.read(20)
        format_versions = header[18:20]
        if header[:16] != b"SQLite format 3\0" or format_versions not in (b"\x01\x01", b"\x02\x02"):
            raise sqlite3.OperationalError("Cannot verify read-only index journal format")
        uri = db_path.absolute().as_uri() + "?mode=ro"
        if format_versions == b"\x02\x02":
            # A cleanly closed WAL database retains its format in the main file.
            # With no sidecars, immutable reads see its last checkpoint without
            # creating a new WAL. DELETE databases keep a normal shared lock.
            uri += "&immutable=1"
        with _database_target(vault_path, db_path) as (current_fd, current_entries):
            if not os.path.samestat(os.fstat(directory_fd), os.fstat(current_fd)):
                raise VaultBoundaryError("Index directory changed during rebuild")
            _check_readonly_rebuild_source(entries[""], current_entries)
            with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0)) as source_db:
                source_db.execute("BEGIN")
                source_db.execute("SELECT rootpage FROM sqlite_schema LIMIT 1").fetchone()
                yield source_db, False
        return
    with contextlib.closing(sqlite3.connect(str(db_path), timeout=0)) as conn:
        try:
            _retire_legacy_wal(conn, required=True)
            # Hold SQLite's exclusive lock across cache reads and publication.
            # In exclusive locking mode COMMIT retains the lock, while ending the
            # transaction so this connection can receive a SQLite backup.
            conn.execute("PRAGMA locking_mode=EXCLUSIVE")
            conn.execute("BEGIN EXCLUSIVE")
            conn.commit()
        except sqlite3.DatabaseError as exc:
            if getattr(exc, "sqlite_errorname", "") not in {"SQLITE_NOTADB", "SQLITE_CORRUPT"}:
                raise
            # A corrupt disposable DB cannot receive a backup; replace its file.
            conn.close()
            yield None, False
        else:
            yield conn, True


@contextlib.contextmanager
def _write_index(vault_path: Path, db_path: Path, *, rebuild: bool):
    if not rebuild:
        with _connect(vault_path, db_path) as conn:
            yield conn, None
        return

    # Build privately through commit and close. A failed scan or insertion must
    # leave the last usable index (including its embeddings) in place.
    staged = db_path.with_name(f".rebuild-{uuid.uuid4().hex}.db")
    with (_database_target(vault_path, db_path) as (directory_fd, original),
          _rebuild_destination(vault_path, db_path, directory_fd, original) as (old, publish_in_place)):
        fd = os.open(staged.name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                     0o600, dir_fd=directory_fd)
        os.close(fd)
        try:
            with _connect(vault_path, staged) as conn:
                yield conn, old
            with _database_target(vault_path, db_path) as (target_fd, entries):
                if not os.path.samestat(os.fstat(directory_fd), os.fstat(target_fd)):
                    raise VaultBoundaryError("Index directory changed during rebuild")
                before, after = original[""], entries[""]
                if ((before is None) != (after is None)
                        or before is not None and after is not None and not os.path.samestat(before, after)):
                    raise VaultBoundaryError("Index file changed during rebuild")
                if publish_in_place:
                    # One SQLite transaction publishes the complete staged DB.
                    # Idle external handles will still point to the current inode.
                    with _read_locked_database(vault_path, staged, immutable=True) as source:
                        source.backup(old)
                else:
                    if old is not None:
                        _check_readonly_rebuild_source(before, entries)
                    elif any(entries[suffix] is not None for suffix in ("-wal", "-shm", "-journal")):
                        raise sqlite3.OperationalError("Close active index journals before rebuilding")
                    os.replace(staged.name, db_path.name, src_dir_fd=directory_fd, dst_dir_fd=target_fd)
        finally:
            for suffix in _DB_SUFFIXES:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(staged.name + suffix, dir_fd=directory_fd)


@contextlib.contextmanager
def _read_locked_database(vault_path: Path, db_path: Path, *, immutable: bool):
    # Even mode=ro may touch WAL/SHM, so disk-read-only clients use immutable=1
    # on a checkpointed index with Engram writers excluded for the entire read.
    with _database_target(vault_path, db_path) as (_, entries):
        if entries[""] is None:
            raise FileNotFoundError(db_path)
        uri = db_path.absolute().as_uri() + "?mode=ro"
        if immutable:
            if any(entries[suffix] and entries[suffix].st_size for suffix in ("-wal", "-journal")):
                raise sqlite3.OperationalError("Index has an active journal; checkpointed snapshot unavailable")
            uri += "&immutable=1"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA temp_store=MEMORY")
            yield conn


@contextlib.contextmanager
def _connect_ro(vault_path: Path, db_path: Path, *, immutable: bool = True):
    with _vault_lock(vault_path, ".sync.lock", shared=True):
        with _read_locked_database(vault_path, db_path, immutable=immutable) as conn:
            yield conn


def _reusable_embeddings(old: sqlite3.Connection | None, live_hashes: set[str]):
    # The caller holds the writer lock. Read only the old generation while building
    # the new one, retaining valid vectors (also for a rebuild with --no-embed).
    if old is None:
        return
    try:
        for row in old.execute("SELECT content_hash, model, dim, vec FROM embedding_cache"):
            content_hash, model, dim, blob = row
            if (content_hash in live_hashes and isinstance(model, str) and model
                    and isinstance(dim, int) and _decode_vec(blob, dim) is not None):
                yield content_hash, model, dim, blob
    except sqlite3.DatabaseError as exc:
        # A missing or corrupt cache is rebuildable. I/O, lock, and active-journal
        # failures must propagate so they cannot silently discard a healthy cache.
        if getattr(exc, "sqlite_errorname", "") in {"SQLITE_NOTADB", "SQLITE_CORRUPT"}:
            return
        if str(exc).startswith(("no such table:", "no such column:")):
            return
        raise


def _fts_word_query(query: str, columns: str | None = None) -> str | None:
    tokens = TOKEN_RE.findall(_nfc(query))
    if not tokens:
        return None
    escaped = " OR ".join(f'"{t}"' for t in dict.fromkeys(tokens))
    return f"{columns}: ({escaped})" if columns else escaped


def _fts_tri_query(query: str, columns: str | None = None) -> str | None:
    tokens = [t for t in TOKEN_RE.findall(_nfc(query)) if len(t) >= 3]
    if not tokens:
        return None
    escaped = " OR ".join(f'"{t}"' for t in dict.fromkeys(tokens))
    return f"{columns}: ({escaped})" if columns else escaped


def _fts_compact_query(query: str, *, history: bool = False) -> str | None:
    tokens = TOKEN_RE.findall(_nfc(query))
    if not tokens:
        return None
    terms: list[str] = []
    full = _compact_key(query)
    if 3 <= len(full) <= 48 and len(tokens) <= 4:
        terms.append(full)
    for i in range(len(tokens) - 1):
        pair = _compact_key(tokens[i] + tokens[i + 1])
        if 3 <= len(pair) <= 48:
            terms.append(pair)
    for tok in tokens:
        ct = _compact_key(tok)
        if 3 <= len(ct) <= 48:
            terms.append(ct)
    unique = list(dict.fromkeys(terms))[:10]
    if not unique:
        return None
    escaped = " OR ".join(f'"{t}"' for t in unique)
    columns = "{compact_text history_compact}" if history else "compact_text"
    return f"{columns}: ({escaped})"


def _fts_phrase_word_query(terms: tuple[str, ...], columns: str | None = None) -> str | None:
    phrases: list[str] = []
    for term in terms:
        toks = TOKEN_RE.findall(_nfc(term))
        if toks:
            phrases.append(" ".join(toks))
    unique = list(dict.fromkeys(phrases))[:10]
    if not unique:
        return None
    escaped = " OR ".join(f'"{p}"' for p in unique)
    return f"{columns}: ({escaped})" if columns else escaped


def _fts_phrase_tri_query(terms: tuple[str, ...], columns: str | None = None) -> str | None:
    phrases: list[str] = []
    for term in terms:
        norm = " ".join(_nfc(term).replace("\x00", " ").split()).replace('"', " ").strip()
        if len(norm) >= 3:
            phrases.append(norm)
    unique = list(dict.fromkeys(phrases))[:10]
    if not unique:
        return None
    escaped = " OR ".join(f'"{p}"' for p in unique)
    return f"{columns}: ({escaped})" if columns else escaped


def _fts_compact_terms_query(terms: tuple[str, ...], *, history: bool = False) -> str | None:
    compacts: list[str] = []
    for term in terms:
        ct = _compact_key(term)
        if 3 <= len(ct) <= 48:
            compacts.append(ct)
    unique = list(dict.fromkeys(compacts))[:10]
    if not unique:
        return None
    escaped = " OR ".join(f'"{t}"' for t in unique)
    columns = "{compact_text history_compact}" if history else "compact_text"
    return f"{columns}: ({escaped})"


_KO_PARTICLES: tuple[str, ...] = (
    "에서는", "으로는", "에게는", "한테는", "까지는", "부터는",
    "에서도", "으로도", "에게도", "한테도", "까지도", "부터도",
    "이라는", "라고는",
    "에서", "으로", "에게", "한테", "까지", "부터", "처럼", "만큼",
    "보다", "마저", "조차", "밖에", "이나", "이라", "라는", "이랑", "하고",
    "은", "는", "이", "가", "을", "를", "의", "에", "로", "와", "과", "도", "만", "랑",
)


def _query_span_compacts(query: str) -> set[str]:
    q_compact = _compact_key(query)
    spans: set[str] = set()
    if q_compact:
        spans.add(q_compact)
    tokens = TOKEN_RE.findall(_nfc(query))
    n = len(tokens)
    for i in range(n):
        max_j = min(n, i + 6)
        for j in range(i + 1, max_j + 1):
            span = _compact_key("".join(tokens[i:j]))
            if not span:
                continue
            spans.add(span)
            last_low = tokens[j - 1].lower()
            if not last_low.isascii():
                for part in _KO_PARTICLES:
                    if not last_low.endswith(part):
                        continue
                    stem = span[:-len(part)]
                    if len(stem) < 2:
                        continue
                    # 로 also ends short noun compounds. Treat those as literal words;
                    # on longer stems accept 로 only after a vowel or final rieul.
                    if part == "로" and len(stem) < 3:
                        continue
                    if "가" <= stem[-1] <= "힣":
                        final = (ord(stem[-1]) - ord("가")) % 28
                        if part in {"은", "이", "을", "과"} and not final:
                            continue
                        if part in {"는", "가", "를", "와"} and final:
                            continue
                        if part.startswith("로") and final not in (0, 8):
                            continue
                    spans.add(stem)
    return spans


def _parse_aliases_json(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, str) or not raw:
        return ()
    try:
        items = json.loads(raw)
    except json.JSONDecodeError:
        return ()
    if not isinstance(items, list):
        return ()
    return tuple(str(x).strip() for x in items if isinstance(x, str) and x.strip())


def _expand_alias_terms(
    query: str,
    doc_aliases_by_id: dict[str, tuple[str, ...]],
) -> tuple[str, ...]:
    span_compacts = _query_span_compacts(query)
    if not span_compacts:
        return ()

    matched_siblings: list[str] = []
    for aliases in doc_aliases_by_id.values():
        if len(aliases) < 2:
            continue
        hit = False
        for alias in aliases:
            akey = _compact_key(alias)
            if len(akey) >= 2 and akey in span_compacts:
                hit = True
                break
        if hit:
            for alias in aliases:
                ak = _compact_key(alias)
                if ak and ak not in span_compacts:
                    matched_siblings.append(alias)

    return tuple(dict.fromkeys(matched_siblings))[:8]


def _make_snippet(
    text: str,
    query: str,
    max_len: int = 240,
    extra_terms: tuple[str, ...] = (),
) -> str:
    clean = " ".join(_nfc(text).split())
    if len(clean) <= max_len:
        return clean
    tokens = TOKEN_RE.findall(_nfc(query).lower())
    for term in extra_terms:
        tokens.extend(TOKEN_RE.findall(_nfc(term).lower()))
    low = clean.lower()
    pos = -1
    for tok in dict.fromkeys(tokens):
        idx = low.find(tok)
        if idx >= 0:
            pos = idx
            break
    if pos < 0:
        return clean[: max_len - 3] + "..."
    start = max(0, pos - 60)
    end = min(len(clean), start + max_len)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(clean) else ""
    return f"{prefix}{clean[start:end]}{suffix}"


class EngramIndex:
    def __init__(
        self,
        vault_path: Path,
        embed_config: EmbedConfig | None = None,
        *,
        read_only: bool = False,
    ) -> None:
        self.vault_path = vault_path.absolute()
        self.db_path = self.vault_path / ".index" / "engram.db"
        self.embed_config = embed_config or EmbedConfig(enabled=False)
        self.embedder = GeminiEmbedder(self.embed_config) if self.embed_config.enabled else None
        self.read_only = read_only

    @contextlib.contextmanager
    def capture_lock(self):
        if self.read_only:
            raise PermissionError("Cannot acquire capture lock in read-only mode")
        with _vault_lock(self.vault_path, ".capture.lock"):
            yield

    def sync(self, *, force_rebuild: bool = False) -> SyncResult:
        if self.read_only:
            raise PermissionError("Cannot run sync() in read-only mode")

        pending_items: list[tuple[str, str]] = []

        # Phase 1: short serialized scan + metadata DB commit (zero network I/O under lock)
        with vault_generation_lock(self.vault_path), _vault_lock(self.vault_path, ".sync.lock"):
            docs, doc_errors = scan_docs_with_errors(self.vault_path)
            captures, cap_errors = scan_captures_with_errors(self.vault_path)
            scan_error_details = [
                {"code": e.code, "path": e.path, "detail": e.detail}
                for e in (*doc_errors, *cap_errors)
            ]

            info: SyncResult = {
                "docs": len(docs),
                "pending_captures": len(captures),
                "embedded_now": 0,
                "embed_model": self.embed_config.model if self.embed_config.enabled else None,
                "embed_error": None,
                "scan_errors": scan_error_details,
            }
            if scan_error_details:
                return info

            with _write_index(self.vault_path, self.db_path, rebuild=force_rebuild) as (conn, old):
                existing_docs = {
                    row["id"]: (row["mtime_ns"], row["content_hash"])
                    for row in conn.execute("SELECT id, mtime_ns, content_hash FROM docs")
                }
                live_doc_ids = {d.id for d in docs}
                for doc_id in set(existing_docs) - live_doc_ids:
                    conn.execute("DELETE FROM docs WHERE id = ?", (doc_id,))
                    conn.execute("DELETE FROM docs_fts_word WHERE id = ?", (doc_id,))
                    conn.execute("DELETE FROM docs_fts_tri WHERE id = ?", (doc_id,))
                    conn.execute("DELETE FROM links WHERE src_id = ?", (doc_id,))

                for d in docs:
                    prev = existing_docs.get(d.id)
                    if prev != (d.mtime_ns, d.content_hash):
                        self._upsert_doc(conn, d)

                existing_caps = {
                    row["capture_id"]: (row["mtime_ns"], row["content_hash"])
                    for row in conn.execute("SELECT capture_id, mtime_ns, content_hash FROM captures")
                }
                live_cap_ids = {c.capture_id for c in captures}
                for cap_id in set(existing_caps) - live_cap_ids:
                    conn.execute("DELETE FROM captures WHERE capture_id = ?", (cap_id,))
                    conn.execute("DELETE FROM captures_fts_word WHERE capture_id = ?", (cap_id,))
                    conn.execute("DELETE FROM captures_fts_tri WHERE capture_id = ?", (cap_id,))

                for c in captures:
                    prev = existing_caps.get(c.capture_id)
                    if prev != (c.mtime_ns, c.content_hash):
                        self._upsert_capture(conn, c)

                if force_rebuild:
                    live_hashes = {d.content_hash for d in docs if not d.no_embed} | {c.content_hash for c in captures}
                    conn.executemany(
                        "INSERT INTO embedding_cache (content_hash, model, dim, vec) VALUES (?, ?, ?, ?)",
                        _reusable_embeddings(old, live_hashes),
                    )
                if self.embedder and self.embed_config.enabled:
                    pending_items = self._collect_missing_embeddings(conn, docs, captures)

        # Phase 2: network embedding calls completely outside DB and file locks
        embed_error: str | None = None
        computed_vecs: list[tuple[str, array.array]] = []
        if pending_items and self.embedder and self.embed_config.enabled:
            chunk_size = 20
            for start in range(0, len(pending_items), chunk_size):
                chunk = pending_items[start : start + chunk_size]
                try:
                    vecs = self.embedder.embed_batch([text for _, text in chunk], batch_size=chunk_size)
                except EmbeddingError as exc:
                    embed_error = exc.reason
                    break
                for (content_hash, _), vec in zip(chunk, vecs):
                    computed_vecs.append((content_hash, vec))

        # Phase 3: brief cache write transaction
        embedded_now = 0
        if computed_vecs:
            model = self.embed_config.model
            dim = self.embed_config.dim
            with (vault_generation_lock(self.vault_path), _vault_lock(self.vault_path, ".sync.lock"),
                  _connect(self.vault_path, self.db_path) as conn):
                for content_hash, vec in computed_vecs:
                    conn.execute(
                        "INSERT OR REPLACE INTO embedding_cache (content_hash, model, dim, vec) VALUES (?, ?, ?, ?)",
                        (content_hash, model, dim, vec.tobytes()),
                    )
                    embedded_now += 1

        info.update(embedded_now=embedded_now, embed_error=embed_error)
        return info

    def _upsert_doc(self, conn: sqlite3.Connection, d: DocRecord) -> None:
        aliases_str = " ".join(d.aliases)
        compact_active = _compact_lines(f"{d.title}\n{aliases_str}\n{d.summary}\n{d.active_body}")
        conn.execute(
            """
            INSERT OR REPLACE INTO docs
            (id, rel_path, scope, domain, kind, title, aliases_json, no_embed, summary, updated, review_by,
             status, superseded_by, source_ref, active_body, history_body, content_hash, mtime_ns)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                d.id,
                d.rel_path,
                d.scope,
                d.domain,
                d.kind,
                d.title,
                json.dumps(list(d.aliases), ensure_ascii=False),
                1 if d.no_embed else 0,
                d.summary,
                d.updated,
                d.review_by,
                d.status,
                d.superseded_by,
                d.source_ref,
                d.active_body,
                d.history_body,
                d.content_hash,
                d.mtime_ns,
            ),
        )
        conn.execute("DELETE FROM docs_fts_word WHERE id = ?", (d.id,))
        conn.execute("DELETE FROM docs_fts_tri WHERE id = ?", (d.id,))
        fields = tuple(map(_nfc, (d.title, aliases_str, d.summary, d.active_body, d.history_body)))
        conn.execute(
            "INSERT INTO docs_fts_word (id, title, aliases, summary, active_body, history_body) VALUES (?, ?, ?, ?, ?, ?)",
            (d.id, *fields),
        )
        conn.execute(
            "INSERT INTO docs_fts_tri (id, title, aliases, summary, active_body, history_body, compact_text, history_compact) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (d.id, *fields, compact_active, _compact_lines(d.history_body)),
        )
        conn.execute("DELETE FROM links WHERE src_id = ?", (d.id,))
        for dst in d.links:
            conn.execute("INSERT OR IGNORE INTO links (src_id, dst_id) VALUES (?, ?)", (d.id, dst))

    def _upsert_capture(self, conn: sqlite3.Connection, c: CaptureRecord) -> None:
        entities_str = " ".join(c.entities)
        compact_cap = _compact_lines(f"{c.text}\n{entities_str}")
        conn.execute(
            """
            INSERT OR REPLACE INTO captures
            (capture_id, rel_path, created_at, actor, origin_tier, kind, domain, stakes,
             review_by, entities_json, text, content_hash, mtime_ns)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                c.capture_id,
                c.rel_path,
                c.created_at,
                c.actor,
                c.origin_tier,
                c.kind,
                c.domain,
                c.stakes,
                c.review_by,
                json.dumps(list(c.entities), ensure_ascii=False),
                c.text,
                c.content_hash,
                c.mtime_ns,
            ),
        )
        conn.execute("DELETE FROM captures_fts_word WHERE capture_id = ?", (c.capture_id,))
        conn.execute("DELETE FROM captures_fts_tri WHERE capture_id = ?", (c.capture_id,))
        conn.execute(
            "INSERT INTO captures_fts_word (capture_id, text, entities) VALUES (?, ?, ?)",
            (c.capture_id, _nfc(c.text), _nfc(entities_str)),
        )
        conn.execute(
            "INSERT INTO captures_fts_tri (capture_id, text, entities, compact_text) VALUES (?, ?, ?, ?)",
            (c.capture_id, _nfc(c.text), _nfc(entities_str), compact_cap),
        )

    def _collect_missing_embeddings(
        self,
        conn: sqlite3.Connection,
        docs: list[DocRecord],
        captures: list[CaptureRecord],
    ) -> list[tuple[str, str]]:
        model = self.embed_config.model
        dim = self.embed_config.dim
        cached = {
            row["content_hash"]
            for row in conn.execute(
                "SELECT content_hash FROM embedding_cache WHERE model = ? AND dim = ?",
                (model, dim),
            )
        }
        pending_items: list[tuple[str, str]] = []
        for d in docs:
            if d.no_embed:
                continue
            if d.content_hash not in cached:
                if d.aliases:
                    text = f"{d.title}\n{' | '.join(d.aliases)}\n{d.summary}\n{d.active_body}"
                else:
                    text = f"{d.title}\n{d.summary}\n{d.active_body}"
                pending_items.append((d.content_hash, text))
                cached.add(d.content_hash)
        # Captures have no document frontmatter. Disable embeddings on the client
        # to keep capture text and recall queries local as well.
        for c in captures:
            if c.content_hash not in cached:
                pending_items.append((c.content_hash, f"{c.text}\n{' '.join(c.entities)}".strip()))
                cached.add(c.content_hash)
        return pending_items

    def _load_vec_map_from_conn(self, conn: sqlite3.Connection) -> dict[str, array.array]:
        vec_map: dict[str, array.array] = {}
        dim = self.embed_config.dim
        for row in conn.execute(
            "SELECT content_hash, vec FROM embedding_cache WHERE model = ? AND dim = ?",
            (self.embed_config.model, dim),
        ):
            v = _decode_vec(row["vec"], dim)
            if v is not None:
                vec_map[row["content_hash"]] = v
        return vec_map

    def _load_vec_map_ro(self) -> dict[str, array.array]:
        try:
            with _connect_ro(self.vault_path, self.db_path) as conn:
                return self._load_vec_map_from_conn(conn)
        except (OSError, PermissionError, sqlite3.Error):
            return {}

    @contextlib.contextmanager
    def _in_memory_snapshot(self):
        with vault_generation_lock(self.vault_path):
            docs, doc_errors = scan_docs_with_errors(self.vault_path)
            captures, cap_errors = scan_captures_with_errors(self.vault_path)
        with contextlib.closing(sqlite3.connect(":memory:")) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA temp_store=MEMORY")
            with conn:
                _ensure_schema(conn)
                for d in docs:
                    self._upsert_doc(conn, d)
                for c in captures:
                    self._upsert_capture(conn, c)
            yield conn, (*doc_errors, *cap_errors)

    def _execute_recall_query(
        self,
        conn: sqlite3.Connection,
        query: str,
        *,
        domain: str | None,
        kind: str | None,
        include_history: bool,
        hops: int,
        limit: int,
        search_mode: str,
        embed_error: str | None,
        q_vec: array.array | None,
        vec_map: dict[str, array.array],
        scan_errors: tuple[ScanError, ...],
    ) -> RecallResult:
        today = dt.date.today().isoformat()
        total_docs = conn.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
        pending_caps = conn.execute("SELECT COUNT(*) FROM captures").fetchone()[0]

        all_doc_rows = {row["id"]: row for row in conn.execute("SELECT * FROM docs")}
        doc_rows = {
            doc_id: row
            for doc_id, row in all_doc_rows.items()
            if (include_history or row["status"] == "active")
            and (not domain or row["domain"] == domain)
            and (not kind or row["kind"] == kind)
        }
        cap_rows = {
            row["capture_id"]: row
            for row in conn.execute("SELECT * FROM captures")
            if (not domain or row["domain"] == domain)
            and (not kind or row["kind"] == kind)
        }

        adj: dict[str, set[str]] = {}
        for row in conn.execute("SELECT src_id, dst_id FROM links"):
            adj.setdefault(row["src_id"], set()).add(row["dst_id"])
            adj.setdefault(row["dst_id"], set()).add(row["src_id"])

        scores: dict[tuple[str, str], float] = {}
        signals: dict[tuple[str, str], dict[str, float]] = {}

        def add_signal(key: tuple[str, str], name: str, value: float) -> None:
            scores[key] = scores.get(key, 0.0) + value
            signals.setdefault(key, {})[name] = round(value, 5)

        doc_filters: list[str] = []
        doc_filter_params: list[object] = []
        if not include_history:
            doc_filters.append("d.status = 'active'")
        if domain:
            doc_filters.append("d.domain = ?")
            doc_filter_params.append(domain)
        if kind:
            doc_filters.append("d.kind = ?")
            doc_filter_params.append(kind)
        doc_filter_sql = (" AND " + " AND ".join(doc_filters)) if doc_filters else ""

        cap_filters: list[str] = []
        cap_filter_params: list[object] = []
        if domain:
            cap_filters.append("c.domain = ?")
            cap_filter_params.append(domain)
        if kind:
            cap_filters.append("c.kind = ?")
            cap_filter_params.append(kind)
        cap_filter_sql = (" AND " + " AND ".join(cap_filters)) if cap_filters else ""

        cols = None if include_history else "{title aliases summary active_body}"
        doc_aliases_by_id = {
            doc_id: _parse_aliases_json(row["aliases_json"])
            for doc_id, row in all_doc_rows.items()
            if include_history or row["status"] == "active"
        }
        expanded_terms = _expand_alias_terms(query, doc_aliases_by_id)

        def run_doc_fts(
            q_text: str,
            *,
            prefix: str,
            w_word: float,
            w_tri: float,
            w_compact: float,
        ) -> None:
            wq = _fts_word_query(q_text, cols)
            tq = _fts_tri_query(q_text, cols)
            cq = _fts_compact_query(q_text, history=include_history)
            if wq:
                rows = conn.execute(
                    f"SELECT f.id FROM docs_fts_word f JOIN docs d ON d.id = f.id "
                    f"WHERE docs_fts_word MATCH ?{doc_filter_sql} "
                    f"ORDER BY bm25(docs_fts_word, 0, 3.0, 3.0, 2.0, 1.0, 0.5) LIMIT 40",
                    [wq, *doc_filter_params],
                ).fetchall()
                for rank, row in enumerate(rows, start=1):
                    add_signal(("doc", row["id"]), f"{prefix}word", w_word / (RRF_K + rank))
            if tq:
                rows = conn.execute(
                    f"SELECT f.id FROM docs_fts_tri f JOIN docs d ON d.id = f.id "
                    f"WHERE docs_fts_tri MATCH ?{doc_filter_sql} "
                    f"ORDER BY bm25(docs_fts_tri) LIMIT 40",
                    [tq, *doc_filter_params],
                ).fetchall()
                for rank, row in enumerate(rows, start=1):
                    add_signal(("doc", row["id"]), f"{prefix}tri", w_tri / (RRF_K + rank))
            if cq:
                rows = conn.execute(
                    f"SELECT f.id FROM docs_fts_tri f JOIN docs d ON d.id = f.id "
                    f"WHERE docs_fts_tri MATCH ?{doc_filter_sql} "
                    f"ORDER BY bm25(docs_fts_tri) LIMIT 40",
                    [cq, *doc_filter_params],
                ).fetchall()
                for rank, row in enumerate(rows, start=1):
                    add_signal(("doc", row["id"]), f"{prefix}compact", w_compact / (RRF_K + rank))

        def run_cap_fts(
            q_text: str,
            *,
            prefix: str,
            w_word: float,
            w_tri: float,
            w_compact: float,
        ) -> None:
            cwq = _fts_word_query(q_text)
            ctq = _fts_tri_query(q_text, "{text entities}")
            ccq = _fts_compact_query(q_text)
            if cwq:
                rows = conn.execute(
                    f"SELECT f.capture_id FROM captures_fts_word f JOIN captures c ON c.capture_id = f.capture_id "
                    f"WHERE captures_fts_word MATCH ?{cap_filter_sql} "
                    f"ORDER BY bm25(captures_fts_word) LIMIT 20",
                    [cwq, *cap_filter_params],
                ).fetchall()
                for rank, row in enumerate(rows, start=1):
                    add_signal(("capture", row["capture_id"]), f"{prefix}word", w_word / (RRF_K + rank))
            if ctq:
                rows = conn.execute(
                    f"SELECT f.capture_id FROM captures_fts_tri f JOIN captures c ON c.capture_id = f.capture_id "
                    f"WHERE captures_fts_tri MATCH ?{cap_filter_sql} "
                    f"ORDER BY bm25(captures_fts_tri) LIMIT 20",
                    [ctq, *cap_filter_params],
                ).fetchall()
                for rank, row in enumerate(rows, start=1):
                    add_signal(("capture", row["capture_id"]), f"{prefix}tri", w_tri / (RRF_K + rank))
            if ccq:
                rows = conn.execute(
                    f"SELECT f.capture_id FROM captures_fts_tri f JOIN captures c ON c.capture_id = f.capture_id "
                    f"WHERE captures_fts_tri MATCH ?{cap_filter_sql} "
                    f"ORDER BY bm25(captures_fts_tri) LIMIT 20",
                    [ccq, *cap_filter_params],
                ).fetchall()
                for rank, row in enumerate(rows, start=1):
                    add_signal(("capture", row["capture_id"]), f"{prefix}compact", w_compact / (RRF_K + rank))

        run_doc_fts(query, prefix="fts_", w_word=1.0, w_tri=0.85, w_compact=0.65)
        run_cap_fts(query, prefix="fts_", w_word=1.0, w_tri=0.85, w_compact=0.65)
        if expanded_terms:
            alias_doc_cols = "{title summary active_body history_body}" if include_history else "{title summary active_body}"
            alias_word_q = _fts_phrase_word_query(expanded_terms, alias_doc_cols)
            alias_tri_q = _fts_phrase_tri_query(expanded_terms, alias_doc_cols)
            alias_compact_q = _fts_compact_terms_query(expanded_terms)
            alias_best: dict[tuple[str, str], float] = {}

            def record_alias_best(key: tuple[str, str], value: float) -> None:
                if value > alias_best.get(key, 0.0):
                    alias_best[key] = value

            if alias_word_q:
                rows = conn.execute(
                    f"SELECT f.id FROM docs_fts_word f JOIN docs d ON d.id = f.id "
                    f"WHERE docs_fts_word MATCH ?{doc_filter_sql} "
                    f"ORDER BY bm25(docs_fts_word, 0, 3.0, 3.0, 2.0, 1.0, 0.5) LIMIT 40",
                    [alias_word_q, *doc_filter_params],
                ).fetchall()
                for rank, row in enumerate(rows, start=1):
                    record_alias_best(("doc", row["id"]), 0.85 / (RRF_K + rank))
            if alias_tri_q:
                rows = conn.execute(
                    f"SELECT f.id FROM docs_fts_tri f JOIN docs d ON d.id = f.id "
                    f"WHERE docs_fts_tri MATCH ?{doc_filter_sql} "
                    f"ORDER BY bm25(docs_fts_tri) LIMIT 40",
                    [alias_tri_q, *doc_filter_params],
                ).fetchall()
                for rank, row in enumerate(rows, start=1):
                    record_alias_best(("doc", row["id"]), 0.75 / (RRF_K + rank))
            if alias_compact_q:
                rows = conn.execute(
                    f"SELECT f.id FROM docs_fts_tri f JOIN docs d ON d.id = f.id "
                    f"WHERE docs_fts_tri MATCH ?{doc_filter_sql} "
                    f"ORDER BY bm25(docs_fts_tri) LIMIT 40",
                    [_fts_compact_terms_query(expanded_terms, history=include_history), *doc_filter_params],
                ).fetchall()
                for rank, row in enumerate(rows, start=1):
                    record_alias_best(("doc", row["id"]), 0.65 / (RRF_K + rank))

            cap_alias_word_q = _fts_phrase_word_query(expanded_terms)
            cap_alias_tri_q = _fts_phrase_tri_query(expanded_terms, "{text entities}")
            if cap_alias_word_q:
                rows = conn.execute(
                    f"SELECT f.capture_id FROM captures_fts_word f JOIN captures c ON c.capture_id = f.capture_id "
                    f"WHERE captures_fts_word MATCH ?{cap_filter_sql} "
                    f"ORDER BY bm25(captures_fts_word) LIMIT 20",
                    [cap_alias_word_q, *cap_filter_params],
                ).fetchall()
                for rank, row in enumerate(rows, start=1):
                    record_alias_best(("capture", row["capture_id"]), 0.85 / (RRF_K + rank))
            if cap_alias_tri_q:
                rows = conn.execute(
                    f"SELECT f.capture_id FROM captures_fts_tri f JOIN captures c ON c.capture_id = f.capture_id "
                    f"WHERE captures_fts_tri MATCH ?{cap_filter_sql} "
                    f"ORDER BY bm25(captures_fts_tri) LIMIT 20",
                    [cap_alias_tri_q, *cap_filter_params],
                ).fetchall()
                for rank, row in enumerate(rows, start=1):
                    record_alias_best(("capture", row["capture_id"]), 0.75 / (RRF_K + rank))
            if alias_compact_q:
                rows = conn.execute(
                    f"SELECT f.capture_id FROM captures_fts_tri f JOIN captures c ON c.capture_id = f.capture_id "
                    f"WHERE captures_fts_tri MATCH ?{cap_filter_sql} "
                    f"ORDER BY bm25(captures_fts_tri) LIMIT 20",
                    [alias_compact_q, *cap_filter_params],
                ).fetchall()
                for rank, row in enumerate(rows, start=1):
                    record_alias_best(("capture", row["capture_id"]), 0.65 / (RRF_K + rank))

            for key, bridge_val in alias_best.items():
                sig = signals.get(key, {})
                existing_fts = max(
                    sig.get("fts_word", 0.0),
                    sig.get("fts_tri", 0.0),
                    sig.get("fts_compact", 0.0),
                )
                if bridge_val > existing_fts:
                    add_signal(key, "alias_bridge", bridge_val - existing_fts)

        q_raw_low = query.strip().lower()
        q_compact = _compact_key(query)
        for doc_id, row in doc_rows.items():
            title_compact = _compact_key(row["title"])
            doc_id_compact = _compact_key(doc_id)
            alias_compacts = {
                _compact_key(a)
                for a in doc_aliases_by_id.get(doc_id, ())
                if _compact_key(a)
            }
            if q_raw_low == doc_id.lower() or (
                q_compact
                and (q_compact == title_compact or q_compact == doc_id_compact or q_compact in alias_compacts)
            ):
                add_signal(("doc", doc_id), "exact_match", 0.15)
            elif len(q_compact) >= 3 and (
                q_compact in title_compact or any(q_compact in ac for ac in alias_compacts)
            ):
                add_signal(("doc", doc_id), "title_match", 0.025)

        if len(q_compact) >= 6:
            for cap_id, row in cap_rows.items():
                if q_compact in _compact_key(row["text"]):
                    add_signal(("capture", cap_id), "direct_text", 0.025)

        if q_vec is not None and vec_map:
            sem_ranked: list[tuple[float, tuple[str, str]]] = []
            for doc_id, row in doc_rows.items():
                if row["no_embed"]:
                    continue
                v = vec_map.get(row["content_hash"])
                if v is not None and len(v) == len(q_vec):
                    sim = dot_product(q_vec, v)
                    if sim >= 0.25:
                        sem_ranked.append((sim, ("doc", doc_id)))
            for cap_id, row in cap_rows.items():
                v = vec_map.get(row["content_hash"])
                if v is not None and len(v) == len(q_vec):
                    sim = dot_product(q_vec, v)
                    if sim >= 0.25:
                        sem_ranked.append((sim, ("capture", cap_id)))
            sem_ranked.sort(key=lambda item: item[0], reverse=True)
            for rank, (sim, key) in enumerate(sem_ranked[:40], start=1):
                add_signal(key, "semantic", 1.35 / (RRF_K + rank))
                signals[key]["cosine"] = round(sim, 4)

        def doc_multiplier(row: sqlite3.Row) -> float:
            if row["status"] != "active":
                return 0.70
            if is_valid_date(row["review_by"]) and row["review_by"] < today:
                return 0.90
            return 1.0

        direct_doc_scores = sorted(
            (
                (item_id, sc * doc_multiplier(all_doc_rows[item_id]))
                for (stype, item_id), sc in scores.items()
                if stype == "doc"
            ),
            key=lambda kv: kv[1],
            reverse=True,
        )
        seed_docs = [item_id for item_id, _ in direct_doc_scores[:5]]
        min_seed_score = direct_doc_scores[min(4, len(direct_doc_scores) - 1)][1] if direct_doc_scores else 0.0

        via_graph_ids: set[str] = set()
        if hops > 0 and seed_docs and min_seed_score > 0.0:
            frontier = set(seed_docs)
            visited = set(seed_docs)
            seed_cap = max(0.0, min_seed_score - 1e-4)
            for hop in range(1, hops + 1):
                next_frontier: set[str] = set()
                raw_bonus = (0.35 / hop) / (RRF_K + 5)
                pure_graph_cap = min(seed_cap, min_seed_score * (0.85 / hop))
                for src in frontier:
                    for nbr in adj.get(src, ()):
                        if nbr in visited:
                            continue
                        if nbr not in doc_rows:
                            continue
                        visited.add(nbr)
                        next_frontier.add(nbr)
                        nbr_mult = doc_multiplier(all_doc_rows[nbr])
                        cur_eff = scores.get(("doc", nbr), 0.0) * nbr_mult
                        if ("doc", nbr) not in scores:
                            via_graph_ids.add(nbr)
                            eff_bonus = min(raw_bonus, pure_graph_cap / nbr_mult)
                        else:
                            eff_bonus = min(raw_bonus, max(0.0, (seed_cap - cur_eff) / nbr_mult))
                        if eff_bonus > 0.0:
                            add_signal(("doc", nbr), f"graph_hop{hop}", eff_bonus)
                frontier = next_frontier

        hits: list[RecallHit] = []
        for (stype, item_id), raw_score in scores.items():
            if stype == "doc":
                row = all_doc_rows[item_id]
                final_score = round(raw_score * doc_multiplier(row), 6)
                basis = row["active_body"]
                if include_history and row["history_body"]:
                    basis = f"{basis}\n{row['history_body']}"
                hits.append(
                    RecallHit(
                        id=item_id,
                        source_type="doc",
                        title=row["title"],
                        summary=row["summary"],
                        domain=row["domain"],
                        kind=row["kind"],
                        status=row["status"],
                        updated=row["updated"],
                        review_by=row["review_by"],
                        score=final_score,
                        signals=signals[(stype, item_id)],
                        snippet=_make_snippet(basis or row["summary"], query, extra_terms=expanded_terms),
                        linked_ids=tuple(sorted(adj.get(item_id, ()))),
                        via_graph=item_id in via_graph_ids,
                    )
                )
            else:
                row = cap_rows[item_id]
                final_score = round(raw_score * 0.97, 6)
                hits.append(
                    RecallHit(
                        id=item_id,
                        source_type="capture",
                        title=f"[pending capture | {row['actor']}]",
                        summary=row["text"][:120],
                        domain=row["domain"] or "inbox",
                        kind=row["kind"],
                        status="pending",
                        updated=row["created_at"][:10],
                        review_by=row["review_by"],
                        score=final_score,
                        signals=signals[(stype, item_id)],
                        snippet=_make_snippet(row["text"], query, extra_terms=expanded_terms),
                        linked_ids=tuple(json.loads(row["entities_json"])),
                        via_graph=False,
                    )
                )

        hits.sort(key=lambda h: (h.score, h.updated), reverse=True)
        return RecallResult(
            query=query,
            search_mode=search_mode,  # type: ignore[arg-type]
            embed_model=self.embed_config.model if self.embed_config.enabled else None,
            embed_error=embed_error,
            total_docs=total_docs,
            pending_captures=pending_caps,
            hits=tuple(hits[:limit]),
            scan_errors=scan_errors,
        )

    def recall(
        self,
        query: str,
        *,
        domain: str | None = None,
        kind: str | None = None,
        include_history: bool = False,
        hops: int = 0,
        limit: int = 8,
    ) -> RecallResult:
        validate_vault_path(self.vault_path, self.vault_path)
        hops = max(0, min(2, hops))
        limit = max(1, min(30, limit))

        embed_error: str | None = None
        scan_errors: tuple[ScanError, ...] = ()
        if not self.read_only:
            sync_info = self.sync()
            embed_error = sync_info["embed_error"]
            scan_errors = tuple(ScanError(**e) for e in sync_info["scan_errors"])

        q_vec: array.array | None = None
        if self.embedder and self.embed_config.enabled and embed_error is None:
            try:
                q_vec = self.embedder.embed(query)
            except EmbeddingError as exc:
                embed_error = exc.reason

        if not self.embed_config.enabled:
            search_mode = "lexical"
        elif q_vec is not None:
            search_mode = "hybrid"
        else:
            search_mode = "lexical_fallback"

        if self.read_only or scan_errors:
            vec_map = self._load_vec_map_ro() if q_vec is not None else {}
            if self.embed_config.enabled and q_vec is not None and not vec_map:
                search_mode = "lexical_fallback"
            with self._in_memory_snapshot() as (mem_conn, current_errors):
                return self._execute_recall_query(
                    mem_conn,
                    query,
                    domain=domain,
                    kind=kind,
                    include_history=include_history,
                    hops=hops,
                    limit=limit,
                    search_mode=search_mode,
                    embed_error=embed_error,
                    q_vec=q_vec,
                    vec_map=vec_map,
                    scan_errors=tuple(dict.fromkeys((*scan_errors, *current_errors))),
                )

        with vault_generation_lock(self.vault_path), _connect_ro(self.vault_path, self.db_path, immutable=False) as conn:
            vec_map = self._load_vec_map_from_conn(conn) if q_vec is not None else {}
            return self._execute_recall_query(
                conn,
                query,
                domain=domain,
                kind=kind,
                include_history=include_history,
                hops=hops,
                limit=limit,
                search_mode=search_mode,
                embed_error=embed_error,
                q_vec=q_vec,
                vec_map=vec_map,
                scan_errors=scan_errors,
            )

    def find_related_docs(
        self,
        text: str,
        *,
        content_hash: str | None = None,
        limit: int = 3,
        min_cosine: float = 0.72,
    ) -> list[dict[str, object]]:
        if limit <= 0:
            return []
        try:
            with _connect_ro(self.vault_path, self.db_path, immutable=self.read_only) as conn:
                doc_rows = {
                    row["id"]: row
                    for row in conn.execute("SELECT * FROM docs WHERE status = 'active'")
                }
                if not doc_rows:
                    return []

                scores: dict[str, float] = {}
                cosines: dict[str, float] = {}

                cols = "{title aliases summary active_body}"
                word_q = _fts_word_query(text, cols)
                tri_q = _fts_tri_query(text, cols)
                compact_q = _fts_compact_query(text)
                if word_q:
                    rows = conn.execute(
                        "SELECT f.id FROM docs_fts_word f JOIN docs d ON d.id = f.id "
                        "WHERE docs_fts_word MATCH ? AND d.status = 'active' "
                        "ORDER BY bm25(docs_fts_word, 0, 3.0, 3.0, 2.0, 1.0, 0.5) LIMIT 10",
                        (word_q,),
                    ).fetchall()
                    for rank, row in enumerate(rows, start=1):
                        scores[row["id"]] = scores.get(row["id"], 0.0) + 1.0 / (RRF_K + rank)
                if tri_q:
                    rows = conn.execute(
                        "SELECT f.id FROM docs_fts_tri f JOIN docs d ON d.id = f.id "
                        "WHERE docs_fts_tri MATCH ? AND d.status = 'active' "
                        "ORDER BY bm25(docs_fts_tri) LIMIT 10",
                        (tri_q,),
                    ).fetchall()
                    for rank, row in enumerate(rows, start=1):
                        scores[row["id"]] = scores.get(row["id"], 0.0) + 0.85 / (RRF_K + rank)
                if compact_q:
                    rows = conn.execute(
                        "SELECT f.id FROM docs_fts_tri f JOIN docs d ON d.id = f.id "
                        "WHERE docs_fts_tri MATCH ? AND d.status = 'active' "
                        "ORDER BY bm25(docs_fts_tri) LIMIT 10",
                        (compact_q,),
                    ).fetchall()
                    for rank, row in enumerate(rows, start=1):
                        scores[row["id"]] = scores.get(row["id"], 0.0) + 0.65 / (RRF_K + rank)

                if content_hash and self.embed_config.enabled:
                    q_row = conn.execute(
                        "SELECT vec FROM embedding_cache WHERE content_hash = ? AND model = ? AND dim = ?",
                        (content_hash, self.embed_config.model, self.embed_config.dim),
                    ).fetchone()
                    q_vec = _decode_vec(q_row["vec"], self.embed_config.dim) if q_row is not None else None
                    if q_vec is not None:
                        vec_map = self._load_vec_map_from_conn(conn)
                        sem_ranked: list[tuple[float, str]] = []
                        for doc_id, row in doc_rows.items():
                            if row["no_embed"]:
                                continue
                            v = vec_map.get(row["content_hash"])
                            if v is not None and len(v) == len(q_vec):
                                sim = dot_product(q_vec, v)
                                if sim >= min_cosine:
                                    sem_ranked.append((sim, doc_id))
                        sem_ranked.sort(key=lambda item: item[0], reverse=True)
                        for rank, (sim, doc_id) in enumerate(sem_ranked[:10], start=1):
                            scores[doc_id] = scores.get(doc_id, 0.0) + 1.35 / (RRF_K + rank)
                            cosines[doc_id] = round(sim, 4)

                ranked_ids = sorted(scores, key=lambda doc_id: scores[doc_id], reverse=True)[:limit]
                out: list[dict[str, object]] = []
                for doc_id in ranked_ids:
                    row = doc_rows[doc_id]
                    item: dict[str, object] = {
                        "id": doc_id,
                        "title": row["title"],
                        "summary": row["summary"],
                        "domain": row["domain"],
                        "kind": row["kind"],
                    }
                    if doc_id in cosines:
                        item["cosine"] = cosines[doc_id]
                    out.append(item)
                return out
        except (OSError, PermissionError, sqlite3.Error):
            return []

    def check_capture_duplicate(
        self,
        text: str,
        *,
        origin_tier: str = "direct",
        kind: str = "fact",
        stakes: str = "normal",
        domain: str | None = None,
        review_by: str | None = None,
        entities: tuple[str, ...] = (),
    ) -> dict[str, object] | None:
        """Exact-only duplicate check (0 API calls). Never suppresses semantic-only matches or high-stakes captures."""
        if stakes == "high":
            return None

        norm_new = _normalize_for_dedup(text)
        if not norm_new:
            return None

        captures, cap_errors = scan_captures_with_errors(self.vault_path)
        for cap in captures:
            if not _capture_covered_by_inbox(
                cap,
                origin_tier=origin_tier,
                kind=kind,
                stakes=stakes,
                domain=domain,
                review_by=review_by,
                entities=entities,
            ):
                continue
            if _normalize_for_dedup(cap.text) == norm_new:
                return {
                    "reason": "exact_match",
                    "matched_source": "inbox",
                    "matched_id": cap.capture_id,
                    "scan_errors": [asdict(error) for error in cap_errors],
                    "cosine": 1.0,
                }

        docs, doc_errors = scan_docs_with_errors(self.vault_path)
        active_docs = [d for d in docs if d.status == "active" and d.scope in {"node", "model"}]
        for doc in active_docs:
            for fact in _node_facts_for_dedup(doc):
                if _normalize_for_dedup(fact) != norm_new:
                    continue
                if not _capture_covered_by_node(
                    doc, kind=kind, domain=domain, review_by=review_by, entities=entities, fact=fact,
                ):
                    continue
                return {
                    "reason": "exact_match",
                    "matched_source": "node",
                    "matched_id": doc.id,
                    "scan_errors": [asdict(error) for error in (*cap_errors, *doc_errors)],
                    "cosine": 1.0,
                    "matched_doc": {
                        "id": doc.id,
                        "title": doc.title,
                        "summary": doc.summary,
                        "domain": doc.domain,
                        "kind": doc.kind,
                        "cosine": 1.0,
                    },
                }

        return None
