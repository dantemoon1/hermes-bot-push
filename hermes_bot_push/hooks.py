"""From what Hermes says a bot is doing, the notifications to send.

A turn that ends is a reply; a bot that asks for something and is still waiting a few seconds
later is waiting on the person. Both are held for those seconds first, so what was read or
answered meanwhile at the person's desk does not ring their phone.

Nothing here may hold a bot up or break its turn: each hook only notes what it needs, and the
rest is done later on a thread of the plugin's own.

From hermex-push (MIT, (c) 2026 Uzair Ansar), much changed: see LICENSE.
"""

from __future__ import annotations

import functools
import logging
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Optional

from . import chats, keys, sealing, words
from .chats import Chat
from .later import Later
from .relay import Sender, relay_url
from .silence import is_silence, without_trailing_marker

logger = logging.getLogger("hermes_bot_push")

HOOKS = (
    "pre_llm_call", "post_llm_call", "on_session_end", "pre_tool_call", "post_tool_call",
    "on_human_input_request", "on_human_input_resolved", "on_session_prompt", "on_session_prompt_settled",
)

# How long something is held before it is sent.
HOLD = 6.0
# Tools that put a card in front of the person and wait for it. Hermes says nothing when they
# do, so one that is still going this long after it began is taken to be waiting: connecting an
# account, and a skill whose loading asks for a key. Otherwise they take no time.
WAITING_TOOLS = {"manage_connections": "connect", "manage_catalog": "connect", "skill_view": "secret"}
TOOL_HOLD = 10.0
# The relay's kind for each thing a bot waits for.
# An elicitation is a connected tool's own question, which the app shows as it does the bot's.
KINDS = {"approval": "approval", "clarify": "clarify", "elicitation": "clarify", "sudo": "input", "secret": "input", "connect": "input"}

_MOST_REPLIES = 1024


def _never_raises(hook: Callable[..., None]) -> Callable[..., None]:
    @functools.wraps(hook)
    def safely(self: Push, **said: Any) -> None:
        try:
            hook(self, **said)
        except Exception as error:
            logger.warning("hermes-bot-push: %s failed (%s)", hook.__name__, type(error).__name__)

    return safely


