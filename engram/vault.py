from __future__ import annotations

import datetime as dt
import errno
import fcntl
import hashlib
import json
import os
import re
import stat as stat_mod
import secrets
import subprocess
import tempfile
import unicodedata
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, TypedDict

from .types import (
    MODE_CAPABILITIES,
    VALID_CAPTURE_KINDS,
    VALID_MODES,
    VALID_STAKES,
    CaptureKind,
    TraceRecord,
    DocRecord,
    Mode,
    ModeSpec,
    ScanError,
    Stakes,
)

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
WIKILINK_RE = re.compile(r"\[\[([^][|#\r\n]+)((?:[|#][^\]\r\n]*)?)\]\]")
HISTORY_HEADING_RE = re.compile(r"^##\s+(?:History|Superseded)\b", re.IGNORECASE)
LEVEL2_HEADING_RE = re.compile(r"^##\s+")
FENCE_RE = re.compile(r"^ {0,3}(`{3,}|\x7e{3,})(.*)$")
QUOTE_PREFIX_RE = re.compile(r" {0,3}> ?")
CONTAINER_RE = re.compile(r" {0,3}(?:(?P<quote>> ?)|(?:[-+*]|[0-9]{1,9}[.)])(?: {1,4}(?! )| ))")

ALLOWED_ROOT_FILES = frozenset({"COMPASS.md", "ATLAS.md", ".gitignore"})
ALLOWED_ROOT_DIRS = frozenset({"memories", "lenses", "traces", "dormant", ".index", ".git"})
MIGRATION_MARKER = ".engram-migration-recovery.json"


_MISSING = object()
_INVALID_CHAT = object()


def _has_chat_controls(text: str) -> bool:
    return any(unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for ch in text)


def normalize_source_chat(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("source_chat must be a string")
    if _has_chat_controls(value):
        raise ValueError("source_chat must be a single line without control characters")
    value = value.strip()
    if not 1 <= len(value) <= 200:
        raise ValueError("source_chat must contain 1 to 200 characters")
    return value


def is_valid_source_trace_id(value: object) -> bool:
    return (isinstance(value, str) and bool(value) and value.isprintable()
            and not any(c.isspace() for c in value) and not any(part in value for part in ("/", "\\", "..")))


def is_valid_date(value: str | None) -> bool:
    if not value or not DATE_RE.match(value):
        return False
    try:
        dt.date.fromisoformat(value)
        return True
    except ValueError:
        return False


def _occurred_on(value: object) -> str | None:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}(?:-[0-9]{2})?", value):
        return None
    day = value + "-01" if len(value) == 7 else value
    return value if is_valid_date(day) else None


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _strip_yaml_comment(raw: str) -> str:
    text = raw.strip()
    if not text:
        return ""
    if text[0] in {'"', "'"}:
        quote = text[0]
        i = 1
        while i < len(text):
            ch = text[i]
            if quote == '"' and ch == "\\" and i + 1 < len(text):
                i += 2
                continue
            if quote == "'" and ch == "'" and i + 1 < len(text) and text[i + 1] == "'":
                i += 2
                continue
            if ch == quote:
                return text[: i + 1]
            i += 1
        return text
    if text[0] == "[":
        in_quote: str | None = None
        at_elem_start = True
        i = 1
        while i < len(text):
            ch = text[i]
            if in_quote:
                if in_quote == '"' and ch == "\\" and i + 1 < len(text):
                    i += 2
                    continue
                if in_quote == "'" and ch == "'" and i + 1 < len(text) and text[i + 1] == "'":
                    i += 2
                    continue
                if ch == in_quote:
                    in_quote = None
                i += 1
                continue
            if ch == "#" and text[i - 1].isspace():
                return text[:i].strip()
            if ch == "]":
                return text[: i + 1]
            if ch == ",":
                at_elem_start = True
            elif at_elem_start and ch in {'"', "'"}:
                in_quote = ch
                at_elem_start = False
            elif not ch.isspace():
                at_elem_start = False
            i += 1
        return text
    for idx, ch in enumerate(text):
        if ch == "#" and (idx == 0 or text[idx - 1].isspace()):
            return text[:idx].strip()
    return text


