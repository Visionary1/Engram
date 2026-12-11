"""One serial SQLite helper per caller process. Only directory descriptors cross the socket."""

import atexit
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path


_COMMAND = (sys.executable, "-I", "-S", str(Path(__file__).with_name("_sqlite_io.py")))
_lock = threading.Lock()
_worker = None


def _close():
    global _worker
    if _worker is None:
        return
    channel, process = _worker
    _worker = None
    channel.close()
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _after_fork():
    global _worker
    if _worker is not None:
        channel, process = _worker
        channel.close()
        # Only the parent can reap this process. Disarm Popen cleanup in the fork.
        process.returncode = 0
        _worker = None
    _lock.release()


os.register_at_fork(before=_lock.acquire, after_in_parent=_lock.release, after_in_child=_after_fork)
atexit.register(_close)


def request(operation, directory_fd, db_path, data, destination):
    global _worker
    payload = json.dumps((operation, str(db_path), data, destination)).encode("ascii") + b"\n"
    # A slow copy or a busy SQLite writer in another vault can hold the helper.
    # Keep one idle process and give overlapping calls their original one-shot path.
    if not _lock.acquire(timeout=0.05):
        reply = subprocess.run(
            [*_COMMAND, str(directory_fd)], input=payload, capture_output=True, pass_fds=(directory_fd,),
        )
        if reply.returncode:
            raise sqlite3.OperationalError("SQLite index helper failed")
        return int(reply.stdout)
    try:
        if _worker is not None and _worker[1].poll() is not None:
            _close()
        if _worker is None:
            channel, peer = socket.socketpair()
            with peer:
                try:
                    process = subprocess.Popen(
                        _COMMAND,
                        stdin=peer, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                    )
                except BaseException:
                    channel.close()
                    raise
            _worker = channel, process
        channel, _ = _worker
        try:
            socket.send_fds(channel, [b"D"], [directory_fd])
            channel.sendall(payload)
            with channel.makefile("rb") as reply:
                line = reply.readline(32)
            if not line.endswith(b"\n"):
                raise ConnectionError("SQLite helper disconnected")
            result = int(line)
        except BaseException:
            # A lost reply can follow a successful commit. Discard the stream
            # and let the caller take a fresh snapshot on its next request.
            _close()
            raise
        if result < 0:
            raise sqlite3.OperationalError("SQLite index helper failed")
        return result
    finally:
        _lock.release()