class Push:
    #: How one copy of this plugin knows another's hooks (see scopes.py).
    is_hermes_bot_push = True

    def __init__(
        self, *, later: Optional[Later] = None, sender: Optional[Sender] = None,
        relay: Callable[[], str] = relay_url, home: Callable[[], Path] = chats.current_home,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._later = Later() if later is None else later
        self._sender = Sender() if sender is None else sender
        self._relay = relay
        self._home = home
        self._clock = clock
        # What each bot has just said, until its turn is over.
        self._replies: OrderedDict[str, tuple[Any, Any]] = OrderedDict()

    def close(self) -> None:
        self._later.close()
        self._sender.close()

    # -- turns

    @_never_raises
    def pre_llm_call(self, *, session_id: str = "", **_: Any) -> None:
        self._replies.pop(session_id, None)
        # Answering again already: what it said just now is not its last word.
        self._later.cancel(lambda key: key == ("turn", session_id))

    @_never_raises
    def post_llm_call(self, *, session_id: str = "", user_message: Any = "", assistant_response: Any = "", **_: Any) -> None:
        self._replies[session_id] = (user_message, assistant_response)
        while len(self._replies) > _MOST_REPLIES:
            self._replies.popitem(last=False)

    @_never_raises
    def on_session_end(self, *, session_id: str = "", completed: bool = False, interrupted: bool = False,
                       failed: bool = False, turn_id: str = "", **_: Any) -> None:
        said = self._replies.pop(session_id, None)
        # A tool that was stopped does not say it is over.
        self._later.cancel(lambda key: key[:2] == ("tool", session_id))
        if interrupted or not session_id:
            return
        about = f"{session_id}:{turn_id or self._clock()}"
        if failed:
            self._hold(("turn", session_id), HOLD, "turn_error", about, (session_id,), words.FAILED)
        elif completed and said is not None:
            asked, reply = said[0], words.as_text(said[1])
            if not reply.strip() or is_silence(reply) or words.is_from_a_bot(asked):
                return
            self._hold(("turn", session_id), HOLD, "reply", about, (session_id,), words.reply(without_trailing_marker(reply)))

    # -- waiting

    @_never_raises
    def on_human_input_request(self, *, kind: str = "", request_id: str = "", session_id: str = "", session_key: str = "", **_: Any) -> None:
        if kind in KINDS:
            self._hold(("asked", request_id), HOLD, KINDS[kind], request_id, (session_id, session_key), words.WAITING[kind])

    @_never_raises
    def on_human_input_resolved(self, *, request_id: str = "", **_: Any) -> None:
        self._later.cancel(lambda key: key == ("asked", request_id))

    @_never_raises
    def on_session_prompt(self, *, kind: str = "", prompt_id: str = "", session_id: str = "", **_: Any) -> None:
        # The rest of what comes this way comes by on_human_input_request too.
        if kind == "secret":
            self._hold(("asked", prompt_id), HOLD, KINDS[kind], prompt_id, (session_id,), words.WAITING[kind])

    @_never_raises
    def on_session_prompt_settled(self, *, prompt_id: str = "", **_: Any) -> None:
        self._later.cancel(lambda key: key == ("asked", prompt_id))

    @_never_raises
    def pre_tool_call(self, *, tool_name: str = "", session_id: str = "", tool_call_id: str = "", **_: Any) -> None:
        if tool_name in WAITING_TOOLS:
            what = WAITING_TOOLS[tool_name]
            self._hold(("tool", session_id, tool_call_id), TOOL_HOLD, KINDS[what], f"{session_id}:{tool_call_id}", (session_id,), words.WAITING[what])

    @_never_raises
    def post_tool_call(self, *, tool_name: str = "", session_id: str = "", tool_call_id: str = "", **_: Any) -> None:
        if tool_name in WAITING_TOOLS:
            self._later.cancel(lambda key: key == ("tool", session_id, tool_call_id))

    # -- sending

    def _hold(self, key: tuple[str, ...], delay: float, kind: str, about: str, sessions: tuple[str, ...], body: str) -> None:
        # Whose hook this is can only be told now, while it runs.
        home = self._home()
        self._later.after(delay, key, lambda: self._notify(home, kind, about, sessions, body))

    def _notify(self, home: Path, kind: str, about: str, sessions: tuple[str, ...], body: str) -> None:
        relay = self._relay()
        if not relay or not keys.is_paired():
            return
        chat = chats.find(home, *sessions)
        if chat is None:
            return
        if kind in ("reply", "turn_error"):
            # What bots say in a group among themselves is not said to the person.
            if chat.is_read or chat.is_group:
                return
        elif chat.is_group and kind != "approval":
            return
        self._send(relay, kind, about, chat, body)

    def _send(self, relay: str, kind: str, about: str, chat: Chat, body: str) -> None:
        # Read each time: the person may have removed them, and a phone been given new ones.
        mine = keys.load_or_make_keys()
        said = {"v": 1, "title": words.title(chat.title), "body": body, "to": chat.to}
        if chat.root:
            said["root"] = chat.root
        event = {
            "v": 1, "kind": kind,
            "event_id": sealing.opaque_id("event", f"{kind}:{about}", mine),
            "thread_id": sealing.opaque_id("thread", chat.to, mine),
            # A bot's newest takes the place of its last.
            "collapse_id": sealing.opaque_id("collapse", chat.to, mine),
            "sent_at": int(self._clock()),
            "sealed": sealing.seal(said, mine),
        }
        asked = self._clock()

        def answered(word: str) -> None:
            if word == "no_devices":
                keys.note_no_phones(asked)

        self._sender.send(f"{relay}/installs/{mine.install_key}/notify", event, answered)
