"""State shared by the plugin copies Hermes loads for each profile in one process.

Hermes loads a separate copy of a plugin for every profile, which would otherwise each keep their
own idea of what is waiting and of the last activity timestamp. One group's outstanding waits and
one monotonic clock for the relay's activity changes have to be shared across those copies.
"""

from __future__ import annotations

import sys
import threading
import types
from collections import OrderedDict
from typing import Any

_SHARED_MODULE = "hermes_bot_push._shared_state"


class SharedState:
    """Waiting prompts, pending group checks, active turns and the activity clock for one host."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        # Wait key -> chat address ("bot:<profile>", "group:<room>", "chat:<session>").
        self.waiting: OrderedDict[tuple[str, ...], str] = OrderedDict()
        # Wait key -> (home string, session ids, wait kind, hook source).
        self.wait_info: dict[tuple[str, ...], tuple[str, tuple[str, ...], str, str]] = {}
        # Alternate hook wait key (e.g. late session_prompt id) -> primary active wait key.
        self.wait_aliases: dict[tuple[str, ...], tuple[str, ...]] = {}
        # Wait keys whose resolution is queued for the next tick.
        self.resolving: set[tuple[str, ...]] = set()
        # Wait key -> (home string, session ids, wait kind, hook source) held but not yet sent.
        self.pending_waits: dict[tuple[str, ...], tuple[str, tuple[str, ...], str, str]] = {}
        # Group room -> the generation of its pending delayed end check.
        self.group_checks: dict[str, int] = {}
        # Monotonic counter so a cancelled check on one profile can never match a newer check.
        self.group_check_seq = 0
        # Group room -> (home string, session id) pairs whose sessions have ended and await cleanup.
        self.group_ended: dict[str, set[tuple[str, str]]] = {}
        # Group rooms that reached a terminal state while a wait was still open.
        self.group_pending_end: set[str] = set()
        # (home string, session id) -> active turn state for long-turn keepalive.
        self.turns: dict[tuple[str, str], dict[str, Any]] = {}
        self.turn_seq = 0
        # Per-conversation monotonic activity clock ("bot:<profile>", "group:<room>", "chat:<session>"),
        # so one bot's update never advances another bot's ending past a newer follow-up start.
        self.last_changes: dict[str, int] = {}


def _registry() -> types.ModuleType:
    module = sys.modules.get(_SHARED_MODULE)
    if module is None:
        module = types.ModuleType(_SHARED_MODULE)
        module.lock = threading.Lock()  # type: ignore[attr-defined]
        module.states = {}  # type: ignore[attr-defined]
        module.wait_listeners = {}  # type: ignore[attr-defined]
        sys.modules[_SHARED_MODULE] = module
    if not hasattr(module, "lock"):
        module.lock = threading.Lock()  # type: ignore[attr-defined]
    if not hasattr(module, "states"):
        module.states = {}  # type: ignore[attr-defined]
    if not hasattr(module, "wait_listeners"):
        module.wait_listeners = {}  # type: ignore[attr-defined]
    module.notify_wait = notify_wait  # type: ignore[attr-defined]
    return module


def register_wait_listener(token: int, home: Any, callback: Any) -> None:
    module = _registry()
    with module.lock:  # type: ignore[attr-defined]
        module.wait_listeners[token] = (home, callback)  # type: ignore[attr-defined]


def unregister_wait_listener(token: int) -> None:
    module = _registry()
    with module.lock:  # type: ignore[attr-defined]
        module.wait_listeners.pop(token, None)  # type: ignore[attr-defined]


def notify_wait(home_path: str, kind: str, request_id: str, session_id: str, waiting: bool) -> None:
    """Deliver a live in-process prompt wait (e.g. checkout CVC) to the matching profile's Push instance."""
    module = _registry()
    with module.lock:  # type: ignore[attr-defined]
        listeners = list(module.wait_listeners.values())  # type: ignore[attr-defined]
    for home_fn, callback in listeners:
        try:
            if str(home_fn().resolve()) != home_path:
                continue
        except Exception:
            continue
        try:
            callback(kind=kind, request_id=request_id, session_id=session_id, waiting=waiting)
        except Exception:
            pass
        break


def shared_state(scope: str) -> SharedState:
    """The one state for ``scope`` (the resolved Hermes root), shared by every loaded copy."""
    module = _registry()
    with module.lock:  # type: ignore[attr-defined]
        state = module.states.get(scope)  # type: ignore[attr-defined]
        if state is None:
            state = SharedState()
            module.states[scope] = state  # type: ignore[attr-defined]
        return state


def isolated_state() -> SharedState:
    return SharedState()
