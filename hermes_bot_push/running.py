"""Which version of the plugin the gateway Hermes's restart restarts runs, for the pairing route
to say.

The hooks are loaded in every process of Hermes that loads plugins (its gateway, its dashboard,
a chat in a terminal), sometimes more than once in one process (a gateway serving several
profiles loads each profile's copy), and an update reaches a process only when it reloads its
plugins or restarts. So each copy, once its hooks are registered, notes the version it loaded
under its process's id and start time and the folder it was loaded from, in
``plugin-data/hermes-bot-push/running/``, outside the plugin's own folder; it takes back only its
own note when it is unloaded. The route, which runs in the dashboard's process, reads the copy
loaded from its own folder (the one an install there replaces) in the process Hermes itself
proves to be the gateway its restart would restart (``_gateway_subcommand``, then
``live_gateway_pid_for_home``, which guards against a reused id). Where any of that cannot be
told (the hooks run in a process of their own, the dashboard and gateway are apart, a Hermes
that says it another way), it says nothing, and an update is taken up at Hermes's next restart.
Nothing here is ever allowed to stop the plugin loading.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
from pathlib import Path
from typing import Any, Callable, Optional

from .keys import data_dir, hermes_root

_VERSION = re.compile(r"^[0-9][0-9A-Za-z.+-]{0,31}$")


def _directory() -> Path:
    return data_dir() / "running"


def _name(pid: int, folder: Path) -> str:
    return f"{pid}-{hashlib.sha256(str(Path(folder).resolve()).encode('utf-8')).hexdigest()[:16]}.json"


def _start_time(pid: int) -> Optional[int]:
    try:
        from gateway.status import get_process_start_time
        return get_process_start_time(pid)
    except Exception:
        return None


def _restarted_gateway_pid() -> Optional[int]:
    """The process of the gateway that this process's Hermes restarts when asked, as Hermes's
    dashboard works it out (a profile served by the root's gateway restarts that one)."""
    try:
        from hermes_cli.web_server_gateway import _gateway_subcommand
        argv = _gateway_subcommand(None, "restart")
        if len(argv) != 4 or argv[0] != "-p" or argv[2:] != ["gateway", "restart"]:
            return None
        if argv[1] == "default":
            home = hermes_root()
        else:
            from hermes_cli.profiles import get_profile_dir
            home = get_profile_dir(argv[1])
        from gateway.status import live_gateway_pid_for_home
        return live_gateway_pid_for_home(Path(home))
    except Exception:
        return None


def _same_process(recorded: Any, current: Any) -> bool:
    """Hermes's own comparison where it has one: a start time read twice may differ a little."""
    try:
        from gateway.status import start_time_fingerprints_match
        return bool(start_time_fingerprints_match(recorded, current))
    except Exception:
        return isinstance(recorded, int) and recorded == current


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def note(version: str, folder: Path, *, directory: Optional[Path] = None, pid: Optional[int] = None,
         start_time: Optional[Callable[[int], Optional[int]]] = None) -> Optional[str]:
    """Notes that the copy loaded from ``folder`` in this process runs ``version``; gives back
    what to take it back with. Where the process's start time cannot be had, nothing is noted: a
    later process given the same id could not be told from it."""
    try:
        directory = directory or _directory()
        pid = pid if pid is not None else os.getpid()
        started = (start_time or _start_time)(pid)
        if started is None or not _VERSION.match(version):
            return None
        token = secrets.token_hex(8)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, beside = tempfile.mkstemp(dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump({"version": version, "start_time": started, "token": token}, file)
            os.replace(beside, directory / _name(pid, folder))
        finally:
            Path(beside).unlink(missing_ok=True)
        # Those of processes gone, so the folder does not grow.
        for other in directory.glob("*.json"):
            owner = other.stem.split("-", 1)[0]
            if owner.isdigit() and int(owner) != pid and not _alive(int(owner)):
                other.unlink(missing_ok=True)
        return token
    except Exception:
        return None


def forget(token: Optional[str], folder: Path, *, directory: Optional[Path] = None, pid: Optional[int] = None) -> None:
    """The copy that noted ``token`` is unloaded: its note goes, unless a copy loaded since from
    the same folder has noted its own."""
    try:
        if token is None:
            return
        path = (directory or _directory()) / _name(pid if pid is not None else os.getpid(), folder)
        if json.loads(path.read_text(encoding="utf-8")).get("token") == token:
            path.unlink(missing_ok=True)
    except Exception:
        return


def gateway_version(folder: Path, *, directory: Optional[Path] = None,
                    gateway_pid: Optional[Callable[[], Optional[int]]] = None,
                    start_time: Optional[Callable[[int], Optional[int]]] = None) -> Optional[str]:
    """The version the copy from ``folder`` noted it runs in the gateway Hermes's restart would
    restart; None where that cannot be told."""
    try:
        pid = (gateway_pid or _restarted_gateway_pid)()
        if pid is None:
            return None
        record = json.loads(((directory or _directory()) / _name(pid, folder)).read_text(encoding="utf-8"))
        version, started = record.get("version"), (start_time or _start_time)(pid)
        if not isinstance(version, str) or not _VERSION.match(version) or started is None:
            return None
        return version if _same_process(record.get("start_time"), started) else None
    except Exception:
        return None
