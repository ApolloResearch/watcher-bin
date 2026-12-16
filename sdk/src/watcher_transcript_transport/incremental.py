"""Plan bounded, independently parseable uploads from a local acknowledgement log."""

from __future__ import annotations

import hashlib
import json
import time
from collections import deque
from collections.abc import Iterator, Sequence
from functools import cached_property
from typing import Any, Literal, TypedDict

from watcher_transcript_transport.claude import (
    SplitOrderCheck,
    TailTrimScan,
    _branch_indices_from_walk,
    _live_chain_walk,
    _unfinished_compaction,
    is_file_prefix,
    release_parse_caches,
    trim_incomplete_tail,
)
from watcher_transcript_transport.claude_splits import ClaudeSplitIndex, TailCompleteness
from watcher_transcript_transport.codex import scan_codex_call_cycles
from watcher_transcript_transport.codex_splits import CodexScanIndex
from watcher_transcript_transport.copilot import CopilotSplitIndex
from watcher_transcript_transport.elision import elide_entry
from watcher_transcript_transport.upload import matches_prefix, next_prefix_digest

MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_CHUNK_ENTRIES = 512
# How long after a compaction finishes an upload keeps receipts the file's next turn will make clean again.
COMPACTION_WAIT_SECONDS = 300.0


class UploadTooLarge(ValueError):
    """The smallest independently parseable request exceeds the wire limit."""


class StaleUploadCheckpoint(Exception):
    """The capture no longer fits the receipt log. Retry with current receipts and a fresh file capture."""


def encode(body: dict[str, Any]) -> bytes:
    """Serialize the exact bytes whose length the planner enforces."""
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()


def fold_context(entries: list[dict[str, Any]]) -> dict[str, str]:
    """Fold nonempty Codex context fields independently, matching its parser."""
    context = {}
    for entry in entries:
        if entry.get("type") == "turn_context" and isinstance(entry.get("payload"), dict):
            for key in ("model", "user_instructions", "developer_instructions"):
                value = entry["payload"].get(key)
                if isinstance(value, str) and value:
                    context[key] = value
    return context


def _claude_acknowledgement_is_safe(
    entries: list[dict[str, Any]], end: int, index: ClaudeSplitIndex | None = None
) -> bool:
    # A saved receipt may include closing assistant text the caller marked final,
    # but cannot cut an open tool cycle when more source entries arrive.
    if index is not None and index.entries is entries and len(entries) == index.count and type(end) is int:
        # The planner asks this of a cut before sending it (see next_chunk), and the next
        # load asks it again of the same snapshot; each exact answer is kept on the index.
        known = index.receipts.get(end)
        if known is None:
            known = index.receipts[end] = _claude_receipt_check(entries, end, index)
        return known
    return _claude_receipt_check(entries, end, index)


def _claude_receipt_check(entries: list[dict[str, Any]], end: int, index: ClaudeSplitIndex | None) -> bool:
    """``_claude_acknowledgement_is_safe`` without its per-snapshot memo."""
    if index is not None and index.covers(entries) and type(end) is int and 0 <= end <= len(entries):
        # Same answer as below: the index's checks cannot raise, so their order does not matter.
        return end == len(entries) or (
            index.acknowledgement_complete(end) and (index.proves(end) or index.whole_split(end))
        )
    whole_split = (
        index.whole_split
        if index is not None and index.entries is entries and len(entries) == index.count
        else SplitOrderCheck(entries)
    )
    return end == len(entries) or (
        whole_split(end) and len(trim_incomplete_tail(entries[:end], allow_trailing_assistant_text=True)) == end
    )


