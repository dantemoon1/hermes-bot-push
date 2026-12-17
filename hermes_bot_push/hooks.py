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
from .shared import SharedState, isolated_state, register_wait_listener, shared_state, unregister_wait_listener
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
# Bounded checks for delayed room settlement after the last member session ends.
GROUP_END_DELAYS = (HOLD, 9.0, 15.0)
# A long turn's live activity is refreshed at this interval so the relay's stale-date does not expire.
KEEPALIVE = 600.0
# Tools that put a card in front of the person and wait for it. Hermes says nothing when they
# do, so one that is still going this long after it began is taken to be waiting: connecting an
# account, and a skill whose loading asks for a key. Otherwise they take no time.
WAITING_TOOLS = {
    "manage_connections": "connect",
    "manage_catalog": "connect",
    "skill_view": "secret",
    "hermie_phone": "phone",
}
TOOL_HOLD = 10.0
# The relay's kind for each thing a bot waits for.
# An elicitation is a connected tool's own question, which the app shows as it does the bot's.
KINDS = {
    "approval": "approval", "clarify": "clarify", "elicitation": "clarify", "sudo": "input",
    "secret": "input", "connect": "input", "phone": "input", "checkout_cvc": "input",
    "vault.unlock_prompt": "input", "vault.code": "input", "vault.save_login": "input",
}
# Prompts reported through on_session_prompt. For kinds Hermes also emits through
# on_human_input_request (sudo, clarify), on_session_prompt carries the answerable prompt_id
# that Hermie uses to focus the decision card on tap, so _hold deduplicates and prefers it.
SESSION_PROMPT_KINDS = frozenset({"secret", "sudo", "clarify", "vault.unlock_prompt", "vault.code", "vault.save_login"})
_DUAL_HOOK_KINDS = frozenset({"sudo", "clarify"})

_MOST_REPLIES = 1024


@dataclass(frozen=True)
class _Reply:
    turn_id: str
    routine: bool
    response: Any = None
    # The start of what was asked: enough to tell the app's own action requests.
    asked: str = ""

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


def _state_for_root() -> SharedState:
    try:
        return shared_state(str(keys.hermes_root().resolve()))
    except Exception:
        return isolated_state()


