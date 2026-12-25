"""Open website work moves on when the account that holds it can no longer work.

Called when an account is deactivated, loses CRM access or is deleted. Its open
General Queries and employer requests go to the next people in turn; finished
ones keep the name of whoever dealt with them. Candidates are not touched here:
their rules are in `balancer.py`.
"""
from __future__ import annotations

from typing import Callable, Dict, Optional

from pymongo import ASCENDING

from app.assignment.turns import take_turn
from app.db import b2b_enquiries, general_queries, mongo
from app.db.users import UserRepository
from app.logging_config import get_logger

log = get_logger(__name__)


def hand_over_open_work(staff_id: str, *, users: UserRepository, database: Optional[object] = None) -> Dict[str, int]:
    """Give away everything still open. Returns how much moved; never raises.

    The account has already changed by the time this runs, and an error here
    must not tell the admin that it hasn't.
    """
    return {
        "queries": _hand_over(
            staff_id, general_queries, {"status": {"$ne": "closed"}}, general_queries.assign_query,
            general_queries.describe, users, database),
        "employer_requests": _hand_over(
            staff_id, b2b_enquiries, {"status": {"$in": list(b2b_enquiries.OPEN_STATUSES)}},
            b2b_enquiries.assign_enquiry,
            lambda doc: f"Employer request from {b2b_enquiries.describe_sender(doc)}", users, database),
    }


def _hand_over(staff_id: str, store, still_open: dict, assign: Callable, describe: Callable, users, database) -> int:
    moved = 0
    try:
        database = mongo.get_db() if database is None else database
        rows = database[store.COLLECTION].find({"assigned_staff_id": staff_id, **still_open})
        for row in list(rows.sort("received_at", ASCENDING)):
            member = take_turn(store.QUEUE, users.list_assignable_staff(), database, exclude=staff_id)
            doc = assign(row["id"], member, guard={"assigned_staff_id": staff_id})
            if not doc:
                continue  # somebody moved or deleted it in the meantime
            moved += 1
            why = f"{row.get('assigned_staff_name') or 'The previous owner'} can no longer take it."
            store.announce(
                doc, f"{describe(doc)} is now yours. {why}" if member else f"{describe(doc)} lost its owner: {why}",
                users=users, previous=staff_id)
    except Exception as exc:  # noqa: BLE001
        log.error("Open %s of %s could not all be handed over (%s)", store.QUEUE, staff_id, type(exc).__name__)
    if moved:
        log.info("%d open %s handed over from %s", moved, store.QUEUE, staff_id)
    return moved
