"""What changed in a candidate list since a browser last read it.

The CRM holds the whole candidate directory in the browser, and used to keep it
current by downloading all of it again every 45 seconds and after every save.
This answers the smaller question instead: which rows are new or different, and
which are gone.

Changes are found by comparing the rows themselves, not by reading `updated_at`.
Several writers touch this collection (the CRM, the email worker, the WhatsApp
bot, one-off scripts) and not all of them stamp it, so a feed that trusted the
stamp would leave a row stale on somebody's screen with nothing to correct it.

State lives in this process: the rows as last read, and one short fingerprint
each. A restart, or a second worker, gives a cursor nobody recognises, and the
answer is then "read the list again" rather than a wrong one.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from typing import Callable, Dict, List, NamedTuple, Optional

# Past this many changed rows, reading the list again costs about the same.
MAX_CHANGES = 500


class Changes(NamedTuple):
    cursor: str
    items: List[dict]
    removed: List[str]
    total: int


def _fingerprint(row: dict) -> bytes:
    return hashlib.blake2b(json.dumps(row, default=str).encode(), digest_size=12).digest()


class DirectoryFeed:
    """Numbers every change to a list, so a reader can ask for the later ones."""

    def __init__(self, load: Callable[[], List[dict]]) -> None:
        self._load = load
        self._lock = threading.Lock()
        self._epoch = secrets.token_hex(6)
        self._seq = 0
        self._scanned_at: Optional[float] = None
        self._rows: Dict[str, dict] = {}
        self._prints: Dict[str, bytes] = {}
        self._changed: Dict[str, int] = {}
        self._removed: Dict[str, int] = {}

    def cursor(self) -> str:
        """A place to resume from, for a reader about to download the whole list.

        Deliberately does not scan: the last known position is at or before
        now, so the first `changes` call may repeat a row the reader already
        has, but can never skip one.
        """
        with self._lock:
            if self._scanned_at is None:
                self._scan()
            return self._cursor()

    def changes(self, since: str) -> Optional[Changes]:
        """Everything after `since`, or None when the reader has to start over."""
        asked_at = time.perf_counter()
        with self._lock:
            self._scan_since(asked_at)
            position = self._position(since)
            if position is None:
                return None
            changed = [key for key, seq in self._changed.items() if seq > position]
            removed = [key for key, seq in self._removed.items() if seq > position]
            if len(changed) + len(removed) > MAX_CHANGES:
                return None
            return Changes(
                cursor=self._cursor(),
                items=[self._rows[key] for key in changed],
                removed=removed,
                total=len(self._prints),
            )

    def rows(self) -> List[dict]:
        """The whole list as it is now. Shared with the feed: read, never edit."""
        asked_at = time.perf_counter()
        with self._lock:
            self._scan_since(asked_at)
            return list(self._rows.values())

    def _scan_since(self, asked_at: float) -> None:
        # Several tabs ask at once. A scan that began after this request
        # arrived already includes every write this reader could expect.
        if self._scanned_at is None or self._scanned_at <= asked_at:
            self._scan()

    def _cursor(self) -> str:
        return f"{self._epoch}.{self._seq}"

    def _position(self, since: str) -> Optional[int]:
        epoch, _, seq = since.partition(".")
        if epoch != self._epoch or not (seq.isascii() and seq.isdigit()):
            return None
        return int(seq) if int(seq) <= self._seq else None

    def _scan(self) -> None:
        started = time.perf_counter()
        rows = {row["id"]: row for row in self._load()}
        prints = {key: _fingerprint(row) for key, row in rows.items()}
        changed = [key for key, value in prints.items() if self._prints.get(key) != value]
        gone = [key for key in self._prints if key not in prints]
        if changed or gone:
            self._seq += 1
            for key in changed:
                self._changed[key] = self._seq
                self._removed.pop(key, None)
            for key in gone:
                self._removed[key] = self._seq
                self._changed.pop(key, None)
        self._rows = rows
        self._prints = prints
        self._scanned_at = started
