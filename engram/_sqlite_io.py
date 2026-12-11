"""Short-lived Unix SQLite I/O isolated from the server process's POSIX locks."""

import contextlib
import errno
import fcntl
import json
import os
import sqlite3
import shutil
import stat
import sys
from pathlib import Path


def index_stamps(entries):
    return {suffix: [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_mode, st.st_nlink]
            if st is not None else None for suffix, st in entries.items()}


def commit(directory_fd, db_path, batch):
    expected, kind, model, dim, rows = batch
    try:
        fd = os.open(db_path.name, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory_fd)
    except FileNotFoundError:
        return 0
    with os.fdopen(fd, "rb", buffering=0), contextlib.ExitStack() as stack:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return 0
        # This process owns no other SQLite handles. A whole-file POSIX lock
        # covers SQLite's lock bytes, including those beyond the end of the file.
        uri = db_path.as_uri() + "?mode=rw"
        try:
            try:
                fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                uri += "&vfs=unix-excl"
            except BlockingIOError:
                # With a pinned WAL reader, reserve the existing shared-memory
                # locks against writers before SQLite takes its own transaction.
                fcntl.lockf(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                if os.pread(fd, 2, 18) != bytes((2, 2)) or expected["-shm"] is None:
                    return 0
                shm = os.open(db_path.name + "-shm", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                              dir_fd=directory_fd)
                stack.enter_context(os.fdopen(shm, "rb", buffering=0))
                if index_stamps({"-shm": os.fstat(shm)})["-shm"] != expected["-shm"]:
                    return 0
                fcntl.lockf(shm, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.ENOENT):
                return 0
            raise
        if not os.path.samestat(os.fstat(directory_fd), db_path.parent.stat()):
            return 0
        entries = {}
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                entries[suffix] = os.stat(db_path.name + suffix, dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                entries[suffix] = None
        if index_stamps(entries) != expected or not os.path.samestat(st, entries[""]):
            return 0
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if kind == "documents":
                return conn.executemany(
                    "INSERT OR IGNORE INTO embedding_cache (content_hash, model, dim, vec) VALUES (?, ?, ?, ?)",
                    ((digest, model, dim, bytes.fromhex(vector)) for digest, vector in rows),
                ).rowcount
            digest, vector = rows[0]
            conn.execute(
                """INSERT INTO query_embedding_cache (query_hash, model, dim, vec, last_used)
                   VALUES (?, ?, ?, ?, (SELECT coalesce(max(last_used), 0) + 1 FROM query_embedding_cache))
                   ON CONFLICT(query_hash, model, dim) DO UPDATE
                   SET last_used=excluded.last_used, vec=excluded.vec
                   WHERE last_used < excluded.last_used - 1 OR vec != excluded.vec""",
                (bytes.fromhex(digest), model, dim, bytes.fromhex(vector)),
            )
            conn.execute(
                """DELETE FROM query_embedding_cache WHERE rowid IN (
                       SELECT rowid FROM query_embedding_cache ORDER BY last_used DESC, rowid DESC
                       LIMIT -1 OFFSET 256
                   )"""
            )
            return 1


def copy_snapshot(directory_fd, db_path, private, suffixes, expected):
    # On POSIX, closing a separately opened main-file descriptor can release
    # another SQLite connection's locks. Only this helper opens it as raw data.
    for suffix in suffixes:
        fd = os.open(db_path.name + suffix, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        with os.fdopen(fd, "rb") as source:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or index_stamps({suffix: st})[suffix] != expected[suffix]:
                return False
            with private.with_name(private.name + suffix).open("wb") as target:
                shutil.copyfileobj(source, target)
    return True


if __name__ == "__main__":
    operation, directory_fd, db_path = sys.argv[1:4]
    if operation == "copy":
        suffixes, expected = json.load(sys.stdin)
        print(int(copy_snapshot(int(directory_fd), Path(db_path), Path(sys.argv[4]), suffixes, expected)))
    elif operation == "write":
        print(commit(int(directory_fd), Path(db_path), json.load(sys.stdin)))
