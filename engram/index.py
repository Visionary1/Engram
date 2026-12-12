from __future__ import annotations

import array
import calendar
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
import stat
import unicodedata
import uuid
from bisect import bisect_left
from itertools import groupby
from collections import OrderedDict
from dataclasses import asdict, dataclass, replace
from threading import Lock
from pathlib import Path

from ._timing import cache_source, phase
from ._sqlite_io import index_stamps
from ._sqlite_worker import request as _sqlite_io
from .embeddings import EmbeddingError, GeminiEmbedder, dot_product
from .types import TraceRecord, DocRecord, EmbedConfig, RecallHit, RecallResult, ScanError, SyncResult
from .vault import (
    VaultBoundaryError,
    _file_stamp,
    iter_markdown_lines,
    load_index_file,
    scan_index_files,
    open_vault_dir,
    open_vault_file,
    is_valid_date,
    scan_traces_with_errors,
    scan_memories_with_errors,
    validate_vault_path,
    vault_generation_lock,
)

TOKEN_RE = re.compile(r"[0-9A-Za-z가-힣_]+")
COMPACT_SEP_RE = re.compile(r"[^0-9A-Za-z가-힣]+")
SCHEMA_VERSION = "7"
TRACE_PARSER_STAMP = "origin-v2:"
RRF_K = 40.0
_FLOAT_ITEMSIZE = array.array("f").itemsize

_QUERY_DATE_RE = re.compile(
    r"(?<![\w./-])(?:"
    r"(?P<numeric>[0-9]{4}[-./][0-9]+(?:[-./][0-9]+)?)(?![A-Za-z0-9_]|[./-][0-9])"
    r"|(?P<year>[0-9]{4})\s*년(?:\s*(?P<month>[0-9]+)\s*월(?:\s*(?P<day>[0-9]+)\s*일)?)?"
    r"|(?P<relative>지난\s*달|저번\s*달|이번\s*달|작년|지난해|올해|(?:last|this)\s+(?:month|year)\b)"
    r"|(?P<fragment>[0-9]{1,2}\s*[월일]|내년|재작년|지지난\s*달"
    r"|다음\s*[해달](?=(?:에는|에도|에서|으로|에|엔|의|은|는|을|를|이|가|과|와|만|도|로|부터|까지)?(?!\w))"
    r"|next\s+(?:month|year)\b))",
    re.IGNORECASE,
)
_DATE_SUFFIX = re.compile(r"(?:에는|에도|에서|으로|에|엔|의|은|는|을|를|이|가|과|와|만|도|로)?(?!\w)")
_RANGE_PREFIX = re.compile(r"(?:\b(?:from|through|since|before|after|until|between|to|than|vs\.?|versus)|"
                           r"\.\.|[<>]=?|[\x7e\u2013\u2014])\s*$", re.IGNORECASE)
_RANGE_SUFFIX = re.compile(r"\s*(?:\.\.|[\x7e\u2013\u2014<>]|-(?=\s|[0-9]|$)|\+(?!\w)|"
                           r"부터|까지|이전|이후|이래|보다|대비|비해|비교|미만|초과|이상|이하|"
                           r"전후(?:에는|에도|에서|에|의|로|부터|까지|는|은|를|가|만|도|해서|하여|해|한)?(?!\w)|"
                           r"(?:전|후)(?:에|의|로|부터|까지)?(?!\w)|"
                           r"(?:onwards?|forward|(?:and|or)\s+(?:earlier|later)|to|through|until|versus|vs)\b)",
                           re.IGNORECASE)


def _extract_query_date_range(query: str, today: dt.date) -> tuple[str, str] | None:
    """Resolve a single explicit calendar period. Leave ambiguous queries unboosted."""
    query = _nfc(query)
    matches = _QUERY_DATE_RE.finditer(query)
    match = next(matches, None)
    if match is None or match["fragment"] or next(matches, None) is not None:
        return None
    # A lone recognized endpoint still does not bound a range such as "before last month".
    suffix = query[match.end():]
    particle = _DATE_SUFFIX.match(suffix)
    if (particle is None or _RANGE_PREFIX.search(query[:match.start()])
            or _RANGE_SUFFIX.match(suffix, particle.end())):
        return None
    try:
        if numeric := match["numeric"]:
            parts = re.fullmatch(r"([0-9]{4})([./-])([0-9]{2})(?:\2([0-9]{2}))?", numeric)
            if not parts or (not parts[4] and parts[2] != "-"):
                return None
            year, month = int(parts[1]), int(parts[3])
            day = int(parts[4]) if parts[4] else None
        elif match["year"]:
            year = int(match["year"])
            month = int(match["month"]) if match["month"] else None
            day = int(match["day"]) if match["day"] else None
        else:
            term = "".join(match["relative"].lower().split())
            day = None
            if term in {"올해", "thisyear", "작년", "지난해", "lastyear"}:
                year = today.year - int(term in {"작년", "지난해", "lastyear"})
                month = None
            else:
                anchor = today.replace(day=1)
                if term in {"지난달", "저번달", "lastmonth"}:
                    anchor -= dt.timedelta(days=1)
                year, month = anchor.year, anchor.month
        if month is None:
            return dt.date(year, 1, 1).isoformat(), dt.date(year, 12, 31).isoformat()
        if day is None:
            return dt.date(year, month, 1).isoformat(), dt.date(year, month, calendar.monthrange(year, month)[1]).isoformat()
        date = dt.date(year, month, day).isoformat()
        return date, date
    except (ValueError, OverflowError):
        return None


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


def _memory_facts_for_dedup(memory: DocRecord):
    yield memory.summary
    for line, literal in iter_markdown_lines(memory.active_body):
        if not literal:
            yield _MARKDOWN_LIST_ITEM_RE.sub("", line, count=1)


@dataclass
class _DedupFile:
    stamp: str
    record: DocRecord | TraceRecord
    facts: dict[str, list[str]]

    @classmethod
    def from_record(cls, stamp: str, record: DocRecord | TraceRecord) -> _DedupFile:
        if isinstance(record, TraceRecord):
            return cls(stamp, record, {_normalize_for_dedup(record.text): [record.text]})
        facts: dict[str, list[str]] = {}
        if record.status == "active" and record.scope in {"memory", "lens"}:
            for fact in _memory_facts_for_dedup(record):
                normalized = _normalize_for_dedup(fact)
                if normalized:
                    facts.setdefault(normalized, []).append(fact)
        # Keep only metadata needed by coverage checks after extracting facts.
        return cls(stamp, replace(record, active_body="", history_body="", links=()), facts)


def _capture_covered_by_fresh(
    existing: TraceRecord,
    *,
    origin_tier: str,
    kind: str,
    stakes: str,
    domain: str | None,
    review_by: str | None,
    entities: tuple[str, ...],
) -> bool:
    if existing.origin_tier == "unknown" or existing.stakes == "unknown":
        return False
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


def _capture_covered_by_memory(
    memory: DocRecord,
    *,
    kind: str,
    domain: str | None,
    review_by: str | None,
    entities: tuple[str, ...],
    fact: str,
) -> bool:
    if kind != "fact" and memory.kind != kind:
        return False
    if domain is not None and memory.domain != domain:
        return False
    if review_by is not None and memory.review_by != review_by:
        return False
    # Entities may contain any punctuation, including operators. Only whitespace
    # or the ends of the fact prove that a name is a complete literal span.
    return all(re.search(rf"(?<!\S){re.escape(entity)}(?!\S)", fact) for entity in entities)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS file_manifest (
    rel_path TEXT PRIMARY KEY,
    stamp TEXT NOT NULL,
    record_id TEXT NOT NULL
);
"""

_SEARCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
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
    mtime_ns INTEGER NOT NULL,
    source_chat TEXT,
    occurred_on TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts_word USING fts5(
    id UNINDEXED,
    title,
    aliases,
    summary,
    active_body,
    history_body,
    tokenize='unicode61'
);

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts_tri USING fts5(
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

CREATE TABLE IF NOT EXISTS traces (
    trace_id TEXT PRIMARY KEY,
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
    mtime_ns INTEGER NOT NULL,
    source_chat TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS traces_fts_word USING fts5(
    trace_id UNINDEXED,
    text,
    entities,
    tokenize='unicode61'
);

CREATE VIRTUAL TABLE IF NOT EXISTS traces_fts_tri USING fts5(
    trace_id UNINDEXED,
    text,
    entities,
    compact_text,
    tokenize='trigram'
);

"""

