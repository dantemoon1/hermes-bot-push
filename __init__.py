"""hermes-bot-push: where hermes-agent loads the plugin.

From hermex-push (MIT, (c) 2026 Uzair Ansar): see LICENSE.
"""

from __future__ import annotations

import sys
from pathlib import Path

# The dashboard imports its API file by itself, outside this package, so what both use is a
# package of its own found by name. Last on the path: nothing in it may hide one of Hermes's.
_ROOT = str(Path(__file__).resolve().parent)
if _ROOT not in sys.path:
    sys.path.append(_ROOT)

from hermes_bot_push.hooks import HOOKS, Push  # noqa: E402
from hermes_bot_push.scopes import serve_every_profile_in_host  # noqa: E402


def register(ctx) -> None:
    push = Push()
    for name in HOOKS:
        ctx.register_hook(name, getattr(push, name))
    # The first copy loaded serves every bot's profile that has no copy of its own.
    undo = serve_every_profile_in_host(push)
    if callable(getattr(ctx, "on_unload", None)):
        if undo is not None:
            ctx.on_unload(undo)
        ctx.on_unload(push.close)