def _unquote_yaml_scalar(val: str) -> str:
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        return val[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")
    return val


def _split_yaml_inline_list(inner: str, *, trace_ids: bool = False) -> Any:
    parse_item = (lambda token: _source_chat_scalar(token, allow_comment=False)) if trace_ids else _unquote_yaml_scalar
    items = []
    buf: list[str] = []
    in_quote: str | None = None
    at_elem_start = True
    i = 0
    while i < len(inner):
        ch = inner[i]
        if in_quote:
            if in_quote == '"' and ch == "\\" and i + 1 < len(inner):
                buf.append(ch)
                buf.append(inner[i + 1])
                i += 2
                continue
            if in_quote == "'" and ch == "'" and i + 1 < len(inner) and inner[i + 1] == "'":
                buf.append("''")
                i += 2
                continue
            buf.append(ch)
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch == ",":
            token = "".join(buf).strip()
            if token:
                items.append(parse_item(token))
            elif trace_ids:
                items.append(_INVALID_CHAT)
            buf = []
            at_elem_start = True
            i += 1
            continue
        if at_elem_start and ch in {'"', "'"}:
            in_quote = ch
            at_elem_start = False
            buf.append(ch)
            i += 1
            continue
        if not ch.isspace():
            at_elem_start = False
        buf.append(ch)
        i += 1
    if trace_ids and in_quote is not None:
        return _INVALID_CHAT
    tail = "".join(buf).strip()
    if tail:
        items.append(parse_item(tail))
    return items


def _source_chat_scalar(raw: str, *, allow_comment: bool = True) -> object:
    # Read this typed field before the generic frontmatter parser strips controls
    # and coerces plain scalars. Quoting preserves numeric conversation IDs.
    value = _strip_yaml_comment(raw) if allow_comment else raw.strip(" \t")
    if value.startswith(('"', "'")):
        if not allow_comment:
            if _has_chat_controls(value):
                return _INVALID_CHAT
        else:
            # Only whitespace and a separated YAML comment may follow the closing quote.
            suffix = raw.strip(" \t")[len(value):]
            if (not re.fullmatch(r"(?:[ \t]+#.*)?", suffix)
                    or _has_chat_controls(value)
                    or _has_chat_controls(suffix.replace("\t", ""))):
                return _INVALID_CHAT
    elif _has_chat_controls(value) or _has_chat_controls(raw.replace("\t", "")):
        return _INVALID_CHAT
    if value.lower() in {"", "null", "none", "\x7e"}:
        return None
    if value.startswith('"'):
        try:
            return json.loads(value)
        except ValueError:
            return _INVALID_CHAT
    if value.startswith("'"):
        return _unquote_yaml_scalar(value) if re.fullmatch(r"'(?:[^']|'')*'", value) else _INVALID_CHAT
    if (value.startswith(("[", "{", "|", ">")) or value.lower() in {"true", "false"}
            or re.fullmatch(r"[+-]?(?:[0-9]+(?:[.][0-9]*)?|[.][0-9]+)(?:[eE][+-]?[0-9]+)?", value)):
        return _INVALID_CHAT
    return value


def parse_frontmatter(raw: str) -> tuple[dict[str, Any], str]:
    lines = raw.removeprefix("\ufeff").splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}, raw
    end_idx = None
    for i in range(1, len(lines)):
        if lines[i].rstrip() == "---":
            end_idx = i
            break
    if end_idx is None:
        # An unfinished header cannot safely authorize external processing.
        return {"no_embed": "unterminated frontmatter"}, raw

    meta: dict[str, Any] = {}
    current_list_key: str | None = None
    typed_field = None
    source_list_indent = None
    for line in lines[1:end_idx]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if typed_field and (line[:1].isspace() or ":" not in stripped or re.match(r"^-(?:\s|$)", line)):
            if typed_field == "source_trace_ids" and current_list_key == typed_field:
                entry = re.fullmatch(r"( *)-(?:[ \t]+(.*)|$)", line.rstrip("\r\n"))
                if entry and (source_list_indent is None or source_list_indent == len(entry[1])):
                    source_list_indent = len(entry[1])
                    if not isinstance(meta[typed_field], list):
                        meta[typed_field] = []
                    meta[typed_field].append(_source_chat_scalar(entry[2] or ""))
                    continue
            # A continuation could change the value of a previously parsed scalar.
            meta[typed_field] = _INVALID_CHAT
            current_list_key = None
            continue
        typed_field = None
        if current_list_key is not None and re.match(r"^\s*-(?:\s|$)", line):
            raw_item = re.sub(r"^\s*-\s*", "", line, count=1).rstrip("\r\n")
            if not isinstance(meta.get(current_list_key), list):
                meta[current_list_key] = []
            if value := _strip_yaml_comment(raw_item):
                meta[current_list_key].append(_unquote_yaml_scalar(value))
            else:
                meta[current_list_key].append("")
            continue
        current_list_key = None
        if line[:1].isspace() or ":" not in stripped:
            continue
        key, val = stripped.split(":", 1)
        key = _unquote_yaml_scalar(key.strip())
        if key in {"source_chat", "occurred_on"}:
            raw_value = line.rstrip("\r\n").split(":", 1)[1]
            meta[key] = _source_chat_scalar(raw_value) if key not in meta else _INVALID_CHAT
            typed_field = key
            continue
        if key == "source_trace_ids":
            typed_field = key
            source_list_indent = None
            raw_value = line.rstrip("\r\n").split(":", 1)[1]
            value = _strip_yaml_comment(raw_value)
            tail = raw_value.strip(" \t")[len(value):]
            if (key in meta or _has_chat_controls(raw_value.replace("\t", ""))
                    or (value and not re.fullmatch(r"(?:[ \t]+#.*)?", tail))):
                meta[key] = _INVALID_CHAT
                continue
            val = value
        else:
            val = _strip_yaml_comment(val)
        if key == "no_embed":
            if key in meta:
                meta[key] = "duplicate no_embed"
            elif val.lower() in {"true", "false"}:
                meta[key] = val.lower() == "true"
            else:
                meta[key] = "invalid no_embed"
            continue
        if not val:
            meta[key] = ""
            current_list_key = key
            continue
        if (val.startswith('"') and val.endswith('"')) or (
            val.startswith("'") and val.endswith("'")
        ):
            meta[key] = _unquote_yaml_scalar(val)
        elif val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            meta[key] = _split_yaml_inline_list(inner, trace_ids=key == "source_trace_ids") if inner else []
        elif val.lower() in {"null", "none", "\x7e"}:
            meta[key] = None
        else:
            meta[key] = val

    body = "\n".join("".join(lines[end_idx + 1 :]).splitlines()).lstrip("\n")
    return meta, body


