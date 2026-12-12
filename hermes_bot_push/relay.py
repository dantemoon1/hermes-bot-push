"""Sending to the relay, on a thread of its own.

From hermex-push (MIT, (c) 2026 Uzair Ansar): see LICENSE.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from . import RELAY_URL, RELAY_URL_ENV, VERSION
from .keys import hermes_root

logger = logging.getLogger("hermes_bot_push")

MOST_WAITING = 256
TIMEOUT = 10.0
RETRY_AFTER = (2.0, 6.0, 15.0)
# Long past, it is no news.
STALE_AFTER = 120.0

PostFn = Callable[[str, bytes], "tuple[int, str]"]  # (address, body) -> (status, the relay's word)


def is_allowed(url: str) -> bool:
    """What a phone takes as well: https, or http to this machine alone, and nothing after the host: the install key goes there."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return False
    if "@" in parts.netloc or parts.path not in ("", "/") or parts.query or parts.fragment or not host:
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and host in ("127.0.0.1", "localhost"))


def _from_dotenv(name: str) -> str:
    """What Hermes's own .env says, for every bot: not a secret, so read past a bot's own."""
    try:
        for line in (hermes_root() / ".env").read_text(encoding="utf-8").splitlines():
            key, found, value = line.strip().partition("=")
            if found and key.strip() == name:
                return value.strip().strip("'\"")
    except OSError:
        pass
    return ""


def relay_url() -> str:
    """The relay to use: the host's own, or else the one this plugin comes with. "" for none."""
    url = (os.environ.get(RELAY_URL_ENV) or "").strip() or _from_dotenv(RELAY_URL_ENV) or RELAY_URL
    if url and not is_allowed(url):
        logger.warning("hermes-bot-push: the relay's address has to be https")
        return ""
    return url.rstrip("/")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Followed, a redirect would hand the install key to whoever it names."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _post(url: str, body: bytes) -> tuple[int, str]:
    request = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "User-Agent": f"hermes-bot-push/{VERSION}",
    })
    try:
        with _opener.open(request, timeout=TIMEOUT) as response:
            raw = response.read(4096)
            try:
                word = json.loads(raw).get("result")
            except (ValueError, AttributeError):
                word = ""
            return response.status, word if isinstance(word, str) else ""
    except urllib.error.HTTPError as error:
        error.close()
        return error.code, ""


class Sender:
    def __init__(self, post: PostFn = _post, *, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._post = post
        self._sleep = sleep
        self._clock = clock
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=MOST_WAITING)
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

    def send(self, url: str, event: dict[str, Any], answered: Callable[[str], None]) -> None:
        """Sends when its turn comes; ``answered`` is given the relay's word for it."""
        try:
            self._queue.put_nowait((self._clock(), url, event, answered))
        except queue.Full:
            logger.warning("hermes-bot-push: too much is waiting for the relay; dropping one")
            return
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="hermes-bot-push-relay", daemon=True)
                self._thread.start()

    def close(self) -> None:
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass

    def _run(self) -> None:
        while (item := self._queue.get()) is not None:
            asked, url, event, answered = item
            terminal = event.get("kind") == "activity" and event.get("phase") in ("finished", "failed", "stopped")
            if self._clock() - asked > STALE_AFTER and not terminal:
                continue
            try:
                self.deliver(url, event, answered)
            except Exception as error:
                logger.debug("hermes-bot-push: sending failed (%s)", type(error).__name__)

    def deliver(self, url: str, event: dict[str, Any], answered: Callable[[str], None]) -> bool:
        """Sends, again after a little while if the relay could not be reached or had trouble.
        What is logged never holds the address, which has the install key in it."""
        body = json.dumps(event, separators=(",", ":")).encode("utf-8")
        why = ""
        for wait in (*RETRY_AFTER, None):
            try:
                status, word = self._post(url, body)
                why = f"HTTP {status}"
            except Exception as error:
                status, word, why = 0, "", type(error).__name__
            if 200 <= status < 300:
                answered(word)
                return True
            if status and status < 500 and status != 429:
                break
            if wait is not None:
                self._sleep(wait)
        logger.warning("hermes-bot-push: the relay did not take a notification (%s)", why)
        return False