SCHEMA_SQL += _SEARCH_SCHEMA + """
CREATE INDEX IF NOT EXISTS memories_occurred_on ON memories(occurred_on) WHERE occurred_on IS NOT NULL;
CREATE TABLE IF NOT EXISTS embedding_cache (
    content_hash TEXT NOT NULL,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vec BLOB NOT NULL,
    PRIMARY KEY (content_hash, model, dim)
);

CREATE TABLE IF NOT EXISTS query_embedding_cache (
    query_hash BLOB NOT NULL,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vec BLOB NOT NULL,
    last_used INTEGER NOT NULL,
    PRIMARY KEY (query_hash, model, dim)
);

-- A data_version value is meaningful only on the connection that observed it.
-- Store a generation shared by all readers, including after a rebuild/backup.
INSERT OR IGNORE INTO schema_meta (key, value) VALUES ('embedding_generation', hex(randomblob(16)));
CREATE TRIGGER IF NOT EXISTS embedding_cache_insert AFTER INSERT ON embedding_cache BEGIN
    UPDATE schema_meta SET value=hex(randomblob(16)) WHERE key='embedding_generation';
END;
CREATE TRIGGER IF NOT EXISTS embedding_cache_update AFTER UPDATE ON embedding_cache BEGIN
    UPDATE schema_meta SET value=hex(randomblob(16)) WHERE key='embedding_generation';
END;
CREATE TRIGGER IF NOT EXISTS embedding_cache_delete AFTER DELETE ON embedding_cache BEGIN
    UPDATE schema_meta SET value=hex(randomblob(16)) WHERE key='embedding_generation';
END;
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
    if not conn.in_transaction:
        conn.execute("BEGIN")
    if current_ver != SCHEMA_VERSION and ({"docs", "memories"} & tables):
        # Upgrade derived index tables in place while preserving both embedding caches and query recency.
        if "schema_meta" in tables:
            conn.execute("DELETE FROM schema_meta WHERE key='indexed_map_stamp'")
        for tbl in (
            # Derived tables from pre-v6 indexes. Neither vector cache is derived here.
            "docs_fts_word", "docs_fts_tri", "captures_fts_word", "captures_fts_tri", "docs", "captures",
            "file_manifest",
            "memories",
            "memories_fts_word",
            "memories_fts_tri",
            "links",
            "traces",
            "traces_fts_word",
            "traces_fts_tri",
        ):
            conn.execute(f"DROP TABLE IF EXISTS {tbl}")
    # executescript() implicitly commits existing DDL before the source rows are
    # published. Keep upgrades and their manifest in one rollbackable transaction.
    statement = ""
    for line in SCHEMA_SQL.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            conn.execute(statement)
            statement = ""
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


def _has_current_schema(conn: sqlite3.Connection) -> bool:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_meta'").fetchone():
        return False
    version = conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
    return version is not None and version[0] == SCHEMA_VERSION


class _UncheckpointedIndex(sqlite3.OperationalError):
    pass


@contextlib.contextmanager
def _current_cache_snapshot(vault_path: Path, db_path: Path):
    with _database_target(vault_path, db_path) as (directory_fd, entries), contextlib.ExitStack() as stack:
        try:
            snapshot = stack.enter_context(_read_locked_database(vault_path, db_path, live_wal=True))
        except (FileNotFoundError, _UncheckpointedIndex):
            yield None
            return
        if not _has_current_schema(snapshot):
            yield None
            return
        yield snapshot, directory_fd, index_stamps(entries)


def _commit_cache_rows(db_path, directory_fd, stamps, kind, model, dim, rows):
    if not rows:
        return 0
    # A process-local POSIX lock must never be released by another SQLite handle
    # in this process. The helper has no inherited connections and no network work.
    return _sqlite_io("write", directory_fd, db_path, [stamps, SCHEMA_VERSION, kind, model, dim, rows],
                      db_path.as_uri() + "?mode=rw")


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
                    with _read_locked_database(vault_path, staged) as source:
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
def _read_locked_database(vault_path: Path, db_path: Path, *, live_wal: bool = False):
    # Even mode=ro may touch WAL/SHM, so disk-read-only clients use immutable=1
    # on a checkpointed index with Engram writers excluded for the entire read.
    with _database_target(vault_path, db_path) as (directory_fd, entries), contextlib.ExitStack() as stack:
        if entries[""] is None:
            raise FileNotFoundError(db_path)
        uri = db_path.absolute().as_uri() + "?mode=ro&immutable=1"
        wal = entries["-wal"] and entries["-wal"].st_size
        rollback = entries["-journal"] and entries["-journal"].st_size
        if wal or rollback:
            if not live_wal or (wal and rollback):
                raise _UncheckpointedIndex("Checkpointed index unavailable")
            if rollback:
                with open_vault_file(vault_path, db_path.with_name(db_path.name + "-journal")) as journal:
                    if journal.read(28) != bytes(28):
                        raise _UncheckpointedIndex("Index has an active rollback journal")
            # Replay WAL frames privately. A zeroed PERSIST journal needs only the main file.
            private = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "snapshot.db"
            suffixes = ["", "-wal"] if wal else [""]
            if not _sqlite_io("copy", directory_fd, db_path, [suffixes, index_stamps(entries)], str(private)):
                raise _UncheckpointedIndex("Index changed before snapshot")
            for suffix in ("", "-wal", "-journal"):
                entry = _regular_entry(directory_fd, db_path.name + suffix)
                if index_stamps({suffix: entry}) != index_stamps({suffix: entries[suffix]}):
                    raise _UncheckpointedIndex("Index changed during snapshot")
            uri = private.as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA temp_store=MEMORY")
            yield conn


@contextlib.contextmanager
def _connect_ro(vault_path: Path, db_path: Path, *, live_wal: bool = False):
    with _vault_lock(vault_path, ".sync.lock", shared=True):
        with _read_locked_database(vault_path, db_path, live_wal=live_wal) as conn:
            yield conn


def _old_cache_rows(old: sqlite3.Connection | None, query: str):
    if old is None:
        return
    try:
        yield from old.execute(query)
    except sqlite3.DatabaseError as exc:
        # A missing or corrupt cache is rebuildable. I/O, lock, and active-journal
        # failures must propagate so they cannot silently discard a healthy cache.
        if getattr(exc, "sqlite_errorname", "") in {"SQLITE_NOTADB", "SQLITE_CORRUPT"}:
            return
        if str(exc).startswith(("no such table:", "no such column:")):
            return
        raise


def _reusable_embeddings(old: sqlite3.Connection | None, live_hashes: set[str]):
    # The writer lock protects both caches while the new generation is built.
    for content_hash, model, dim, blob in _old_cache_rows(
        old, "SELECT content_hash, model, dim, vec FROM embedding_cache"
    ):
        if (content_hash in live_hashes and isinstance(model, str) and model
                and isinstance(dim, int) and _decode_vec(blob, dim) is not None):
            yield content_hash, model, dim, blob


def _reusable_query_embeddings(old: sqlite3.Connection | None):
    rows = _old_cache_rows(old, "SELECT query_hash, model, dim, vec, last_used FROM query_embedding_cache "
                                "ORDER BY last_used DESC, rowid DESC LIMIT 256")
    for key, model, dim, blob, last_used in reversed(list(rows)):
        if (isinstance(key, bytes) and len(key) == 32 and isinstance(model, str) and model
                and isinstance(dim, int) and _decode_vec(blob, dim) is not None and isinstance(last_used, int)):
            yield key, model, dim, blob, last_used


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
    memory_aliases_by_id: dict[str, tuple[str, ...]],
) -> tuple[str, ...]:
    span_compacts = _query_span_compacts(query)
    if not span_compacts:
        return ()

    matched_siblings: list[str] = []
    for aliases in memory_aliases_by_id.values():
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


_PASSAGE_ENDINGS = ("에는", "에도", "하도록", "합니다", "하세요", "할까", "하는",
                    "했다", "한다", "해요", "해", "함", *_KO_PARTICLES)


def _passage_stem(token: str) -> str:
    if not token.isascii():
        for ending in _PASSAGE_ENDINGS:
            if len(token) >= len(ending) + 2 and token.endswith(ending):
                return token[:-len(ending)]
    return token


def passage_terms(query: str, terms: tuple[str, ...], body: str) -> tuple[str, ...]:
    """Prefer literal matches in multi-term questions, keeping alias-only passages eligible."""
    primary = tuple(dict.fromkeys(TOKEN_RE.findall(_nfc(query).lower())))
    if len(primary) >= 3 and len(terms) > len(primary):
        normalized = _nfc(body).lower()
        if any(t in normalized for t in primary if len(t) >= 2):
            terms = primary
    return tuple(dict.fromkeys((*terms, *map(_passage_stem, primary))))


def _first_term_position(text: str, terms: tuple[str, ...]) -> int:
    # Prefer a passage with several distinct terms over the first generic word.
    keywords = [t for t in terms[:16] if len(t) >= 2]
    if len(keywords) >= 2:
        weights = {t: min(len(t), 6) / max(1, text.count(t)) for t in keywords}
        best = (0, 0)
        for term in keywords:
            pos = text.find(term)
            for _ in range(8):
                if pos < 0:
                    break
                region = text[max(0, pos - 55):pos + 150]
                score = weights[term] + sum(weight for t, weight in weights.items() if t in region)
                best = max(best, (score, -pos))
                pos = text.find(term, pos + len(term))
        if best[0]:
            return -best[1]
    for term in terms:
        pos = text.find(term)
        if pos >= 0:
            return pos
    return -1


def body_match_offset(body: str, terms: tuple[str, ...]) -> int:
    """Locate the ranked search term in the original body, preserving its whitespace and spelling."""
    if not terms:
        return 0
    normalized = _nfc(body).lower()
    pos = _first_term_position(normalized, terms)
    if pos <= 0:
        return 0
    if len(normalized) == len(body) and unicodedata.is_normalized("NFC", body):
        return pos
    # Composition and lowercase expansion can shift indices in the original text.
    # Find the first raw prefix containing the start of the normalized match.
    stop = bisect_left(range(len(body) + 1), pos + 1, key=lambda end: len(_nfc(body[:end]).lower()))
    return max(0, stop - 1)


def _make_snippet(text: str, terms: tuple[str, ...], max_len: int = 240) -> str:
    clean = " ".join(_nfc(text).split())
    if len(clean) <= max_len:
        return clean
    pos = _first_term_position(clean.lower(), terms)
    if pos < 0:
        return clean[: max_len - 3] + "..."
    start = max(0, pos - 60)
    end = min(len(clean), start + max_len)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(clean) else ""
    return f"{prefix}{clean[start:end]}{suffix}"


@dataclass
class _RankPartition:
    source: str
    rows: int
    tokens: int
    live_lengths: dict[int, int]


def _fts_length(blob: bytes) -> int:
    # FTS5's %_docsize stores one unsigned SQLite varint per column. Only
    # token counts (well below 2**56 for a SQLite value) are being decoded.
    total = value = 0
    for byte in blob:
        value = (value << 7) | (byte & 127)
        if byte < 128:
            total += value
            value = 0
    return total


class _OverlayRanks:
    """Corpus counts shared by all word, trigram and alias queries on one snapshot."""

    def __init__(self):
        self.tables: dict[str, tuple[list[_RankPartition], int, float]] = {}

    def corpus(self, conn, table, items, key):
        if table not in self.tables:
            partitions = []
            live_rows = live_tokens = 0
            for source in ("main", "temp"):
                # Read compact column sizes and IDs only. No document bodies or
                # posting lists are copied or re-tokenized for unchanged rows.
                if source == "main":
                    sizes = conn.execute(
                        f"SELECT s.id, s.sz, h.id IS NULL FROM main.{table}_docsize s "
                        f"JOIN main.{table} f ON f.rowid=s.id "
                        f"LEFT JOIN temp.hidden_{items} h ON h.id=f.{key}"
                    )
                else:
                    sizes = conn.execute(f"SELECT id, sz, 1 FROM temp.{table}_docsize")
                lengths = {}
                rows = tokens = 0
                for rowid, size, live in sizes:
                    length = _fts_length(size)
                    tokens += length
                    rows += 1
                    if live:
                        lengths[rowid] = length
                live_rows += len(lengths)
                live_tokens += sum(lengths.values())
                partitions.append(_RankPartition(source, rows, tokens, lengths))
            self.tables[table] = partitions, live_rows, live_tokens / live_rows if live_rows else 0.0
        return self.tables[table]


def _idf(rows: int, matches: int) -> float:
    value = math.log((rows - matches + 0.5) / (matches + 0.5))
    return value if value > 0 else 1e-6  # SQLite FTS5's common-phrase floor.


_FTS_WEIGHTS = {
    "memories_fts_word": (0, 3, 3, 2, 1, 0.5),
    "memories_fts_tri": (1,) * 8,
    "traces_fts_word": (1,) * 3,
    "traces_fts_tri": (1,) * 4,
}


def _overlay_matches(conn, table, query, overlay, items, alias, key, filters, params, limit):
    partitions, count, average = overlay.corpus(conn, table, items, key)
    if not average:
        return []
    # All internal query builders emit quoted phrases joined by OR, optionally
    # under a single column filter. Ask FTS5 to match each original phrase so
    # tokenizer semantics, overlapping trigrams and column scoping stay native.
    prefix = query.partition('"')[0]
    prefix = prefix.split(":", 1)[0] + ": " if ":" in prefix else ""
    scores: dict[str, float] = {}
    # Keep the single-phrase measurement away from its saturation limit, even
    # for long documents. Power-of-two scaling preserves the exact weights.
    scale = 65536
    weights = "".join(f", {w / scale}" for w in _FTS_WEIGHTS[table])
    for phrase in re.findall(r'"[^"]*"', query):
        matches = []
        phrase_memories = 0
        for part in partitions:
            if not part.rows:
                continue
            source = part.source
            meta = "changed_" + items if source == "temp" else items
            rows = conn.execute(
                f"SELECT f.rowid, f.{key}, bm25({table}{weights}), (1{filters}) "
                f"FROM {source}.{table} f JOIN {source}.{meta} {alias} ON {alias}.{key}=f.{key} "
                f"WHERE {table} MATCH ?", (*params, prefix + phrase),
            ).fetchall()
            if not rows:
                continue
            local_idf = _idf(part.rows, len(rows))
            local_average = part.tokens / part.rows
            for rowid, item_id, native, eligible in rows:
                length = part.live_lengths.get(rowid)
                if length is None:
                    continue
                phrase_memories += 1
                if eligible:
                    # For a single phrase, SQLite returns -idf*2.2*f/(f+K).
                    # Recover f from that score. Our column weights are integers
                    # or half-integers, so rounding removes floating-point noise.
                    k = 1.2 * (0.25 + 0.75 * length / local_average)
                    freq = round(2 * scale * (-native) * k / (2.2 * local_idf + native)) / 2
                    matches.append((item_id, freq, length))
        if phrase_memories:
            idf = _idf(count, phrase_memories)
            for item_id, freq, length in matches:
                k = 1.2 * (0.25 + 0.75 * length / average)
                contribution = idf * ((2.2 * freq) / (freq + k))
                scores[item_id] = scores.get(item_id, 0.0) - contribution
    ranked = sorted(scores, key=lambda item_id: (scores[item_id], item_id))
    return [{key: item_id, "score": scores[item_id]} for item_id in ranked[:limit]]


def _equal_ranks(rows):
    start = 1
    for _, group in groupby(rows, key=lambda row: row["score"]):
        tied = list(group)
        rank = start + (len(tied) - 1) / 2
        for row in tied:
            yield rank, row
        start += len(tied)


def _ranking_time(value: str | None) -> float:
    try:
        stamp = dt.datetime.fromisoformat((value or "").strip().replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=dt.timezone.utc)
        return stamp.timestamp()
    except (ValueError, OverflowError, OSError):
        pass
    return -math.inf


def _fts_matches(conn: sqlite3.Connection, table: str, query: str, *, overlay=False,
                 filters: str = "", params=(), limit: int):
    items, alias, key = ("memories", "d", "id") if table.startswith("memories_") else ("traces", "c", "trace_id")
    if overlay:
        return _overlay_matches(conn, table, query, overlay, items, alias, key, filters, params, limit)
    weights = "".join(f", {w}" for w in _FTS_WEIGHTS[table]) if table == "memories_fts_word" else ""
    return conn.execute(
        f"SELECT f.{key}, bm25({table}{weights}) AS score FROM main.{table} f "
        f"JOIN main.{items} {alias} ON {alias}.{key}=f.{key} "
        f"WHERE {table} MATCH ?{filters} ORDER BY score, f.{key} LIMIT ?", (query, *params, limit),
    ).fetchall()


class _IncompleteScan(OSError):
    """The on-disk index must not be used to serve an incomplete vault scan."""


def _manifest(conn: sqlite3.Connection) -> dict[str, tuple[str, str]]:
    version = conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
    if not version or version[0] != SCHEMA_VERSION:
        raise sqlite3.OperationalError("Index schema needs migration")
    return {path: ((stamp.removeprefix(TRACE_PARSER_STAMP) if stamp.startswith(TRACE_PARSER_STAMP)
                    else "") if path.startswith("traces/fresh/") else stamp, record_id)
            for path, stamp, record_id in
            conn.execute("SELECT rel_path, stamp, record_id FROM file_manifest")}


def _record_key(path: str, record_id: str) -> tuple[str, str]:
    return ("trace" if path.startswith("traces/fresh/") else "memory", record_id)


@dataclass
class _IndexChanges:
    stamps: dict[str, str]
    changed: dict[str, str]
    removed: set[str]
    hidden: set[tuple[str, str]]
    records: list[DocRecord | TraceRecord]
    errors: list[ScanError]

    @property
    def dirty(self) -> bool:
        return bool(self.changed or self.removed)


def _index_changes(vault: Path, previous: dict[str, tuple[str, str]],
                   files: dict[str, str], errors: list[ScanError]) -> _IndexChanges:
    removed = previous.keys() - files.keys()
    changed: dict[str, str] = {}
    records: dict[str, DocRecord | TraceRecord] = {}
    touched = {_record_key(path, previous[path][1]) for path in removed}
    for path, stamp in files.items():
        old = previous.get(path)
        if old and old[0] == stamp:
            continue
        if old:
            touched.add(_record_key(path, old[1]))
        record, error = load_index_file(vault, path, expected_stamp=files[path])
        if error:
            errors.append(error)
            continue
        assert record is not None
        record_id = record.id if isinstance(record, DocRecord) else record.trace_id
        changed[path] = record_id
        records[path] = record
        touched.add(_record_key(path, record_id))

    # Multiple input files may declare the same ID. Preserve the full scan's
    # last-file-wins order, including restoration of a deleted winner's predecessor.
    winners: dict[tuple[str, str], str] = {}
    for path in files:
        record_id = changed.get(path)
        if record_id is None and path in previous:
            record_id = previous[path][1]
        if record_id is not None and _record_key(path, record_id) in touched:
            winners[_record_key(path, record_id)] = path
    publish = []
    for path in winners.values():
        if path in records:
            publish.append(records[path])
        elif not errors:
            record, error = load_index_file(vault, path, expected_stamp=files[path])
            if error:
                errors.append(error)
            elif record is not None:
                publish.append(record)
    return _IndexChanges(files, changed, removed, touched, publish, errors)


def _memory_multiplier(row: sqlite3.Row, today: str) -> float:
    if row["status"] != "active":
        return 0.70
    if is_valid_date(row["review_by"]) and row["review_by"] < today:
        return 0.90
    return 1.0


def _graph_bonuses(direct: dict[str, float], adjacency: dict[str, set[str]], rows: dict[str, sqlite3.Row],
                  today: str, hops: int) -> list[tuple[str, str, float]]:
    ranked = sorted(((item_id, score * _memory_multiplier(rows[item_id], today))
                     for item_id, score in direct.items()), key=lambda item: (-item[1], item[0]))
    seeds = ranked[:5]
    if not seeds or seeds[-1][1] <= 0:
        return []
    min_seed_score = seeds[-1][1]
    seed_cap = max(0.0, min_seed_score - 1e-4)
    frontier = {item_id for item_id, _ in seeds}
    visited = set(frontier)
    bonuses = []
    for hop in range(1, hops + 1):
        next_frontier: set[str] = set()
        raw_bonus = (0.35 / hop) / (RRF_K + 5)
        pure_graph_cap = min(seed_cap, min_seed_score * (0.85 / hop))
        for src in sorted(frontier):
            for neighbor in sorted(adjacency.get(src, ())):
                if neighbor in visited or neighbor not in rows:
                    continue
                visited.add(neighbor)
                next_frontier.add(neighbor)
                multiplier = _memory_multiplier(rows[neighbor], today)
                if neighbor in direct:
                    remaining = max(0.0, seed_cap - direct[neighbor] * multiplier)
                else:
                    remaining = pure_graph_cap
                bonus = min(raw_bonus, remaining / multiplier)
                if bonus > 0.0:
                    bonuses.append((neighbor, f"graph_hop{hop}", bonus))
        frontier = next_frontier
    return bonuses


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
        self._cache_lock = Lock()
        self._query_vectors: OrderedDict[tuple[bytes, str, int], array.array] = OrderedDict()
        self._vector_generation: tuple[str, str, int] | None = None
        self._decoded_vectors: dict[str, array.array] = {}
        self._dedup_files: dict[str, _DedupFile] = {}

    @contextlib.contextmanager
    def capture_lock(self):
        if self.read_only:
            raise PermissionError("Cannot acquire capture lock in read-only mode")
        with _vault_lock(self.vault_path, ".capture.lock"):
            yield

    def _sync_info(self, files: dict[str, str], errors: list[ScanError]) -> SyncResult:
        failed = {e.path for e in errors}
        valid = files.keys() - failed
        traces = sum(path.startswith("traces/fresh/") for path in valid)
        return {
            "total_memories": len(valid) - traces,
            "fresh_traces": traces,
            "embedded_now": 0,
            "embed_model": self.embed_config.model if self.embed_config.enabled else None,
            "embed_error": None,
            "scan_errors": [asdict(error) for error in errors],
        }

    def _atlas_stamp(self) -> str:
        try:
            return _file_stamp((self.vault_path / "ATLAS.md").lstat())
        except FileNotFoundError:
            return ""

    @staticmethod
    def _indexed_atlas_stamp(conn: sqlite3.Connection) -> str | None:
        row = conn.execute("SELECT value FROM schema_meta WHERE key='indexed_atlas_stamp'").fetchone()
        return row[0] if row else None

    def _clean_sync(self, *, embed_missing: bool):
        # Shared probe only. A writer repeats the inventory under its exclusive
        # lock, so an older probe cannot roll back a newer sync.
        try:
            with _connect_ro(self.vault_path, self.db_path) as conn:
                with _database_target(self.vault_path, self.db_path) as (_, entries):
                    if any(entries[s] is not None for s in _DB_SUFFIXES[1:]):
                        return None  # Let the writer retire an idle legacy journal.
                if self._indexed_atlas_stamp(conn) != self._atlas_stamp():
                    return None  # Publish a fresh ATLAS stamp with the verified document generation.
                previous = _manifest(conn)
                files, errors = scan_index_files(self.vault_path)
                if errors or len(previous) != len(files) or any(
                    path not in previous or previous[path][0] != stamp for path, stamp in files.items()
                ):
                    return None
                pending = self._collect_missing_embeddings(conn) if embed_missing else []
                return self._sync_info(files, []), pending
        except (FileNotFoundError, sqlite3.Error):
            return None

    def _publish_changes(self, conn: sqlite3.Connection, changes: _IndexChanges) -> None:
        replacements = {_record_key(r.rel_path, r.id if isinstance(r, DocRecord) else r.trace_id)
                        for r in changes.records}
        for kind, item_id in changes.hidden - replacements:
            if kind == "memory":
                for table in ("memories", "memories_fts_word", "memories_fts_tri"):
                    conn.execute(f"DELETE FROM {table} WHERE id=?", (item_id,))
                conn.execute("DELETE FROM links WHERE src_id=?", (item_id,))
            else:
                for table in ("traces", "traces_fts_word", "traces_fts_tri"):
                    conn.execute(f"DELETE FROM {table} WHERE trace_id=?", (item_id,))
        for record in changes.records:
            if isinstance(record, DocRecord):
                self._upsert_memory(conn, record)
            else:
                self._upsert_trace(conn, record)
        conn.executemany("DELETE FROM file_manifest WHERE rel_path=?", ((p,) for p in changes.removed))
        conn.executemany("INSERT OR REPLACE INTO file_manifest VALUES (?, ?, ?)",
                         ((p, (TRACE_PARSER_STAMP if p.startswith("traces/fresh/") else "") + changes.stamps[p], item_id)
                          for p, item_id in changes.changed.items()))

    def _sync_locked(self, *, force_rebuild: bool, embed_missing: bool):
        previous: dict[str, tuple[str, str]] = {}
        full_scan = True
        if not force_rebuild:
            try:
                with _read_locked_database(self.vault_path, self.db_path) as conn:
                    previous = _manifest(conn)
                    full_scan = False
            except (FileNotFoundError, sqlite3.Error):
                pass  # A new index or schema upgrade must read all source files.
        atlas_stamp = self._atlas_stamp()
        files, errors = scan_index_files(self.vault_path)
        changes = _index_changes(self.vault_path, previous, files, errors)
        info = self._sync_info(files, changes.errors)
        if changes.errors:
            return info, []
        with _write_index(self.vault_path, self.db_path, rebuild=force_rebuild) as (conn, old):
            if full_scan and not force_rebuild:
                # A WAL can hide a newer manifest from an immutable probe. Once
                # all files parsed successfully, replace all derived rows together.
                for table in ("file_manifest", "memories", "memories_fts_word", "memories_fts_tri", "links",
                              "traces", "traces_fts_word", "traces_fts_tri"):
                    conn.execute(f"DELETE FROM {table}")
            self._publish_changes(conn, changes)
            conn.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('indexed_atlas_stamp', ?)",
                         (atlas_stamp,))
            if force_rebuild:
                old_version = next(_old_cache_rows(old, "SELECT value FROM schema_meta WHERE key='schema_version'"), None)
                if old_version is not None and old_version[0] in {"5", "6"}:
                    # These upgrades change the search schema, not the vector caches.
                    # Preserve every row and its LRU order, just as an in-place upgrade does.
                    vectors = _old_cache_rows(old, "SELECT content_hash, model, dim, vec FROM embedding_cache ORDER BY rowid")
                    queries = _old_cache_rows(old, "SELECT query_hash, model, dim, vec, last_used "
                                                   "FROM query_embedding_cache ORDER BY rowid")
                else:
                    hashes = {row[0] for row in conn.execute(
                        "SELECT content_hash FROM memories WHERE no_embed=0 UNION SELECT content_hash FROM traces"
                    )}
                    vectors = _reusable_embeddings(old, hashes)
                    queries = _reusable_query_embeddings(old)
                conn.executemany("INSERT INTO embedding_cache VALUES (?, ?, ?, ?)", vectors)
                conn.executemany("INSERT INTO query_embedding_cache VALUES (?, ?, ?, ?, ?)", queries)
            return info, self._collect_missing_embeddings(conn) if embed_missing else []

    def sync(self, *, force_rebuild: bool = False, embed_missing: bool = False) -> SyncResult:
        if self.read_only:
            raise PermissionError("Cannot run sync() in read-only mode")
        embed_missing = embed_missing and self.embedder is not None
        with vault_generation_lock(self.vault_path):
            prepared = None if force_rebuild else self._clean_sync(embed_missing=embed_missing)
            if prepared is None:
                with _vault_lock(self.vault_path, ".sync.lock"):
                    prepared = self._sync_locked(force_rebuild=force_rebuild, embed_missing=embed_missing)
        info, pending_items = prepared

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
                  _current_cache_snapshot(self.vault_path, self.db_path) as cache):
                if cache is None:
                    info.update(embedded_now=0, embed_error=embed_error)
                    return info
                conn, directory_fd, stamps = cache
                # A rebuild or an unpublished file edit can retire an owner during the network call.
                files, errors = scan_index_files(self.vault_path)
                changes = _index_changes(self.vault_path, _manifest(conn), files, errors)
                if changes.errors:
                    info.update(scan_errors=[asdict(error) for error in changes.errors], embed_error=embed_error)
                    return info
                owners = conn.execute(
                    "SELECT 'memory', id, content_hash FROM memories WHERE no_embed=0 "
                    "UNION ALL SELECT 'trace', trace_id, content_hash FROM traces"
                )
                live = {digest for kind, item_id, digest in owners if (kind, item_id) not in changes.hidden}
                live.update(r.content_hash for r in changes.records if isinstance(r, TraceRecord) or not r.no_embed)
                rows = [(digest, vec.tobytes().hex()) for digest, vec in computed_vecs if digest in live]
                embedded_now = _commit_cache_rows(self.db_path, directory_fd, stamps, "documents", model, dim, rows)

        info.update(embedded_now=embedded_now, embed_error=embed_error)
        return info

    def _upsert_memory(self, conn: sqlite3.Connection, d: DocRecord) -> None:
        aliases_str = " ".join(d.aliases)
        compact_active = _compact_lines(f"{d.title}\n{aliases_str}\n{d.summary}\n{d.active_body}")
        conn.execute(
            """
            INSERT OR REPLACE INTO memories
            (id, rel_path, scope, domain, kind, title, aliases_json, no_embed, summary, updated, review_by,
             status, superseded_by, source_ref, active_body, history_body, content_hash, mtime_ns, source_chat, occurred_on)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                d.source_chat,
                d.occurred_on,
            ),
        )
        conn.execute("DELETE FROM memories_fts_word WHERE id = ?", (d.id,))
        conn.execute("DELETE FROM memories_fts_tri WHERE id = ?", (d.id,))
        fields = tuple(map(_nfc, (d.title, aliases_str, d.summary, d.active_body, d.history_body)))
        conn.execute(
            "INSERT INTO memories_fts_word (id, title, aliases, summary, active_body, history_body) VALUES (?, ?, ?, ?, ?, ?)",
            (d.id, *fields),
        )
        conn.execute(
            "INSERT INTO memories_fts_tri (id, title, aliases, summary, active_body, history_body, compact_text, history_compact) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (d.id, *fields, compact_active, _compact_lines(d.history_body)),
        )
        conn.execute("DELETE FROM links WHERE src_id = ?", (d.id,))
        for dst in d.links:
            conn.execute("INSERT OR IGNORE INTO links (src_id, dst_id) VALUES (?, ?)", (d.id, dst))

    def _upsert_trace(self, conn: sqlite3.Connection, c: TraceRecord) -> None:
        entities_str = " ".join(c.entities)
        compact_cap = _compact_lines(f"{c.text}\n{entities_str}")
        conn.execute(
            """
            INSERT OR REPLACE INTO traces
            (trace_id, rel_path, created_at, actor, origin_tier, kind, domain, stakes,
             review_by, entities_json, text, content_hash, mtime_ns, source_chat)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                c.trace_id,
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
                c.source_chat,
            ),
        )
        conn.execute("DELETE FROM traces_fts_word WHERE trace_id = ?", (c.trace_id,))
        conn.execute("DELETE FROM traces_fts_tri WHERE trace_id = ?", (c.trace_id,))
        conn.execute(
            "INSERT INTO traces_fts_word (trace_id, text, entities) VALUES (?, ?, ?)",
            (c.trace_id, _nfc(c.text), _nfc(entities_str)),
        )
        conn.execute(
            "INSERT INTO traces_fts_tri (trace_id, text, entities, compact_text) VALUES (?, ?, ?, ?)",
            (c.trace_id, _nfc(c.text), _nfc(entities_str), compact_cap),
        )

    def _collect_missing_embeddings(self, conn: sqlite3.Connection) -> list[tuple[str, str]]:
        # Recover an offline backlog directly from the current persisted generation.
        # Filtering in SQL avoids reading cached bodies on the clean path.
        params = (self.embed_config.model, self.embed_config.dim)
        pending: dict[str, str] = {}
        for row in conn.execute(
            "SELECT d.content_hash, title, aliases_json, summary, active_body FROM memories d "
            "WHERE no_embed=0 AND NOT EXISTS (SELECT 1 FROM embedding_cache e "
            "WHERE e.content_hash=d.content_hash AND model=? AND dim=?)", params,
        ):
            parts = [row["title"]]
            aliases = _parse_aliases_json(row["aliases_json"])
            if aliases:
                parts.append(" | ".join(aliases))
            parts.extend((row["summary"], row["active_body"]))
            pending.setdefault(row["content_hash"], "\n".join(parts))
        for row in conn.execute(
            "SELECT c.content_hash, text, entities_json FROM traces c "
            "WHERE NOT EXISTS (SELECT 1 FROM embedding_cache e "
            "WHERE e.content_hash=c.content_hash AND model=? AND dim=?)", params,
        ):
            entities = " ".join(json.loads(row["entities_json"]))
            pending.setdefault(row["content_hash"], f"{row['text']}\n{entities}".strip())
        return list(pending.items())

    def _persist_query_vector(self, key: tuple[bytes, str, int], vector: array.array) -> None:
        # A concurrent rebuild may replace the index during the network call.
        with (vault_generation_lock(self.vault_path), _vault_lock(self.vault_path, ".sync.lock"),
              _current_cache_snapshot(self.vault_path, self.db_path) as cache):
            if cache is None:
                return
            conn, directory_fd, stamps = cache
            digest, model, dim = key
            blob = vector.tobytes()
            # A repeated lookup already at the head of a bounded LRU needs no writer.
            if conn.execute(
                "SELECT 1 FROM query_embedding_cache WHERE query_hash=? AND model=? AND dim=? AND vec=? "
                "AND last_used=(SELECT max(last_used) FROM query_embedding_cache) "
                "AND NOT EXISTS (SELECT 1 FROM query_embedding_cache LIMIT 1 OFFSET 256)", (*key, blob),
            ).fetchone():
                return
            _commit_cache_rows(self.db_path, directory_fd, stamps, "query", model, dim,
                               [(digest.hex(), blob.hex())])

    def _query_vector(self, query: str, *, persist: bool) -> array.array:
        assert self.embedder is not None and self.embed_config.enabled
        normalized = " ".join(_nfc(query).split())
        key = (hashlib.sha256(normalized.encode("utf-8")).digest(),
               self.embed_config.model, self.embed_config.dim)
        with self._cache_lock:
            vector = self._query_vectors.get(key)
            if vector is not None:
                self._query_vectors.move_to_end(key)
        if vector is not None:
            cache_source("memory")
        if vector is None:
            try:
                with _connect_ro(self.vault_path, self.db_path, live_wal=not self.read_only) as conn:
                    row = conn.execute(
                        "SELECT vec FROM query_embedding_cache WHERE query_hash=? AND model=? AND dim=?", key,
                    ).fetchone()
                    vector = _decode_vec(row[0], key[2]) if row else None
            except (OSError, sqlite3.Error):
                pass  # A missing, locked or pre-cache index can still serve a query.
            if vector is None:
                cache_source("miss")
                with phase("embed"):
                    vector = self.embedder.embed(normalized)
            else:
                cache_source("disk")
            with self._cache_lock:
                self._query_vectors[key] = vector
                self._query_vectors.move_to_end(key)
                if len(self._query_vectors) > 128:
                    self._query_vectors.popitem(last=False)
        if persist and not self.read_only:
            try:
                self._persist_query_vector(key, vector)
            except (OSError, sqlite3.Error):
                pass  # The in-memory result remains usable.
        return vector

    @staticmethod
    def _embedding_generation(conn: sqlite3.Connection) -> str | None:
        try:
            row = conn.execute(
                "SELECT value FROM main.schema_meta WHERE key='embedding_generation'"
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if str(exc).startswith("no such table:"):
                return None
            raise
        return row[0] if row else None

    def _load_vec_map_from_conn(self, conn: sqlite3.Connection) -> dict[str, array.array]:
        generation = self._embedding_generation(conn)
        key = (generation, self.embed_config.model, self.embed_config.dim) if generation else None
        with self._cache_lock:
            if key is not None and key == self._vector_generation:
                return self._decoded_vectors
        vec_map: dict[str, array.array] = {}
        dim = self.embed_config.dim
        for row in conn.execute(
            "SELECT content_hash, vec FROM embedding_cache WHERE model = ? AND dim = ?",
            (self.embed_config.model, dim),
        ):
            v = _decode_vec(row["vec"], dim)
            if v is not None:
                vec_map[row["content_hash"]] = v
        if key is not None and generation == self._embedding_generation(conn):
            with self._cache_lock:
                self._vector_generation = key
                self._decoded_vectors = vec_map
        return vec_map

    def _load_vec_map_ro(self) -> dict[str, array.array]:
        try:
            with _connect_ro(self.vault_path, self.db_path) as conn:
                return self._load_vec_map_from_conn(conn)
        except (OSError, PermissionError, sqlite3.Error):
            return {}

    @contextlib.contextmanager
    def _readonly_snapshot(self, *, live_wal: bool = False):
        """Validated read-only base plus a private, memory-only delta if necessary."""
        with contextlib.ExitStack() as stack:
            stack.enter_context(vault_generation_lock(self.vault_path))
            try:
                conn = stack.enter_context(_connect_ro(self.vault_path, self.db_path, live_wal=live_wal))
            except _UncheckpointedIndex:
                if not live_wal:
                    raise
                conn, errors = stack.enter_context(self._in_memory_snapshot())
                if errors:
                    raise _IncompleteScan("Vault scan incomplete")
                yield conn, False
                return
            dirty = self._apply_readonly_changes(conn)
            yield conn, _OverlayRanks() if dirty else False

    def _apply_readonly_changes(self, conn: sqlite3.Connection, *, documents_only: bool = False) -> bool:
        """Overlay changed files on an open, locked connection without touching disk."""
        previous = _manifest(conn)
        if documents_only:
            previous = {path: value for path, value in previous.items() if not path.startswith("traces/fresh/")}
            files, errors = scan_index_files(self.vault_path, include_traces=False)
        else:
            files, errors = scan_index_files(self.vault_path)
        changes = _index_changes(self.vault_path, previous, files, errors)
        if changes.errors:
            raise _IncompleteScan("Vault scan incomplete")
        if changes.dirty:
            self._build_overlay(conn, changes)
        return changes.dirty

    def _build_overlay(self, conn: sqlite3.Connection, changes: _IndexChanges) -> None:
        # TEMP tables shadow the immutable main schema only on this connection.
        # Reuse the exact same indexers, analyzers and link extraction as a write.
        conn.executescript(_SEARCH_SCHEMA.replace("IF NOT EXISTS ", "IF NOT EXISTS temp."))
        for record in changes.records:
            if isinstance(record, DocRecord):
                self._upsert_memory(conn, record)
            else:
                self._upsert_trace(conn, record)
        for table, kind, key in (("memories", "memory", "id"), ("traces", "trace", "trace_id")):
            conn.execute(f"ALTER TABLE temp.{table} RENAME TO changed_{table}")
            conn.execute(f"CREATE TEMP TABLE hidden_{table}(id TEXT PRIMARY KEY)")
            conn.executemany(f"INSERT INTO temp.hidden_{table} VALUES (?)",
                             ((item_id,) for item_kind, item_id in changes.hidden if item_kind == kind))
            conn.execute(
                f"CREATE TEMP VIEW {table} AS SELECT * FROM main.{table} "
                f"WHERE {key} NOT IN (SELECT id FROM temp.hidden_{table}) "
                f"UNION ALL SELECT * FROM temp.changed_{table}"
            )
        conn.execute("ALTER TABLE temp.links RENAME TO changed_links")
        conn.execute("CREATE TEMP VIEW links AS SELECT * FROM main.links "
                     "WHERE src_id NOT IN (SELECT id FROM temp.hidden_memories) "
                     "UNION ALL SELECT * FROM temp.changed_links")

    @contextlib.contextmanager
    def _in_memory_snapshot(self):
        with vault_generation_lock(self.vault_path):
            memories, memory_errors = scan_memories_with_errors(self.vault_path)
            traces, cap_errors = scan_traces_with_errors(self.vault_path)
        with contextlib.closing(sqlite3.connect(":memory:")) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA temp_store=MEMORY")
            with conn:
                _ensure_schema(conn)
                for d in memories:
                    self._upsert_memory(conn, d)
                for c in traces:
                    self._upsert_trace(conn, c)
            yield conn, (*memory_errors, *cap_errors)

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
        overlay: _OverlayRanks | bool = False,
        inline_bodies: bool = False,
    ) -> RecallResult:
        today_date = dt.date.today()
        today = today_date.isoformat()
        total_memories = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        fresh_trace_count = conn.execute("SELECT COUNT(*) FROM traces").fetchone()[0]

        all_memory_rows = {row["id"]: row for row in conn.execute("SELECT * FROM memories")}
        memory_rows = {
            memory_id: row
            for memory_id, row in all_memory_rows.items()
            if (include_history or row["status"] == "active")
            and (not domain or row["domain"] == domain)
            and (not kind or row["kind"] == kind)
        }
        cap_rows = {
            row["trace_id"]: row
            for row in conn.execute("SELECT * FROM traces")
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

        memory_filters: list[str] = []
        memory_filter_params: list[object] = []
        if not include_history:
            memory_filters.append("d.status = 'active'")
        if domain:
            memory_filters.append("d.domain = ?")
            memory_filter_params.append(domain)
        if kind:
            memory_filters.append("d.kind = ?")
            memory_filter_params.append(kind)
        memory_filter_sql = (" AND " + " AND ".join(memory_filters)) if memory_filters else ""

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
        memory_aliases_by_id = {
            memory_id: _parse_aliases_json(row["aliases_json"])
            for memory_id, row in all_memory_rows.items()
            if include_history or row["status"] == "active"
        }
        expanded_terms = _expand_alias_terms(query, memory_aliases_by_id)
        snippet_terms = tuple(dict.fromkeys(
            token for term in (query, *expanded_terms) for token in TOKEN_RE.findall(_nfc(term).lower())
        ))

        def run_memory_fts(q_text: str) -> None:
            wq = _fts_word_query(q_text, cols)
            tq = _fts_tri_query(q_text, cols)
            cq = _fts_compact_query(q_text, history=include_history)
            if wq:
                rows = _fts_matches(conn, "memories_fts_word", wq, overlay=overlay,
                                    filters=memory_filter_sql, params=memory_filter_params, limit=40)
                for rank, row in enumerate(rows, start=1):
                    add_signal(("memory", row["id"]), "fts_word", 1.0 / (RRF_K + rank))
            if tq:
                rows = _fts_matches(conn, "memories_fts_tri", tq, overlay=overlay,
                                    filters=memory_filter_sql, params=memory_filter_params, limit=40)
                for rank, row in enumerate(rows, start=1):
                    add_signal(("memory", row["id"]), "fts_tri", 0.85 / (RRF_K + rank))
            if cq:
                rows = _fts_matches(conn, "memories_fts_tri", cq, overlay=overlay,
                                    filters=memory_filter_sql, params=memory_filter_params, limit=40)
                for rank, row in enumerate(rows, start=1):
                    add_signal(("memory", row["id"]), "fts_compact", 0.65 / (RRF_K + rank))

        def run_cap_fts(q_text: str) -> None:
            cwq = _fts_word_query(q_text)
            ctq = _fts_tri_query(q_text, "{text entities}")
            ccq = _fts_compact_query(q_text)
            if cwq:
                rows = _fts_matches(conn, "traces_fts_word", cwq, overlay=overlay,
                                    filters=cap_filter_sql, params=cap_filter_params, limit=20)
                for rank, row in _equal_ranks(rows):
                    add_signal(("trace", row["trace_id"]), "fts_word", 1.0 / (RRF_K + rank))
            if ctq:
                rows = _fts_matches(conn, "traces_fts_tri", ctq, overlay=overlay,
                                    filters=cap_filter_sql, params=cap_filter_params, limit=20)
                for rank, row in _equal_ranks(rows):
                    add_signal(("trace", row["trace_id"]), "fts_tri", 0.85 / (RRF_K + rank))
            if ccq:
                rows = _fts_matches(conn, "traces_fts_tri", ccq, overlay=overlay,
                                    filters=cap_filter_sql, params=cap_filter_params, limit=20)
                for rank, row in _equal_ranks(rows):
                    add_signal(("trace", row["trace_id"]), "fts_compact", 0.65 / (RRF_K + rank))

        run_memory_fts(query)
        run_cap_fts(query)
        if expanded_terms:
            alias_memory_cols = "{title summary active_body history_body}" if include_history else "{title summary active_body}"
            alias_word_q = _fts_phrase_word_query(expanded_terms, alias_memory_cols)
            alias_tri_q = _fts_phrase_tri_query(expanded_terms, alias_memory_cols)
            alias_compact_q = _fts_compact_terms_query(expanded_terms)
            alias_best: dict[tuple[str, str], float] = {}

            def record_alias_best(key: tuple[str, str], value: float) -> None:
                if value > alias_best.get(key, 0.0):
                    alias_best[key] = value

            if alias_word_q:
                rows = _fts_matches(conn, "memories_fts_word", alias_word_q, overlay=overlay,
                                    filters=memory_filter_sql, params=memory_filter_params, limit=40)
                for rank, row in enumerate(rows, start=1):
                    record_alias_best(("memory", row["id"]), 0.85 / (RRF_K + rank))
            if alias_tri_q:
                rows = _fts_matches(conn, "memories_fts_tri", alias_tri_q, overlay=overlay,
                                    filters=memory_filter_sql, params=memory_filter_params, limit=40)
                for rank, row in enumerate(rows, start=1):
                    record_alias_best(("memory", row["id"]), 0.75 / (RRF_K + rank))
            if alias_compact_q:
                rows = _fts_matches(conn, "memories_fts_tri", _fts_compact_terms_query(expanded_terms, history=include_history), overlay=overlay,
                                    filters=memory_filter_sql, params=memory_filter_params, limit=40)
                for rank, row in enumerate(rows, start=1):
                    record_alias_best(("memory", row["id"]), 0.65 / (RRF_K + rank))

            cap_alias_word_q = _fts_phrase_word_query(expanded_terms)
            cap_alias_tri_q = _fts_phrase_tri_query(expanded_terms, "{text entities}")
            if cap_alias_word_q:
                rows = _fts_matches(conn, "traces_fts_word", cap_alias_word_q, overlay=overlay,
                                    filters=cap_filter_sql, params=cap_filter_params, limit=20)
                for rank, row in enumerate(rows, start=1):
                    record_alias_best(("trace", row["trace_id"]), 0.85 / (RRF_K + rank))
            if cap_alias_tri_q:
                rows = _fts_matches(conn, "traces_fts_tri", cap_alias_tri_q, overlay=overlay,
                                    filters=cap_filter_sql, params=cap_filter_params, limit=20)
                for rank, row in enumerate(rows, start=1):
                    record_alias_best(("trace", row["trace_id"]), 0.75 / (RRF_K + rank))
            if alias_compact_q:
                rows = _fts_matches(conn, "traces_fts_tri", alias_compact_q, overlay=overlay,
                                    filters=cap_filter_sql, params=cap_filter_params, limit=20)
                for rank, row in enumerate(rows, start=1):
                    record_alias_best(("trace", row["trace_id"]), 0.65 / (RRF_K + rank))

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
        for memory_id, row in memory_rows.items():
            title_compact = _compact_key(row["title"])
            memory_id_compact = _compact_key(memory_id)
            alias_compacts = {
                compact for alias in memory_aliases_by_id.get(memory_id, ())
                if (compact := _compact_key(alias))
            }
            if q_raw_low == memory_id.lower() or (
                q_compact
                and (q_compact == title_compact or q_compact == memory_id_compact or q_compact in alias_compacts)
            ):
                add_signal(("memory", memory_id), "exact_match", 0.15)
            elif len(q_compact) >= 3 and (
                q_compact in title_compact or any(q_compact in ac for ac in alias_compacts)
            ):
                add_signal(("memory", memory_id), "title_match", 0.025)

        if len(q_compact) >= 6:
            for cap_id, row in cap_rows.items():
                if q_compact in _compact_key(row["text"]):
                    add_signal(("trace", cap_id), "direct_text", 0.025)

        if q_vec is not None and vec_map:
            sem_ranked: list[tuple[float, tuple[str, str]]] = []
            for memory_id, row in memory_rows.items():
                if row["no_embed"]:
                    continue
                v = vec_map.get(row["content_hash"])
                if v is not None and len(v) == len(q_vec):
                    sim = dot_product(q_vec, v)
                    if sim >= 0.25:
                        sem_ranked.append((sim, ("memory", memory_id)))
            for cap_id, row in cap_rows.items():
                v = vec_map.get(row["content_hash"])
                if v is not None and len(v) == len(q_vec):
                    sim = dot_product(q_vec, v)
                    if sim >= 0.25:
                        sem_ranked.append((sim, ("trace", cap_id)))
            sem_ranked.sort(key=lambda item: (-item[0], item[1]))
            # Ranks alone discard the gap between the two best semantic matches.
            # Bound the extra evidence to one vote and require lexical support.
            if len(sem_ranked) >= 2:
                best, top = sem_ranked[0]
                runner = sem_ranked[1][0]
                if top in scores and runner < best <= 1.0 and any(k.startswith("fts_") for k in signals[top]):
                    separation = (best - runner) / (1.0 - runner)
                    add_signal(top, "semantic_margin", separation * 1.35 / (RRF_K + 1))
            for rank, (sim, key) in enumerate(sem_ranked[:40], start=1):
                add_signal(key, "semantic", 1.35 / (RRF_K + rank))
                signals[key]["cosine"] = round(sim, 4)

        # An exact path inside a longer question can identify a canonical document.
        for token in dict.fromkeys(query.split()):
            if "/" in token and token in memory_rows and token != query.strip():
                add_signal(("memory", token), "explicit_id", 0.10)

        # Inflected Korean words may miss all three FTS queries. Require distinct
        # terms together in a snippet, even when FTS supplied no candidate.
        tokens = tuple(map(_passage_stem, TOKEN_RE.findall(_nfc(q_raw_low))))
        keywords = tuple(dict.fromkeys(t for t in tokens if len(t) >= 2))
        if 2 <= len(keywords) <= 24:
            short_pairs = {(a, b) for a, b in zip(tokens, tokens[1:])
                           if len(a) == 1 and "가" <= a <= "힣" and len(b) >= 2}
            korean = any(not t.isascii() for t in keywords)

            def passage_matches(key, text):
                if key not in scores:
                    if not korean:
                        return 0
                    normalized = _nfc(text).lower()
                    if sum(t in normalized for t in keywords) < 2:
                        return 0
                passage = _make_snippet(text, keywords).lower()
                words = tuple(map(_passage_stem, TOKEN_RE.findall(passage)))
                matches = len(set(keywords).intersection(words))
                if matches >= 2:
                    if key not in scores:
                        add_signal(key, "stem_match", 1.0 / (RRF_K + 1))
                    add_signal(key, "passage_match", min(0.032, 0.009 * matches))
                    return matches
                # A one-syllable modifier is evidence only in an adjacent phrase.
                if matches == 1 and short_pairs.intersection(zip(words, words[1:])):
                    return 1
                return 0

            if korean:
                for memory_id, row in memory_rows.items():
                    key = ("memory", memory_id)
                    if key not in scores:
                        body = row["active_body"]
                        if include_history and row["history_body"]:
                            body += "\n" + row["history_body"]
                        passage_matches(key, body or row["summary"])

            candidates = []
            for cap_id, row in cap_rows.items():
                key = ("trace", cap_id)
                matches = passage_matches(key, row["text"])
                if row["content_hash"] in vec_map:
                    continue
                if row["origin_tier"] != "direct" or row["stakes"] == "unknown" or not matches:
                    continue
                if matches == 1:
                    if len(keywords) != 2 or "fts_compact" not in signals.get(key, {}):
                        continue
                elif matches * 3 < len(keywords) * 2:
                    continue
                decision = matches >= 2 and row["kind"] == "decision"
                stamp = _ranking_time(row["created_at"]) if decision else -math.inf
                candidates.append((matches, decision, scores[key], stamp, key))

            # Give one strong direct trace at most the weight of one missing
            # semantic vote. Keep the remaining slots open for canonical evidence.
            if candidates and not any("explicit_id" in s or "exact_match" in s for s in signals.values()):
                matches, decision, _, _, key = max(candidates)
                if decision or q_vec is not None:
                    if matches == 1:
                        add_signal(key, "phrase_match", 0.009)
                    add_signal(key, "direct_passage", 1.35 / (RRF_K + 1))

        via_graph_ids: set[str] = set()
        if hops:
            direct = {item_id: score for (source, item_id), score in scores.items() if source == "memory"}
            for item_id, signal, bonus in _graph_bonuses(direct, adj, memory_rows, today, hops):
                if item_id not in direct:
                    via_graph_ids.add(item_id)
                add_signal(("memory", item_id), signal, bonus)

        window = _extract_query_date_range(query, today_date)
        hits: list[RecallHit] = []
        for (stype, item_id), raw_score in scores.items():
            if stype == "memory":
                row = all_memory_rows[item_id]
                event = row["occurred_on"]
                if window and event and item_id not in via_graph_ids:
                    start, end = window
                    # Compare at the precision the note actually supplies.
                    if start[:len(event)] <= event <= end[:len(event)]:
                        bonus = 0.015 if start == end == event else 0.010
                        signals[(stype, item_id)]["temporal_match"] = bonus
                        raw_score += bonus
                final_score = round(raw_score * _memory_multiplier(row, today), 6)
                basis = row["active_body"]
                if include_history and row["history_body"]:
                    basis = f"{basis}\n{row['history_body']}"
                hits.append(
                    RecallHit(
                        id=item_id,
                        source_type="memory",
                        title=row["title"],
                        summary=row["summary"],
                        domain=row["domain"],
                        kind=row["kind"],
                        status=row["status"],
                        superseded_by=row["superseded_by"],
                        updated=row["updated"],
                        occurred_on=event,
                        review_by=row["review_by"],
                        source_chat=row["source_chat"],
                        score=final_score,
                        signals=signals[(stype, item_id)],
                        snippet=_make_snippet(basis or row["summary"],
                                              passage_terms(query, snippet_terms, basis or row["summary"])),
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
                        source_type="trace",
                        title=f"[fresh trace | {row['actor']}]",
                        summary=row["text"][:120],
                        domain=row["domain"] or "fresh",
                        kind=row["kind"],
                        status="fresh",
                        actor=row["actor"],
                        origin_tier=row["origin_tier"],
                        stakes=row["stakes"],
                        updated=row["created_at"][:10],
                        review_by=row["review_by"],
                        source_chat=row["source_chat"],
                        score=final_score,
                        signals=signals[(stype, item_id)],
                        snippet=_make_snippet(row["text"], passage_terms(query, snippet_terms, row["text"])),
                        linked_ids=tuple(json.loads(row["entities_json"])),
                        via_graph=False,
                    )
                )

        # Establish the last tie-break first, preserving descending score and date.
        def order(hit: RecallHit):
            stamp = cap_rows[hit.id]["created_at"] if hit.source_type == "trace" else hit.updated
            return hit.score, _ranking_time(stamp)

        hits.sort(key=lambda h: (h.id, h.source_type))
        hits.sort(key=order, reverse=True)
        bodies = []
        if inline_bodies:
            for hit in hits[:min(limit, 3)]:
                if hit.source_type == "trace":
                    bodies.append(cap_rows[hit.id]["text"])
                    continue
                row = memory_rows[hit.id]
                body = row["active_body"]
                if include_history and row["history_body"]:
                    body = (body + "\n\n" + row["history_body"]).strip()
                bodies.append(body)
        return RecallResult(
            query=query,
            search_mode=search_mode,  # type: ignore[arg-type]
            embed_model=self.embed_config.model if self.embed_config.enabled else None,
            embed_error=embed_error,
            total_memories=total_memories,
            fresh_traces=fresh_trace_count,
            hits=tuple(hits[:limit]),
            inline_bodies=tuple(bodies),
            inline_search_terms=snippet_terms if inline_bodies else (),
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
        inline_bodies: bool = False,
        lexical_only: bool = False,
    ) -> RecallResult:
        validate_vault_path(self.vault_path, self.vault_path)
        hops = max(0, min(2, hops))
        limit = max(1, min(30, limit))

        embed_error: str | None = None
        scan_errors: tuple[ScanError, ...] = ()
        if not self.read_only:
            with phase("sync"):
                sync_info = self.sync(embed_missing=False)
            embed_error = sync_info["embed_error"]
            scan_errors = tuple(ScanError(**e) for e in sync_info["scan_errors"])

        q_vec: array.array | None = None
        if not lexical_only and self.embedder and self.embed_config.enabled and embed_error is None:
            try:
                with phase("vector"):
                    q_vec = self._query_vector(query, persist=not scan_errors)
            except EmbeddingError as exc:
                embed_error = exc.reason

        if lexical_only or not self.embed_config.enabled:
            search_mode = "lexical"
        elif q_vec is not None:
            search_mode = "hybrid"
        else:
            search_mode = "lexical_fallback"

        def search(conn, *, vec_map, overlay=False, errors=()):
            mode = search_mode
            if self.embed_config.enabled and q_vec is not None and not vec_map:
                mode = "lexical_fallback"
            return self._execute_recall_query(
                conn, query, domain=domain, kind=kind, include_history=include_history, hops=hops,
                limit=limit, search_mode=mode, embed_error=embed_error, q_vec=q_vec,
                vec_map=vec_map, scan_errors=errors, overlay=overlay, inline_bodies=inline_bodies,
            )

        if self.read_only:
            try:
                with self._readonly_snapshot() as (conn, overlay):
                    vectors = self._load_vec_map_from_conn(conn) if q_vec is not None else {}
                    return search(conn, vec_map=vectors, overlay=overlay)
            except (OSError, sqlite3.Error):
                pass  # Missing, partial or unusable index: current canonical files win.
        elif not scan_errors:
            # The generation synchronized before embedding can be gone or replaced.
            try:
                with (vault_generation_lock(self.vault_path),
                      _connect_ro(self.vault_path, self.db_path, live_wal=True) as conn):
                    conn.execute("BEGIN")
                    if _has_current_schema(conn):
                        vectors = self._load_vec_map_from_conn(conn) if q_vec is not None else {}
                        return search(conn, vec_map=vectors)
            except (FileNotFoundError, _UncheckpointedIndex):
                pass  # Read the current vault files below.

        vectors = self._load_vec_map_ro() if q_vec is not None else {}
        with self._in_memory_snapshot() as (conn, current_errors):
            return search(conn, vec_map=vectors, errors=tuple(dict.fromkeys((*scan_errors, *current_errors))))

    def find_related_memories(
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
            with self._readonly_snapshot(live_wal=not self.read_only) as (conn, overlay):
                memory_rows = {
                    row["id"]: row
                    for row in conn.execute("SELECT id, title, summary, domain, kind, content_hash, no_embed FROM memories WHERE status = 'active'")
                }
                if not memory_rows:
                    return []

                scores: dict[str, float] = {}
                cosines: dict[str, float] = {}

                cols = "{title aliases summary active_body}"
                word_q = _fts_word_query(text, cols)
                tri_q = _fts_tri_query(text, cols)
                compact_q = _fts_compact_query(text)
                for table, query, weight in (
                    ("memories_fts_word", word_q, 1.0),
                    ("memories_fts_tri", tri_q, 0.85),
                    ("memories_fts_tri", compact_q, 0.65),
                ):
                    if query:
                        rows = _fts_matches(conn, table, query, overlay=overlay,
                                            filters=" AND d.status = 'active'", limit=10)
                        for rank, row in enumerate(rows, start=1):
                            scores[row["id"]] = scores.get(row["id"], 0.0) + weight / (RRF_K + rank)

                if content_hash and self.embed_config.enabled:
                    q_row = conn.execute(
                        "SELECT vec FROM embedding_cache WHERE content_hash = ? AND model = ? AND dim = ?",
                        (content_hash, self.embed_config.model, self.embed_config.dim),
                    ).fetchone()
                    q_vec = _decode_vec(q_row["vec"], self.embed_config.dim) if q_row is not None else None
                    if q_vec is not None:
                        vec_map = self._load_vec_map_from_conn(conn)
                        sem_ranked: list[tuple[float, str]] = []
                        for memory_id, row in memory_rows.items():
                            if row["no_embed"]:
                                continue
                            v = vec_map.get(row["content_hash"])
                            if v is not None and len(v) == len(q_vec):
                                sim = dot_product(q_vec, v)
                                if sim >= min_cosine:
                                    sem_ranked.append((sim, memory_id))
                        sem_ranked.sort(key=lambda item: item[0], reverse=True)
                        for rank, (sim, memory_id) in enumerate(sem_ranked[:10], start=1):
                            scores[memory_id] = scores.get(memory_id, 0.0) + 1.35 / (RRF_K + rank)
                            cosines[memory_id] = round(sim, 4)

                ranked_ids = sorted(scores, key=lambda memory_id: scores[memory_id], reverse=True)[:limit]
                out: list[dict[str, object]] = []
                for memory_id in ranked_ids:
                    row = memory_rows[memory_id]
                    item: dict[str, object] = {
                        "id": memory_id,
                        "title": row["title"],
                        "summary": row["summary"],
                        "domain": row["domain"],
                        "kind": row["kind"],
                    }
                    if memory_id in cosines:
                        item["cosine"] = cosines[memory_id]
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
        source_chat: str | None = None,
    ) -> dict[str, object] | None:
        """Exact-only duplicate check (0 API calls). Never suppresses semantic-only matches or high-stakes traces."""
        if stakes == "high":
            return None

        norm_new = _normalize_for_dedup(text)
        if not norm_new:
            return None

        with vault_generation_lock(self.vault_path):
            stamps, errors = scan_index_files(self.vault_path)
            current: dict[str, _DedupFile] = {}
            for path, stamp in stamps.items():
                entry = self._dedup_files.get(path)
                if entry is None or entry.stamp != stamp:
                    record, error = load_index_file(self.vault_path, path, expected_stamp=stamp)
                    if error:
                        errors.append(error)
                        continue
                    assert record is not None
                    entry = _DedupFile.from_record(stamp, record)
                current[path] = entry
            self._dedup_files = current

        # Fresh coverage has precedence over memories regardless of traversal order.
        # Only fresh records participate, including source files sharing an ID.
        matches = [entry for entry in current.values()
                   if norm_new in entry.facts and (source_chat is None or source_chat == entry.record.source_chat)]
        for entry in matches:
            cap = entry.record
            if isinstance(cap, TraceRecord) and _capture_covered_by_fresh(
                cap, origin_tier=origin_tier, kind=kind, stakes=stakes,
                domain=domain, review_by=review_by, entities=entities,
            ):
                return {
                    "reason": "exact_match",
                    "matched_source": "fresh",
                    "matched_id": cap.trace_id,
                    "scan_errors": [asdict(e) for e in errors if e.path.startswith("traces/fresh")],
                    "cosine": 1.0,
                }

        for entry in matches:
            memory = entry.record
            if isinstance(memory, DocRecord) and any(
                _capture_covered_by_memory(memory, kind=kind, domain=domain, review_by=review_by,
                                         entities=entities, fact=fact)
                for fact in entry.facts[norm_new]
            ):
                return {
                    "reason": "exact_match",
                    "matched_source": "memory",
                    "matched_id": memory.id,
                    "scan_errors": [asdict(error) for error in errors],
                    "cosine": 1.0,
                    "matched_memory": {
                        "id": memory.id,
                        "title": memory.title,
                        "summary": memory.summary,
                        "domain": memory.domain,
                        "kind": memory.kind,
                        "cosine": 1.0,
                    },
                }
        return None
