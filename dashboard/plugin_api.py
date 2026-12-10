"""What the app asks for to turn notifications on: ``GET /api/plugins/hermes-bot-push/pairing``.

Hermes mounts this behind its own sign-in, so only someone who can use the gateway is answered.

    {"relay_url": str, "install_key": <64 hex>, "preview_key": <base64 of 32 bytes>,
     "payload_version": 1, "plugin_version": str}

409 when there is no relay to send to.

From hermex-push (MIT, (c) 2026 Uzair Ansar): see LICENSE.
"""

from __future__ import annotations

import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.append(_ROOT)

from hermes_bot_push import VERSION  # noqa: E402
from hermes_bot_push.keys import load_or_make_keys, note_paired  # noqa: E402
from hermes_bot_push.relay import relay_url  # noqa: E402

router = APIRouter()


@router.get("/pairing")
def pairing() -> JSONResponse:
    relay = relay_url()
    if not relay:
        raise HTTPException(status_code=409, detail="No relay is set for notifications.")
    keys = load_or_make_keys()
    note_paired()
    return JSONResponse({
        "relay_url": relay, "install_key": keys.install_key, "preview_key": keys.preview_key_b64,
        "payload_version": 1, "plugin_version": VERSION,
    }, headers={"Cache-Control": "no-store"})