class _MarkdownBlocks:
    """Track indentation and fence openings within the current quote/list."""

    def __init__(self):
        self.containers: list[int] = []  # Zero for a quote, otherwise the list content indent.
        self.opening = ""

    @staticmethod
    def continued(content: str, containers: list[int]) -> tuple[int, int]:
        pos = 0
        for depth, width in enumerate(containers):
            if width:
                if content.startswith(" " * width, pos):
                    pos += width
                    continue
                if not content[pos:].strip():
                    pos = len(content)
                    continue
            else:
                quote = QUOTE_PREFIX_RE.match(content, pos)
                if quote:
                    pos = quote.end()
                    continue
            return pos, depth
        return pos, len(containers)

    def content(self, line: str) -> tuple[str, bool]:
        content = line.expandtabs(4)
        pos, depth = self.continued(content, self.containers)
        changed = depth < len(self.containers)
        if changed:
            del self.containers[depth:]
            self.opening = ""
        if not self.opening:
            while prefix := CONTAINER_RE.match(content, pos):
                self.containers.append(0 if prefix["quote"] else prefix.end() - pos)
                pos = prefix.end()
                changed = True
        return content[pos:], changed

    @staticmethod
    def fence(tail: str) -> str:
        if tail.strip() == "$$":
            return "$$"
        match = FENCE_RE.match(tail)
        return match[1] if match and (match[1][0] != "`" or "`" not in match[2]) else ""

    def is_literal(self, line: str) -> bool:
        tail, _ = self.content(line)
        if self.opening:
            if self.opening == "$$":
                closed = tail.strip() == self.opening
            else:
                match = FENCE_RE.match(tail)
                closed = match and match[1].startswith(self.opening) and not match[2].strip()
            if closed:
                self.opening = ""
            return True

        if tail.startswith("    "):
            return True
        self.opening = self.fence(tail)
        return bool(self.opening)


def iter_markdown_lines(body: str) -> Iterator[tuple[str, bool]]:
    # A heading or list marker has meaning only at a nonliteral line start.
    for line, parts in _markdown_rows(body):
        first_literal = next((literal for part, literal in parts if part.strip()), False)
        yield line, first_literal


def split_active_and_history(body: str) -> tuple[str, str]:
    active_lines: list[str] = []
    history_lines: list[str] = []
    in_history = False

    for line, literal in iter_markdown_lines(body):
        if not literal:
            if HISTORY_HEADING_RE.match(line):
                in_history = True
            elif in_history and LEVEL2_HEADING_RE.match(line):
                in_history = False

        (history_lines if in_history else active_lines).append(line)

    # Initial indentation distinguishes a code example from a list item.
    return "\n".join(active_lines).lstrip("\n").rstrip(), "\n".join(history_lines).lstrip("\n").rstrip()


def is_markdown_escaped(text: str, position: int) -> bool:
    start = position
    while start and text[start - 1] == "\\":
        start -= 1
    return (position - start) % 2 == 1


_INLINE_MARK = re.compile(r"`+|\$\$|<!--|<(?:pre|code)(?=[\s/>])", re.I)
_INLINE_DELIMITER = re.compile(r"`+|\$\$")
_ATX_HEADING = re.compile(r"^ {0,3}#{1,6}(?:[ \t]|$)")
_HTML_TAG = re.compile(r"""<(/?)([a-z][a-z0-9:_-]*)(?=[\s/>])(?:[^"'<>]|"[^"]*"|'[^']*')*>""", re.I)
_HTML_TOKEN = re.compile(r"<!--(?:[\s\S]*?-->|[\s\S]*\Z)|" + _HTML_TAG.pattern, re.I)


def _paired_delimiters(text: str) -> dict[int, int]:
    # Tokenize delimiters independently: a code span may contain HTML tokens and
    # its closing backtick can even occur inside an apparent HTML attribute.
    openers: dict[str, int] = {}
    ends: dict[int, int] = {}
    layout = _MarkdownBlocks()
    offset = 0
    for raw in text.splitlines(keepends=True):
        tail, changed = layout.content(raw.rstrip("\r\n"))
        heading = _ATX_HEADING.match(tail)
        # Look only for block boundaries. A fence inside a comment must not
        # leave this lookahead in fence mode after the comment has closed.
        boundary = not tail.strip() or tail.startswith("    ") or layout.fence(tail)
        if boundary or changed or heading:
            openers.clear()
        if not boundary:
            for mark in _INLINE_DELIMITER.finditer(raw):
                value = mark[0]
                escaped = is_markdown_escaped(raw, mark.start())
                if value in openers and (value != "$$" or not escaped):
                    ends[openers.pop(value)] = offset + mark.end()
                if not escaped:
                    openers[value] = offset + mark.start()
        if heading:
            openers.clear()
        offset += len(raw)
    return ends


def _html_end(text: str, start: int) -> int | None:
    tag = _HTML_TAG.match(text, start)
    if tag is None:
        return None
    if tag[0].endswith("/>"):
        return tag.end()
    stack = [tag[2].lower()]
    for token in _HTML_TOKEN.finditer(text, tag.end()):
        name = (token[2] or "").lower()
        if name not in {"pre", "code"}:
            continue
        if token[1]:
            if name in stack:
                while stack.pop() != name:
                    pass
                if not stack:
                    return token.end()
        elif not token[0].endswith("/>"):
            stack.append(name)
    return len(text)