class Push:
    #: How one copy of this plugin knows another's hooks (see scopes.py).
    is_hermes_bot_push = True

    def __init__(
        self, *, later: Optional[Later] = None, sender: Optional[Sender] = None,
        activity_sender: Optional[Sender] = None,
        relay: Callable[[], str] = relay_url, home: Callable[[], Path] = chats.current_home,
        clock: Callable[[], float] = time.time,
        turn_client: Optional[Callable[[], Any]] = None,
        shared_state: Optional[SharedState] = None,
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
        # Shared across every profile's copy of this plugin in this process, keyed by Hermes's root.
        self._state = shared_state if shared_state is not None else _state_for_root()
        self._own_turns: set[tuple[str, str]] = set()
        # The manager can serve many profiles. Session ids are local to each one's database.
        self._replies: OrderedDict[tuple[Path, str], _Reply] = OrderedDict()
        register_wait_listener(id(self), self._home, self._on_device_wait)

    @property
    def _waiting(self) -> OrderedDict[tuple[str, ...], str]:
        return self._state.waiting

    @property
    def _last_change(self) -> int:
        return self._state.last_change

    @_last_change.setter
    def _last_change(self, value: int) -> None:
        self._state.last_change = value

    def close(self) -> None:
        unregister_wait_listener(id(self))
        state = self._state
        with state.lock:
            for key in list(self._own_turns):
                turn = state.turns.pop(key, None)
                if turn is not None:
                    turn["active"] = False
        self._own_turns.clear()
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
        # A failed turn need not reach post_llm_call. Keep no job name or raw output,
        # but remember an app action or card-Space request prefix so a failure still links the card.
        routine = words.is_routine(user_message)
        asked_prefix = words.as_text(user_message)[:200]
        is_private_turn = words.private(asked_prefix, "") is not None
        if routine or is_private_turn:
            self._remember(home, session_id, _Reply(turn_id, routine=routine, asked=asked_prefix if is_private_turn else ""))
        # A redirected reply is superseded. An independent refresh may stay silent, so
        # replace a held reply only once that refresh actually has something to say.
        pending = ("interrupt",) if routine else ("turn", "interrupt")
        self._later.cancel(lambda key: key[0] in pending and key[1:] == (str(home), session_id))
        self._cancel_group_end_for(home, session_id)
        self._start_turn(home, session_id, routine)

    @_never_raises
    def post_llm_call(self, *, session_id: str = "", user_message: Any = "", assistant_response: Any = "",
                      turn_id: str = "", platform: str = "", **_: Any) -> None:
        if not session_id or platform == "cron":
            return
        home = self._home()
        previous = self._replies.get((home, session_id))
        routine = (previous and previous.matches(turn_id) and previous.routine) or words.is_routine(user_message)
        response = None if words.is_from_a_bot(user_message) else assistant_response
        asked = words.as_text(user_message)[:200]
        self._remember(home, session_id, _Reply(turn_id, routine, response, asked))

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
        # Stop any keepalive and clear waits this ended session left open.
        self._end_turn(home, session_id)
        self._forget_pending_waits(str(home), session_id)
        room = self._group_room(home, session_id)
        if room:
            self._forget_session_waits(home, session_id, skip_resolving=True)
            self._schedule_group_end(home, room, session_id)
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
        card = ""
        if failed:
            kind, body = "turn_error", words.FAILED
            shown = words.private(said.asked, "") if said is not None else None
            card = shown[1] if shown else ""
        elif completed and said is not None:
            reply = words.as_text(said.response)
            if not reply.strip() or is_silence(reply):
                return
            kind, body = "reply", words.reply(without_trailing_marker(reply))
            if routine and (routine_silence(reply) or words.routine_acknowledgement(body)):
                return
            # Totals, addresses and order numbers never reach a locked phone.
            shown = words.private(said.asked, reply)
            if shown:
                body, card = shown
        else:
            return
        key = ("turn", str(home), session_id)
        self._later.after(HOLD, key, lambda: self._notify(home, key, kind, about, (session_id,), body,
                                                          routine=routine, card=card))

    # -- long-turn keepalive and group completion

    def _turn_key(self, home: Path | str, session_id: str) -> tuple[str, str]:
        return (str(home), session_id)

    def _start_turn(self, home: Path, session_id: str, routine: bool) -> None:
        state = self._state
        home_key, key = str(home), self._turn_key(home, session_id)
        with state.lock:
            state.turn_seq += 1
            token = state.turn_seq
            state.turns[key] = {
                "active": True, "waiting": False, "routine": bool(routine),
                "token": token, "due_at": self._clock() + KEEPALIVE,
            }
        self._own_turns.add(key)
        self._later.cancel(lambda job: job[:3] == ("keepalive", home_key, session_id))
        self._later.after(KEEPALIVE, ("keepalive", home_key, session_id),
                          lambda: self._keepalive(home, session_id, token))

    def _end_turn(self, home: Path, session_id: str) -> None:
        state = self._state
        home_key = str(home)
        key = (home_key, session_id)
        with state.lock:
            turn = state.turns.pop(key, None)
            if turn is not None:
                turn["active"] = False
        self._own_turns.discard(key)
        self._later.cancel(lambda job: job[:3] == ("keepalive", home_key, session_id))

    def _arm_keepalive(self, home_key: str, session_id: str, delay: float) -> None:
        state = self._state
        now = self._clock()
        with state.lock:
            turn = state.turns.get((home_key, session_id))
            if not turn or not turn.get("active") or turn.get("waiting"):
                return
            state.turn_seq += 1
            token = state.turn_seq
            turn["token"] = token
            turn["due_at"] = now + delay
        home = Path(home_key)
        self._later.cancel(lambda job: job[:3] == ("keepalive", home_key, session_id))
        self._later.after(delay, ("keepalive", home_key, session_id),
                          lambda: self._keepalive(home, session_id, token))

    def _keepalive(self, home: Path, session_id: str, token: int) -> None:
        state = self._state
        home_key = str(home)
        key = (home_key, session_id)
        with state.lock:
            turn = state.turns.get(key)
            if not turn or turn.get("token") != token or not turn.get("active") or turn.get("waiting"):
                return
            due = float(turn.get("due_at") or 0)
            routine = bool(turn.get("routine"))
        now = self._clock()
        if now < due:
            # A fake clock has not reached the interval yet: keep the same deadline.
            self._arm_keepalive(home_key, session_id, max(0.0, due - now))
            return
        if not keys.is_paired():
            return
        chat = chats.find(home, session_id, exact=routine, routine=routine)
        if chat is None:
            # A transient read miss must not disable keepalive for an active turn.
            self._arm_keepalive(home_key, session_id, KEEPALIVE)
            return
        pending = False
        with state.lock:
            turn = state.turns.get(key)
            if not turn or turn.get("token") != token or not turn.get("active") or turn.get("waiting"):
                return
            if any(address == chat.to for address in state.waiting.values()):
                # Another member in this group is waiting; keep the timer armed so keepalives
                # resume automatically once that wait settles.
                waiting_elsewhere = True
            else:
                waiting_elsewhere = False
                pending = any(
                    owner == home_key and session_id in sessions
                    for owner, sessions, _, _ in state.pending_waits.values()
                )
        if waiting_elsewhere or pending:
            self._arm_keepalive(home_key, session_id, KEEPALIVE)
            return
        self._change(chat.to, "working", self._clock())
        with state.lock:
            turn = state.turns.get(key)
            still = bool(turn and turn.get("token") == token and turn.get("active") and not turn.get("waiting"))
        if still:
            self._arm_keepalive(home_key, session_id, KEEPALIVE)

    def _mark_turn_waiting(self, home_key: str, sessions: tuple[str, ...]) -> None:
        state = self._state
        named = tuple(str(session) for session in sessions if session)
        with state.lock:
            for session in named:
                turn = state.turns.get((home_key, session))
                if turn and turn.get("active"):
                    turn["waiting"] = True
                    turn["token"] = None
        self._later.cancel(lambda job: job[0] == "keepalive" and job[1] == home_key and job[2] in named)

    def _cancel_group_end_for(self, home: Path, session_id: str) -> None:
        state = self._state
        with state.lock:
            if not state.group_checks:
                return
        try:
            chat = chats.find(home, session_id)
        except Exception:
            chat = None
        if chat is None or not chat.is_group:
            return
        room = chat.to.split(":", 1)[1]
        with state.lock:
            state.group_pending_end.discard(room)
            pending = room in state.group_checks
            if pending:
                state.group_checks.pop(room, None)
                state.group_ended.pop(room, None)
        if pending:
            self._later.cancel(lambda key: key == ("group-end", room))

    def _group_room(self, home: Path, session_id: str) -> str:
        try:
            chat = chats.find(home, session_id)
        except Exception:
            return ""
        if chat is None or not chat.is_group:
            return ""
        return chat.to.split(":", 1)[1]

    def _schedule_group_end(self, home: Path, room: str, session_id: str = "", *, attempt: int = 0) -> None:
        state = self._state
        with state.lock:
            state.group_check_seq += 1
            token = state.group_check_seq
            state.group_checks[room] = token
            if session_id:
                state.group_ended.setdefault(room, set()).add((str(home), session_id))
        delay = GROUP_END_DELAYS[min(attempt, len(GROUP_END_DELAYS) - 1)]
        self._later.cancel(lambda key: key == ("group-end", room))
        self._later.after(delay, ("group-end", room), lambda: self._check_group_end(home, room, token, attempt))

    def _check_group_end(self, home: Path, room: str, token: int, attempt: int = 0) -> None:
        state = self._state
        with state.lock:
            if state.group_checks.get(room) != token:
                return
            ended = list(state.group_ended.pop(room, ()))
        for home_key, session_id in ended:
            self._forget_waits_by_key(home_key, session_id)
        if not keys.is_paired():
            with state.lock:
                if state.group_checks.get(room) == token:
                    state.group_checks.pop(room, None)
                    state.group_pending_end.discard(room)
            return
        phase = chats.room_end_phase(room)
        if phase not in ("finished", "stopped"):
            if attempt + 1 < len(GROUP_END_DELAYS):
                with state.lock:
                    still_mine = state.group_checks.get(room) == token
                if still_mine:
                    next_delay = GROUP_END_DELAYS[attempt + 1]
                    self._later.after(
                        next_delay, ("group-end", room),
                        lambda: self._check_group_end(home, room, token, attempt + 1),
                    )
                    return
            with state.lock:
                if state.group_checks.get(room) == token:
                    state.group_checks.pop(room, None)
            return
        address = f"group:{room}"
        with state.lock:
            if state.group_checks.get(room) != token:
                return
            if any(to == address for to in state.waiting.values()):
                # Re-check once the open group wait resolves.
                state.group_pending_end.add(room)
                state.group_checks.pop(room, None)
                return
            state.group_pending_end.discard(room)
            state.group_checks.pop(room, None)
        self._change(address, phase, self._clock())

    # -- waiting

    @_never_raises
    def on_human_input_request(self, *, kind: str = "", request_id: str = "", session_id: str = "", session_key: str = "", **_: Any) -> None:
        if kind in KINDS:
            self._hold(("asked", request_id, session_id, session_key), HOLD, KINDS[kind], request_id,
                       (session_id, session_key), words.WAITING[kind], wait_kind=kind, source="input")

    @_never_raises
    def on_human_input_resolved(self, *, request_id: str = "", **_: Any) -> None:
        self._resolved(("asked", request_id))

    @_never_raises
    def on_session_prompt(self, *, kind: str = "", prompt_id: str = "", session_id: str = "", **_: Any) -> None:
        if kind in SESSION_PROMPT_KINDS:
            self._hold(("asked", prompt_id, session_id), HOLD, KINDS[kind], prompt_id, (session_id,),
                       words.WAITING[kind], wait_kind=kind, source="prompt")

    @_never_raises
    def on_session_prompt_settled(self, *, prompt_id: str = "", **_: Any) -> None:
        self._resolved(("asked", prompt_id))

    @_never_raises
    def _on_device_wait(self, *, kind: str = "", request_id: str = "", session_id: str = "", waiting: bool = False, **_: Any) -> None:
        if waiting:
            if kind in KINDS and request_id and session_id:
                self._hold(("tool", session_id, f"device:{request_id}"), HOLD, KINDS[kind], f"{session_id}:device:{request_id}",
                           (session_id,), words.WAITING[kind], wait_kind=kind, source="device")
        elif request_id and session_id:
            self._resolved(("tool", session_id, f"device:{request_id}"))

    @_never_raises
    def pre_tool_call(self, *, tool_name: str = "", args: Any = None, session_id: str = "", tool_call_id: str = "", **_: Any) -> None:
        what = WAITING_TOOLS.get(tool_name)
        if what is not None:
            self._hold(("tool", session_id, tool_call_id), TOOL_HOLD, KINDS[what], f"{session_id}:{tool_call_id}",
                       (session_id,), words.WAITING[what], wait_kind=what, source="tool")

    @_never_raises
    def post_tool_call(self, *, tool_name: str = "", session_id: str = "", tool_call_id: str = "", **_: Any) -> None:
        if tool_name in WAITING_TOOLS:
            self._resolved(("tool", session_id, tool_call_id))

    # -- Live Activities. The phone starts one in the working state. Only changes go over
    # the wire. An individual bot's turn cannot say whether a whole group has finished.

    def _forget_session_waits(self, home: Path, session_id: str, *, skip_resolving: bool = False) -> None:
        self._forget_waits_by_key(str(home), session_id, skip_resolving=skip_resolving)

    def _forget_pending_waits(self, home_key: str, session_id: str) -> None:
        if not session_id:
            return
        state = self._state
        with state.lock:
            doomed = [
                key for key, (owner, sessions, _, _) in state.pending_waits.items()
                if owner == home_key and session_id in sessions
            ]
            for key in doomed:
                state.pending_waits.pop(key, None)

    def _forget_waits_by_key(self, home_key: str, session_id: str, *, skip_resolving: bool = False) -> None:
        if not session_id:
            return
        state = self._state
        with state.lock:
            doomed = [
                key for key, (owner, sessions, _, _) in state.wait_info.items()
                if owner == home_key and session_id in sessions
                and not (skip_resolving and key in state.resolving)
            ]
            for key in doomed:
                state.waiting.pop(key, None)
                state.wait_info.pop(key, None)
            for alias, primary in list(state.wait_aliases.items()):
                if primary in doomed:
                    state.wait_aliases.pop(alias, None)
            pending = [
                key for key, (owner, sessions, _, _) in state.pending_waits.items()
                if owner == home_key and session_id in sessions
            ]
            for key in pending:
                state.pending_waits.pop(key, None)

    def _resolved(self, key: tuple[str, ...]) -> None:
        state = self._state
        with state.lock:
            canonical = state.wait_aliases.pop(key, key)
            # Clear any alias pointing to canonical too.
            for alias, primary in list(state.wait_aliases.items()):
                if primary == canonical:
                    state.wait_aliases.pop(alias, None)
            if canonical in state.waiting:
                state.resolving.add(canonical)
        self._later.cancel(lambda held: held[:len(key)] == key or held[:len(canonical)] == canonical)
        at = self._clock()

        def resume() -> None:
            state = self._state
            recheck_room = ""
            with state.lock:
                state.resolving.discard(canonical)
                pending = state.pending_waits.pop(canonical, None)
                to = state.waiting.pop(canonical, None)
                info = state.wait_info.pop(canonical, None) or pending
                still = bool(to and to in state.waiting.values())
                if to and not still and to.startswith("group:"):
                    room = to.split(":", 1)[1]
                    if room in state.group_pending_end:
                        state.group_pending_end.discard(room)
                        recheck_room = room
            if to and not still and keys.is_paired():
                self._change(to, "working", at)
            if recheck_room:
                home_path = Path(info[0]) if info else self._home()
                self._schedule_group_end(home_path, recheck_room, attempt=0)
            if info is None:
                return
            home_key, sessions, _, _ = info
            for session in sessions:
                if not session:
                    continue
                with state.lock:
                    open_wait = any(
                        owner == home_key and session in named
                        for owner, named, _, _ in list(state.wait_info.values()) + list(state.pending_waits.values())
                    )
                    if open_wait:
                        continue
                    turn = state.turns.get((home_key, session))
                    eligible = bool(turn and turn.get("active") and turn.get("waiting"))
                    if eligible:
                        turn["waiting"] = False
                if eligible:
                    self._arm_keepalive(home_key, session, KEEPALIVE)

        self._later.after(0, ("resume", object()), resume)

    def _end(self, home: Path, session: str, phase: str, at: float, routine: bool) -> None:
        if not keys.is_paired():
            return
        chat = chats.find(home, session, exact=routine, routine=routine)
        if chat is None or chat.is_group:
            return
        state = self._state
        with state.lock:
            cleared = [key for key, to in state.waiting.items() if to == chat.to]
            for key in cleared:
                state.waiting.pop(key, None)
                state.wait_info.pop(key, None)
            for alias, primary in list(state.wait_aliases.items()):
                if primary in cleared:
                    state.wait_aliases.pop(alias, None)
        self._change(chat.to, phase, at)

    def _change(self, to: str, phase: str, at: float) -> None:
        relay = self._relay()
        if not relay:
            return
        self._activity(relay, keys.load_or_make_keys(), to, phase, at)

    # -- sending

    def _hold(self, key: tuple[str, ...], delay: float, kind: str, about: str, sessions: tuple[str, ...], body: str,
              *, wait_kind: str = "", source: str = "") -> None:
        # Whose hook this is can only be told now, while it runs.
        home = self._home()
        home_key = str(home)
        named = tuple(str(session) for session in sessions if session)
        wait_key = key[:2] if key[0] == "asked" else key
        state = self._state
        superseded: list[tuple[str, ...]] = []
        with state.lock:
            # Hermes can emit both on_human_input_request (random UUID) and on_session_prompt
            # (answerable prompt_id) for sudo and clarify. Prefer the answerable session_prompt id
            # so tapping focuses the decision card, and alias any late arrival so settling either id resolves it.
            if wait_kind in _DUAL_HOOK_KINDS and named:
                if source == "input":
                    primary = next(
                        (
                            existing_key for existing_key, (owner, existing, wkind, src)
                            in list(state.pending_waits.items()) + list(state.wait_info.items())
                            if owner == home_key and wkind == wait_kind and src == "prompt" and set(named) & set(existing)
                        ),
                        None,
                    )
                    if primary is not None:
                        state.wait_aliases[wait_key] = primary
                        return
                elif source == "prompt":
                    for old_key, (owner, existing, wkind, src) in list(state.pending_waits.items()):
                        if owner == home_key and wkind == wait_kind and src == "input" and set(named) & set(existing):
                            state.pending_waits.pop(old_key, None)
                            state.wait_aliases[old_key] = wait_key
                            superseded.append(old_key)
                    # If the human-input hook already fired a banner for this wait, alias this
                    # prompt_id to it so settling either hook clears waiting cleanly without a duplicate alert.
                    already = next(
                        (
                            existing_key for existing_key, (owner, existing, wkind, src) in state.wait_info.items()
                            if owner == home_key and wkind == wait_kind and src == "input" and set(named) & set(existing)
                        ),
                        None,
                    )
                    if already is not None:
                        state.wait_aliases[wait_key] = already
                        return
            state.pending_waits[wait_key] = (home_key, named, wait_kind, source)
        for old_key in superseded:
            self._later.cancel(lambda held, prefix=old_key: held[:len(prefix)] == prefix)
        if key[0] == "asked":
            # A prompt heard through two hooks is still one question.
            self._later.cancel(lambda held: held[:2] == key[:2])
        self._later.after(delay, key, lambda: self._notify(home, key, kind, about, sessions, body,
                                                           wait_kind=wait_kind, source=source))

    def _notify(self, home: Path, key: tuple[str, ...], kind: str, about: str, sessions: tuple[str, ...], body: str,
                *, routine: bool = False, wait_kind: str = "", source: str = "", card: str = "") -> None:
        if key[0] in ("asked", "tool"):
            wait_key = key[:2] if key[0] == "asked" else key
            with self._state.lock:
                self._state.pending_waits.pop(wait_key, None)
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
                   require_sealed=routine, card=card)
        if key[0] in ("asked", "tool"):
            wait_key = key[:2] if key[0] == "asked" else key
            state = self._state
            home_key = str(home)
            with state.lock:
                already_waiting = chat.to in state.waiting.values()
                state.waiting[wait_key] = chat.to
                state.wait_info[wait_key] = (home_key, tuple(str(session) for session in sessions if session), wait_kind, source)
                while len(state.waiting) > _MOST_REPLIES:
                    old, _ = state.waiting.popitem(last=False)
                    state.wait_info.pop(old, None)
            self._mark_turn_waiting(home_key, sessions)
            if already_waiting:
                return
            self._activity(relay, mine, chat.to, "waiting", self._clock())

    def _activity(self, relay: str, mine: keys.Keys, to: str, phase: str, at: float) -> None:
        state = self._state
        with state.lock:
            previous = state.last_changes.get(to, 0)
            changed = max(int(at * 1000), previous + 1)
            state.last_changes[to] = changed
            if len(state.last_changes) > _MOST_REPLIES:
                state.last_changes.pop(next(iter(state.last_changes)))
        self._post(self._activities, relay, mine, {
            "v": 1, "kind": "activity", "phase": phase, "changed_at": changed,
            "thread_id": sealing.opaque_id("thread", to, mine),
        })

    def _send(self, relay: str, mine: keys.Keys, kind: str, about: str, chat: Chat, body: str, request: str,
              *, require_sealed: bool = False, card: str = "") -> None:
        said = {"v": 1, "title": words.title(chat.title), "body": body, "to": chat.to}
        if chat.root:
            said["root"] = chat.root
        # A malformed id must not crowd the rest of a banner out of Apple's payload.
        if isinstance(request, str) and request and len(request.encode("utf-8")) <= 512:
            said["request"] = request
        # Which card a tap opens on. Only ever the app's own 12 hex characters.
        if words.is_card(card):
            said["card"] = card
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
