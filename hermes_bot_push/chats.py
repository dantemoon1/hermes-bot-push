"""Which chat of the app's a Hermes session is, read from Hermes's own files.

Three kinds are the app's: a bot's one chat (titled exactly ``Bot Chat``), a group chat, and a
regular chat on the main bot. Everything else (Telegram, routines' own runs, another program's
sessions) is not, and is never notified of. Read straight from ``state.db`` and never written,
since Hermes's own calls for it have moved between versions and these tables have not.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from .keys import hermes_root

logger = logging.getLogger("hermes_bot_push")

BOT_CHAT = "Bot Chat"
GROUP_SOURCE, GROUP_TITLE = "bot_room", "Group: "
# What graphical apps say they are. Someone in a terminal is looking at the answer.
REGULAR_SOURCES = frozenset({"desktop", "gui", "ios"})
# What works for a chat and is not one, whatever it was begun from.
NOT_CHATS = frozenset({"subagent", "tool", "cron"})
# What Hermes marks a session with that was begun from another and does not go on from it.
_FORKS = ("_delegate_from", "_branched_from", "_reset_from")
# A long chat goes on in a new session, whose parent is the one it goes on from.
_MOST_PARENTS = 64


@dataclass(frozen=True)
class Chat:
    #: Where a tap goes: ``bot:<profile>``, ``group:<room>`` or ``chat:<session>``.
    to: str
    title: str
    #: The session a regular chat began as, which the app may know it by.
    root: str = ""
    #: Whether the person has read it to its end, on any device.
    is_read: bool = False

    @property
    def is_group(self) -> bool:
        return self.to.startswith("group:")


def current_home() -> Path:
    """The folder of the bot whose hook is running. A failed lookup must never pick the main bot."""
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home())


def profile_of(home: Path) -> str:
    return home.name if home.parent.name == "profiles" else "default"


def _open(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    return db


def _yaml(text: str) -> Any:
    """Read with whichever reader this Hermes comes with: PyYAML until 1.0, ruamel.yaml since.
    With neither, nothing is read, and a bot goes by its profile's name."""
    try:
        import yaml
    except ImportError:
        try:
            from ruamel.yaml import YAML
        except ImportError:
            return None
        return YAML(typ="safe", pure=True).load(text)
    return yaml.safe_load(text)


def _notes(home: Path) -> tuple[dict[str, Any], str]:
    """What the app keeps with the bot, and the bot's name."""
    try:
        data = _yaml((home / "profile.yaml").read_text(encoding="utf-8"))
    except Exception:
        data = None
    data = data if isinstance(data, dict) else {}
    meta = data.get("ui_meta")
    meta = meta if isinstance(meta, dict) else {}
    ours, theirs = (meta.get(key) if isinstance(meta.get(key), dict) else {} for key in ("hermes-bot", "hermes-bots"))
    profile = profile_of(home)
    names = (ours.get("title"), theirs.get("title"), data.get("display_name"), "Hermes" if profile == "default" else profile)
    return ours, next(name.strip() for name in names if isinstance(name, str) and name.strip())


def _number(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


# Hermes notes a chat's activity only every minute or so, so its newest message counts as well.
_ROW = ("SELECT id, title, source, hidden, parent_session_id, end_reason, model_config, last_read_at, "
        "MAX(COALESCE(last_activity_at, started_at, 0), "
        "COALESCE((SELECT MAX(timestamp) FROM messages WHERE session_id = sessions.id), 0)) AS active FROM sessions WHERE ")


def _known_home(home: Path) -> bool:
    """A routine cannot take the default address just because its home is unrecognised."""
    root = hermes_root().resolve()
    profile = profile_of(home)
    if profile == "default":
        return home.parent.name != "profiles" and home.resolve() == root
    return (bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", profile))
            and home.resolve() == root / "profiles" / profile)


def find(home: Path, *sessions: str, exact: bool = False, routine: bool = False) -> Optional[Chat]:
    """The chat any of ``sessions`` is (a session's id, or else its key); None if it is none of
    the app's, or if that cannot be told."""
    try:
        if routine and not _known_home(home):
            return None
        with closing(_open(home / "state.db")) as db:
            named = [session for session in sessions if session]
            columns = ("id",) if exact or routine else ("id", "session_key")
            rows = (db.execute(_ROW + f"{column} = ?", (session,)).fetchone() for column in columns for session in named)
            row = next((row for row in rows if row is not None), None)
            if row is None or (routine and row["source"] not in REGULAR_SOURCES):
                return None
            chat = _chat(db, home, row)
            if routine and (chat is None or not chat.to.startswith("bot:")):
                return None
            return chat
    except Exception as error:
        logger.debug("hermes-bot-push: a session could not be looked up (%s)", type(error).__name__)
        return None


def _goes_on(row: sqlite3.Row, parent: sqlite3.Row) -> bool:
    """Whether a session is its parent gone on. A long chat that has been is marked as its
    parent was, so a mark counts only where it names that very parent."""
    if parent["end_reason"] != "compression":
        return False
    try:
        marks = json.loads(row["model_config"] or "{}")
    except ValueError:
        marks = {}
    return not isinstance(marks, dict) or all(marks.get(fork) != parent["id"] for fork in _FORKS)


def _chat(db: sqlite3.Connection, home: Path, row: sqlite3.Row) -> Optional[Chat]:
    source = (row["source"] or "").strip().lower()
    if source in NOT_CHATS:
        return None
    chain = [row]
    while chain[-1]["parent_session_id"] and len(chain) <= _MOST_PARENTS:
        parent = db.execute(_ROW + "id = ?", (chain[-1]["parent_session_id"],)).fetchone()
        # A branch's parent is another chat.
        if parent is None or not _goes_on(chain[-1], parent):
            break
        chain.append(parent)
    titles = [one["title"] or "" for one in chain]
    profile = profile_of(home)
    active = _number(row["active"])
    if BOT_CHAT in titles:
        notes, name = _notes(home)
        return Chat(f"bot:{profile}", name, is_read=_number(notes.get("read")) >= active > 0)
    if source == GROUP_SOURCE:
        room = next((title[len(GROUP_TITLE):] for title in titles if title.startswith(GROUP_TITLE)), "")
        return Chat(f"group:{room}", _group_name(room)) if room else None
    if profile != "default" or source not in REGULAR_SOURCES or row["hidden"]:
        return None
    root = chain[-1]["id"]
    return Chat(
        f"chat:{row['id']}", next((title.strip() for title in titles if title.strip()), "") or _notes(home)[1],
        root=root if root != row["id"] else "", is_read=_number(row["last_read_at"]) >= active > 0,
    )


def _group_name(room: str) -> str:
    try:
        with closing(_open(hermes_root() / "shared-state.db")) as db:
            row = db.execute("SELECT name FROM hosted_rooms WHERE room_id = ?", (room,)).fetchone()
            return (row["name"] or "").strip() or "Group chat"
    except Exception:
        return "Group chat"
