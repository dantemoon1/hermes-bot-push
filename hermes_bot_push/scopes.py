"""One copy of the plugin for every bot.

Hermes loads plugins for each bot's profile apart, from that profile's own folder, so a plugin
installed once would hear only the main bot. Every hook goes through ``PluginManager``'s
``invoke_hook`` (some only after asking its ``has_hook``): the first copy loaded in a process
wraps both, and hears every profile that has no copy of its own. A Hermes without these gets no
wrapping, and only the bots the plugin is installed for are heard.

From hermex-push (MIT, (c) 2026 Uzair Ansar): see LICENSE.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Optional

from .hooks import HOOKS, Push

logger = logging.getLogger("hermes_bot_push")

# On the manager's class and not in this module: Hermes may load another copy of the plugin,
# which must see that one has wrapped it already.
_MARK = "_hermes_bot_push_serves_every_profile"
_lock = threading.Lock()


def _has_own_copy(manager: Any, hook: str) -> bool:
    return any(getattr(getattr(callback, "__self__", None), "is_hermes_bot_push", False)
               for callback in manager.iter_hook_callbacks(hook))


def serve_every_profile(manager_class: type, push: Push) -> Optional[Callable[[], None]]:
    """Wraps ``manager_class``, once; gives back how to undo it, or None if there is nothing to."""
    with _lock:
        if getattr(manager_class, _MARK, None) is not None:
            return None
        if not all(callable(getattr(manager_class, name, None)) for name in ("invoke_hook", "has_hook", "iter_hook_callbacks")):
            logger.warning("hermes-bot-push: this Hermes loads plugins another way; only bots the plugin is installed for will notify")
            return None
        own = {name: manager_class.__dict__.get(name) for name in ("invoke_hook", "has_hook")}
        invoke, has = manager_class.invoke_hook, manager_class.has_hook

        def invoke_hook(self: Any, hook_name: str, **said: Any) -> list:
            results = invoke(self, hook_name, **said)
            try:
                if hook_name in HOOKS and not _has_own_copy(self, hook_name):
                    result = getattr(push, hook_name)(**said)
                    if hook_name == "pre_llm_call" and result is not None:
                        return [*results, result]
            except Exception as error:
                logger.warning("hermes-bot-push: %s failed (%s)", hook_name, type(error).__name__)
            return results

        def has_hook(self: Any, hook_name: str) -> bool:
            return hook_name in HOOKS or has(self, hook_name)

        manager_class.invoke_hook, manager_class.has_hook = invoke_hook, has_hook
        mark = object()
        setattr(manager_class, _MARK, mark)

    def undo() -> None:
        with _lock:
            if getattr(manager_class, _MARK, None) is not mark:
                return
            for name, original in own.items():
                if original is None:
                    delattr(manager_class, name)
                else:
                    setattr(manager_class, name, original)
            delattr(manager_class, _MARK)

    return undo


def serve_every_profile_in_host(push: Push) -> Optional[Callable[[], None]]:
    try:
        from hermes_cli.plugins import PluginManager
    except Exception:
        return None
    return serve_every_profile(PluginManager, push)
