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
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from . import chats, keys, sealing, words
from .chats import Chat
from .later import Later
from .relay import Sender, relay_url
from .silence import is_silence, routine_silence, without_trailing_marker

logger = logging.getLogger("hermes_bot_push")

# Kept separate from the system prompt and scoped to one submitting client.
# Hermes can replay earlier turns, including their model-only context.
COMMUNICATION = """For this Hermie turn only, keep your own voice and follow the person's preferences.
Answer quick questions directly. During longer work, share short updates at meaningful milestones.
Say what the person will notice, like “I’m checking whether those dates work with your calendar.”
After an action, lead with the verified result in a sentence or two. Leave out the implementation report
unless requested. Say what failed, what remains uncertain, and what the person can do next when relevant.
For research, explanations or technical questions, lead with the answer and give the depth and evidence needed."""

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


@dataclass(frozen=True)
class _Reply:
    turn_id: str
    routine: bool
    response: Any = None

    def matches(self, turn_id: str) -> bool:
        # Some versions omit the id on the initial pre-hook. A known id
        # must still win over a late completion from an earlier turn.
        return self.turn_id == turn_id or (self.routine and not self.turn_id and self.response is None)


def _muted(session_id: str) -> bool:
    # The owning gateway can mute a diagnostic notice while it runs a real chat turn.
    try:
        from agent.notification_presentation import event_presentation_muted
    except ImportError:
        return False
    return event_presentation_muted("message.complete", session_id)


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
        turn_client: Optional[Callable[[], Any]] = None,
    ) -> None:
        self._lock = threading.RLock()
        self._later = Later() if later is None else later
        self._sender = Sender() if sender is None else sender
        # An activity retry must not hold up a banner.
        self._activities = activity_sender if activity_sender is not None else (Sender() if sender is None else sender)
        self._relay = relay
        self._home = home
        self._clock = clock
        self._turn_client = turn_client
        # The manager can serve many profiles. Session ids are local to each one's database.
        self._replies: OrderedDict[tuple[Path, str], _Reply] = OrderedDict()
        # Only Later touches these. Resolutions can arrive with just a request id.
        self._waiting: OrderedDict[tuple[str, ...], str] = OrderedDict()
        self._last_change = 0

    def close(self) -> None:
        self._later.close()
        self._sender.close()
        if self._activities is not self._sender:
            self._activities.close()

    # -- turns

    def pre_llm_call(self, *, session_id: str = "", platform: str = "", user_message: Any = "",
                     turn_id: str = "", **_: Any) -> Optional[dict[str, str]]:
        if not session_id or platform == "cron":
            return None
        self._begin_reply(session_id=session_id, user_message=user_message, turn_id=turn_id)
        # Ask in the hook's own turn context, outside the notification lock.
        # A client label can suggest tone only. Never infer it from the session
        # creator, a previous turn, or a marker in untrusted message text.
        # Hermes excludes delegated children in turn_client(). A session
        # lineage by itself does not tell us who submitted this turn.
        if self._turn_client is None:
            return None
        try:
            client = self._turn_client()
            if isinstance(client, dict) and client.get("name") == "hermie":
                if not words.is_routine(user_message) and not words.is_from_a_bot(user_message):
                    return {"context": COMMUNICATION}
        except Exception:
            # Older or isolated hosts may not expose attribution.
            pass
        return None

    @_never_raises
    def _begin_reply(self, *, session_id: str, user_message: Any, turn_id: str) -> None:
        home = self._home()
        self._replies.pop((home, session_id), None)
        # A failed turn need not reach post_llm_call. Keep no job name or raw output.
        routine = words.is_routine(user_message)
        if routine:
            self._remember(home, session_id, _Reply(turn_id, routine=True))
        # A redirected reply is superseded. An independent refresh may stay silent, so
        # replace a held reply only once that refresh actually has something to say.
        pending = ("interrupt",) if routine else ("turn", "interrupt")
        self._later.cancel(lambda key: key[0] in pending and key[1:] == (str(home), session_id))

    @_never_raises
    def post_llm_call(self, *, session_id: str = "", user_message: Any = "", assistant_response: Any = "",
                      turn_id: str = "", platform: str = "", **_: Any) -> None:
        if not session_id or platform == "cron":
            return
        home = self._home()
        previous = self._replies.get((home, session_id))
        routine = (previous and previous.matches(turn_id) and previous.routine) or words.is_routine(user_message)
        response = None if words.is_from_a_bot(user_message) else assistant_response
        self._remember(home, session_id, _Reply(turn_id, routine, response))

    def _remember(self, home: Path, session_id: str, reply: _Reply) -> None:
        self._replies[home, session_id] = reply
        while len(self._replies) > _MOST_REPLIES:
            self._replies.popitem(last=False)

    @_never_raises
    def on_session_end(self, *, session_id: str = "", completed: bool = False, interrupted: bool = False,
                       failed: bool = False, turn_id: str = "", platform: str = "", task_id: str = "", **_: Any) -> None:
        # Cron's worker runs before Hermes decides whether and where to deliver. Only the
        # receiving Bot Chat's own turn has a reply a tap can open.
        if not session_id or platform == "cron":
            return
        home = self._home()
        said = self._replies.get((home, session_id))
        if said is not None:
            if not said.matches(turn_id):
                return
            del self._replies[home, session_id]
        routine = said is not None and said.routine
        # A stopped tool or prompt need not settle. Never send a held question after its turn.
        self._later.cancel(lambda key: key[:2] == ("tool", session_id) or
                           (key[0] == "asked" and session_id in key[2:]))
        if interrupted or failed or completed:
            phase = "stopped" if interrupted else "failed" if failed else "finished"
            at = self._clock()
            # A redirect interrupts the old turn just before the next pre_llm_call.
            # Let the next call cancel the stop, preserving the activity through the handoff.
            key = ("interrupt", str(home), session_id) if interrupted else ("end", object())
            self._later.after(HOLD if interrupted else 0, key, lambda: self._end(home, session_id, phase, at, routine))
        if interrupted or (routine and _muted(task_id or session_id)):
            return
        about = f"{session_id}:{turn_id or self._clock()}"
        if routine:
            about = f"routine:{chats.profile_of(home)}:{about}"
        if failed:
            kind, body = "turn_error", words.FAILED
        elif completed and said is not None:
            reply = words.as_text(said.response)
            if not reply.strip() or is_silence(reply):
                return
            kind, body = "reply", words.reply(without_trailing_marker(reply))
            if routine and (routine_silence(reply) or words.routine_acknowledgement(body)):
                return
        else:
            return
        key = ("turn", str(home), session_id)
        self._later.after(HOLD, key, lambda: self._notify(home, key, kind, about, (session_id,), body, routine=routine))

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

    def _end(self, home: Path, session: str, phase: str, at: float, routine: bool) -> None:
        if not keys.is_paired():
            return
        chat = chats.find(home, session, exact=routine, routine=routine)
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

    def _notify(self, home: Path, key: tuple[str, ...], kind: str, about: str, sessions: tuple[str, ...], body: str,
                *, routine: bool = False) -> None:
        relay = self._relay()
        if not relay or not keys.is_paired():
            return
        chat = chats.find(home, *sessions, exact=key[0] == "turn", routine=routine)
        if chat is None:
            return
        if kind in ("reply", "turn_error"):
            # What bots say in a group among themselves is not said to the person.
            if chat.is_read or chat.is_group:
                return
        elif chat.is_group and kind != "approval":
            return
        mine = keys.load_or_make_keys()
        self._send(relay, mine, kind, about, chat, body, request=about if key[0] == "asked" else "",
                   require_sealed=routine)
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

    def _send(self, relay: str, mine: keys.Keys, kind: str, about: str, chat: Chat, body: str, request: str,
              *, require_sealed: bool = False) -> None:
        said = {"v": 1, "title": words.title(chat.title), "body": body, "to": chat.to}
        if chat.root:
            said["root"] = chat.root
        # A malformed id must not crowd the rest of a banner out of Apple's payload.
        if isinstance(request, str) and request and len(request.encode("utf-8")) <= 512:
            said["request"] = request
        sealed = sealing.seal(said, mine)
        if require_sealed and sealed is None:
            return
        event = {
            "v": 1, "kind": kind,
            "event_id": sealing.opaque_id("event", f"{kind}:{about}", mine),
            "thread_id": sealing.opaque_id("thread", chat.to, mine),
            # A bot's newest takes the place of its last.
            "collapse_id": sealing.opaque_id("collapse", chat.to, mine),
            "sent_at": int(self._clock()),
            "sealed": sealed,
        }
        self._post(self._sender, relay, mine, event)

    def _post(self, sender: Sender, relay: str, mine: keys.Keys, event: dict[str, Any]) -> None:
        asked = self._clock()

        def answered(word: str) -> None:
            if word == "no_devices":
                keys.note_no_phones(asked)

        sender.send(f"{relay}/installs/{mine.install_key}/notify", event, answered)
