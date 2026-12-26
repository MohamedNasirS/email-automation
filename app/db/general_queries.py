"""General Queries: questions sent through the website, each with one owner.

Not a candidate (nobody applied for anything) and not a B2B enquiry (nobody is
hiring): somebody asked something and a named person has to answer it. So a
query is given an owner the moment it is stored, and an owner sees only their
own.

One submission is one query. The website retries until it hears back, and a
repeat of the same `idempotency_key` returns the query it already made.

The website also sends questions asked before it was connected. `received_at` is
therefore when the visitor sent it, never just when it got here: somebody who
wrote in March must not read as somebody who wrote today.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from pymongo import ASCENDING, DESCENDING
from pymongo.errors import DuplicateKeyError

from app.assignment.turns import take_turn
from app.db.mongo import ensure_index, get_db
from app.db.users import User, UserRepository
from app.logging_config import get_logger

log = get_logger(__name__)

COLLECTION = "general_queries"

#: The name of this work's turn order (`app/assignment/turns.py`).
QUEUE = "general_queries"

STATUSES = QUERY_STATUSES = ("new", "in_progress", "closed")

QUERY_TYPES = ("general", "employer_partnerships", "job_seeker", "visa")
TYPE_LABELS = {
    "general": "General",
    "employer_partnerships": "Employer partnerships",
    "job_seeker": "Job seeker",
    "visa": "Visa",
}

#: Later than this and the alert says when it was sent, not "New". The website
#: retries for a day, so a query held up by an outage is still a new one.
OLDER = timedelta(days=2)

#: What a caller passes as `staff_id` to list queries nobody owns.
UNASSIGNED = "unassigned"

_TEXT_FIELDS = ("form", "name", "email", "phone", "whatsapp", "city", "state", "country", "message", "looking_for")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def collection():
    return get_db()[COLLECTION]


def ensure_general_query_indexes() -> None:
    """Called from `ensure_indexes`. Safe to run repeatedly."""
    coll = collection()
    # The one that is load-bearing: two retries at once must not make two queries.
    ensure_index(coll, [("idempotency_key", ASCENDING)], "general_query_key_unique", unique=True)
    ensure_index(coll, [("id", ASCENDING)], "general_query_id_unique", unique=True)
    ensure_index(coll, [("assigned_staff_id", ASCENDING), ("received_at", DESCENDING)], "general_query_owner_idx")


def describe(query: Dict[str, Any]) -> str:
    """How a query is named in an alert: `Visa query from Priya S`."""
    label = TYPE_LABELS.get(query.get("type"), TYPE_LABELS["general"])
    return f"{label} query from {query.get('name') or 'a visitor'}"


# --------------------------------------------------------------------------- #
#  Arriving
# --------------------------------------------------------------------------- #
def _arrival(query: Dict[str, Any], now: datetime) -> str:
    sent = query["received_at"]
    if now - sent < OLDER:
        return f"New {describe(query)}."
    day = sent.astimezone(ZoneInfo("Asia/Kolkata"))
    return f"{describe(query)}, sent on {day.day} {day:%b %Y}."


def record_query(fields: Dict[str, Any], *, database, users: UserRepository) -> Tuple[Dict[str, Any], bool]:
    """Store one query with its owner and tell them. Returns `(query, created)`.

    `created` is False for a repeat of a submission already stored. One that was
    `answered` before it got here is filed closed, and its owner is not alerted:
    there is nothing for them to do.
    """
    queries = database[COLLECTION]
    key = fields["idempotency_key"]
    existing = queries.find_one({"idempotency_key": key}, {"_id": 0})
    if existing:
        return existing, False

    now = utcnow()
    submitted_at = fields.get("submitted_at")
    answered = fields.get("answered") is True
    owner = take_turn(QUEUE, users.list_assignable_staff(), database)
    query = {
        "id": f"QRY-{uuid.uuid4().hex[:8].upper()}",
        "source": "website",
        "status": "closed" if answered else "new",
        "type": fields.get("type") if fields.get("type") in QUERY_TYPES else "general",
        **{name: fields.get(name) or "" for name in _TEXT_FIELDS},
        "submitted_at": submitted_at,
        "remarks": [],
        "assigned_staff_id": owner.id if owner else None,
        "assigned_staff_name": owner.name if owner else None,
        "assigned_at": now if owner else None,
        "idempotency_key": key,
        # The date comes from the visitor's device, whose clock may run ahead.
        "received_at": min(submitted_at, now) if submitted_at else now,
        "updated_at": now,
    }
    try:
        queries.insert_one(dict(query))
    except DuplicateKeyError:
        # Another attempt at the same submission stored it between the two calls.
        existing = queries.find_one({"idempotency_key": key}, {"_id": 0})
        if existing:
            return existing, False
        raise
    if answered:
        publish_change(query, users=users)
    else:
        announce(query, _arrival(query, now), users=users)
    return query, True


def announce(query: Dict[str, Any], message: str, *, users: UserRepository, previous: Optional[str] = None) -> None:
    """Tell the owner, or the admins when there is none, and refresh open screens."""
    from app import notifications

    if query["assigned_staff_id"]:
        notifications.notify_work_assigned(
            query["assigned_staff_id"], kind=notifications.store.GENERAL_QUERY_ASSIGNED,
            title="General query assigned", message=message)
    else:
        notifications.notify_admins_unassigned(
            notifications.store.GENERAL_QUERY_ASSIGNED, "General query without an owner",
            f"{message} No staff account could take it, so it has no owner.", users=users)
    publish_change(query, users=users, previous=previous)


def publish_change(query: Dict[str, Any], *, users: UserRepository, previous: Optional[str] = None) -> None:
    """Refresh the list on open screens. Carries the id and nothing else."""
    from app import notifications

    notifications.publish_work_changed(
        "general_queries_changed", query["id"], [query.get("assigned_staff_id"), previous], users=users)


# --------------------------------------------------------------------------- #
#  Reading. `staff_id` limits everything to one owner's queries.
# --------------------------------------------------------------------------- #
def _owned_by(staff_id: Optional[str]) -> Dict[str, Any]:
    if not staff_id:
        return {}
    return {"assigned_staff_id": None if staff_id == UNASSIGNED else staff_id}


def list_queries(
    *,
    staff_id: Optional[str] = None,
    status: Optional[str] = None,
    query_type: Optional[str] = None,
    limit: int = 500,
) -> List[Dict[str, Any]]:
    """Newest first."""
    wanted = _owned_by(staff_id)
    if status in STATUSES:
        wanted["status"] = status
    if query_type in QUERY_TYPES:
        wanted["type"] = query_type
    return list(collection().find(wanted, {"_id": 0}).sort("received_at", DESCENDING).limit(limit))


def status_counts(staff_id: Optional[str] = None) -> Dict[str, int]:
    """How many are in each state, states with none included."""
    coll, owned = collection(), _owned_by(staff_id)
    return {status: coll.count_documents({**owned, "status": status}) for status in STATUSES}


def get_query(query_id: str, staff_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    return collection().find_one({"id": query_id, **_owned_by(staff_id)}, {"_id": 0})


# --------------------------------------------------------------------------- #
#  Working on one. The owner is part of each write, so a query that was given to
#  somebody else a moment ago cannot be changed by the person who had it.
# --------------------------------------------------------------------------- #
def _change(query_id: str, staff_id: Optional[str], update: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    wanted = {"id": query_id, **_owned_by(staff_id)}
    if not collection().update_one(wanted, update).matched_count:
        return None
    return collection().find_one({"id": query_id}, {"_id": 0})


def set_status(query_id: str, status: str, staff_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if status not in STATUSES:
        raise ValueError(f"status must be one of {', '.join(STATUSES)}")
    return _change(query_id, staff_id, {"$set": {"status": status, "updated_at": utcnow()}})


def add_remark(query_id: str, text: str, user: Dict[str, Any], staff_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    now = utcnow()
    remark = {"id": uuid.uuid4().hex, "text": text, "author_id": user["id"],
              "author_name": user.get("name") or user.get("email") or "", "created_at": now}
    return _change(query_id, staff_id, {"$push": {"remarks": remark}, "$set": {"updated_at": now}})


def assign_query(
    query_id: str,
    member: Optional[User],
    *,
    guard: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Give a query to `member`, or to nobody. `guard` must still be true of it."""
    now = utcnow()
    result = collection().update_one({"id": query_id, **(guard or {})}, {"$set": {
        "assigned_staff_id": member.id if member else None,
        "assigned_staff_name": member.name if member else None,
        "assigned_at": now if member else None,
        "updated_at": now,
    }})
    return get_query(query_id) if result.matched_count else None


def delete_query(query_id: str) -> bool:
    return collection().delete_one({"id": query_id}).deleted_count > 0
