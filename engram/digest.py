"""Render a bounded plain-text projection of orientation, with no vault access."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator

# Retain complete references when an adjacent local path has an ambiguous end.
_WIKILINK = re.compile(r"(\[\[[^\[\]\n]+\]\])")
_REFERENCE = re.compile(r"(\[\[[^\[\]\n]+\]\]|https?://[^\s<>\[\]]+)", re.IGNORECASE)
_HOME = r"(?:(?:file://)?[/](?:Users|home)[/]|" + chr(126) + r"[/])"
_LOCAL_LINK = re.compile(r"!?\[([^\[\]]*)\]\(<?" + _HOME + r"(?:[^()\n]|\([^()\n]*\))*>?\)")
_LOCAL_PATH = re.compile(r"(?P<quote>[`'\"])" + _HOME + r".*?(?P=quote)|" + _HOME + r".*")
_PUNCTUATION = str.maketrans({c: "-" for c in (0x2013, 0x2014, 0x00B7, 0x318D, 0x30FB)})
_URL_ESCAPES = {code: "".join(f"%{byte:02X}" for byte in chr(code).encode("utf-8")) for code in _PUNCTUATION}


def _safe_text(text: str) -> str:
    pieces = []
    text = _LOCAL_LINK.sub(r"\1", " ".join(text.split()))
    for part in _REFERENCE.split(text):
        if part.lower().startswith(("https://", "http://")):
            # Preserve external link destinations, including paths named like local home folders.
            url = part.translate(_URL_ESCAPES)
            pieces.append(url.replace("/" + "Users/", "/%55sers/"))
        elif part.startswith("[[") and part.endswith("]]"):
            if not re.search(_HOME, part):
                target, _, label = part[2:-2].partition("|")
                # Sanitizing a label keeps the destination. A changed target must be plain text.
                pieces.append(part if target.translate(_PUNCTUATION) == target else label or target)
        else:
            pieces.append(_LOCAL_PATH.sub("", part))
    return " ".join("".join(pieces).translate(_PUNCTUATION).split())


def _focus_bullets(compass: str) -> Iterator[str]:
    """Use Active Focus from structured compass notes, or visible bullets from an unsectioned note."""
    fence = ""
    sectioned = False
    in_focus = False
    unsectioned = []
    for line in re.sub(r"<!--.*?(?:-->|\Z)", "", compass, flags=re.DOTALL).splitlines():
        stripped = line.strip()
        if fence:
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = ""
            continue
        if stripped.startswith(("```", chr(126) * 3)):
            fence = stripped[:len(stripped) - len(stripped.lstrip(stripped[0]))]
            continue
        heading = re.match(r"^##\s+(.+)", stripped)
        if heading:
            sectioned = True
            in_focus = bool(re.match(r"Active Focus\b", heading[1], re.IGNORECASE))
            continue
        if sectioned and not in_focus:
            continue
        item = re.match(r"(?:[-*+]|[0-9]{1,9}[.)])\s+(.+)", stripped)
        if not item or line.startswith(("    ", "\t")):
            continue
        raw = item[1].strip()
        if raw.startswith(("[x]", "[X]", chr(126) * 2)):
            continue
        bullet = _safe_text(raw)
        if not bullet or bullet in {"(none)", "(Active cross-agent priorities)"}:
            continue
        if in_focus:
            yield bullet
        else:
            unsectioned.append(bullet)
    if not sectioned:
        yield from unsectioned


def _shorten_text(text: str, maximum: int) -> str:
    if len(text.encode("utf-8")) <= maximum:
        return text
    available = maximum - 3
    pieces = []
    for part in _WIKILINK.split(text):
        raw = part.encode("utf-8")
        if len(raw) > available:
            if available > 0 and not part.startswith("[["):
                pieces.append(raw[:available].decode("utf-8", errors="ignore"))
            break
        pieces.append(part)
        available -= len(raw)
    prefix = "".join(pieces).rstrip()
    return prefix + "..." if prefix else ""


def build_digest(orientation: dict, *, max_lines: int = 20, max_bytes: int = 1200,
                 title: str = "Engram digest", include_fresh_count: bool = True) -> str:
    """Return only complete lines and references. Each emitted LF consumes one byte."""
    if max_lines < 0 or max_bytes < 0:
        raise ValueError("Digest limits must be non-negative")
    lines: list[str] = []
    remaining = max_bytes

    def add(line: str) -> bool:
        nonlocal remaining
        size = len(line.encode("utf-8")) + 1
        if not line or len(lines) >= max_lines or size > remaining:
            return False
        lines.append(line)
        remaining -= size
        return True

    def ids_line(label: str, ids: Iterable[str], *, ceiling: int) -> None:
        parts = []
        available = min(ceiling, remaining) - len(label.encode("utf-8")) - 1
        for item_id in ids:
            clean = _safe_text(item_id)
            if not clean:
                continue
            size = len(clean.encode("utf-8")) + (2 if parts else 0)
            if size > available:
                break
            parts.append(clean)
            available -= size
        if parts:
            add(label + ", ".join(parts))

    counts = f"Active memories: {orientation['total_active_memories']}"
    if include_fresh_count:
        counts += f", fresh traces: {orientation['fresh_count']}"
    counts_size = len(counts.encode("utf-8")) + 1
    if remaining < counts_size:
        add(_safe_text(title))
    else:
        if max_lines > 1:
            add(_shorten_text(_safe_text(title), min(max_bytes // 4, remaining - counts_size - 1)))
        add(counts)
    for key, label in (("lenses", "Lenses: "), ("workflows", "Workflows: ")):
        ids_line(label, (row["id"] for row in orientation[key]), ceiling=max_bytes // 4)
    # Reserve space for domains when COMPASS contains many long focus bullets.
    focus_bytes = remaining // 2 if orientation["domains"] else remaining
    focus_lines = (max_lines - len(lines) + 1) // 2 if orientation["domains"] else max_lines - len(lines)
    for bullet in _focus_bullets(orientation["compass"]):
        if focus_lines <= 0:
            break
        excerpt = _shorten_text(bullet, focus_bytes - 3)
        if not excerpt:
            continue
        line = "- " + excerpt
        cost = len(line.encode("utf-8")) + 1
        if cost <= focus_bytes and add(line):
            focus_bytes -= cost
            focus_lines -= 1
    for domain in orientation["domains"]:
        name = _safe_text(domain["domain"])
        if not name:
            continue
        label = f"{name}: {domain['active_memories']} active"
        before = len(lines)
        ids_line(label + ", recent: ", domain["recent"], ceiling=remaining)
        if len(lines) == before:
            add(label)
    return "".join(line + "\n" for line in lines)
