"""Per-message split of one assistant response (``output_phases``).

Codex (OpenAI Responses API) returns one response as several output message
items, each with a ``phase`` ("commentary" / "final_answer"). The client joins
them into one text; ``output_phases`` keeps the per-message split so a later
request can send the past assistant turn back as the same messages with their
``phase`` (docs/issues/codex_output_phase_passback.md).

Shape: ``[{"phase": "commentary" | "final_answer" | None, "text": str}, ...]``
with no empty ``text``. The list is only meaningful together with the text it
was split from: :func:`join_message_texts` of the texts must equal that text
exactly. Every producer and consumer checks that equality and treats a
mismatch as "no split known" (the caller then sends one plain message, as
before).

This module holds the join rule and every function that builds or checks the
list, so the rule exists in one place for the client (which produces and
consumes the list) and for SEA (which stores it next to a possibly rebuilt
text).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

OUTPUT_PHASES_METADATA_KEY = "output_phases"
"""Key of the list in an assistant message's ``metadata``."""

VALID_PHASES = ("commentary", "final_answer")


def join_message_texts(texts: Sequence[str]) -> str:
    """Join per-message texts the same way the Codex client streams them.

    空のメッセージは飛ばし、前の本文が改行で終わっていない境目にだけ改行を
    挟む。ストリームで流した chunk の結合と同じ文字列になる。
    """
    joined = ""
    for text in texts:
        if not text:
            continue
        if joined and not joined.endswith("\n"):
            joined += "\n"
        joined += text
    return joined


def normalize_phase(value: Any) -> Optional[str]:
    """Return ``value`` when it is a known phase name, else None."""
    return value if value in VALID_PHASES else None


def coerce_output_phases(value: Any) -> Optional[List[Dict[str, Any]]]:
    """Return a clean copy of an ``output_phases`` list, or None.

    Accepts only a list whose items are dicts with a ``str`` ``text``. Entries
    with empty text are dropped, unknown phase values become None. Returns None
    when the value has another shape or no entry with text remains (a fake or
    absent client value never turns into stored metadata).
    """
    if not isinstance(value, list):
        return None
    cleaned: List[Dict[str, Any]] = []
    for entry in value:
        if not isinstance(entry, dict):
            return None
        text = entry.get("text")
        if not isinstance(text, str):
            return None
        if not text:
            continue
        cleaned.append({"phase": normalize_phase(entry.get("phase")), "text": text})
    return cleaned or None


def output_phases_for_text(value: Any, text: Any) -> Optional[List[Dict[str, Any]]]:
    """Return the cleaned list when its join equals ``text`` exactly, else None."""
    phases = coerce_output_phases(value)
    if phases is None or not isinstance(text, str):
        return None
    if join_message_texts([entry["text"] for entry in phases]) != text:
        return None
    return phases


def _strip_edge_entries(
    phases: List[Dict[str, Any]], *, leading: bool, trailing: bool,
) -> List[Dict[str, Any]]:
    """Remove whitespace at the start / end of the joined text, entry by entry.

    Entries that become empty are dropped and the strip continues into the
    neighbouring entry, so the result equals stripping the joined text (the
    separators the join inserts are newlines, which strip removes too).
    """
    out = [dict(entry) for entry in phases]
    if leading:
        while out:
            out[0]["text"] = out[0]["text"].lstrip()
            if out[0]["text"]:
                break
            out.pop(0)
    if trailing:
        while out:
            out[-1]["text"] = out[-1]["text"].rstrip()
            if out[-1]["text"]:
                break
            out.pop()
    return out


def output_phases_for_sent_text(value: Any, text: Any) -> Optional[List[Dict[str, Any]]]:
    """Like :func:`output_phases_for_text`, tolerating a stripped ``text``.

    SAIMemory returns a stored message's content stripped
    (``sai_memory.memory.storage.compose_message_content``), while the list
    was matched to the content as stored. When the join differs from ``text``
    only by surrounding whitespace, the outer edges of the first / last
    entries are stripped the same way and the exact equality is checked
    again. Any other difference returns None.
    """
    phases = output_phases_for_text(value, text)
    if phases is not None:
        return phases
    cleaned = coerce_output_phases(value)
    if cleaned is None or not isinstance(text, str):
        return None
    if join_message_texts([entry["text"] for entry in cleaned]).strip() != text:
        return None
    stripped = _strip_edge_entries(cleaned, leading=True, trailing=True)
    if not stripped or join_message_texts([e["text"] for e in stripped]) != text:
        return None
    return stripped


