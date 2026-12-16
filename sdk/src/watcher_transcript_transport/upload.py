"""Effect-free JSONL upload planning for Watcher ingestion clients.

The functions in this module make deterministic transport decisions without
performing filesystem, persistence, HTTP, deadline, or logging work. Runtimes
provide those effects around this shared core so Watcher Live and remote
collectors follow the same cursor, chunking, and recovery rules.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator, Sequence
from contextvars import ContextVar, Token
from enum import Enum
from typing import Any, Protocol, TypeVar

__all__ = [
    "DEFAULT_UPLOAD_CHUNK_TARGET_BYTES",
    "PrefixHashes",
    "SharedPlanning",
    "UploadCursor",
    "UploadMode",
    "UploadReason",
    "choose_upload",
    "chunk_ends",
    "opening_end_candidates",
    "parse_jsonl_entries",
    "parse_jsonl_snapshot",
]

DEFAULT_UPLOAD_CHUNK_TARGET_BYTES = 8 * 1024 * 1024

JsonEntry = dict[str, Any]
# A TypeVar rather than PEP 695 syntax: the Remote Collector runs this module on Python 3.10.
_Entries = TypeVar("_Entries", bound=Sequence[Any])
BoundaryCheck = Callable[[int, int, bool], bool]


class UploadMode(Enum):
    """Network operation selected for the current transcript snapshot."""

    FULL = "full"
    APPEND = "append"
    SKIP = "skip"


class UploadReason(Enum):
    """Why a transcript snapshot selected its upload mode."""

    NO_CURSOR = "no_cursor"
    PREFIX_MISMATCH = "prefix_mismatch"
    UNCHANGED = "unchanged"
    REBASELINE_REQUIRED = "rebaseline_required"
    APPENDABLE = "appendable"


# The block ``SharedPlanning`` opened in this context, if any: a one-slot holder of its remembered result, an
# immutable ``(key, inputs, result)`` tuple or None (see ``shared_result``).
_shared_planning: ContextVar[list[tuple[tuple[object, ...], tuple[object, ...], Any] | None] | None] = ContextVar(
    "_shared_planning", default=None
)


class SharedPlanning:
    """A block in which planning may reuse its latest result for the same input, released at the end.

    One caller that plans the same snapshot several times in a row, such as a
    policy hook that plans its grading window and then catches up the upload,
    wraps that work in ``with SharedPlanning():``. A planner repeating a costly
    step on identical input (``shared_result``) then computes it once. Only one
    result is remembered, so the block pins at most one extra result, and the
    planners' answers are the same with or without it. Threads started with
    the block's context, such as ``asyncio.to_thread``, share it, and may run
    at once (a timed-out step's thread keeps going while the caller moves on);
    outside a block nothing is remembered.
    """

    __slots__ = ("_token",)
    _token: Token[list[tuple[tuple[object, ...], tuple[object, ...], Any] | None] | None]

    def __enter__(self) -> SharedPlanning:
        self._token = _shared_planning.set([None])
        return self

    def __exit__(self, *_: object) -> None:
        _shared_planning.reset(self._token)


_T = TypeVar("_T")


def shared_result(  # noqa: UP047 - the Remote Collector runs this module on Python 3.10
    kind: str, inputs: Sequence[object], compute: Callable[[], _T]
) -> _T:
    """``compute()``, reused when the enclosing ``SharedPlanning`` block's latest result was ``kind`` of these inputs.

    ``inputs`` are compared by identity, element by element, and the block
    keeps them alive alongside the result, so an equal key always means the
    very same objects. Callers must not mutate the inputs or the result.
    Threads sharing the block may race: each reads the remembered entry once
    and replaces it whole, so a hit always returns the result stored with its
    own key, and concurrent misses only repeat work.
    """
    slot = _shared_planning.get()
    if slot is None:
        return compute()
    key = (kind, *map(id, inputs))
    remembered = slot[0]
    if remembered is not None and remembered[0] == key:
        return remembered[2]
    result = compute()
    slot[0] = (key, tuple(inputs), result)
    return result


# These records stay dependency-free for hook startup and cannot use the
# repository's preferred Pydantic models; dataclasses are prohibited by style.
class TranscriptSnapshot:  # noqa: B903
    """Valid JSONL entries and the cumulative fingerprint after each entry."""

    __slots__ = ("entries", "prefix_hashes", "retained_entries", "resumable_hashes")

    entries: list[JsonEntry]
    prefix_hashes: list[str]

    def __init__(
        self,
        entries: list[JsonEntry],
        prefix_hashes: list[str],
        retained_entries: int = 0,
        *,
        resumable_hashes: list[str] | None = None,
    ) -> None:
        self.entries = entries
        self.prefix_hashes = prefix_hashes
        self.retained_entries = retained_entries
        self.resumable_hashes = resumable_hashes

    def matches_prefix(self, end: int, fingerprint: str) -> bool:
        """Match a receipt from either a complete read or a resumed file upload."""
        return matches_prefix(self.prefix_hashes, self.resumable_hashes, end, fingerprint)


def matches_prefix(prefixes: list[str], resumable: list[str] | None, end: int, fingerprint: str) -> bool:
    """Whether either supported fingerprint identifies the source through the exclusive record count."""
    return 0 < end <= len(prefixes) and (
        prefixes[end - 1] == fingerprint or (resumable is not None and resumable[end - 1] == fingerprint)
    )


class PrefixHashes(Protocol):
    """Prefix fingerprints indexed by entry: a snapshot's list, or a view that computes them on demand."""

    def __len__(self) -> int: ...

    def __getitem__(self, index: int, /) -> str: ...


class UploadCursor:  # noqa: B903
    """Runtime-independent cursor describing the transcript prefix on the server."""

    __slots__ = ("uploaded_entry_count", "uploaded_leaf_hash", "uploaded_prefix_hash")

    uploaded_entry_count: int
    uploaded_leaf_hash: str | None
    uploaded_prefix_hash: str | None

    def __init__(
        self,
        uploaded_entry_count: int,
        uploaded_leaf_hash: str | None,
        uploaded_prefix_hash: str | None,
    ) -> None:
        self.uploaded_entry_count = uploaded_entry_count
        self.uploaded_leaf_hash = uploaded_leaf_hash
        self.uploaded_prefix_hash = uploaded_prefix_hash


class UploadDecision:  # noqa: B903
    """Selected mode plus the caller-visible cursor action behind it."""

    __slots__ = ("mode", "reason", "should_clear_cursor")

    mode: UploadMode
    reason: UploadReason
    should_clear_cursor: bool

    def __init__(self, mode: UploadMode, reason: UploadReason, should_clear_cursor: bool) -> None:
        self.mode = mode
        self.reason = reason
        self.should_clear_cursor = should_clear_cursor


def next_prefix_digest(previous: bytes, encoded: bytes) -> bytes:
    """Extend an upload fingerprint by the raw bytes of one accepted, stripped JSONL record."""
    digest = hashlib.sha256(previous)
    digest.update(encoded)
    return digest.digest()


def _parse_jsonl(
    lines: Iterator[str], prefix_hashes: list[str] | None, resumable_hashes: list[str] | None
) -> list[JsonEntry]:
    """Parse valid JSONL lines, optionally fingerprinting accepted prefixes.

    Entries come back with very large tool outputs capped, as the server caps
    them (`watcher_transcript_transport.elision`), so no single entry is too
    large for a bounded upload; the fingerprints still cover the raw lines.
    """
    # Imported on first parse, not with this module: hooks import this module at
    # startup and are held to a module-count budget (`test_hook_import_budget`).
    from watcher_transcript_transport.elision import elide_entry

    entries: list[JsonEntry] = []
    digest = None
    previous = b""
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        entries.append(elide_entry(entry) if isinstance(entry, dict) else entry)
        if prefix_hashes is not None:
            if digest is None:
                digest = hashlib.sha256()
            encoded = line.encode("utf-8")
            digest.update(len(encoded).to_bytes(8, "big"))
            digest.update(encoded)
            prefix_hashes.append(digest.hexdigest())
            if resumable_hashes is not None:
                previous = next_prefix_digest(previous, encoded)
                resumable_hashes.append("r1:" + previous.hex())
    return entries


def parse_jsonl_entries(lines: Iterator[str]) -> list[JsonEntry]:
    """Parse valid JSONL entries without computing upload fingerprints."""
    return _parse_jsonl(lines, None, None)


def parse_jsonl_snapshot(lines: Iterator[str], *, resumable: bool = False) -> TranscriptSnapshot:
    """Parse valid JSONL lines and fingerprint the accepted raw prefixes.

    Blank and malformed lines are ignored exactly as Watcher Live historically
    ignored them. Each fingerprint commits to the stripped bytes and their
    lengths, preventing concatenation ambiguity while allowing a persisted
    cursor to detect same-length rewrites and changed prefixes.
    """
    prefix_hashes: list[str] = []
    resumable_hashes = [] if resumable else None
    entries = _parse_jsonl(lines, prefix_hashes, resumable_hashes)
    return TranscriptSnapshot(entries, prefix_hashes, resumable_hashes=resumable_hashes)


def choose_upload(  # noqa: UP047 - the Remote Collector runs this module on Python 3.10
    entries: _Entries,
    prefix_hashes: PrefixHashes,
    cursor: UploadCursor | None,
    rebaseline_check: Callable[[_Entries, int], bool] | None,
) -> UploadDecision:
    """Choose full, append, or skip from one transcript snapshot and cursor.

    A missing or incomplete cursor selects a safe full upload. A cursor whose
    stored prefix no longer matches also requests that the runtime clear its
    persisted cursor before uploading in full. Only a matching, shorter prefix
    may append, and the platform-specific parser guard gets the final say.
    """
    if cursor is None or not cursor.uploaded_leaf_hash or cursor.uploaded_entry_count <= 0:
        return UploadDecision(UploadMode.FULL, UploadReason.NO_CURSOR, False)

    uploaded_count = cursor.uploaded_entry_count
    prefix_is_invalid = (
        cursor.uploaded_prefix_hash is None
        or uploaded_count > len(entries)
        or uploaded_count > len(prefix_hashes)
        or prefix_hashes[uploaded_count - 1] != cursor.uploaded_prefix_hash
    )
    if prefix_is_invalid:
        return UploadDecision(UploadMode.FULL, UploadReason.PREFIX_MISMATCH, True)
    if uploaded_count == len(entries):
        return UploadDecision(UploadMode.SKIP, UploadReason.UNCHANGED, False)
    if rebaseline_check is not None and rebaseline_check(entries, uploaded_count):
        return UploadDecision(UploadMode.FULL, UploadReason.REBASELINE_REQUIRED, False)
    return UploadDecision(UploadMode.APPEND, UploadReason.APPENDABLE, False)


def chunk_ends(
    entries: list[JsonEntry],
    start: int,
    boundary_check: BoundaryCheck | None,
    mode: UploadMode,
    target_bytes: int = DEFAULT_UPLOAD_CHUNK_TARGET_BYTES,
) -> list[int]:
    """Return exclusive safe chunk ends covering ``entries[start:]``.

    JSON size only proposes each boundary: every interior end becomes the
    cursor for a later append, so the optional platform guard may move it
    forward until both the remaining suffix and, for append chunks, the chunk
    itself parse independently. Correctness wins over the target size when no
    earlier safe boundary exists. A single oversized entry is likewise kept
    intact rather than making progress impossible.
    """
    ends: list[int] = []
    total = len(entries)
    sizes = [len(json.dumps(entry, separators=(",", ":"))) for entry in entries[start:]]
    chunk_start = start
    while chunk_start < total:
        size = 0
        end = chunk_start
        while end < total:
            entry_size = sizes[end - start]
            if size and size + entry_size > target_bytes:
                break
            size += entry_size
            end += 1
        if boundary_check is not None:
            chunk_is_append = mode == UploadMode.APPEND or bool(ends)
            while end < total and boundary_check(chunk_start, end, chunk_is_append):
                end += 1
        ends.append(end)
        chunk_start = end
    if not ends:
        ends.append(total)
    return ends


def opening_end_candidates(
    entries: list[JsonEntry],
    first_end: int,
    boundary_check: BoundaryCheck | None,
    acknowledged_entry_count: int | None,
) -> list[int]:
    """Return progressively larger full-ingest ends for an overtaken opening chunk.

    When a size-bounded opening chunk is already an interior snapshot of the
    server chain, it cannot become an append anchor. The next attempts jump one
    entry beyond the last acknowledged count when that helps, then restore the
    historical whole-file upload contract.
    """
    total = len(entries)
    candidates = [first_end]
    if first_end >= total:
        return candidates
    if acknowledged_entry_count is not None and acknowledged_entry_count > first_end:
        informed = min(acknowledged_entry_count + 1, total)
        if boundary_check is not None:
            while informed < total and boundary_check(0, informed, False):
                informed += 1
        if informed < total:
            candidates.append(informed)
    candidates.append(total)
    return candidates
