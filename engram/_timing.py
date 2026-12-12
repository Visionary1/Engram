"""Per-request timings in milliseconds. recall includes sync and vector, vector includes embed."""
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter

_current = ContextVar("engram_metrics", default=None)


@contextmanager
def measurements():
    values = {}
    token = _current.set(values)
    try:
        yield values
    finally:
        _current.reset(token)


def cache_source(source):
    values = _current.get()
    if values is not None:
        values["query_cache"] = source


@contextmanager
def phase(name):
    values = _current.get()
    if values is None:
        yield
        return
    start = perf_counter()
    try:
        yield
    finally:
        key = name + "_ms"
        values[key] = round(values.get(key, 0) + 1000 * (perf_counter() - start), 3)