def _markdown_rows(text: str) -> Iterator[tuple[str, list[tuple[str, bool]]]]:
    """Classify source ranges once for link, history and deduplication readers."""
    blocks = _MarkdownBlocks()
    pairs = _paired_delimiters(text)
    offset = protected_until = 0
    protected_containers: list[int] = []
    for line, raw in zip(text.splitlines(), text.splitlines(keepends=True), strict=True):
        stop = offset + len(raw)
        if offset < protected_until and protected_containers:
            _, remaining = blocks.continued(line.expandtabs(4), protected_containers)
            if remaining < len(protected_containers):
                protected_until = offset
        if offset >= protected_until and blocks.is_literal(line):
            yield line, [(raw, True)]
            offset = stop
            continue
        parts = []
        pos = offset
        if pos < protected_until:
            pos = min(stop, protected_until)
            parts.append((text[offset:pos], True))
        plain = pos
        while mark := _INLINE_MARK.search(text, pos, stop):
            pos = mark.end()
            if is_markdown_escaped(text, mark.start()):
                continue
            if mark[0] == "<!--":
                close = text.find("-->", pos)
                end = len(text) if close < 0 else close + 3
            elif mark[0].startswith("<"):
                end = _html_end(text, mark.start())
            else:
                end = pairs.get(mark.start())
            if end is None:
                continue
            if plain < mark.start():
                parts.append((text[plain:mark.start()], False))
            protected_until = end
            protected_containers = blocks.containers.copy() if end > stop and mark[0].startswith("<") else []
            pos = min(stop, end)
            parts.append((text[mark.start():pos], True))
            plain = pos
        if plain < stop:
            parts.append((text[plain:stop], False))
        yield line, parts
        offset = stop


def iter_markdown_segments(text: str) -> Iterator[tuple[str, bool]]:
    for _, parts in _markdown_rows(text):
        yield from parts


def extract_wikilinks(text: str) -> tuple[str, ...]:
    targets = {}
    for part, literal in iter_markdown_segments(text):
        if not literal:
            for match in WIKILINK_RE.finditer(part):
                target = match[1].strip().removesuffix(".md")
                if target and not is_markdown_escaped(part, match.start()):
                    targets[target] = None
    return tuple(targets)


def memory_id_from_rel_path(rel: Path) -> tuple[str, str, str]:
    parts = rel.with_suffix("").parts
    if parts[0] == "memories" and len(parts) == 3:
        return f"{parts[1]}/{parts[2]}", "memory", parts[1]
    if parts[0] == "lenses" and len(parts) == 2:
        return f"lenses/{parts[1]}", "lens", "lenses"
    if parts[0] == "dormant":
        inner = "/".join(parts[1:])
        domain = parts[2] if len(parts) >= 4 else (parts[1] if len(parts) >= 2 else "dormant")
        return f"dormant/{inner}", "dormant", domain
    return "/".join(parts), "memory", parts[0]


class VaultBoundaryError(PermissionError):
    """Raised when a path escapes the vault root or traverses a symlink inside the vault."""


class MigrationRecoveryRequired(OSError):
    """The vault has no verified complete generation pending manual recovery."""


def _relative(vault_path: Path, path: Path) -> Path:
    try:
        rel = path.relative_to(vault_path)
    except ValueError as exc:
        raise VaultBoundaryError(f"Path escapes vault boundary: {path}") from exc
    if ".." in rel.parts:
        raise VaultBoundaryError(f"Parent traversal inside vault: {rel}")
    return rel


def _open_directory(path: str | Path, parent_fd: int | None = None) -> int:
    try:
        return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            if stat_mod.S_ISLNK(os.stat(path, dir_fd=parent_fd, follow_symlinks=False).st_mode):
                raise VaultBoundaryError(f"Symlink directory not allowed: {path}") from exc
        raise


