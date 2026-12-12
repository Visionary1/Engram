from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, TypedDict

Mode = Literal["ro", "capture", "rw"]
MemoryKind = Literal["entity", "preference", "decision", "thread", "reference", "lens", "workflow"]
CaptureKind = Literal["fact", "decision", "preference", "thought", "thread", "workflow"]
Stakes = Literal["normal", "high"]
OriginTier = Literal["direct", "radar"]

VALID_MODES: frozenset[str] = frozenset({"ro", "capture", "rw"})
VALID_MEMORY_KINDS: frozenset[str] = frozenset(
    {"entity", "preference", "decision", "thread", "reference", "workflow"}
)
VALID_CAPTURE_KINDS: frozenset[str] = frozenset(
    {"fact", "decision", "preference", "thought", "thread", "workflow"}
)
VALID_STAKES: frozenset[str] = frozenset({"normal", "high"})
REVIEW_REQUIRED_KINDS: frozenset[str] = frozenset({"thread", "decision"})


@dataclass(frozen=True)
class ModeSpec:
    mode: Mode
    tools: tuple[str, ...]
    allow_capture: bool
    allow_decision_capture: bool
    allow_high_stakes: bool
    origin_tier: OriginTier

    @property
    def capture_kinds(self) -> list[str]:
        if not self.allow_capture:
            return []
        return sorted(VALID_CAPTURE_KINDS if self.allow_decision_capture else VALID_CAPTURE_KINDS - {"decision"})


MODE_CAPABILITIES: dict[Mode, ModeSpec] = {
    "ro": ModeSpec(
        mode="ro",
        tools=("mem_context",),
        allow_capture=False,
        allow_decision_capture=False,
        allow_high_stakes=False,
        origin_tier="radar",
    ),
    "capture": ModeSpec(
        mode="capture",
        tools=("mem_context", "mem_capture"),
        allow_capture=True,
        allow_decision_capture=False,
        allow_high_stakes=False,
        origin_tier="radar",
    ),
    "rw": ModeSpec(
        mode="rw",
        tools=("mem_context", "mem_capture"),
        allow_capture=True,
        allow_decision_capture=True,
        allow_high_stakes=True,
        origin_tier="direct",
    ),
}


@dataclass(frozen=True)
class EmbedConfig:
    model: str = "gemini-embedding-2"
    dim: int = 768
    api_key_file: str | None = None
    enabled: bool = True
    timeout_sec: float = 15.0


@dataclass(frozen=True)
class DocRecord:
    id: str
    rel_path: str
    scope: Literal["memory", "lens", "dormant"]
    domain: str
    kind: str
    title: str
    summary: str
    updated: str
    review_by: str | None
    status: Literal["active", "dormant"]
    superseded_by: str | None
    source_ref: str | None
    active_body: str
    history_body: str
    links: tuple[str, ...]
    content_hash: str
    mtime_ns: int
    aliases: tuple[str, ...] = ()
    no_embed: bool = False
    source_chat: str | None = None
    source_trace_ids: tuple[str, ...] = ()
    occurred_on: str | None = None


@dataclass(frozen=True)
class TraceRecord:
    trace_id: str
    rel_path: str
    created_at: str
    actor: str
    origin_tier: OriginTier | Literal["unknown"]
    kind: CaptureKind
    domain: str | None
    stakes: Stakes | Literal["unknown"]
    review_by: str | None
    entities: tuple[str, ...]
    text: str
    content_hash: str
    mtime_ns: int
    source_chat: str | None = None


@dataclass(frozen=True)
class RecallHit:
    id: str
    source_type: Literal["memory", "trace"]
    title: str
    summary: str
    domain: str
    kind: str
    status: str
    updated: str
    review_by: str | None
    score: float
    signals: dict[str, float]
    snippet: str
    linked_ids: tuple[str, ...] = field(default_factory=tuple)
    via_graph: bool = False
    source_chat: str | None = None
    occurred_on: str | None = None
    superseded_by: str | None = None
    actor: str | None = None
    origin_tier: OriginTier | Literal["unknown"] | None = None
    stakes: Stakes | Literal["unknown"] | None = None


class SyncResult(TypedDict):
    total_memories: int
    fresh_traces: int
    embedded_now: int
    embed_model: str | None
    embed_error: str | None
    scan_errors: list[dict[str, str]]


@dataclass(frozen=True)
class RecallResult:
    query: str
    search_mode: Literal["hybrid", "lexical", "lexical_fallback"]
    embed_model: str | None
    embed_error: str | None
    total_memories: int
    fresh_traces: int
    hits: tuple[RecallHit, ...]
    scan_errors: tuple[ScanError, ...] = ()
    inline_bodies: tuple[str, ...] = ()
    inline_search_terms: tuple[str, ...] = ()


@dataclass(frozen=True)
class LintIssue:
    severity: Literal["error", "warning"]
    code: str
    path: str
    message: str


@dataclass(frozen=True)
class ScanError:
    path: str
    detail: str
    code: str = "INSPECTION_BLOCKED"
