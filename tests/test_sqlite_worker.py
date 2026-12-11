import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from engram import _sqlite_worker
from engram._sqlite_io import index_stamps


class SQLiteWorkerTests(unittest.TestCase):
    def test_concurrent_directories_share_one_helper_and_replace_a_dead_one(self):
        self.addCleanup(_sqlite_worker._close)
        with tempfile.TemporaryDirectory() as tmp:
            def copy(number):
                directory = Path(tmp) / str(number)
                directory.mkdir()
                source = directory / "index"
                source.write_text(str(number))
                target = directory / "copy"
                fd = os.open(directory, os.O_RDONLY)
                try:
                    stamps = index_stamps({"": source.stat()})
                    count = _sqlite_worker.request("copy", fd, source, [[""], stamps], str(target))
                finally:
                    os.close(fd)
                self.assertEqual(count, 1)
                self.assertEqual(target.read_text(), str(number))
                return _sqlite_worker._worker[1]

            with ThreadPoolExecutor(max_workers=5) as pool:
                processes = list(pool.map(copy, range(20)))
            first = processes[0]
            self.assertTrue(all(p is first for p in processes))
            first.kill()
            first.wait(timeout=5)
            second = copy(20)
            self.assertNotEqual(first.pid, second.pid)
            with _sqlite_worker._lock, patch.object(subprocess, "run", wraps=subprocess.run) as run:
                self.assertIs(copy(21), second)
                run.assert_called_once()
            _sqlite_worker._close()
            self.assertEqual(second.returncode, 0)

    def test_forked_caller_can_close_its_helper_without_stopping_parent(self):
        script = textwrap.dedent("""
            import os, sys
            from pathlib import Path
            from engram import _sqlite_worker as w

            path = Path(sys.argv[1]) / "absent"
            fd = os.open(path.parent, os.O_RDONLY)
            def request():
                assert w.request("write", fd, path, [{}, "7", "documents", "test", 2, []], path.as_uri() + "?mode=rw") == 0
                return w._worker[1].pid

            parent = request()
            child = os.fork()
            if child == 0:
                try:
                    assert request() != parent
                    w._close()
                    os._exit(0)
                except BaseException:
                    os._exit(1)
            assert os.waitpid(child, 0)[1] == 0
            assert request() == parent
            os.close(fd)
            """)
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run([sys.executable, "-B", "-c", script, tmp], check=True,
                           cwd=Path(__file__).resolve().parents[1], timeout=10)
