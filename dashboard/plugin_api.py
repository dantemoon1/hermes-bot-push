"""What the app asks for to turn notifications on: ``GET /api/plugins/hermes-bot-push/pairing``.

Hermes mounts this behind its own sign-in, so only someone who can use the gateway is answered.

    {"relay_url": str, "install_key": <64 hex>, "preview_key": <base64 of 32 bytes>,
     "payload_version": 1, "plugin_version": str, "running_version"?: str}

``plugin_version`` is what is installed, read from disk each time: Hermes keeps a route it has
mounted until it restarts, so this code may be older than what an update put there.
``running_version`` is what the gateway Hermes's restart restarts runs, where that can be proved
(see ``running``).

409 when there is no relay to send to.

From hermex-push (MIT, (c) 2026 Uzair Ansar): see LICENSE.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse

_FOLDER = Path(__file__).resolve().parents[1]


def _own_package() -> str:
    """Hermes imports this file alone, not as part of a package: the package beside it is
    imported under a name made from its folder, never one of another copy of the plugin
    (another profile's, or another version's) in the same process, and afresh each time this
    file is, as after an update."""
    folder = _FOLDER / "hermes_bot_push"
    name = "_hermes_bot_push_" + hashlib.sha256(str(folder).encode("utf-8")).hexdigest()[:16]
    for loaded in [loaded for loaded in list(sys.modules) if loaded == name or loaded.startswith(name + ".")]:
        sys.modules.pop(loaded, None)
    spec = importlib.util.spec_from_file_location(name, folder / "__init__.py", submodule_search_locations=[str(folder)])
    package = importlib.util.module_from_spec(spec)
    sys.modules[name] = package
    try:
        spec.loader.exec_module(package)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return name


_PACKAGE = _own_package()
_own = sys.modules[_PACKAGE]
_keys = importlib.import_module(_PACKAGE + ".keys")
_relay = importlib.import_module(_PACKAGE + ".relay")
_running = importlib.import_module(_PACKAGE + ".running")

router = APIRouter()


@router.get("/pairing")
def pairing() -> JSONResponse:
    relay = _relay.relay_url()
    if not relay:
        raise HTTPException(status_code=409, detail="No relay is set for notifications.")
    keys = _keys.load_or_make_keys()
    _keys.note_paired()
    running = _running.gateway_version(_FOLDER)
    return JSONResponse({
        "relay_url": relay, "install_key": keys.install_key, "preview_key": keys.preview_key_b64,
        "payload_version": 1, "plugin_version": _own.installed_version(),
        **({"running_version": running} if running else {}),
    }, headers={"Cache-Control": "no-store"})
