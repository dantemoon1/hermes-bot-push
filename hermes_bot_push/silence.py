"""Replies that are no reply: Hermes's ``[SILENT]`` and its like, which mean the bot chose to
say nothing, and the same on the last line of one that does say something.

From hermex-push (MIT, (c) 2026 Uzair Ansar), after hermes-agent's gateway/response_filters.py.
"""

from __future__ import annotations

_MARKERS = frozenset({"[SILENT]", "SILENT", "NO_REPLY", "NO REPLY", "[静默]", "静默", "[沉默]", "沉默", "[审核]", "审核"})
_LONGEST = 64


def is_silence(text: str) -> bool:
    text = text.strip()
    if not 0 < len(text) <= _LONGEST:
        return False
    return any(" ".join(form.upper().split()) in _MARKERS for form in (text, text.strip(".,;:!?*_`\"'")))


def without_trailing_marker(text: str) -> str:
    head, _, tail = text.rstrip().rpartition("\n")
    return head.rstrip() if head.strip() and is_silence(tail) else text


def routine_silence(text: str) -> bool:
    """Match Hermes's autonomous lane, including a marker followed by an explanation."""
    try:
        from gateway.response_filters import is_autonomous_silence_response
    except ImportError:
        # A plugin host may not expose gateway modules.
        stripped = text.strip()
        return (stripped.upper().startswith(tuple(m for m in _MARKERS if m.startswith("[")))
                or is_silence(stripped.partition("\n")[0]) or is_silence(stripped.rpartition("\n")[2]))
    return is_autonomous_silence_response(text)
