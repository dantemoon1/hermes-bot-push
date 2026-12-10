"""Things to do a little later, on a thread of this plugin's own, unless something comes first."""

from __future__ import annotations

import heapq
import itertools
import logging
import threading
import time
from typing import Callable, Hashable

logger = logging.getLogger("hermes_bot_push")


class Later:
    """Hermes's hooks run in the middle of a bot's work, and one that is slow holds the bot up:
    everything that reads a file or waits is done here instead."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._changed = threading.Condition()
        self._order = itertools.count()
        self._due: list[tuple[float, int, Hashable]] = []
        self._jobs: dict[Hashable, tuple[int, Callable[[], None]]] = {}
        self._thread: threading.Thread | None = None
        self._closed = False

    def after(self, delay: float, key: Hashable, job: Callable[[], None]) -> None:
        """Does ``job`` in ``delay`` seconds, in place of any other under the same key."""
        with self._changed:
            if self._closed:
                return
            number = next(self._order)
            self._jobs[key] = (number, job)
            heapq.heappush(self._due, (self._clock() + delay, number, key))
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="hermes-bot-push", daemon=True)
                self._thread.start()
            self._changed.notify()

    def cancel(self, which: Callable[[Hashable], bool]) -> None:
        with self._changed:
            for key in [key for key in self._jobs if which(key)]:
                del self._jobs[key]

    def close(self) -> None:
        with self._changed:
            self._closed = True
            self._jobs.clear()
            self._changed.notify()

    def _run(self) -> None:
        while True:
            with self._changed:
                while not self._closed and (not self._due or self._due[0][0] > self._clock()):
                    self._changed.wait(self._due[0][0] - self._clock() if self._due else None)
                if self._closed:
                    return
                _, number, key = heapq.heappop(self._due)
                # Cancelled, or asked for again since.
                if key not in self._jobs or self._jobs[key][0] != number:
                    continue
                job = self._jobs.pop(key)[1]
            try:
                job()
            except Exception as error:
                logger.warning("hermes-bot-push: a notification was dropped (%s)", type(error).__name__)
