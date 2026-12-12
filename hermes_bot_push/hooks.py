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
import threading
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
            # Hooks on different threads share the reply cache and enqueue work in that order.
            # File access and sends stay on Later and Sender, outside this lock.
            with self._lock:
                hook(self, **said)
        except Exception as error:
            logger.warning("hermes-bot-push: %s failed (%s)", hook.__name__, type(error).__name__)

    return safely


class Push:
    #: How one copy of this plugin knows another's hooks (see scopes.py).
    is_hermes_bot_push = True

    def __init__(
        self, *, later: Optional[Later] = None, sender: Optional[Sender] = None,
        activity_sender: Optional[Sender] = None,
        relay: Callable[[], str] = relay_url, home: Callable[[], Path] = chats.current_home,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._lock = threading.RLock()
        self._later = Later() if later is None else later
        self._sender = Sender() if sender is None else sender
        # An activity retry must not hold up a banner.
        self._activities = activity_sender if activity_sender is not None else (Sender() if sender is None else sender)
        self._relay = relay
        self._home = home
        self._clock = clock
        # What each bot has just said, until its turn is over.
        self._replies: OrderedDict[str, tuple[Any, Any]] = OrderedDict()
        # Only Later touches these. Resolutions can arrive with just a request id.
        self._waiting: OrderedDict[tuple[str, ...], str] = OrderedDict()
        self._last_change = 0

    def close(self) -> None:
        self._later.close()
        self._sender.close()
        if self._activities is not self._sender:
            self._activities.close()

    # -- turns

    @_never_raises
    def pre_llm_call(self, *, session_id: str = "", **_: Any) -> None:
        self._replies.pop(session_id, None)
        # Answering again already: what it said just now is not its last word.
        self._later.cancel(lambda key: key in (("turn", session_id), ("interrupt", session_id)))

    @_never_raises
    def post_llm_call(self, *, session_id: str = "", user_message: Any = "", assistant_response: Any = "", **_: Any) -> None:
        self._replies[session_id] = (user_message, assistant_response)
        while len(self._replies) > _MOST_REPLIES:
            self._replies.popitem(last=False)

    @_never_raises
    def on_session_end(self, *, session_id: str = "", completed: bool = False, interrupted: bool = False,
                       failed: bool = False, turn_id: str = "", **_: Any) -> None:
        said = self._replies.pop(session_id, None)
        if not session_id:
            return
        # A stopped tool or prompt need not settle. Never send a held question after its turn.
        self._later.cancel(lambda key: key[:2] == ("tool", session_id) or
                           (key[0] == "asked" and session_id in key[2:]))
        if interrupted or failed or completed:
            phase = "stopped" if interrupted else "failed" if failed else "finished"
            home, at = self._home(), self._clock()
            # A redirect interrupts the old turn just before the next pre_llm_call.
            # Let the next call cancel the stop, preserving the activity through the handoff.
            key = ("interrupt", session_id) if interrupted else ("end", object())
            self._later.after(HOLD if interrupted else 0, key, lambda: self._end(home, session_id, phase, at))
        if interrupted:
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
            self._hold(("asked", request_id, session_id, session_key), HOLD, KINDS[kind], request_id, (session_id, session_key), words.WAITING[kind])

    @_never_raises
    def on_human_input_resolved(self, *, request_id: str = "", **_: Any) -> None:
        self._resolved(("asked", request_id))

    @_never_raises
    def on_session_prompt(self, *, kind: str = "", prompt_id: str = "", session_id: str = "", **_: Any) -> None:
        # The rest of what comes this way comes by on_human_input_request too.
        if kind == "secret":
            self._hold(("asked", prompt_id, session_id), HOLD, KINDS[kind], prompt_id, (session_id,), words.WAITING[kind])

    @_never_raises
    def on_session_prompt_settled(self, *, prompt_id: str = "", **_: Any) -> None:
        self._resolved(("asked", prompt_id))

    @_never_raises
    def pre_tool_call(self, *, tool_name: str = "", session_id: str = "", tool_call_id: str = "", **_: Any) -> None:
        if tool_name in WAITING_TOOLS:
            what = WAITING_TOOLS[tool_name]
            self._hold(("tool", session_id, tool_call_id), TOOL_HOLD, KINDS[what], f"{session_id}:{tool_call_id}", (session_id,), words.WAITING[what])

    @_never_raises
    def post_tool_call(self, *, tool_name: str = "", session_id: str = "", tool_call_id: str = "", **_: Any) -> None:
        if tool_name in WAITING_TOOLS:
            self._resolved(("tool", session_id, tool_call_id))

    # -- Live Activities. The phone starts one in the working state. Only changes go over
    # the wire. An individual bot's turn cannot say whether a whole group has finished.

    def _resolved(self, key: tuple[str, ...]) -> None:
        self._later.cancel(lambda held: held[:len(key)] == key)
        at = self._clock()

        def resume() -> None:
            to = self._waiting.pop(key, None)
            if to and to not in self._waiting.values() and keys.is_paired():
                self._change(to, "working", at)

        self._later.after(0, ("resume", object()), resume)

    def _end(self, home: Path, session: str, phase: str, at: float) -> None:
        if not keys.is_paired():
            return
        chat = chats.find(home, session)
        if chat is None or chat.is_group:
            return
        for key in [key for key, to in self._waiting.items() if to == chat.to]:
            del self._waiting[key]
        self._change(chat.to, phase, at)

    def _change(self, to: str, phase: str, at: float) -> None:
        relay = self._relay()
        if not relay:
            return
        self._activity(relay, keys.load_or_make_keys(), to, phase, at)

    # -- sending

    def _hold(self, key: tuple[str, ...], delay: float, kind: str, about: str, sessions: tuple[str, ...], body: str) -> None:
        # Whose hook this is can only be told now, while it runs.
        home = self._home()
        if key[0] == "asked":
            # A prompt heard through two hooks is still one question.
            self._later.cancel(lambda held: held[:2] == key[:2])
        self._later.after(delay, key, lambda: self._notify(home, key, kind, about, sessions, body))

    def _notify(self, home: Path, key: tuple[str, ...], kind: str, about: str, sessions: tuple[str, ...], body: str) -> None:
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
        mine = keys.load_or_make_keys()
        self._send(relay, mine, kind, about, chat, body, request=about if key[0] == "asked" else "")
        if key[0] in ("asked", "tool"):
            already_waiting = chat.to in self._waiting.values()
            self._waiting[key[:2] if key[0] == "asked" else key] = chat.to
            while len(self._waiting) > _MOST_REPLIES:
                self._waiting.popitem(last=False)
            if already_waiting:
                return
            self._activity(relay, mine, chat.to, "waiting", self._clock())

    def _activity(self, relay: str, mine: keys.Keys, to: str, phase: str, at: float) -> None:
        self._last_change = max(int(at * 1000), self._last_change + 1)
        self._post(self._activities, relay, mine, {
            "v": 1, "kind": "activity", "phase": phase, "changed_at": self._last_change,
            "thread_id": sealing.opaque_id("thread", to, mine),
        })

    def _send(self, relay: str, mine: keys.Keys, kind: str, about: str, chat: Chat, body: str, request: str) -> None:
        said = {"v": 1, "title": words.title(chat.title), "body": body, "to": chat.to}
        if chat.root:
            said["root"] = chat.root
        # A malformed id must not crowd the rest of a banner out of Apple's payload.
        if isinstance(request, str) and request and len(request.encode("utf-8")) <= 512:
            said["request"] = request
        event = {
            "v": 1, "kind": kind,
            "event_id": sealing.opaque_id("event", f"{kind}:{about}", mine),
            "thread_id": sealing.opaque_id("thread", chat.to, mine),
            # A bot's newest takes the place of its last.
            "collapse_id": sealing.opaque_id("collapse", chat.to, mine),
            "sent_at": int(self._clock()),
            "sealed": sealing.seal(said, mine),
        }
        self._post(self._sender, relay, mine, event)

    def _post(self, sender: Sender, relay: str, mine: keys.Keys, event: dict[str, Any]) -> None:
        asked = self._clock()

        def answered(word: str) -> None:
            if word == "no_devices":
                keys.note_no_phones(asked)

        sender.send(f"{relay}/installs/{mine.install_key}/notify", event, answered)
