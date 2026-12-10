"""The two keys a host and its phones share, made once, and whether any phone has them.

In ``<hermes root>/plugin-data/hermes-bot-push/``, readable only by the person Hermes runs as,
and outside the plugin's own folder, which an update replaces.

- ``install_key``: 64 hex characters. Whoever has it can register a phone with the relay for
  this host, or send to those registered.
- ``preview_key``: 32 bytes. Seals the words. The relay is never given it.
- ``paired``: an empty file, there while a phone has asked for the keys and the relay has not
  said since that none is left. Without it nothing is sent.

From hermex-push (MIT, (c) 2026 Uzair Ansar): see LICENSE.
"""

from __future__ import annotations

import base64
import os
import secrets
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from . import PLUGIN

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

INSTALL_KEY_CHARS = 64
PREVIEW_KEY_BYTES = 32


def hermes_root() -> Path:
    """Hermes's own folder, never one bot's: one host pairs as one, whichever bot speaks."""
    try:
        from hermes_constants import get_default_hermes_root
        return Path(get_default_hermes_root())
    except Exception:
        home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser()
        return home.parents[1] if home.parent.name == "profiles" else home


def data_dir() -> Path:
    return hermes_root() / "plugin-data" / PLUGIN


@dataclass(frozen=True, repr=False)
class Keys:
    install_key: str
    preview_key: bytes

    @property
    def preview_key_b64(self) -> str:
        return base64.b64encode(self.preview_key).decode("ascii")


@contextmanager
def _locked(directory: Path) -> Iterator[None]:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory / ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        if fcntl:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _read_or_make(path: Path, make: Callable[[], bytes]) -> bytes:
    if path.exists():
        os.chmod(path, 0o600)
        return path.read_bytes()
    # Written beside it and then given its name, so it is never seen half written, and where
    # two make one at once (Windows has no lock here) the first is the one both use.
    fd, beside = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(make())
        try:
            os.link(beside, path)
        except FileExistsError:
            pass
        except OSError:  # A disk without links.
            if not path.exists():
                os.replace(beside, path)
    finally:
        Path(beside).unlink(missing_ok=True)
    return path.read_bytes()


def load_or_make_keys() -> Keys:
    directory = data_dir()
    with _locked(directory):
        install = _read_or_make(directory / "install_key", lambda: secrets.token_hex(INSTALL_KEY_CHARS // 2).encode()).decode("ascii").strip()
        preview = _read_or_make(directory / "preview_key", lambda: secrets.token_bytes(PREVIEW_KEY_BYTES))
    if len(install) != INSTALL_KEY_CHARS or set(install) - set("0123456789abcdef") or len(preview) != PREVIEW_KEY_BYTES:
        raise ValueError(f"{PLUGIN}: a key file is damaged; remove both to make new ones, which unpairs every phone")
    return Keys(install, preview)


def note_paired() -> None:
    directory = data_dir()
    with _locked(directory):
        (directory / "paired").touch(mode=0o600)
        os.utime(directory / "paired")


def is_paired() -> bool:
    return (data_dir() / "paired").exists()


def note_no_phones(asked_at: float) -> None:
    """The relay, asked at ``asked_at``, had no phone left. One that fetched the keys in the
    minutes before may not have got to the relay yet, so that does not count."""
    marker = data_dir() / "paired"
    try:
        with _locked(marker.parent):
            if asked_at - marker.stat().st_mtime > 300:
                marker.unlink()
    except OSError:
        pass
