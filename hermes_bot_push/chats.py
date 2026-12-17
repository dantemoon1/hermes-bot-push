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
_ROW_COLUMNS = ("SELECT id, title, source, {created}, hidden, parent_session_id, end_reason, model_config, last_read_at, "
                "MAX(COALESCE(last_activity_at, started_at, 0), "
                "COALESCE((SELECT MAX(timestamp) FROM messages WHERE session_id = sessions.id), 0)) AS active FROM sessions WHERE ")


def _has_created_source(db: sqlite3.Connection) -> bool:
    """Some Hermes databases predate ``created_source`` and cannot be altered when opened read-only."""
    try:
        return any(str(column["name"]).lower() == "created_source"
                   for column in db.execute("PRAGMA table_info(sessions)").fetchall())
    except Exception:
        return False


def _row_sql(db: sqlite3.Connection, created: Optional[bool] = None) -> str:
    if created is None:
        created = _has_created_source(db)
    return _ROW_COLUMNS.format(created="created_source" if created else "NULL AS created_source")


def _column(row: Any, name: str) -> str:
    try:
        value = row[name]
    except (KeyError, IndexError, TypeError):
        return ""
    return value if isinstance(value, str) else ""


def _effective_source(row: Any) -> str:
    """The surface that began a session. Hermes stores gateway sessions as local while keeping the
    surface that made them in ``created_source``."""
    source = _column(row, "source").strip().lower()
    created = _column(row, "created_source").strip().lower()
    return created if source == "local" and created else source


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
            created = _has_created_source(db)
            row_sql = _row_sql(db, created)
            rows = (db.execute(row_sql + f"{column} = ?", (session,)).fetchone() for column in columns for session in named)
            row = next((row for row in rows if row is not None), None)
            if row is None or (routine and _effective_source(row) not in REGULAR_SOURCES):
                return None
            chat = _chat(db, home, row, created)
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


def _chat(db: sqlite3.Connection, home: Path, row: sqlite3.Row, created: Optional[bool] = None) -> Optional[Chat]:
    raw = _column(row, "source").strip().lower()
    made = _column(row, "created_source").strip().lower()
    if raw in NOT_CHATS or made in NOT_CHATS:
        return None
    source = _effective_source(row)
    row_sql = _row_sql(db, created)
    chain = [row]
    while chain[-1]["parent_session_id"] and len(chain) <= _MOST_PARENTS:
        parent = db.execute(row_sql + "id = ?", (chain[-1]["parent_session_id"],)).fetchone()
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