def _message_ranges(phases: List[Dict[str, Any]]) -> List[Tuple[int, int, int]]:
    """``(entry index, start, end)`` of each entry inside the joined text."""
    ranges: List[Tuple[int, int, int]] = []
    joined_len = 0
    last_char = ""
    for index, entry in enumerate(phases):
        text = entry["text"]
        if joined_len and last_char != "\n":
            joined_len += 1  # the separator newline the join inserts
        ranges.append((index, joined_len, joined_len + len(text)))
        joined_len += len(text)
        last_char = text[-1]
    return ranges


def align_output_phases_to_spell_round(
    raw_text: str,
    phases: Any,
    spell_lines: Sequence[Tuple[int, int, str]],
    rebuilt_text: str,
) -> Optional[List[Dict[str, Any]]]:
    """Split the stored text of a spell round back into its original messages.

    The spell loop does not store a round's raw response. It stores
    ``rebuilt_text`` =
    ``(raw[:first_start].rstrip() + "\\n" + "\\n".join(lines) +
    ("\\n" + raw[last_end:].strip() if that is non-empty)).strip()``
    — the text before the first spell line, every spell line replaced by its
    normalized form, and the text after the last spell line. Text between two
    spell lines is dropped.

    Arguments:
        raw_text: the round's response as received.
        phases: the ``output_phases`` reported for ``raw_text``; the join of its
            texts must equal ``raw_text``.
        spell_lines: ``(start, end, normalized_line)`` of every spell-like line
            of the round, in position order; ``start`` / ``end`` index
            ``raw_text``.
        rebuilt_text: the text that is stored for the round.

    Each output piece is assigned to the message its raw span lies in (the text
    before / after the spell lines is cut at message boundaries when it spans
    several messages). Pieces of one message are joined with a newline, and
    the per-message results form the returned list.

    Returns a new list whose join equals ``rebuilt_text`` exactly, or None when
    the input does not line up (join of ``phases`` differs from ``raw_text``, a
    spell line crosses a message boundary, or the assembled join differs from
    ``rebuilt_text``).
    """
    entries = coerce_output_phases(phases)
    if entries is None or not spell_lines or not isinstance(raw_text, str):
        return None
    if join_message_texts([entry["text"] for entry in entries]) != raw_text:
        return None
    ranges = _message_ranges(entries)

    def _split(start: int, end: int) -> List[Dict[str, Any]]:
        pieces: List[Dict[str, Any]] = []
        for index, msg_start, msg_end in ranges:
            lo, hi = max(start, msg_start), min(end, msg_end)
            if lo < hi:
                pieces.append({"index": index, "text": raw_text[lo:hi]})
        return pieces

    def _owner(start: int, end: int) -> Optional[int]:
        for index, msg_start, msg_end in ranges:
            if msg_start <= start and end <= msg_end:
                return index
        return None

    ordered = sorted(spell_lines, key=lambda line: line[0])
    pieces: List[Dict[str, Any]] = _strip_edge_entries(
        _split(0, ordered[0][0]), leading=False, trailing=True,
    )
    for start, end, normalized in ordered:
        index = _owner(start, end)
        if index is None:
            return None
        pieces.append({"index": index, "text": normalized})
    pieces.extend(_strip_edge_entries(
        _split(ordered[-1][1], len(raw_text)), leading=True, trailing=True,
    ))

    grouped: List[Dict[str, Any]] = []
    for piece in pieces:
        if not piece["text"]:
            continue
        if grouped and grouped[-1]["index"] == piece["index"]:
            grouped[-1]["text"] += "\n" + piece["text"]
        else:
            grouped.append(dict(piece))
    aligned = _strip_edge_entries(
        [{"phase": entries[g["index"]]["phase"], "text": g["text"]} for g in grouped],
        leading=True, trailing=True,
    )
    if not aligned:
        return None
    if join_message_texts([entry["text"] for entry in aligned]) != rebuilt_text:
        return None
    return aligned


def _clean_display_text(
    text: str, *, wrap_spells: bool = False, remove_marks: bool = True,
) -> str:
    """Apply the same display sanitization as building history persistence."""
    from saiverse.content_tags import strip_in_heart, wrap_spell_blocks
    from saiverse.marker_parser import strip_marks

    cleaned = strip_marks(text) if remove_marks else text
    cleaned = strip_in_heart(cleaned)
    if wrap_spells:
        cleaned = wrap_spell_blocks(cleaned)
    return cleaned


