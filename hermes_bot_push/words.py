"""What a notification says: a reply as plain words, and the app's own words for the rest.

From hermex-push (MIT, (c) 2026 Uzair Ansar): see LICENSE.
"""

from __future__ import annotations

import re
from typing import Any, Optional

# The app's own words, as it shows them on a bot's row. Never what is asked: a command, a
# path, the name of a secret or the bot's words would be on a locked phone for anyone to read.
WAITING = {
    "approval": "Waiting for approval",
    "clarify": "Waiting for your answer",
    "elicitation": "Waiting for your answer",
    "secret": "Waiting for a secret",
    "sudo": "Waiting for a password",
    "connect": "Waiting to connect",
    "phone": "Waiting for your iPhone",
    "checkout_cvc": "Waiting for card verification",
    "vault.unlock_prompt": "Waiting to unlock wallet",
    "vault.code": "Waiting for a verification code",
    "vault.save_login": "Waiting to save login",
}
FAILED = "Couldn\u2019t finish"
# A reply of which nothing can be shown here, such as a picture alone.
NOTHING_TO_SHOW = "New message"
# An order, booking, email or event, and how one went, hold amounts, addresses, order
# numbers and cards. A locked phone shows only what kind of thing is waiting.
REVIEW = {
    "purchase": "Order ready to review",
    "reservation": "Reservation ready to review",
    "schedule": "Event ready to review",
    "email": "Email ready to review",
}
UPDATE = "Update on your request"

TITLE_CHARS = 80
BODY_CHARS = 400
# UTF-8 byte ceilings keep the sealed words and Apple's wrapper safely inside its 4 KiB payload
# even with four-byte emoji or CJK and the longest request id.
TITLE_BYTES = 200
BODY_BYTES = 1200
# Only the start of a long reply is read, since no more of it is shown.
READ_CHARS = 8000

# A file handed over, or a page placed in the chat: places on the host, which the app draws.
_HANDED_OVER = re.compile(r"^[ \t>*+-]*[`\"']?MEDIA:.*$|^[ \t]*::[a-z-]+\{.*\}[ \t]*$", re.M)
# What the app takes for a file's ending (ReplyFormat).
_ENDINGS = ("png|jpe?g|gif|webp|heic|bmp|tiff?|svg|pdf|txt|md|csv|tsv|json|ya?ml|xml|html?|zip|tar|gz|mp3|wav|m4a|ogg|flac|"
            "mp4|mov|webm|mkv|docx?|xlsx?|pptx?|ics|log|py|js|ts|sh")
_HANDED_OVER_INLINE = re.compile(r"([`\"'])MEDIA:[^\n]*?\1|\bMEDIA:\s*(?:`[^`\n]*`|\"[^\"\n]*\"|'[^'\n]*'|"
    # A place may hold spaces, and ends with a kind of file.
    rf"~?/[^\n]*?\.(?i:{_ENDINGS})(?=[\s.,;:!?)\]]|$)|\S+)", re.M)
# How a message from another bot opens (tools/message_agent_tool.py in hermes-agent).
_FROM_A_BOT = re.compile(r"Message from \U0001F916 .+? \(@[^)\s]+\):\s|\[Message from agent '")
# cron/scheduler_delivery.py's bot_chat_message. This envelope can only narrow delivery.
# A name (even a [bot:...] tag) or anything else in the message never chooses a profile.
_ROUTINE = re.compile(r'^\[Cronjob ".*?" output — scheduled job, not the user\.', re.S)
_ACKNOWLEDGEMENTS = frozenset({
    "done", "ok", "success", "completed", "completed successfully", "routine completed",
    "no changes", "no changes detected", "nothing new", "nothing to report", "no updates",
    "updated", "refreshed", "panel updated", "panel refreshed", "panel updated successfully",
    "panel refreshed successfully", "refresh complete", "refresh successful",
})