def _payload(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    try:
        return db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None
    except Exception:
        return False


def _table_columns(db: sqlite3.Connection, name: str) -> set[str]:
    try:
        return {str(column["name"]).lower() for column in db.execute(f"PRAGMA table_info({name})").fetchall()}
    except Exception:
        return set()


def room_end_phase(room: str) -> Optional[str]:
    """Whether a group room has finished or been stopped, read from Hermes's own shared state.

    Returns ``"stopped"`` after disbanding or a Stop that ended the latest discussion, ``"finished"``
    when the latest discussion settled or bounded without a later Stop, and ``None`` while work is
    still open or the room cannot be read."""
    if not room:
        return None
    try:
        path = hermes_root() / "shared-state.db"
        if not path.exists():
            return None
        with closing(_open(path)) as db:
            if not _table_exists(db, "hosted_rooms"):
                return None
            room_columns = _table_columns(db, "hosted_rooms")
            disbanded = "disbanded_at" if "disbanded_at" in room_columns else "NULL AS disbanded_at"
            row = db.execute(f"SELECT {disbanded} FROM hosted_rooms WHERE room_id = ?", (room,)).fetchone()
            if row is None:
                return None
            if row["disbanded_at"] is not None:
                return "stopped"
            if not _table_exists(db, "hosted_room_events"):
                return None
            event_columns = _table_columns(db, "hosted_room_events")
            event_id = "event_id" if "event_id" in event_columns else "NULL AS event_id"
            payload = "payload_json" if "payload_json" in event_columns else "NULL AS payload_json"
            raw_events = db.execute(
                f"SELECT seq, {event_id}, kind, {payload} FROM hosted_room_events WHERE room_id = ? ORDER BY seq",
                (room,),
            ).fetchall()

            events: list[tuple[int, str, dict[str, Any]]] = []
            stopped_through_seq = 0
            continued_at: dict[str, int] = {}
            user_events: list[tuple[int, str, str]] = []
            latest_by_thread: dict[str, tuple[int, str]] = {}
            messages_without_thread: list[tuple[int, str]] = []
            for event in raw_events:
                seq = int(event["seq"])
                kind = _column(event, "kind").strip()
                event_id = _column(event, "event_id")
                payload = _payload(event["payload_json"])
                events.append((seq, kind, payload))
                if kind == "room.stop_requested":
                    stopped_through_seq = max(stopped_through_seq, seq)
                elif kind == "room.continued":
                    discussion = payload.get("discussion_event_id")
                    if isinstance(discussion, str) and discussion:
                        continued_at[discussion] = max(continued_at.get(discussion, 0), seq)
                        user_events.append((seq, discussion, kind))
                elif kind in ("message.user", "user.message"):
                    discussion = event_id or (payload.get("discussion_event_id") if isinstance(payload.get("discussion_event_id"), str) else "")
                    if discussion:
                        user_events.append((seq, discussion, kind))
                        thread = payload.get("thread_id")
                        if isinstance(thread, str) and thread:
                            current = latest_by_thread.get(thread)
                            if current is None or seq >= current[0]:
                                latest_by_thread[thread] = (seq, discussion)
                        else:
                            messages_without_thread.append((seq, discussion))

            if _table_exists(db, "hosted_room_policy_cursors"):
                try:
                    cursor_columns = _table_columns(db, "hosted_room_policy_cursors")
                    through = "through_seq" if "through_seq" in cursor_columns else "NULL AS through_seq"
                    stopped = "stopped_through_seq" if "stopped_through_seq" in cursor_columns else "NULL AS stopped_through_seq"
                    found = db.execute(
                        f"SELECT {through}, {stopped} FROM hosted_room_policy_cursors WHERE room_id = ?",
                        (room,),
                    ).fetchone()
                except Exception:
                    found = None
                if found is not None:
                    stopped_through_seq = max(stopped_through_seq, int(found["stopped_through_seq"] or 0))
                    through_seq = int(found["through_seq"] or 0)
                    if any(seq > through_seq for seq, _, _ in user_events):
                        return None
            if _table_exists(db, "hosted_room_policy_threads"):
                try:
                    threads = db.execute(
                        "SELECT completed, latest_user_seq FROM hosted_room_policy_threads WHERE room_id = ?",
                        (room,),
                    ).fetchall()
                except Exception:
                    threads = []
                for thread in threads:
                    if int(thread["completed"] or 0) == 0 and int(thread["latest_user_seq"] or 0) > stopped_through_seq:
                        return None

            if not user_events:
                return None
            latest_user_seq = max(seq for seq, _, _ in user_events)
            completed_discussion_ids: set[str] = set()
            for seq, kind, payload in events:
                if kind != "room.activity":
                    continue
                if str(payload.get("status") or "").lower() not in {"settled", "bounded"}:
                    continue
                discussion = payload.get("discussion_event_id")
                if isinstance(discussion, str) and discussion and seq > continued_at.get(discussion, 0):
                    completed_discussion_ids.add(discussion)
            messages = list(latest_by_thread.values()) + messages_without_thread
            pending = [
                (seq, discussion) for seq, discussion in messages
                if seq > stopped_through_seq and discussion not in completed_discussion_ids
            ]
            if pending:
                return None
            for seq, discussion, kind in user_events:
                if kind != "room.continued" or seq <= stopped_through_seq:
                    continue
                if not any(
                    event_kind == "room.activity"
                    and event_seq > seq
                    and str(payload.get("status") or "").lower() in {"settled", "bounded"}
                    and payload.get("discussion_event_id") == discussion
                    for event_seq, event_kind, payload in events
                ):
                    return None
            return "stopped" if stopped_through_seq >= latest_user_seq else "finished"
    except Exception:
        return None