def matching_acknowledgements(
    entries: list[dict[str, Any]],
    prefixes: list[str],
    acknowledgements: list[dict[str, Any]],
    format: str,
    index: ClaudeSplitIndex | CodexScanIndex | CopilotSplitIndex | None = None,
    *,
    resumable_hashes: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Keep matching source prefixes whose resumed parse preserves the history.

    ``index``, built for ``entries``, only makes the safety checks cheaper.
    """
    valid = [
        ack
        for ack in acknowledgements
        if ack.get("branch_end") is None and matches_prefix(prefixes, resumable_hashes, ack["end"], ack["prefix"])
    ]
    if format == "claude-code-jsonl":
        claude_index = index if isinstance(index, ClaudeSplitIndex) else None
        while valid and not _claude_acknowledgement_is_safe(entries, valid[-1]["end"], claude_index):
            valid.pop()
    elif format == "copilot-events-jsonl":
        copilot_index = (
            index if isinstance(index, CopilotSplitIndex) and index.covers(entries) else CopilotSplitIndex(entries)
        )
        while valid and not copilot_index.is_safe(valid[-1]["end"]):
            valid.pop()
    else:
        codex_index = index if isinstance(index, CodexScanIndex) and index.covers(entries) else None
        if codex_index is not None:
            safe_ends = codex_index.safe_ends
        else:
            safe_ends = set(scan_codex_call_cycles(entries, allow_trailing_assistant_output=False).boundaries)
            safe_ends.add(scan_codex_call_cycles(entries, allow_trailing_assistant_output=True).complete_until)
            safe_ends.add(len(entries))
        while valid and valid[-1]["end"] not in safe_ends:
            end = valid[-1]["end"]
            # Bookkeeping after an acknowledged closing message does not alter it.
            next_response = next(
                (i for i in range(end, len(entries)) if entries[i].get("type") in ("response_item", "compacted")),
                len(entries),
            )
            if next_response in safe_ends and (
                (
                    codex_index.prefix_complete_until(end)
                    if codex_index is not None and type(end) is int and 0 <= end <= len(entries)
                    else scan_codex_call_cycles(entries[:end], allow_trailing_assistant_output=True).complete_until
                )
                == end
            ):
                break
            valid.pop()
    return valid


class Chunk:  # noqa: B903
    """A request and the exclusive local entry offset it acknowledges.

    ``anchor`` and ``fork`` are the request's ``append_after`` and ``fork`` fields.
    A branched plan keeps its local ``branch_index`` for checking earlier refusals.
    """

    __slots__ = ("body", "end", "start", "anchor", "fork", "branch_end", "branch_prefix", "branch_index")

    def __init__(self, body: bytes, start: int, end: int, anchor: dict[str, Any] | None, fork: bool) -> None:
        self.body = body
        self.start = start
        self.end = end
        self.anchor = anchor
        self.fork = fork
        self.branch_end: int | None = None
        self.branch_prefix: str | None = None
        self.branch_index: int | None = None


def next_chunk(
    template: dict[str, Any],
    entries: list[dict[str, Any]],
    start: int,
    anchor: dict[str, Any] | None,
    fork: bool,
    index: ClaudeSplitIndex | CodexScanIndex | CopilotSplitIndex | None = None,
) -> Chunk:
    """Choose an independently parseable native transcript interval.

    Codex compactions start unanchored windows. Context comes from local source,
    including the first session metadata that identifies inherited child work.
    Claude cuts preserve both tree order and complete tool-use/result cycles.
    Callers trim live snapshots before planning; the final boundary preserves
    any open calls deliberately retained for an exited process. A boundary may
    exceed the entry-count target, but never the byte limit for Claude or Codex.
    Copilot instead treats 8 MiB as a target: its first indivisible interval may
    exceed it so a large tool result and all events it depends on stay intact.

    ``index``, built for this exact ``entries`` list, makes the checks cheap: a
    `ClaudeSplitIndex` also lets the tool-cycle check run before a target is
    encoded, a `CodexScanIndex` replaces the window scans and the fold of
    everything before ``start``, and a `CopilotSplitIndex` indexes cut safety. Any exception raised
    stays the same, and so does the chunk returned, with two exceptions. On a file whose walk holds
    prompts back, a `ClaudeSplitIndex` makes the planner cut at the largest target it proves, where one
    fits, rather than at the largest safe one. And on a file whose walk holds prompts back or whose
    compaction summaries were moved back into place, a chunk not at the start of the file ends only
    where its receipt will be kept (see `_claude_acknowledgement_is_safe`). Resumable uploads go
    through `UploadPlan`, which always supplies the matching index.
    """
    if start >= len(entries):
        raise ValueError("No entries remain")
    if template["format"] == "copilot-events-jsonl":
        copilot_index = (
            index if isinstance(index, CopilotSplitIndex) and index.covers(entries) else CopilotSplitIndex(entries)
        )
        return _next_copilot_chunk(template, entries, start, anchor, fork, copilot_index)
    codex = template["format"] == "codex-jsonl"
    codex_index = index if codex and isinstance(index, CodexScanIndex) and index.covers(entries) else None
    stop = len(entries)
    starts_window = False
    if codex and codex_index is not None:
        stop = codex_index.next_reset_after(start)
        starts_window = codex_index.is_reset(start)
        if starts_window:
            anchor = None
        candidates = codex_index.candidates(start, stop, min(start + MAX_CHUNK_ENTRIES, stop))
    elif codex:
        resets = [
            i
            for i, e in enumerate(entries)
            if e.get("type") == "compacted"
            and isinstance(e.get("payload"), dict)
            and (e["payload"].get("replacement_history") is not None or e["payload"].get("message"))
        ]
        stop = next((i for i in resets if i > start), len(entries))
        starts_window = start in resets
        if starts_window:
            anchor = None
        scan = scan_codex_call_cycles(entries[start:stop], allow_trailing_assistant_output=True)
        safe_ends = set(scan_codex_call_cycles(entries[start:stop], allow_trailing_assistant_output=False).boundaries)
        safe_ends.add(scan.complete_until)
        if stop == len(entries):
            safe_ends.add(stop - start)
        candidates = [start + i for i in sorted(safe_ends) if i > 0]
    else:
        candidates = range(start + 1, len(entries) + 1)

    def body(end: int) -> bytes:
        selected = entries[start:end]
        if codex and start:
            if codex_index is not None:
                meta, context = codex_index.session_meta_before(start), codex_index.context_before(start)
            else:
                meta = next((e for e in entries[:start] if e.get("type") == "session_meta"), None)
                context = fold_context(entries[:start])
            seeds = [meta] if meta is not None else []
            if starts_window and meta is not None:
                boundary = meta.get("payload", {}).get("subagent_history_start_ordinal")
                if isinstance(boundary, int):
                    # Replacement history carries native IDs, but loses ordinals.
                    # Parse its inherited prefix first so those IDs keep their
                    # provenance when the compaction replaces the messages.
                    seeds.extend(
                        e
                        for e in entries[:start]
                        if e is not meta and isinstance(e.get("ordinal"), int) and e["ordinal"] < boundary
                    )
            if context:
                seeds.append(
                    {
                        "type": "turn_context",
                        "timestamp": entries[start].get("timestamp", template["timestamp"]),
                        "payload": context,
                    }
                )
            selected = [*seeds, *selected]
        return encode(
            {
                "source": "watcher",
                "trajectories": [{**template, "entries": selected, "append_after": anchor, "fork": fork}],
            }
        )

    tail = proof = None
    if isinstance(index, ClaudeSplitIndex) and not codex and index.covers(entries):
        tail, proof = TailCompleteness(entries, start, allow_trailing_assistant_text=False), index
    # When the walk holds prompts back, or the file's compaction summaries were moved back into place, a
    # cut that splits the rest of the file cleanly may still not split the whole file cleanly (a prefix
    # that stops before the later work is not repaired, or not held back), and its receipt would then be
    # refused (see _claude_acknowledgement_is_safe), sending the same chunk again forever. Such a file only
    # cuts where its receipt will be kept. From the start of the file the two checks agree.
    # One check for the rest of the file, which parses it once for every cut tried, or not at all when the
    # index already knows its order; with an index it shares the order after each cut with the receipt
    # check, or takes it from the whole order. The index also refutes cuts the whole order shows cannot split.
    remaining_split = (
        SplitOrderCheck(entries[start:])
        if proof is None
        else SplitOrderCheck(entries[start:], proof.window_order(start), suffixes=proof.suffix_orders, offset=start)
    )
    refutes = None if proof is None else proof.window_refutation(start)
    receipt_index = index if isinstance(index, ClaudeSplitIndex) and index.entries is entries else None
    needs_receipt = (
        receipt_index is not None and (receipt_index.holds_prompts or receipt_index.moves_summaries) and start > 0
    )

    def safe(end: int) -> bool:
        if tail is not None and proof is not None and refutes is not None and end != len(entries):
            # Same answer as below: neither check can raise on an indexed snapshot.
            return (
                tail.complete(end)
                and (proof.proves_window(start, end) or (not refutes(end) and remaining_split(end - start)))
                and (not needs_receipt or _claude_acknowledgement_is_safe(entries, end, proof))
            )
        return (
            codex
            or end == len(entries)
            or (
                remaining_split(end - start)
                and len(trim_incomplete_tail(entries[start:end], allow_trailing_assistant_text=False)) == end - start
                and (not needs_receipt or _claude_acknowledgement_is_safe(entries, end, receipt_index))
            )
        )

    preferred = min(start + MAX_CHUNK_ENTRIES, stop)
    # Try the largest target boundary first. Linear histories normally need one
    # parse, rather than reparsing every possible boundary in the transcript.
    targets = [i for i in candidates if i <= preferred]
    targets.reverse()
    # With an index, a target that ends inside a tool cycle is skipped before
    # it is encoded. That returns the same target, because on an indexed
    # snapshot only encoding can raise (a lone surrogate, extreme nesting), and
    # encoding fails for every target at or past the first bad entry: the
    # plain loop raises exactly when encoding its first target raises. When
    # that first target was skipped, it is encoded anyway wherever the plain
    # loop would have met it first: on an exception, before falling through to
    # the larger targets, or when an entry between the chosen end and it fails
    # a cheap per-entry probe. Every encode stays at this function's call depth.
    skipped = None
    if tail is not None and targets and targets[0] != len(entries) and not tail.complete(targets[0]):
        skipped = targets[0]
    if tail is not None and proof is not None and proof.holds_prompts:
        # On a file whose walk holds prompts back, an unproven cut costs exact parses of nearly the
        # whole file: the rest after it, and everything before it for its receipt. A process with a
        # short budget (background recovery, the Remote Collector) that meets one on every resume can
        # then never send a chunk. A proven cut needs only a parse of its window, because the whole
        # file's order gives the order after it (`ClaudeSplitIndex.window_order`) and proves its receipt.
        # So such a file cuts at the largest proven target that fits, even where a larger unproven one
        # is also safe: the cut is as safe, though the chunk can be shorter, and ``safe`` still decides.
        # When encoding fails here, or an entry up to the first target fails the per-entry probe, the
        # usual loop below chooses instead, and so meets any encoding failure exactly where it did.
        try:
            for end in targets:
                if end != len(entries) and not (proof.proves(end) and tail.complete(end)):
                    continue
                encoded = body(end)
                if len(encoded) <= MAX_BODY_BYTES and safe(end):
                    if _entries_encode(entries[end : targets[0]]):
                        return Chunk(encoded, start, end, anchor, fork)
                    break
        except Exception:  # noqa: BLE001, S110 - the usual loop raises the same failure where it always did
            pass
    found = None
    try:
        for end in targets:
            if tail is not None and end != len(entries) and not tail.complete(end):
                continue
            encoded = body(end)
            if len(encoded) <= MAX_BODY_BYTES and safe(end):
                found = Chunk(encoded, start, end, anchor, fork)
                break
    except Exception:
        if skipped is not None:
            body(skipped)
        raise
    if skipped is not None and (found is None or not _entries_encode(entries[found.end : skipped])):
        body(skipped)
    if found is not None:
        return found
    for end in candidates:
        if end <= preferred:
            continue
        encoded = body(end)
        if len(encoded) > MAX_BODY_BYTES:
            break
        if safe(end):
            return Chunk(encoded, start, end, anchor, fork)
    raise UploadTooLarge("No independently parseable interval fits in an 8 MiB request")


def _next_copilot_chunk(
    template: dict[str, Any],
    entries: list[dict[str, Any]],
    start: int,
    anchor: dict[str, Any] | None,
    fork: bool,
    index: CopilotSplitIndex,
) -> Chunk:
    """Keep the first indivisible Copilot interval whole, even above 8 MiB.

    Only cut where the remaining events can be parsed as an append, including
    dependencies that close or reuse earlier calls. A resumed chunk carries the
    original session.start and referenced skill invocations as context seeds,
    which do not count toward the acknowledged source offset. Tool outputs are
    capped on the wire, while offsets and hashes still identify the raw source.
    Callers may retain an incomplete final interval after its process exits;
    a later extension revalidates that acknowledgement.

    First find the byte/count target without repeatedly encoding growing bodies.
    Prefer the last indexed safe cut before it, otherwise extend to the first
    safe cut. Once the starting cut is globally safe, it stays safe for every
    shorter suffix, so selecting an endpoint requires no prefix rescans.
    This preserves progress without growing an opening request to the whole file
    merely because the server has already stored later messages.
    """
    if start and not index.is_safe(start):
        raise ValueError("Copilot append depends on events before its cursor")
    seeded = index.seed_entries(start, start)
    envelope: dict[str, Any] = {
        "source": "watcher",
        "trajectories": [{**template, "entries": seeded, "append_after": anchor, "fork": fork}],
    }
    size = len(encode(envelope))
    preferred = start
    skill_sources: set[int] = set()
    for end in range(start + 1, min(start + MAX_CHUNK_ENTRIES, len(entries)) + 1):
        source = index.skill_sources.get(end - 1)
        needs_skill = source is not None and source < start and source not in skill_sources
        preceding = len(seeded) + len(skill_sources) + end - start - 1
        entry_size = len(encode(elide_entry(entries[end - 1]))) + int(preceding > 0 or needs_skill)
        if needs_skill:
            assert source is not None
            entry_size += len(encode(entries[source])) + int(preceding > 0)
        if preferred > start and size + entry_size > MAX_BODY_BYTES:
            break
        size += entry_size
        if needs_skill:
            assert source is not None
            skill_sources.add(source)
        preferred = end

    for end in range(preferred, start, -1):
        if index.is_safe(end):
            break
    else:
        end = preferred + 1
        while end < len(entries) and not index.is_safe(end):
            end += 1
    envelope["trajectories"][0]["entries"] = [
        elide_entry(entry) for entry in [*index.seed_entries(start, end), *entries[start:end]]
    ]
    return Chunk(encode(envelope), start, end, anchor, fork)


def _entries_encode(entries: list[dict[str, Any]]) -> bool:
    """Whether each entry encodes on its own, nested as deep as a request body nests it.

    A cheap probe of a few entries instead of a whole chunk. A failure only
    sends the caller to encode the full target, whose outcome decides.
    """
    try:
        for entry in entries:
            encode({"source": "watcher", "trajectories": [{"entries": [entry]}]})
    except Exception:  # noqa: BLE001
        return False
    return True


class ClaudeBranchTip(TypedDict):
    """One fully uploaded branch in planner order, with the active branch last."""

    count: int
    digest: str
    anchor: dict[str, str]


class ClaudeBranchHashes:
    """Fingerprint canonical branch records for upload and grading receipts.

    Full reads can match the original streaming SHA-256 receipts. A resumed
    read extends the chained digest at its tip using only the appended records.
    Each representation is built only when a receipt actually needs it.
    """

    def __init__(self, entries: list[dict[str, Any]], seed: str = "") -> None:
        self.entries = entries
        self.seed = seed

    @cached_property
    def legacy(self) -> list[str]:
        digest = hashlib.sha256()
        hashes = []
        for entry in self.entries:
            digest.update(encode(entry))
            digest.update(b"\n")
            hashes.append(digest.hexdigest())
        return hashes

    def _digests(self) -> Iterator[str]:
        previous = bytes.fromhex(self.seed.removeprefix("r1:"))
        for entry in self.entries:
            previous = next_prefix_digest(previous, encode(entry))
            yield "r1:" + previous.hex()

    @cached_property
    def resumable(self) -> list[str]:
        return list(self._digests())

    def end_digest(self) -> str:
        """Keep only the tip when a full read matched exclusively old-style receipts."""
        if "resumable" in self.__dict__:
            return self.resumable[-1]
        return deque(self._digests(), maxlen=1)[0]

    def matches(self, end: int, prefix: str | None) -> bool:
        if prefix is None or not 0 < end <= len(self.entries):
            return False
        if prefix.startswith("r1:"):
            return self.resumable[end - 1] == prefix
        return not self.seed and self.legacy[end - 1] == prefix


class _ClaudeBranch:
    """One branch's records in this capture and their positions in the raw file."""

    def __init__(self, entries: list[dict[str, Any]], positions: list[int], tip: ClaudeBranchTip | None):
        self.positions = positions
        self.entries = [entries[i] for i in positions]
        self.tip = tip
        self.offset = tip["count"] if tip else 0
        self.hashes = ClaudeBranchHashes(self.entries, tip["digest"] if tip else "")
        self._tool_scan = TailTrimScan(allow_trailing_assistant_text=True)
        self._settled = bytearray([True])

    @cached_property
    def index(self) -> ClaudeSplitIndex:
        return ClaudeSplitIndex.build(self.entries)

    def tools_are_settled(self, end: int) -> bool:
        """Whether all tool calls in the first ``end`` raw branch records have closed.

        A single open call can invalidate many receipts on an abandoned branch.
        Remember each prefix as we scan so checking older receipts is constant time.
        """
        for position in range(len(self._settled) - 1, end):
            self._tool_scan.feed(self.entries[position])
            self._settled.append(not self._tool_scan.open_calls)
        return bool(self._settled[end])

    def _can_append_after(self, end: int) -> bool:
        """Check whether a matching receipt at this raw record count can anchor the next upload."""
        return end == len(self.entries) or (
            self.tools_are_settled(end) and (self.index.proves(end) or self.index.whole_split(end))
        )

    def acknowledged(self, ordered: list[dict[str, Any]]) -> tuple[int, dict[str, Any] | None]:
        """Furthest safe cut in this capture and the endpoint to which its next chunk appends."""
        for ack in ordered:
            end = ack.get("branch_end")
            if end is None:
                end = ack["end"]
                matches = self.tip is None and is_file_prefix(self.positions, end)
            else:
                end -= self.offset
                matches = self.hashes.matches(end, ack.get("branch_prefix"))
            if matches and self._can_append_after(end):
                return end, ack["anchor"]
        return 0, self.tip["anchor"] if self.tip else None


class UploadPlan:
    """Schedule each raw Claude branch against durable, content-verified anchors.

    Checkpoints fingerprint a branch prefix rather than a contiguous file span.
    Appending a rewind therefore keeps the old branch's acknowledgements and
    can reuse the shared prefix while uploading the new branch independently.
    Ordinary non-fork histories continue through the existing linear planner.

    For a verified file suffix, pass the receipt immediately before its first
    record. Linear plans can also take already-acknowledged parser seeds, such
    as Codex session metadata. Receipt positions count only source records.
    For a branched Claude suffix, pass the previous plan's
    ``completed_branch_tips()``, including the active tip last. Verify that
    UUID-bearing records extend that tip. Records without a UUID belong to
    every branch.
    """

    def __init__(
        self,
        template: dict[str, Any],
        entries: list[dict[str, Any]],
        prefixes: list[str],
        *,
        resumable_hashes: list[str] | None = None,
        base_receipt: dict[str, Any] | None = None,
        branch_tips: list[ClaudeBranchTip] | None = None,
        parser_seeds: Sequence[dict[str, Any]] = (),
    ) -> None:
        self.template = template
        self.entries = [*parser_seeds, *entries] if parser_seeds else entries
        self.prefixes = prefixes
        self.resumable_hashes = resumable_hashes
        self._base_receipt = base_receipt
        self.offset: int = base_receipt["end"] if base_receipt is not None else 0
        self._parser_offset = self.offset - len(parser_seeds)
        claude = template["format"] == "claude-code-jsonl"
        walk = _live_chain_walk(entries) if claude and not branch_tips else None
        if branch_tips:
            # The caller proved all UUID-bearing records descend from the active tip. The full
            # reader visits its attachments too, and assigns records without a UUID to every branch.
            shared = [i for i, entry in enumerate(entries) if not entry.get("uuid")]
            self.positions = [shared] * (len(branch_tips) - 1) + [list(range(len(entries)))]
        else:
            self.positions = _branch_indices_from_walk(entries, walk) if claude else []
        self.is_branched = len(self.positions) > 1
        self.last_anchor: dict[str, Any] | None = None
        # Boundary indexes are built on first use: a linear Claude file reuses
        # the walk above, a branched one gets an index per branch list, and a
        # Codex rollout or Copilot conversation gets one scan index.
        self._linear_index_due = (claude and not self.is_branched) or template["format"] in (
            "codex-jsonl",
            "copilot-events-jsonl",
        )
        self._linear_walk = walk if claude and self._linear_index_due else None
        self._linear_index: ClaudeSplitIndex | CodexScanIndex | CopilotSplitIndex | None = None
        branches = self.positions if self.is_branched else []
        self._branches = [
            _ClaudeBranch(entries, pos, branch_tips[i] if branch_tips else None) for i, pos in enumerate(branches)
        ]
        self._completed_anchors: list[dict[str, Any] | None] = []

    @property
    def end(self) -> int:
        """Exclusive source record count at the end of this plan."""
        return self._parser_offset + len(self.entries)

    def prefix_at(self, end: int) -> str:
        """Fingerprint for the absolute record count written into a receipt."""
        hashes = self.resumable_hashes if self.resumable_hashes is not None else self.prefixes
        return hashes[end - self.offset - 1]

    def matches_prefix(self, end: int, fingerprint: str) -> bool:
        """Check either receipt format against source records in this plan at an absolute record count."""
        return matches_prefix(self.prefixes, self.resumable_hashes, end - self.offset, fingerprint)

    def _matches_branch_receipt(self, ack: dict[str, Any]) -> bool:
        end = ack.get("branch_end")
        if end is None:
            return self.matches_prefix(ack["end"], ack["prefix"])
        return any(b.hashes.matches(end - b.offset, ack.get("branch_prefix")) for b in self._branches)

    def _after_checkpoint(self, acknowledgements: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Return the receipts for these records, or stop if another writer removed the base."""
        if self._base_receipt is None:
            return acknowledgements
        try:
            start = acknowledgements.index(self._base_receipt) + 1
        except ValueError as error:
            raise StaleUploadCheckpoint from error
        return acknowledgements[start:]

    def valid_acknowledgements(self, acknowledgements: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Keep matching receipts. A suffix must preserve the entire log or raise StaleUploadCheckpoint."""
        if self._base_receipt is not None:
            for ack in self._after_checkpoint(acknowledgements):
                if not self.matches_prefix(ack["end"], ack["prefix"]) or (
                    self.is_branched and not self._matches_branch_receipt(ack)
                ):
                    raise StaleUploadCheckpoint
            return acknowledgements
        if self.is_branched:
            return [ack for ack in acknowledgements if self._matches_branch_receipt(ack)]
        return matching_acknowledgements(
            self.entries,
            self.prefixes,
            acknowledgements,
            self.template["format"],
            self._index(),
            resumable_hashes=self.resumable_hashes,
        )

    def waits_for_compaction(self, acknowledgements: list[dict[str, Any]], valid: list[dict[str, Any]]) -> bool:
        """Whether to keep every receipt and send nothing until the file grows past a compaction being written.

        ``valid`` is what ``valid_acknowledgements`` kept. Waiting applies to a
        linear Claude Code file whose receipts all still match it, when the file
        ends inside a compaction finished less than ``COMPACTION_WAIT_SECONDS``
        ago (``_unfinished_compaction``) and a receipt from before its summary no
        longer splits it cleanly: dropping it would resend everything back to the
        previous compaction, although it splits the file cleanly again once the
        next turn arrives, seconds later. A receipt dropped only from inside the
        compaction, such as one ending at its replayed call, is dropped as usual.
        A file still ending there after that long, such as a session that
        stopped mid-compaction or receipts that no longer split it for another
        reason, drops them as before, so it is still stored whole; so does a
        summary stamped later than this machine's clock.
        """
        return (
            len(valid) < len(acknowledgements)
            and self.template["format"] == "claude-code-jsonl"
            and not self.is_branched
            and all(
                ack.get("branch_end") is None and self.matches_prefix(ack["end"], ack["prefix"])
                for ack in acknowledgements
            )
            and (compaction := _unfinished_compaction(self.entries)) is not None
            and 0 <= time.time() - compaction[1] < COMPACTION_WAIT_SECONDS
            and any(ack["end"] <= compaction[0] for ack in acknowledgements[len(valid) :])
        )

    def next_chunk(self, acknowledgements: list[dict[str, Any]], fork: bool) -> Chunk | None:
        """Choose the next bounded request, or None after every branch is acknowledged."""
        if not self.is_branched:
            start = acknowledgements[-1]["end"] if acknowledgements else self.offset
            self.last_anchor = acknowledgements[-1]["anchor"] if acknowledgements else None
            if start == self.end:
                return None
            chunk = next_chunk(
                self.template, self.entries, start - self._parser_offset, self.last_anchor, fork, self._index()
            )
            chunk.start += self._parser_offset
            chunk.end += self._parser_offset
            return chunk
        # Earlier receipts remain useful for rewinds, but validating each one
        # repeats whole-branch parsing before reaching the furthest safe prefix.
        ordered_acknowledgements = sorted(
            self._after_checkpoint(acknowledgements),
            key=lambda ack: ack["end"] if ack.get("branch_end") is None else ack["branch_end"],
            reverse=True,
        )
        self._completed_anchors = []
        for index, branch in enumerate(self._branches):
            start, anchor = branch.acknowledged(ordered_acknowledgements)
            self.last_anchor = anchor
            if start == len(branch.entries):
                self._completed_anchors.append(anchor)
                continue
            chunk = next_chunk(self.template, branch.entries, start, anchor, True, branch.index)
            chunk.branch_index = index
            chunk.branch_end = branch.offset + chunk.end
            chunk.branch_prefix = (branch.hashes.resumable if branch.tip else branch.hashes.legacy)[chunk.end - 1]
            chunk.end = self.offset + branch.positions[chunk.end - 1] + 1
            chunk.start += branch.offset
            return chunk
        return None

    def completed_branch_tips(self) -> list[ClaudeBranchTip]:
        """Capture the tips once every branch has an acknowledged endpoint and no open tool calls."""
        if len(self._completed_anchors) != len(self._branches):
            return []
        tips: list[ClaudeBranchTip] = []
        for branch, anchor in zip(self._branches, self._completed_anchors, strict=True):
            if anchor is None or not branch.tools_are_settled(len(branch.entries)):
                return []
            if not branch.entries:
                assert branch.tip is not None
                tips.append(branch.tip)
            else:
                tips.append(
                    ClaudeBranchTip(
                        count=branch.offset + len(branch.entries), digest=branch.hashes.end_digest(), anchor=anchor
                    )
                )
        return tips

    def resumed_branch_prefix(self, chunk: Chunk) -> str | None:
        """Recover a suffix reader's branch fingerprint when a full read retries a refused chunk."""
        if self._base_receipt is not None or chunk.branch_index is None:
            return None
        assert chunk.branch_end is not None
        return self._branches[chunk.branch_index].hashes.resumable[chunk.branch_end - 1]

    def _index(self) -> ClaudeSplitIndex | CodexScanIndex | CopilotSplitIndex | None:
        """The unbranched snapshot's boundary index, built once; None for formats without one."""
        if self._linear_index_due:
            if self.template["format"] == "codex-jsonl":
                self._linear_index = CodexScanIndex(self.entries)
            elif self.template["format"] == "copilot-events-jsonl":
                self._linear_index = CopilotSplitIndex(self.entries)
            else:
                self._linear_index = ClaudeSplitIndex(self.entries, self._linear_walk)
            self._linear_index_due = False
        self._linear_walk = None
        return self._linear_index


class UploadState:
    """Shared acknowledgement, replay and refusal decisions; callers own I/O and locking.

    ``wait_for_compaction`` lets ``load`` wait out a compaction being written
    (``UploadPlan.waits_for_compaction``). Only a caller that is sure to try
    again later, after the wait has expired, may set it: a one-shot final upload
    that waited would leave the rest of the file unsent.
    """

    def __init__(self, plan: UploadPlan, *, wait_for_compaction: bool = False) -> None:
        self.plan = plan
        self.wait_for_compaction = wait_for_compaction
        self.acknowledgements: list[dict[str, Any]] = []
        self.blocked_body: str | None = None
        self.forking = False
        self.restarted = False
        self.finished = False
        self.waiting = False
        self.chunk: Chunk | None = None

    def load(self, acknowledgements: list[dict[str, Any]], blocked_body: str | None, forking: bool) -> bool:
        """Reconcile durable state with this snapshot; return whether every checkpoint still matches.

        With ``wait_for_compaction``, while the file ends inside a compaction that
        makes some receipts stop splitting it cleanly for now
        (``UploadPlan.waits_for_compaction``), every receipt is kept and
        ``next_chunk`` sends nothing, without finishing.
        """
        valid = self.plan.valid_acknowledgements(acknowledgements)
        self.waiting = self.wait_for_compaction and self.plan.waits_for_compaction(acknowledgements, valid)
        if self.waiting:
            valid = list(acknowledgements)
        old_end = acknowledgements[-1]["end"] if acknowledgements else 0
        new_end = valid[-1]["end"] if valid else 0
        self.acknowledgements = valid
        self.blocked_body = blocked_body
        self.forking = forking or new_end < old_end
        self.finished = False
        return len(valid) == len(acknowledgements)

    def next_chunk(self) -> Chunk | None:
        if self.waiting:
            self.chunk = None
            return None
        self.chunk = self.plan.next_chunk(self.acknowledgements, self.forking)
        if self.chunk is None:
            self.finished = True
            release_parse_caches()
            if self.plan.end:
                completion = {
                    "end": self.plan.end,
                    "prefix": self.plan.prefix_at(self.plan.end),
                    "anchor": self.plan.last_anchor,
                    "branch_end": None,
                    "branch_prefix": None,
                }
                if not self.acknowledgements or self.acknowledgements[-1] != completion:
                    self.acknowledgements.append(completion)
            self.forking = False
        elif self.blocked_body is not None and (
            self.refusal_key(self.chunk) == self.blocked_body
            or (
                self.plan.resumable_hashes is not None
                and self.refusal_key(self.chunk, legacy=True) == self.blocked_body
            )
            or (
                (branch_prefix := self.plan.resumed_branch_prefix(self.chunk)) is not None
                and self.refusal_key(self.chunk, branch_prefix=branch_prefix) == self.blocked_body
            )
        ):
            return None
        return self.chunk

    def refusal_key(self, chunk: Chunk, *, legacy: bool = False, branch_prefix: str | None = None) -> str:
        """Identify the chunk by what the server's refusal depends on.

        The body itself would not do: its template carries the transcript's last
        timestamp, so a refused chunk would look new, and be sent again, on every
        pass after the transcript grows. The range, the content hash of every
        entry up to its end, the anchor and the fork flag stay put until one of
        them changes the request in a way the server could judge differently.
        A full Claude read also recognizes keys written before its resumable
        fingerprints were available, using the original prefix when ``legacy`` is set.
        Keys stored in the older whole-body format never match, so the chunk
        they blocked is sent once more and then blocked under this key.
        """
        identity = {
            "start": chunk.start,
            "end": chunk.end,
            "prefix": self.plan.prefixes[chunk.end - self.plan.offset - 1]
            if legacy
            else self.plan.prefix_at(chunk.end),
            "branch_end": chunk.branch_end,
            "branch_prefix": branch_prefix or chunk.branch_prefix,
            "anchor": chunk.anchor,
            "fork": chunk.fork,
        }
        return hashlib.sha256(encode(identity)).hexdigest()

    def accept(self, anchor: dict[str, Any] | None) -> None:
        """Advance only after the caller has accepted the server's response."""
        assert self.chunk is not None
        self.acknowledgements.append(
            {
                "end": self.chunk.end,
                "prefix": self.plan.prefix_at(self.chunk.end),
                "anchor": anchor,
                "branch_end": self.chunk.branch_end,
                "branch_prefix": self.chunk.branch_prefix,
            }
        )
        self.blocked_body = None
        self.forking = self.forking and self.chunk.end < self.plan.end

    def reject(
        self, missing_anchor: bool, content_refusal: bool, reason: str | None = None
    ) -> Literal["retry", "stop", "raise"]:
        """Restart once for missing state; fork once onto an occupied parent; else suppress a refused request.

        ``reason`` is the server's refusal message (``anchor_not_leaf`` and so on),
        or None when the caller has none. ``anchor_not_leaf`` means the server
        already stores a different child under the chunk's first new message,
        for example content past the last acknowledgement whose receipt was
        lost, and the source then continued from an earlier message. Sending
        the same anchored chunk with ``fork`` stores the continuation as a
        branch, as a whole-file upload would; ``accept`` keeps forking until the
        upload reaches the end of the snapshot. A chunk already sent with
        ``fork`` is suppressed instead, so each chunk gets at most one such retry.
        """
        assert self.chunk is not None
        if missing_anchor and not self.restarted:
            self.acknowledgements = []
            self.blocked_body = None
            self.forking = False
            self.restarted = True
            return "retry"
        if content_refusal and reason == "anchor_not_leaf" and self.chunk.anchor is not None and not self.chunk.fork:
            self.blocked_body = None
            self.forking = True
            return "retry"
        if content_refusal:
            self.blocked_body = self.refusal_key(self.chunk)
            return "stop"
        return "raise"

    def to_dict(self) -> dict[str, Any]:
        return {
            "acknowledgements": self.acknowledgements,
            "blocked_body": self.blocked_body,
            "forking": self.forking,
        }