@contextmanager
def open_vault_dir(vault_path: Path, directory: Path, *, create: bool = False) -> Iterator[int]:
    """Hold the directory open through the caller's I/O. Never traverse a vault symlink."""
    rel = _relative(vault_path, directory)
    fd = _open_directory(vault_path)
    try:
        for part in rel.parts:
            if create:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
            child = _open_directory(part, fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def vault_generation_lock(vault_path: Path, *, exclusive: bool = False, allow_previous_layout: bool = False) -> Iterator[int]:
    """Keep multi-entry scans consistent with migration, without creating a lock file."""
    with open_vault_dir(vault_path, vault_path) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            os.stat(MIGRATION_MARKER, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise MigrationRecoveryRequired(
                f"Vault migration requires recovery. Backup location is recorded in {vault_path / MIGRATION_MARKER}."
            )
        if not allow_previous_layout and any(
            name in {"nodes", "captures", "models", "archive"} or
            (name.endswith(".md") and name[:-3] in {"HORIZON", "MAP"})
            for name in os.listdir(fd)
        ):
            raise MigrationRecoveryRequired("Migrate the vault layout to v6 before opening it with this engine.")
        yield fd


def _stat_entry(directory_fd: int, name: str) -> os.stat_result:
    st = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    if stat_mod.S_ISLNK(st.st_mode):
        raise VaultBoundaryError(f"Symlink not allowed inside vault: {name}")
    return st


def validate_vault_path(vault_path: Path, path: Path) -> Path:
    """Inspect existing components. Use open_vault_dir for operations after inspection."""
    rel = _relative(vault_path, path)
    if not rel.parts:
        with open_vault_dir(vault_path, path):
            return path
    try:
        with open_vault_dir(vault_path, path.parent) as fd:
            _stat_entry(fd, path.name)
    except FileNotFoundError:
        pass
    return path


def is_safe_vault_file(vault_path: Path, path: Path) -> bool:
    try:
        validate_vault_path(vault_path, path)
        return True
    except OSError:
        return False


def ensure_safe_dir(vault_path: Path, target_dir: Path) -> Path:
    with open_vault_dir(vault_path, target_dir, create=True):
        return target_dir


@contextmanager
def open_vault_file(vault_path: Path, path: Path) -> Iterator[BinaryIO]:
    _relative(vault_path, path)
    with open_vault_dir(vault_path, path.parent) as parent_fd:
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise VaultBoundaryError(f"Symlink not allowed inside vault: {path.name}") from exc
            raise
        try:
            st = os.fstat(fd)
            if not stat_mod.S_ISREG(st.st_mode):
                raise OSError(f"Expected regular file inside vault: {path}")
            with os.fdopen(fd, "rb", closefd=False) as fh:
                yield fh
        finally:
            os.close(fd)


def _file_stamp(st: os.stat_result) -> str:
    fields = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_mode)
    return ":".join(map(str, fields))


def _exact_entry_spelling(vault: Path, path: Path, fd: int) -> bool:
    """Keep logical IDs case-sensitive even on filesystems that fold names."""
    parts = path.relative_to(vault).parts
    try:
        if hasattr(fcntl, "F_GETPATH"):
            raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
            actual = os.fsdecode(raw.partition(b"\0")[0])
        else:
            actual = os.readlink(f"/proc/self/fd/{fd}")
        return Path(actual).parts[-len(parts):] == parts
    except OSError:
        # Platforms without descriptor paths can check the canonical directory entries.
        directory = vault
        for name in parts:
            with open_vault_dir(vault, directory) as parent:
                if name not in os.listdir(parent):
                    return False
            directory = directory / name
        return True


def safe_read_text_with_stat(
    vault_path: Path, path: Path, *, errors: str = "strict", expected_stamp: str | None = None,
    exact_spelling: bool = False,
) -> tuple[str, os.stat_result]:
    with open_vault_file(vault_path, path) as fh:
        if exact_spelling and not _exact_entry_spelling(vault_path, path, fh.fileno()):
            raise FileNotFoundError(path)
        if expected_stamp is not None and _file_stamp(os.fstat(fh.fileno())) != expected_stamp:
            raise OSError(f"File changed before reading: {path}")
        data = fh.read()
        st = os.fstat(fh.fileno())
        if expected_stamp is not None and _file_stamp(st) != expected_stamp:
            raise OSError(f"File changed while reading: {path}")
        return data.decode("utf-8", errors=errors), st


def _publish_text(directory_fd: int, name: str, text: str, *, replace: bool) -> os.stat_result:
    tmp = f".tmp.{secrets.token_hex(16)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(tmp, flags, 0o644, dir_fd=directory_fd)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(text.encode("utf-8"))
            fh.flush()
            st = os.fstat(fd)
        if replace:
            try:
                _stat_entry(directory_fd, name)
            except FileNotFoundError:
                pass
            os.replace(tmp, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        else:
            os.link(tmp, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd, follow_symlinks=False)
        return st
    finally:
        try:
            os.unlink(tmp, dir_fd=directory_fd)
        except FileNotFoundError:
            pass


def safe_read_text(vault_path: Path, path: Path) -> str:
    raw, _ = safe_read_text_with_stat(vault_path, path)
    return raw


def load_memory(vault_path: Path, path: Path, *, expected_stamp: str | None = None,
             exact_spelling: bool = False) -> DocRecord:
    rel = path.relative_to(vault_path)
    raw, stat = safe_read_text_with_stat(vault_path, path, expected_stamp=expected_stamp, exact_spelling=exact_spelling)
    meta, body = parse_frontmatter(raw)
    memory_id, scope, domain = memory_id_from_rel_path(rel)
    active_body, history_body = split_active_and_history(body)
    status = "dormant" if scope == "dormant" or meta.get("status") == "dormant" else "active"
    kind = str(meta.get("kind") or ("lens" if scope == "lens" else "entity"))
    title = str(meta.get("title") or path.stem)
    summary = str(meta.get("summary") or "")
    updated = str(meta.get("updated") or "")
    review_by = str(meta["review_by"]) if meta.get("review_by") else None
    superseded_by = str(meta["superseded_by"]) if meta.get("superseded_by") else None
    source_ref = str(meta["source_ref"]) if meta.get("source_ref") else None
    source_chat = None
    if meta.get("source_chat") not in (None, ""):
        try:
            source_chat = normalize_source_chat(meta["source_chat"])
        except ValueError:
            pass  # Lint reports invalid optional metadata. Keep the document readable.
    raw_ids = meta.get("source_trace_ids")
    source_trace_ids = ()
    if isinstance(raw_ids, list) and all(is_valid_source_trace_id(v) for v in raw_ids):
        source_trace_ids = tuple(dict.fromkeys(raw_ids))
    raw_aliases = meta.get("aliases")
    if isinstance(raw_aliases, list):
        aliases = tuple(
            dict.fromkeys(str(item).strip() for item in raw_aliases if isinstance(item, str) and item.strip())
        )
    else:
        aliases = ()
    no_embed = meta.get("no_embed", False) is not False
    links = extract_wikilinks(active_body)
    if aliases:
        embed_basis = f"{title}\n{' | '.join(aliases)}\n{summary}\n{active_body}"
    else:
        embed_basis = f"{title}\n{summary}\n{active_body}"
    return DocRecord(
        id=memory_id,
        rel_path=rel.as_posix(),
        scope=scope,  # type: ignore[arg-type]
        domain=domain,
        kind=kind,
        title=title,
        summary=summary,
        updated=updated,
        review_by=review_by,
        status=status,  # type: ignore[arg-type]
        superseded_by=superseded_by,
        source_ref=source_ref,
        source_chat=source_chat,
        active_body=active_body,
        history_body=history_body,
        links=links,
        content_hash=sha256_text(embed_basis),
        mtime_ns=stat.st_mtime_ns,
        aliases=aliases,
        source_trace_ids=source_trace_ids,
        occurred_on=_occurred_on(meta.get("occurred_on")),
        no_embed=no_embed,
    )


def walk_vault_entries(
    vault_path: Path, directory: Path, *, recursive: bool = True, include_hidden: bool = False,
    on_error: Callable[[Path, OSError], None] | None = None, readable_suffix: str | None = None,
) -> Iterator[tuple[Path, os.stat_result]]:
    """List entries without following links. Report incomplete subtrees at their own path."""
    def failed(path: Path, exc: OSError) -> None:
        if on_error is None:
            raise exc
        on_error(path, exc)

    def visit(fd: int, parent: Path) -> Iterator[tuple[Path, os.stat_result]]:
        try:
            with os.scandir(fd) as entries:
                ordered = sorted(entries, key=lambda entry: entry.name)
        except OSError as exc:
            failed(parent, exc)
            return
        for entry in ordered:
            name = entry.name
            if not include_hidden and name.startswith("."):
                continue
            path = parent / name
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                failed(path, exc)
                continue
            if (readable_suffix and name.endswith(readable_suffix) and stat_mod.S_ISREG(st.st_mode)
                    and not os.access(name, os.R_OK, dir_fd=fd, effective_ids=True, follow_symlinks=False)):
                failed(path, PermissionError(f"Cannot read vault file: {path}"))
                continue
            yield path, st
            if recursive and stat_mod.S_ISDIR(st.st_mode):
                try:
                    child = _open_directory(name, fd)
                except OSError as exc:
                    failed(path, exc)
                    continue
                try:
                    yield from visit(child, path)
                finally:
                    os.close(child)

    with open_vault_dir(vault_path, directory) as fd:
        yield from visit(fd, directory)


def _scan_paths(
    vault_path: Path, directory: Path, suffix: str, *, recursive: bool,
) -> tuple[dict[Path, os.stat_result], list[ScanError]]:
    paths: dict[Path, os.stat_result] = {}
    errors: list[ScanError] = []

    def blocked(path: Path, exc: OSError) -> None:
        errors.append(ScanError(path=path.relative_to(vault_path).as_posix(),
                                detail=f"{type(exc).__name__}: {exc}", code="INSPECTION_BLOCKED"))

    try:
        for path, st in walk_vault_entries(vault_path, directory, recursive=recursive, on_error=blocked, readable_suffix=suffix):
            if stat_mod.S_ISLNK(st.st_mode):
                blocked(path, VaultBoundaryError(f"Symlink not allowed inside vault: {path.name}"))
            elif path.name.endswith(suffix) and not stat_mod.S_ISDIR(st.st_mode):
                if stat_mod.S_ISREG(st.st_mode):
                    paths[path] = st
                else:
                    blocked(path, OSError(f"Expected regular file inside vault: {path}"))
    except FileNotFoundError:
        pass  # Absent optional buckets contain no records.
    except OSError as exc:
        blocked(directory, exc)
    return dict(sorted(paths.items())), errors


def scan_index_files(vault_path: Path, *, include_traces: bool = True) -> tuple[dict[str, str], list[ScanError]]:
    """Stat visible index inputs in the same order used by the full parsers."""
    files: dict[str, str] = {}
    errors: list[ScanError] = []
    buckets = ("memories", "lenses", "dormant") + (("traces/fresh",) if include_traces else ())
    for bucket in buckets:
        capture = bucket == "traces/fresh"
        paths, blocked = _scan_paths(vault_path, vault_path / bucket, ".json" if capture else ".md",
                                     recursive=not capture)
        errors.extend(blocked)
        for path, st in paths.items():
            files[path.relative_to(vault_path).as_posix()] = _file_stamp(st)
    return files, errors


def scan_memories_with_errors(vault_path: Path) -> tuple[list[DocRecord], list[ScanError]]:
    memories: list[DocRecord] = []
    errors: list[ScanError] = []
    for name in ("memories", "lenses", "dormant"):
        paths, blocked = _scan_paths(vault_path, vault_path / name, ".md", recursive=True)
        errors.extend(blocked)
        for path in paths:
            try:
                memories.append(load_memory(vault_path, path))
            except (UnicodeDecodeError, OSError) as exc:
                code = "BAD_MEMORY" if isinstance(exc, UnicodeDecodeError) else "INSPECTION_BLOCKED"
                errors.append(ScanError(path=path.relative_to(vault_path).as_posix(),
                                        detail=f"{type(exc).__name__}: {exc}", code=code))
    return memories, errors


def scan_memories(vault_path: Path) -> list[DocRecord]:
    memories, _ = scan_memories_with_errors(vault_path)
    return memories


def load_trace(vault_path: Path, path: Path, *, expected_stamp: str | None = None) -> TraceRecord:
    raw, stat = safe_read_text_with_stat(vault_path, path, expected_stamp=expected_stamp)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid trace file: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Capture JSON must be an object, got {type(data).__name__}")
    text_val = data.get("text")
    if not isinstance(text_val, str) or not text_val.strip():
        raise ValueError("Capture missing non-empty string text")
    rel = path.relative_to(vault_path).as_posix()
    text = text_val.strip()
    entities_raw = data.get("entities")
    if isinstance(entities_raw, list):
        entities = tuple(str(e).strip() for e in entities_raw if str(e).strip())
    else:
        entities = ()
    trace_id = str(data.get("trace_id") or path.stem)
    embed_basis = f"{text}\n{' '.join(entities)}".strip()
    return TraceRecord(
        trace_id=trace_id,
        rel_path=rel,
        created_at=str(data.get("created_at") or ""),
        actor=str(data.get("actor") or "unknown"),
        origin_tier=data["origin_tier"] if data.get("origin_tier") in ("direct", "radar") else "unknown",
        kind=data.get("kind") if isinstance(data.get("kind"), str) and data.get("kind") in VALID_CAPTURE_KINDS else "fact",
        domain=str(data["domain"]) if data.get("domain") else None,
        stakes=data["stakes"] if data.get("stakes") in ("normal", "high") else "unknown",
        review_by=str(data["review_by"]) if data.get("review_by") else None,
        entities=entities,
        text=text,
        source_chat=normalize_source_chat(data["source_chat"]) if data.get("source_chat") is not None else None,
        content_hash=sha256_text(embed_basis),
        mtime_ns=stat.st_mtime_ns,
    )


def load_index_file(
    vault_path: Path, rel: str, *, expected_stamp: str | None = None,
) -> tuple[DocRecord | TraceRecord | None, ScanError | None]:
    capture = rel.startswith(("traces/fresh/", "traces/settled/"))
    try:
        path = vault_path / rel
        loader = load_trace if capture else load_memory
        return loader(vault_path, path, expected_stamp=expected_stamp), None
    except OSError as exc:
        return None, ScanError(path=rel, detail=f"{type(exc).__name__}: {exc}", code="INSPECTION_BLOCKED")
    except ValueError as exc:
        detail = str(exc)
        if isinstance(exc, UnicodeDecodeError):
            detail = f"Invalid trace file: {exc}" if capture else f"{type(exc).__name__}: {exc}"
        return None, ScanError(path=rel, detail=detail, code="BAD_TRACE" if capture else "BAD_MEMORY")


def scan_traces_with_errors(vault_path: Path, *, settled: bool = False) -> tuple[list[TraceRecord], list[ScanError]]:
    directory = vault_path / ("traces/settled" if settled else "traces/fresh")
    paths, errors = _scan_paths(vault_path, directory, ".json", recursive=settled)
    records: list[TraceRecord] = []
    for path in paths:
        record, error = load_index_file(vault_path, path.relative_to(vault_path).as_posix())
        if error:
            errors.append(error)
        elif isinstance(record, TraceRecord):
            records.append(record)
    return records, errors


def scan_traces(vault_path: Path) -> list[TraceRecord]:
    records, _ = scan_traces_with_errors(vault_path)
    return records


class _ValidatedCapture(TypedDict):
    spec: ModeSpec
    cleaned_text: str
    safe_actor: str
    source_chat: str | None
    clean_domain: str | None
    clean_entities: tuple[str, ...]
    effective_stakes: Stakes
    embed_basis: str
    content_hash: str


def validate_capture_input(
    *,
    mode: Mode,
    text: str,
    actor: str = "agent",
    kind: CaptureKind = "fact",
    domain: str | None = None,
    entities: list[str] | tuple[str, ...] | None = None,
    review_by: str | None = None,
    stakes: Stakes = "normal",
    source_chat: object = _MISSING,
) -> _ValidatedCapture:
    if mode not in VALID_MODES:
        raise ValueError(f"Invalid mode: {mode}")
    spec = MODE_CAPABILITIES[mode]
    if not spec.allow_capture:
        raise PermissionError(f"Mode '{mode}' is read-only and cannot write traces")

    cleaned_text = text.strip()
    if not cleaned_text:
        raise ValueError("Capture text must not be empty")
    allowed_kinds = spec.capture_kinds
    if kind not in VALID_CAPTURE_KINDS:
        raise ValueError(f"Invalid capture kind: {kind}. Allowed: {', '.join(allowed_kinds)}")
    if stakes not in VALID_STAKES:
        hint = "" if spec.allow_high_stakes else " This mode records all traces with normal stakes."
        raise ValueError(f"Invalid stakes: {stakes}. Allowed: {', '.join(sorted(VALID_STAKES))}.{hint}")
    if review_by is not None and not is_valid_date(review_by):
        raise ValueError(f"review_by must be YYYY-MM-DD, got: {review_by}")

    if kind == "decision" and not spec.allow_decision_capture:
        raise PermissionError(
            f"Mode '{mode}' cannot emit kind='decision'. Allowed: {', '.join(allowed_kinds)}"
        )
    effective_stakes: Stakes = stakes if spec.allow_high_stakes else "normal"
    safe_actor = re.sub(r"[^a-zA-Z0-9_-]+", "-", actor.strip().lower()).strip("-") or "agent"
    clean_entities = tuple(
        str(e).strip() for e in (entities or ()) if str(e).strip()
    )
    clean_domain = re.sub(r"[^a-zA-Z0-9_-]+", "-", domain.strip().lower()).strip("-") if domain else None
    embed_basis = f"{cleaned_text}\n{' '.join(clean_entities)}".strip()

    return {
        "spec": spec,
        "cleaned_text": cleaned_text,
        "safe_actor": safe_actor,
        "source_chat": None if source_chat is _MISSING else normalize_source_chat(source_chat),
        "clean_domain": clean_domain,
        "clean_entities": clean_entities,
        "effective_stakes": effective_stakes,
        "embed_basis": embed_basis,
        "content_hash": sha256_text(embed_basis),
    }


def write_trace(
    vault_path: Path,
    *,
    mode: Mode,
    text: str,
    actor: str = "agent",
    kind: CaptureKind = "fact",
    domain: str | None = None,
    entities: list[str] | tuple[str, ...] | None = None,
    review_by: str | None = None,
    stakes: Stakes = "normal",
    source_chat: object = _MISSING,
) -> TraceRecord:
    validated = validate_capture_input(
        mode=mode,
        text=text,
        actor=actor,
        kind=kind,
        domain=domain,
        entities=entities,
        review_by=review_by,
        stakes=stakes,
        source_chat=source_chat,
    )
    return _publish_validated_trace(vault_path, validated, kind=kind, review_by=review_by)


def _publish_validated_trace(
    vault_path: Path, validated: _ValidatedCapture, *, kind: CaptureKind, review_by: str | None,
) -> TraceRecord:
    spec = validated["spec"]
    cleaned_text: str = validated["cleaned_text"]
    safe_actor: str = validated["safe_actor"]
    clean_domain: str | None = validated["clean_domain"]
    clean_entities: tuple[str, ...] = validated["clean_entities"]
    effective_stakes: Stakes = validated["effective_stakes"]
    content_hash: str = validated["content_hash"]

    now = dt.datetime.now(dt.timezone.utc)
    ts_slug = now.strftime("%Y%m%dT%H%M%SZ")
    payload = {
        "created_at": now.isoformat().replace("+00:00", "Z"),
        "actor": safe_actor,
        "origin_tier": spec.origin_tier,
        "kind": kind,
        "domain": clean_domain,
        "stakes": effective_stakes,
        "review_by": review_by,
        "entities": list(clean_entities),
        "text": cleaned_text,
    }
    if validated["source_chat"] is not None:
        payload["source_chat"] = validated["source_chat"]
    fresh = vault_path / "traces/fresh"
    with open_vault_dir(vault_path, fresh, create=True) as fd:
        while True:
            trace_id = f"trc_{ts_slug}_{safe_actor}_{uuid.uuid4().hex}"
            final_path = fresh / f"{trace_id}.json"
            payload["trace_id"] = trace_id
            raw = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
            try:
                stat = _publish_text(fd, final_path.name, raw, replace=False)
                break
            except FileExistsError:
                continue

    return TraceRecord(
        trace_id=trace_id,
        rel_path=final_path.relative_to(vault_path).as_posix(),
        created_at=payload["created_at"],
        actor=safe_actor,
        origin_tier=spec.origin_tier,
        kind=kind,
        domain=clean_domain,
        stakes=effective_stakes,
        review_by=review_by,
        entities=clean_entities,
        text=cleaned_text,
        source_chat=validated["source_chat"],
        content_hash=content_hash,
        mtime_ns=stat.st_mtime_ns,
    )


def render_atlas(memories: list[DocRecord]) -> str:
    active = [d for d in memories if d.status == "active" and d.scope in {"memory", "lens"}]
    lenses = sorted((d for d in active if d.scope == "lens"), key=lambda d: d.id)
    by_domain: dict[str, list[DocRecord]] = {}
    for d in active:
        if d.scope == "memory":
            by_domain.setdefault(d.domain, []).append(d)

    lines: list[str] = [
        "# Vault Atlas",
        "",
        "<!-- Auto-generated by engram build-atlas. Do not edit manually. -->",
        "",
    ]

    lines.append("## Lenses")
    if lenses:
        for d in lenses:
            lines.append(f"- `{d.id}` [{d.kind}]: {d.summary or d.title}")
    else:
        lines.append("- (none)")
    lines.append("")

    for domain in sorted(by_domain):
        lines.append(f"## {domain.title()}")
        for d in sorted(by_domain[domain], key=lambda item: item.id):
            due = f" (review_by: {d.review_by})" if d.review_by else ""
            lines.append(f"- `{d.id}` [{d.kind}]{due}: {d.summary or d.title}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def write_atlas(vault_path: Path) -> str:
    with vault_generation_lock(vault_path) as fd:
        return _write_atlas_locked(vault_path, fd)


def _write_atlas_locked(vault_path: Path, root_fd: int) -> str:
    memories, memory_errors = scan_memories_with_errors(vault_path)
    if memory_errors:
        sample = ", ".join(f"{e.path} ({e.code})" for e in memory_errors[:5])
        raise PermissionError(f"Cannot rebuild ATLAS.md while vault documents are unreadable: {sample}")
    content = render_atlas(memories)
    _publish_text(root_fd, "ATLAS.md", content, replace=True)
    return content


DEFAULT_COMPASS = (
    "# Compass\n\n"
    "## Identity\n"
    "- (Fill core static profile; keep COMPASS.md <= 60 lines)\n\n"
    "## Active Focus (max 7)\n"
    "- (Active cross-agent priorities)\n\n"
    "## Due & Resurfaced (max 5)\n"
    "- (none)\n\n"
    "## Needs Confirmation\n"
    "- (none)\n"
)


def init_vault(vault_path: Path, domains: list[str], *, init_git: bool = True) -> None:
    vault_path.mkdir(parents=True, exist_ok=True)
    with vault_generation_lock(vault_path, exclusive=True) as fd:
        for sub in ("memories", "lenses", "traces/fresh", "traces/settled", "dormant", ".index"):
            ensure_safe_dir(vault_path, vault_path / sub)
        for domain in domains:
            clean = re.sub(r"[^a-zA-Z0-9_-]+", "-", domain.strip().lower()).strip("-")
            if clean:
                ensure_safe_dir(vault_path, vault_path / "memories" / clean)

        for name, content in (
            (".gitignore", ".index/\n.DS_Store\n.tmp.*\ntraces/fresh/.tmp.*\n"),
            ("COMPASS.md", DEFAULT_COMPASS),
        ):
            try:
                _publish_text(fd, name, content, replace=False)
            except FileExistsError:
                if not stat_mod.S_ISREG(_stat_entry(fd, name).st_mode):
                    raise OSError(f"Expected regular file inside vault: {name}")
        _write_atlas_locked(vault_path, fd)
        if init_git:
            try:
                _stat_entry(fd, ".git")
            except FileNotFoundError:
                # Git opens paths internally. Build privately, then move the complete repo into place.
                with tempfile.TemporaryDirectory(dir=vault_path.parent, prefix=".engram-init-") as tmp:
                    subprocess.run(["git", "init", "-b", "main"], cwd=tmp, check=True, capture_output=True)
                    os.rename(Path(tmp) / ".git", ".git", dst_dir_fd=fd)
