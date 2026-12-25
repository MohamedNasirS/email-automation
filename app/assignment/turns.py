"""Whose turn it is, for work that is not a candidate.

Candidates are dealt by `balancer.py`, which reads the turn order back from the
candidates themselves. Website queries and employer requests can be deleted, and
a deleted one would give its owner their turn back, so their order is kept here
instead: one row per queue and person, holding the number of the last turn they
took. Each queue has its own order.
"""
from __future__ import annotations

from typing import Optional, Sequence

from pymongo import ASCENDING
from pymongo.errors import DuplicateKeyError

from app.db.users import User
from app.logging_config import get_logger

log = get_logger(__name__)

COLLECTION = "assignment_turns"

#: Two requests landing together both read the same order. One of them wins the
#: write and the other reads again, so this only has to outlast a small burst.
ATTEMPTS = 10


def ensure_turn_indexes() -> None:
    """Called from `ensure_indexes`. Safe to run repeatedly."""
    from app.db.mongo import ensure_index, get_db

    ensure_index(get_db()[COLLECTION], [("queue", ASCENDING)], "assignment_turns_queue_idx")


def take_turn(
    queue: str,
    staff: Sequence[User],
    database,
    *,
    exclude: Optional[str] = None,
) -> Optional[User]:
    """The person who has waited longest for this kind of work, and their turn is used.

    Somebody never served goes first; ties go to the lower id. None when there
    is nobody to choose from.
    """
    pool = [member for member in staff if member.id != exclude]
    if not pool:
        return None
    rows = database[COLLECTION]
    chosen = pool[0]
    for _ in range(ATTEMPTS):
        turns = {row["staff_id"]: row["turn"] for row in rows.find({"queue": queue})}
        chosen = min(pool, key=lambda member: (turns.get(member.id, 0), member.id))
        if _record(rows, queue, chosen.id, turns.get(chosen.id), max(turns.values(), default=0) + 1):
            return chosen
    log.warning("The %s turn order is very busy; %s was chosen without using a turn", queue, chosen.id)
    return chosen


def _record(rows, queue: str, staff_id: str, seen: Optional[int], turn: int) -> bool:
    """Write the turn only if nobody else has used it since it was read."""
    key = f"{queue}/{staff_id}"
    if seen is None:
        try:
            rows.insert_one({"_id": key, "queue": queue, "staff_id": staff_id, "turn": turn})
        except DuplicateKeyError:
            return False
        return True
    return rows.update_one({"_id": key, "turn": seen}, {"$set": {"turn": turn}}).modified_count == 1
