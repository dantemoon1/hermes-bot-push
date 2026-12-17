"""hermes-bot-push: where hermes-agent loads the plugin.

Hermes imports this file as a package of its own, with this folder as its path and a name for each
profile that loads it, and lets go of it and everything imported under it when it reloads its
plugins, as after an update. So the package beside it is imported relative to it: never a copy
of another folder (another profile's, or another version's) loaded in the same process.

From hermex-push (MIT, (c) 2026 Uzair Ansar): see LICENSE.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from .hermes_bot_push import VERSION, running
from .hermes_bot_push.hooks import HOOKS, Push
from .hermes_bot_push.scopes import serve_every_profile_in_host

_FOLDER = Path(__file__).resolve().parent


def register(ctx) -> None:
    push = Push(turn_client=getattr(ctx, "turn_client", None))
    for name in HOOKS:
        ctx.register_hook(name, getattr(push, name))
    # The first copy loaded serves every bot's profile that has no copy of its own.
    undo = serve_every_profile_in_host(push)
    # Which version this copy runs, once its hooks are Hermes's (Hermes takes up none where
    # register() fails), so the app can tell when the gateway has taken an update up, however it
    # came to restart.
    noted = running.note(VERSION, _FOLDER)
    if callable(getattr(ctx, "on_unload", None)):
        if undo is not None:
            ctx.on_unload(undo)
            # Only the one copy serving all profiles can publish. Optional
            # discovery must never affect notification registration.
            if os.environ.get("HERMIE_NEARBY"):
                try:
                    from .hermes_bot_push import nearby
                    close = nearby.start()
                    if close:
                        ctx.on_unload(close)
                except Exception:
                    logging.getLogger("hermes_bot_push").warning("Could not start nearby discovery.")
        ctx.on_unload(push.close)
        ctx.on_unload(lambda: running.forget(noted, _FOLDER))
