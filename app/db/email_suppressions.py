"""Senders whose mail the CRM leaves in the inbox, unread and unmoved.

The mail counterpart of the bot suppression numbers. An entry is one address
(`accounts@vendor.com`) or a whole company (`@vendor.com`, that domain exactly).
"""
from __future__ import annotations

import re
import uuid
from email.utils import parseaddr

from pymongo import ASCENDING, DESCENDING
from pymongo.errors import DuplicateKeyError

from app.core.models import utcnow
from app.db.ledger import SENDER_SUPPRESSED_SENTINEL, get_ledger_collection
from app.db.mongo import ensure_index, get_db

COLLECTION = "email_suppressions"

_DOMAIN = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+"
_ADDRESS_RE = re.compile(rf"[^\s@<>,;]+@{_DOMAIN}")
_DOMAIN_RE = re.compile(rf"@?({_DOMAIN})")

#: Where applicants write from. Suppressing one of these whole would stop
#: almost every resume, so only single addresses there are accepted.
SHARED_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in", "yahoo.in", "ymail.com",
    "rocketmail.com", "outlook.com", "outlook.in", "hotmail.com", "live.com", "live.in",
    "msn.com", "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com",
    "rediffmail.com", "zoho.com", "zohomail.in", "mail.com", "gmx.com",
})


def collection():
    return get_db()[COLLECTION]


def ensure_email_suppression_indexes() -> None:
    coll = collection()
    ensure_index(coll, [("key", ASCENDING)], "email_suppression_key_unique", unique=True)
    ensure_index(coll, [("created_at", DESCENDING)], "email_suppression_created_idx")


def _key(sender: str) -> str:
    """`address@domain` or `@domain`, or a ValueError saying what is wrong."""
    text = (sender or "").strip().lower()
    if _ADDRESS_RE.fullmatch(text):
        return text
    domain = _DOMAIN_RE.fullmatch(text)
    if not domain:
        raise ValueError("Enter an email address, or a company domain such as @company.com.")
    if domain[1] in SHARED_DOMAINS:
        raise ValueError(
            f"{domain[1]} is used by candidates too, so it cannot be suppressed as a whole. "
            "Add the full email address instead."
        )
    return f"@{domain[1]}"


def _row(doc: dict) -> dict:
    return {
        "id": str(doc["_id"]),
        "sender": doc["key"],
        "label": doc.get("label") or "",
        "created_by": doc.get("created_by"),
        "created_at": doc.get("created_at"),
    }


def list_senders() -> list[dict]:
    return [_row(doc) for doc in collection().find({}).sort("created_at", DESCENDING)]


def add_sender(sender: str, label: str = "", created_by: str = "") -> dict:
    doc = {
        "_id": uuid.uuid4().hex,
        "key": _key(sender),
        "label": (label or "").strip(),
        "created_by": (created_by or "").strip() or None,
        "created_at": utcnow(),
    }
    if collection().find_one({"key": doc["key"]}):
        raise ValueError(f"{doc['key']} is already suppressed.")
    try:
        collection().insert_one(doc)
    except DuplicateKeyError as exc:
        # Two admins adding the same sender at once both pass the lookup above.
        raise ValueError(f"{doc['key']} is already suppressed.") from exc
    return _row(doc)


def delete_sender(entry_id: str) -> bool:
    """Take a sender off the list, and forget the mail it held back.

    That mail is still unread in the inbox, so the next poll reads it: a sender
    added by mistake does not cost the resumes they sent in the meantime.
    """
    doc = collection().find_one_and_delete({"_id": entry_id})
    if not doc:
        return False
    get_ledger_collection().delete_many(
        {"resume_hash": SENDER_SUPPRESSED_SENTINEL, "detail": doc["key"]}
    )
    return True


def suppressed_by(from_addr: str) -> str | None:
    """The entry that covers this sender, or None."""
    address = (parseaddr(from_addr or "")[1] or from_addr or "").strip().lower()
    if "@" not in address:
        return None
    keys = [address, "@" + address.rsplit("@", 1)[1]]
    doc = collection().find_one({"key": {"$in": keys}}, {"key": 1})
    return doc["key"] if doc else None