def as_text(value: Any) -> str:
    """Hook payloads are not always strings: a multimodal user message is a list of parts."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(
            as_text(part.get("text") if isinstance(part, dict) else part) for part in value
            if not isinstance(part, dict) or part.get("type", "text") == "text"
        )
    if isinstance(value, dict):
        return as_text(value.get("text") or value.get("content") or "")
    return "" if value is None else str(value)


# Code is stashed behind NUL-delimited indexes first so its content stays verbatim: a fenced
# block (closed, or running to the end of the text) or a one-line span between equal backtick runs.
_CODE = re.compile(
    r"^[ \t]*(?P<fence>`{3,}|~{3,})[^`\n]*\n(?P<block>.*?)(?:^[ \t]*(?P=fence)[`~]*[ \t]*$|\Z)"
    r"|(?<![`])(?P<ticks>[`]+)(?![`])(?P<span>[^\n]+?)(?<![`])(?P=ticks)(?![`])",
    re.M | re.S,
)
_STASHED = re.compile(r"\x00(\d+)\x00")

# Applied in order to the text around the code. Block markers only count at a line start, so
# this runs while the newlines are still there. Emphasis follows CommonMark flanking: an opener
# is followed by non-space, a closer preceded by non-space (so ``2 * 3 * 4`` stays), a ``*``
# between a word and punctuation is literal (so ``2*(n-1)*k`` and ``f(*args)`` stay), and ``_``
# never opens or closes inside a word (so ``snake_case_name`` stays).
_MARKDOWN = [
    (re.compile(r"^[ \t]*(?:>[ \t]?)+", re.M), ""),  # blockquote markers
    (re.compile(r"^[ \t]*([-*_])(?:[ \t]*\1){2,}[ \t]*$", re.M), ""),  # thematic breaks
    (re.compile(r"^[ \t]*#{1,6}[ \t]+", re.M), ""),  # heading markers; `C#` and `#tag` stay
    (re.compile(r"^[ \t]*[-*+][ \t]+", re.M), ""),  # list bullets
    (re.compile(r"!?\[([^\]]*)\]\((?:[^()]|\([^()]*\))*\)"), r"\1"),  # links and images
    # The `*` rules match the literal before checking flanking, so a long line of unpaired
    # asterisks stays cheap to scan.
    (re.compile(r"\*\*(?:(?<![\w*]\*\*)(?=\S)|(?<=\w\*\*)(?=\w))(.+?)"
                r"\*\*(?<=\S\*\*)(?:(?![\w*])|(?<=\w\*\*)(?=\w))"), r"\1"),
    (re.compile(r"(?<!\w)__(?!\s)(.+?)(?<!\s)__(?!\w)"), r"\1"),
    (re.compile(r"(?<!~)~~(?!\s)(.+?)(?<!\s)~~(?!~)"), r"\1"),
    (re.compile(r"\*(?:(?<![\w*]\*)(?=[^\s*])|(?<=\w\*)(?=\w))(.+?)"
                r"\*(?<=[^\s*]\*)(?:(?![\w*])|(?<=\w\*)(?=\w))"), r"\1"),
    (re.compile(r"(?<!\w)_(?![\s_])(.+?)(?<![\s_])_(?!\w)"), r"\1"),
]


def _plain(text: str) -> str:
    """Markdown to the plain text a banner can show: the syntax goes, the words stay."""
    code: list[str] = []

    def stash(match: re.Match[str]) -> str:
        code.append(match["block"] if match["fence"] else match["span"])
        return f"\x00{len(code) - 1}\x00"

    text = _CODE.sub(stash, text.replace("\x00", ""))
    for pattern, replacement in _MARKDOWN:
        text = pattern.sub(replacement, text)
    return _STASHED.sub(lambda match: code[int(match[1])], text)


def _clip(text: str, limit: int, max_bytes: int = 0) -> str:
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "\u2026"
    if max_bytes and len(text.encode("utf-8")) > max_bytes:
        ellipsis = "\u2026"
        budget = max(0, max_bytes - len(ellipsis.encode("utf-8")))
        kept: list[str] = []
        used = 0
        for character in text:
            size = len(character.encode("utf-8"))
            if used + size > budget:
                break
            kept.append(character)
            used += size
        text = "".join(kept).rstrip() + ellipsis
    return text


def title(text: str) -> str:
    return _clip(text, TITLE_CHARS, TITLE_BYTES)


def reply(text: str) -> str:
    """A reply's first words, without its marks or the places of files."""
    text = _HANDED_OVER_INLINE.sub("", _HANDED_OVER.sub("", text[:READ_CHARS]))
    return _clip(_plain(text), BODY_CHARS, BODY_BYTES) or NOTHING_TO_SHOW


# The app's own requests (ReplyActions): carrying out a card, checking on it, or changing
# a checkout's card or address.
_ACTION_TURN = re.compile(r"Hermie (?:action|status) ([0-9a-f]{12})(?![0-9A-Za-z_])|Hermie checkout change(?![0-9A-Za-z_])")
# The app's Keep-in-Spaces request for a confirmed card (SpaceRequest.keepCard).
_CARD_SPACE_TURN = re.compile(
    r"\[Hermie Space\] Keep this confirmed [^.\n]{1,60} as a Space saved as hermie-card-([0-9a-f]{12})\.html(?![0-9A-Za-z_])"
)
# A card the app draws, or the result of one.
_ACTION_REPLY = re.compile(r"::(purchase|reservation|schedule|email|outcome)\{")
_OUTCOME_CARD = re.compile(r"::outcome\{[^}\n]*?\bid=([0-9a-f]{12})(?![0-9A-Za-z_])")


def private(asked: Any, response: Any) -> Optional[tuple[str, str]]:
    """For a turn about an order, booking, email, event, or kept card Space: fixed words,
    and which card it is (12 hex characters, or empty). None for any other turn, whose
    reply is shown as it is."""
    asked_text = as_text(asked).lstrip()
    turn = _ACTION_TURN.match(asked_text)
    card_space = _CARD_SPACE_TURN.match(asked_text) if turn is None else None
    text = as_text(response)
    directives = [match[1] for match in _ACTION_REPLY.finditer(text)]
    if turn is None and card_space is None and not directives:
        return None
    card = (turn[1] if turn and turn[1] else "") or (card_space[1] if card_space else "")
    if not card:
        outcome = _OUTCOME_CARD.search(text)
        card = outcome[1] if outcome else ""
    proposal = next((kind for kind in directives if kind in REVIEW), None)
    return (REVIEW[proposal] if proposal else UPDATE), card


def is_card(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{12}", value) is not None


def is_from_a_bot(message: Any) -> bool:
    """Whether what the bot answered was another bot's, not the person's."""
    return bool(_FROM_A_BOT.match(as_text(message)))


def is_routine(message: Any) -> bool:
    return bool(_ROUTINE.match(as_text(message)))


def routine_acknowledgement(body: str) -> bool:
    """Only whole acknowledgements. 'Updated. Your flight moved.' still matters."""
    return body == NOTHING_TO_SHOW or body.casefold().rstrip(".! ") in _ACKNOWLEDGEMENTS
