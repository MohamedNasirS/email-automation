"""Durable record of what has already been ingested.

Why this exists
---------------
Every dedup check used to run against the *candidates* collection:

    find_by_message_id / find_by_resume_hash / find_by_email_or_phone

That works right up until someone deletes a candidate. Deleting the candidate
also deletes the only evidence that the message and attachment were ever seen,
so the next Gmail poll re-fetches the same mail, finds no duplicate, and
re-ingests the profile the user just removed.

The ledger keeps that evidence separately. It is append-only from the
pipeline's point of view and is never cleaned up when a candidate is deleted —
instead the entry is marked ``suppressed``, which means "seen before, and the
user does not want it back".

One document per (message_id, resume_hash) pair, so an email carrying two
different resumes is tracked as two entries.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence

from pymongo import ASCENDING

from app.core.models import utcnow
from app.db.mongo import get_db
from app.logging_config import get_logger

log = get_logger(__name__)

LEDGER_COLLECTION = "ingest_ledger"

# Stands in for the resume hash on a "this email is dead" tombstone, so the row
# is keyed by message alone and never matches a real file. See retire_candidate.
DELETED_SENTINEL = "__deleted__"

# Stands in for the resume hash on a "this email carries no resume" row. There
# is no file to key it by — that is the whole finding — and the row exists so
# the poll stops re-downloading the same non-candidate email on every pass.
# Like the deleted sentinel it can never match a real file.
NOT_A_RESUME_SENTINEL = "__not_a_resume__"

# The same for mail from a sender on the email suppression list. `detail` holds
# the entry that covered it, so taking the entry off the list can free the mail.
SENDER_SUPPRESSED_SENTINEL = "__sender_suppressed__"

#: How many message ids go into one `$in`. Large enough that an ordinary
#: mailbox is a single round trip, small enough that a very large one does
#: not build a query document the server refuses.
_SEEN_CHUNK = 500


def get_ledger_collection():
    return get_db()[LEDGER_COLLECTION]


@dataclass
class LedgerEntry:
    message_id: str
    resume_hash: str
    candidate_id: Optional[str]
    suppressed: bool
    reason: str = ""


def _key(message_id: str, resume_hash: str) -> str:
    return f"{message_id}:{resume_hash}"


class IngestLedger:
    """Append-only 'have we seen this before' index."""

    def __init__(self, collection=None):
        self._coll = collection if collection is not None else get_ledger_collection()

    # ---- reads ------------------------------------------------------------ #
    def find(self, message_id: str, resume_hash: str) -> Optional[LedgerEntry]:
        doc = self._coll.find_one({"_id": _key(message_id, resume_hash)})
        return self._to_entry(doc) if doc else None

    def find_by_hash(self, resume_hash: str) -> Optional[LedgerEntry]:
        """Same file arriving from a *different* email still counts as seen."""
        doc = self._coll.find_one({"resume_hash": resume_hash})
        return self._to_entry(doc) if doc else None

    def is_suppressed(self, resume_hash: str) -> bool:
        """True when the user deleted a candidate that came from this file."""
        return self._coll.count_documents(
            {"resume_hash": resume_hash, "suppressed": True}, limit=1
        ) > 0

    def message_seen(self, message_id: str) -> bool:
        return self._coll.count_documents({"message_id": message_id}, limit=1) > 0

    def seen_message_ids(self, message_ids: Sequence[str]) -> set:
        """Which of these have been handled — in one round trip, not one each.

        The poll asks this about every message sitting in the inbox, and that is
        a much bigger number than the batch it will work: 1,193 in one mailbox
        here. Asked one at a time against a remote Mongo at ~340ms each, the
        filter alone took **seven and a half minutes** before a single résumé was
        fetched, on every poll, and the run looked hung because the line that
        reports the count comes after it.

        One `$in` over the `message_id` index answers the same question in a
        single trip. Chunked so the query document cannot grow without bound on
        a mailbox larger than this one.
        """
        ids = [m for m in message_ids if m]
        if not ids:
            return set()

        found: set = set()
        for start in range(0, len(ids), _SEEN_CHUNK):
            chunk = ids[start:start + _SEEN_CHUNK]
            found.update(
                self._coll.distinct("message_id", {"message_id": {"$in": chunk}})
            )
        return found

    def is_message_suppressed(self, message_id: str) -> bool:
        """True when this exact email belonged to a candidate the user deleted.

        The durable half of the delete: the Gmail label hides the message from
        future searches, but Gmail's index lags by a minute or more, so this is
        what actually stops a re-ingest in the meantime.
        """
        return self._coll.count_documents(
            {"message_id": message_id, "suppressed": True}, limit=1
        ) > 0

    def message_ids_for_candidate(
        self, candidate_id: str, resume_hash: Optional[str] = None
    ) -> list[str]:
        """Every email that carried this candidate's resume.

        A resume often arrives more than once (forwarded, re-sent, cc'd), and the
        candidate record only remembers the message it was created from. Deleting
        the candidate has to un-label *all* of them, or the polls keep skipping
        the leftovers as already processed.

        Call this before clearing the ledger — `unsuppress_candidate` removes the
        rows this reads.
        """
        query: list[dict] = [{"candidate_id": candidate_id}]
        if resume_hash:
            query.append({"resume_hash": resume_hash})
        ids = self._coll.distinct("message_id", {"$or": query})
        return [m for m in ids if m]

    @staticmethod
    def _to_entry(doc) -> LedgerEntry:
        return LedgerEntry(
            message_id=doc.get("message_id", ""),
            resume_hash=doc.get("resume_hash", ""),
            candidate_id=doc.get("candidate_id"),
            suppressed=bool(doc.get("suppressed", False)),
            reason=doc.get("reason", ""),
        )

    # ---- writes ----------------------------------------------------------- #
    def record(
        self,
        message_id: str,
        resume_hash: str,
        candidate_id: Optional[str],
        status: str,
        detail: str = "",
    ) -> None:
        """Note that this attachment was handled. Never overwrites a suppression."""
        now = utcnow()
        self._coll.update_one(
            {"_id": _key(message_id, resume_hash)},
            {
                "$set": {
                    "message_id": message_id,
                    "resume_hash": resume_hash,
                    "candidate_id": candidate_id,
                    "status": status,
                    "detail": detail,
                    "updated_at": now,
                },
                "$setOnInsert": {"created_at": now, "suppressed": False},
            },
            upsert=True,
        )

    def retire_candidate(
        self,
        candidate_id: str,
        message_ids: list[str],
        resume_hash: Optional[str] = None,
    ) -> int:
        """Record that these *emails* are dead, while freeing the *file*.

        Deleting a candidate has to satisfy two opposite rules:

        * the emails it came from must never be ingested again — even though the
          Gmail label that hides them takes a while to reach Gmail's search
          index, so a poll seconds later still returns them;
        * the exact same resume arriving on a *new* email must ingest as a new
          candidate.

        Both hold if the hash-keyed rows go away and a message-keyed tombstone
        takes their place: `is_message_suppressed` blocks the old emails, while
        every hash lookup comes up empty for the file itself.

        The second rule is the one that keeps a mistaken deletion recoverable.
        A hash tombstone here would block the file for ever, so a candidate
        removed by accident could never be re-sent, however many times they
        applied and from whatever address. That is why `suppress_hash` does not
        exist any more, and why nothing in this method may reintroduce it.

        Returns the number of tombstones written.
        """
        # Ordered so the tombstones survive: the delete would otherwise remove
        # the rows we are about to write.
        query: list[dict] = [{"candidate_id": candidate_id}]
        if resume_hash:
            query.append({"resume_hash": resume_hash})
            query.append({"_id": _key("__manual__", resume_hash)})
        for mid in message_ids:
            query.append({"message_id": mid})
        cleared = self._coll.delete_many({"$or": query}).deleted_count

        now = utcnow()
        for mid in message_ids:
            self._coll.update_one(
                {"_id": _key(mid, DELETED_SENTINEL)},
                {
                    "$set": {
                        "message_id": mid,
                        # Deliberately NOT the resume hash: this tombstone must
                        # not match the file when it arrives on a new email.
                        "resume_hash": DELETED_SENTINEL,
                        "candidate_id": candidate_id,
                        "status": "deleted",
                        "suppressed": True,
                        "reason": "candidate deleted by user",
                        "updated_at": now,
                    },
                    "$setOnInsert": {"created_at": now},
                },
                upsert=True,
            )

        log.info(
            "Ledger: cleared %d row(s) and tombstoned %d message(s) for deleted candidate %s",
            cleared, len(message_ids), candidate_id,
        )
        return len(message_ids)

    def unsuppress_candidate(
        self,
        candidate_id: str,
        resume_hash: Optional[str] = None,
        message_id: Optional[str] = None,
    ) -> int:
        """Clear ledger entries for a deleted candidate so resending their resume can re-ingest."""
        query = [{"candidate_id": candidate_id}]
        if resume_hash:
            query.append({"resume_hash": resume_hash})
            query.append({"_id": _key("__manual__", resume_hash)})
        if message_id:
            query.append({"message_id": message_id})
        res = self._coll.delete_many({"$or": query})
        log.info("Ledger: unsuppressed / cleared %d entr(ies) for candidate %s", res.deleted_count, candidate_id)
        return res.deleted_count

    # `suppress_candidate` and `suppress_hash` used to live here, and both
    # suppressed by *file hash* — which is the one thing deletion must not do.
    # A hash-keyed tombstone blocks the file for ever, so a candidate who was
    # deleted and then re-applied could never be ingested again, however many
    # times they sent their CV from a new address.
    #
    # `retire_candidate` replaced them and does the opposite on purpose: it
    # clears the hash-keyed rows and tombstones the *messages*, so the old
    # emails stay dead while the file itself comes free. Both were unreachable
    # by the time they were removed, and they are not coming back as a
    # convenience — a caller reaching for "suppress this candidate" wants
    # `retire_candidate`, and the two tests in `test_pipeline_redelivery.py`
    # pin the difference.


def ensure_ledger_indexes() -> None:
    from app.db.mongo import ensure_index

    coll = get_ledger_collection()
    ensure_index(coll, [("resume_hash", ASCENDING)], "ledger_hash_idx")
    ensure_index(coll, [("message_id", ASCENDING)], "ledger_msg_idx")
    ensure_index(coll, [("candidate_id", ASCENDING)], "ledger_candidate_idx", sparse=True)