def display_output_phases_for_text(
    value: Any,
    text: Any,
) -> Optional[List[Dict[str, Any]]]:
    """Validate a display ``output_phases`` list against persisted building ``content``.

    Unlike :func:`output_phases_for_text` (which enforces exact ``join_message_texts``
    equality for LLM passback in SAIMemory), persisted building history can have
    extra blank lines at phase boundaries (e.g. ``</user_only>\\n\\n`` after a spell
    block in ``commentary`` followed by ``final_answer``).

    This check requires every non-empty entry's stripped text to appear in order
    within ``text`` with **only whitespace** allowed before, between, and after
    entries — so every non-whitespace character of ``text`` is accounted for
    exactly once. Cross-phase tags/fences or edited messages fail and return None.
    """
    cleaned = coerce_output_phases(value)
    if cleaned is None or not isinstance(text, str):
        return None
    trimmed: List[Dict[str, Any]] = []
    for entry in cleaned:
        piece = entry["text"].strip()
        if piece:
            trimmed.append({"phase": entry["phase"], "text": piece})
    if not trimmed:
        return None

    cursor = 0
    length = len(text)
    for entry in trimmed:
        while cursor < length and text[cursor].isspace():
            cursor += 1
        piece = entry["text"]
        if not text.startswith(piece, cursor):
            return None
        cursor += len(piece)
    while cursor < length and text[cursor].isspace():
        cursor += 1
    if cursor != length:
        return None
    return trimmed


def prepare_display_output_phases(
    phases: Any,
    raw_text: str,
    *,
    display_text: Optional[str] = None,
    wrap_spells: bool = False,
    remove_marks: bool = True,
) -> Optional[List[Dict[str, Any]]]:
    """Convert raw LLM ``output_phases`` into building-history display ``output_phases``.

    When ``display_text`` is already materialized (e.g. ``building_content``), it is
    validated directly without re-running sanitization on it so the stored phases are
    guaranteed to match the exact persisted ``content``.
    """
    entries = output_phases_for_sent_text(phases, raw_text)
    if entries is None or not isinstance(raw_text, str):
        return None
    expected = (
        display_text
        if display_text is not None
        else _clean_display_text(
            raw_text, wrap_spells=wrap_spells, remove_marks=remove_marks,
        )
    )
    if not expected:
        return None
    candidate: List[Dict[str, Any]] = []
    for entry in entries:
        piece = _clean_display_text(
            entry["text"], wrap_spells=wrap_spells, remove_marks=remove_marks,
        )
        if piece:
            candidate.append({"phase": entry["phase"], "text": piece})
    return display_output_phases_for_text(candidate, expected)


def align_display_output_phases_to_spell_round(
    raw_text: str,
    phases: Any,
    spell_blocks: Sequence[Tuple[int, int, str]],
    display_text: str,
    *,
    keep_between: bool = False,
    wrap_spells: bool = False,
) -> Optional[List[Dict[str, Any]]]:
    """Align raw LLM ``output_phases`` to a spell round's display ``BeatSegment.text``.

    ``spell_blocks`` is a list of ``(start, end, user_only_html_block)`` referencing
    spans in ``raw_text``. Each ``<user_only>`` block is attributed to the phase
    entry that contained the original ``/spell`` line.

    When ``keep_between=False`` (normal spell round), prose between two spell lines
    is omitted just like ``BeatSegment.text``. When ``keep_between=True`` (round-limit
    overflow closing beat), prose between overflow spells is kept in order.
    """
    entries = output_phases_for_text(phases, raw_text)
    if entries is None or not spell_blocks or not isinstance(raw_text, str):
        return None
    ranges = _message_ranges(entries)

    def _split(start: int, end: int) -> List[Dict[str, Any]]:
        pieces: List[Dict[str, Any]] = []
        for index, msg_start, msg_end in ranges:
            lo, hi = max(start, msg_start), min(end, msg_end)
            if lo < hi:
                pieces.append({"index": index, "text": raw_text[lo:hi]})
        return pieces

    def _owner(start: int, end: int) -> Optional[int]:
        for index, msg_start, msg_end in ranges:
            if msg_start <= start and end <= msg_end:
                return index
        return None

    ordered = sorted(spell_blocks, key=lambda item: item[0])
    pieces: List[Dict[str, Any]] = []
    if not keep_between:
        pieces.extend(
            _strip_edge_entries(_split(0, ordered[0][0]), leading=False, trailing=True)
        )
        for start, end, block in ordered:
            index = _owner(start, end)
            if index is None:
                return None
            pieces.append({"index": index, "text": block})
        pieces.extend(
            _strip_edge_entries(
                _split(ordered[-1][1], len(raw_text)), leading=True, trailing=True,
            )
        )
    else:
        cursor = 0
        for start, end, block in ordered:
            if start > cursor:
                pieces.extend(
                    _strip_edge_entries(
                        _split(cursor, start), leading=True, trailing=True,
                    )
                )
            index = _owner(start, end)
            if index is None:
                return None
            pieces.append({"index": index, "text": block})
            cursor = max(cursor, end)
        if cursor < len(raw_text):
            pieces.extend(
                _strip_edge_entries(
                    _split(cursor, len(raw_text)), leading=True, trailing=True,
                )
            )

    grouped: List[Dict[str, Any]] = []
    for piece in pieces:
        if not piece["text"]:
            continue
        if grouped and grouped[-1]["index"] == piece["index"]:
            grouped[-1]["text"] += "\n" + piece["text"]
        else:
            grouped.append(dict(piece))

    candidate: List[Dict[str, Any]] = []
    for g in grouped:
        cleaned = _clean_display_text(g["text"], wrap_spells=wrap_spells)
        if cleaned:
            candidate.append({"phase": entries[g["index"]]["phase"], "text": cleaned})

    expected = _clean_display_text(display_text, wrap_spells=wrap_spells)
    if not expected:
        return None
    return display_output_phases_for_text(candidate, expected)


def slice_display_output_phases_prefix(
    raw_text: str,
    phases: Any,
    prefix_text: str,
    *,
    wrap_spells: bool = False,
) -> Optional[List[Dict[str, Any]]]:
    """Slice display ``output_phases`` for an early-emitted leading ``prefix_text``."""
    entries = output_phases_for_text(phases, raw_text)
    if entries is None or not prefix_text or not isinstance(raw_text, str):
        return None
    if not raw_text.startswith(prefix_text):
        return None
    ranges = _message_ranges(entries)
    limit = len(prefix_text)
    candidate: List[Dict[str, Any]] = []
    for index, msg_start, msg_end in ranges:
        lo, hi = msg_start, min(limit, msg_end)
        if lo < hi:
            cleaned = _clean_display_text(raw_text[lo:hi], wrap_spells=wrap_spells)
            if cleaned:
                candidate.append({"phase": entries[index]["phase"], "text": cleaned})
    expected = _clean_display_text(prefix_text, wrap_spells=wrap_spells)
    if not expected:
        return None
    return display_output_phases_for_text(candidate, expected)


def strip_display_output_phases_prefix(
    phases: Any,
    strip_prefix: str,
    remaining_display_text: str,
    *,
    wrap_spells: bool = False,
) -> Optional[List[Dict[str, Any]]]:
    """Remove an early-emitted leading ``strip_prefix`` from display ``output_phases``."""
    cleaned = coerce_output_phases(phases)
    if cleaned is None:
        return None
    prefix_clean = _clean_display_text(strip_prefix, wrap_spells=wrap_spells)
    expected = _clean_display_text(remaining_display_text, wrap_spells=wrap_spells)
    if not expected:
        return None
    if not prefix_clean:
        return display_output_phases_for_text(cleaned, expected)

    # Walk the cleaned entries, consuming characters that match prefix_clean
    # (allowing whitespace differences only at entry boundaries).
    p_cursor = 0
    p_len = len(prefix_clean)
    remaining: List[Dict[str, Any]] = []
    for entry in cleaned:
        text = entry["text"].strip()
        if not text:
            continue
        if p_cursor >= p_len:
            remaining.append({"phase": entry["phase"], "text": text})
            continue
        while p_cursor < p_len and prefix_clean[p_cursor].isspace():
            p_cursor += 1
        rem_prefix = prefix_clean[p_cursor:]
        if not rem_prefix:
            remaining.append({"phase": entry["phase"], "text": text})
            continue
        if rem_prefix.startswith(text):
            p_cursor += len(text)
            continue
        if text.startswith(rem_prefix):
            tail = text[len(rem_prefix):].lstrip()
            p_cursor = p_len
            if tail:
                remaining.append({"phase": entry["phase"], "text": tail})
            continue
        return None
    while p_cursor < p_len and prefix_clean[p_cursor].isspace():
        p_cursor += 1
    if p_cursor != p_len:
        return None
    return display_output_phases_for_text(remaining, expected)


def extract_final_answer_text(phases: Any) -> Optional[str]:
    """Return joined non-empty ``final_answer`` text from ``phases``, or None."""
    cleaned = coerce_output_phases(phases)
    if not cleaned:
        return None
    finals = [
        entry["text"].strip()
        for entry in cleaned
        if entry.get("phase") == "final_answer" and entry["text"].strip()
    ]
    if not finals:
        return None
    return "\n".join(finals)


__all__ = [
    "OUTPUT_PHASES_METADATA_KEY",
    "VALID_PHASES",
    "align_display_output_phases_to_spell_round",
    "align_output_phases_to_spell_round",
    "coerce_output_phases",
    "display_output_phases_for_text",
    "extract_final_answer_text",
    "join_message_texts",
    "normalize_phase",
    "output_phases_for_sent_text",
    "output_phases_for_text",
    "prepare_display_output_phases",
    "slice_display_output_phases_prefix",
    "strip_display_output_phases_prefix",
]
