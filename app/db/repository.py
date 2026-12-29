"""Persistence for candidate records + duplicate lookups.

The pipeline talks only to this repository, never to PyMongo directly, so the
storage engine could change without touching business logic.
"""
from __future__ import annotations

import hashlib
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Collection, Dict, List, Optional, Sequence

from bson import ObjectId
from bson.errors import InvalidId
from pymongo import ASCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.core.crm_ids import candidate_code
from app.core.models import (
    SERVER_ATTACHMENT_KINDS,
    CandidateAttachment,
    CandidateContact,
    CandidateProfile,
    CandidateRecord,
    NationalityCheck,
    StoredResume,
    WebsiteApplication,
)
from app.db import whatsapp_compat
from app.db.dedup import normalize_phone
from app.db.mongo import get_candidates_collection, get_db
from app.logging_config import get_logger

log = get_logger(__name__)

CANDIDATE_DELETIONS_COLLECTION = "candidate_deletions"

# Unique database indexes protect exact email, passport, resume, and request
# identities. Phone is intentionally non-unique, so this short lease closes
# the remaining lookup-then-insert race across API and worker processes.
_LOCAL_CREATION_LOCK = threading.RLock()
_CREATION_LOCK_COLLECTION = "candidate_creation_locks"
_CREATION_LOCK_TTL_SECONDS = 30
_CREATION_LOCK_WAIT_SECONDS = 5.0


def _fingerprint(value: Optional[str]) -> Optional[str]:
    """One-way deletion key; enough to block a retry without retaining PII."""
    cleaned = (value or "").strip().lower()
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest() if cleaned else None


def ensure_candidate_deletion_indexes() -> None:
    """Indexes for the source fingerprints checked on automated intake."""
    from app.db.mongo import ensure_index

    coll = get_db()[CANDIDATE_DELETIONS_COLLECTION]
    for field in (
        "idempotency_fingerprint",
        "phone_fingerprint",
        "email_fingerprint",
        "resume_hash",
        "message_fingerprint",
    ):
        ensure_index(coll, [(field, ASCENDING)], f"candidate_deletion_{field}_idx", sparse=True)


def _record(doc: dict) -> CandidateRecord:
    """A stored document as a candidate, including one the bot wrote itself."""
    if "profile" not in doc or isinstance(doc.get("_id"), ObjectId):
        key = doc.get("idempotency_key")
        doc = {**whatsapp_compat.normalize(doc), "_id": str(doc["_id"])}
        if isinstance(key, str):
            # Written by `adopt_bot_document`, not by the bot.
            doc["idempotency_key"] = key
    return CandidateRecord.from_mongo(doc)


def _id_filter(candidate_id: str) -> dict:
    """Match one candidate by id, whichever way its `_id` was written.

    Every record this repository creates keys `_id` on a hex uuid *string*. The
    WhatsApp bot, writing its own document straight into the collection, keys it
    on an ObjectId — and `{"_id": "6a8c..."}` does not match `ObjectId("6a8c...")`,
    so the candidate simply was not there. Not "was not readable": every by-id
    operation returned nothing, which the API turns into a 404, which is why one
    of these rows could be listed but never opened, edited, allocated, or even
    deleted.

    An id that is 24 hex characters is therefore looked up both ways. Anything
    else cannot be an ObjectId and is matched as the string it is, so the common
    path costs one comparison and no extra index work.
    """
    try:
        return {"_id": {"$in": [candidate_id, ObjectId(candidate_id)]}}
    except (InvalidId, TypeError):
        return {"_id": candidate_id}


def _international_phone(value: Optional[str]) -> Optional[str]:
    """Return digits for an explicitly international phone, if available."""
    if not value:
        return None
    raw = value.strip()
    digits = "".join(character for character in raw if character.isdigit())
    if not digits:
        return None
    if raw.startswith("+") or len(digits) > 10:
        return digits
    return None


def phone_on_record(record: CandidateRecord, phone_key: Optional[str]) -> Optional[str]:
    """The number of theirs that `phone_key` found, as it was written.

    Usually the profile's. A website applicant may have typed another number
    than the one on their resume, and be found by that.
    """
    own = record.profile.phone_e164 or record.profile.phone
    typed = (application.phone for application in record.website_applications)
    return next((n for n in (own, *typed) if phone_key and normalize_phone(n) == phone_key), own)


# --------------------------------------------------------------------------- #
#  Listing projections
# --------------------------------------------------------------------------- #
# A candidate document carries the OCR provider's verbatim response under
# `raw_ocr`, and a second copy of it under `profile.raw_ocr`. That payload is
# the whole document text plus per-page text — tens to hundreds of kilobytes
# each, so a page of 200 rows was moving megabytes out of Atlas, through
# Pydantic, and over the wire every few seconds. Nothing in a list row reads it.
#
# The fields are named rather than excluded on purpose: an allow-list cannot be
# defeated by someone adding a new blob to the schema tomorrow. Anything not
# named here is available from `GET /candidates/{id}`.
LIST_PROJECTION = {
    "_id": 1,
    "candidate_code": 1,
    "status": 1,
    "duplicate_of": 1,
    "auto_reply_sent": 1,
    "email_key": 1,
    "phone_key": 1,
    "resume_hash": 1,
    "created_at": 1,
    "updated_at": 1,
    # Identity and the columns the directory sorts, searches and filters on.
    "profile.full_name": 1,
    "profile.email": 1,
    "profile.phone": 1,
    "profile.confidence": 1,
    "profile.location": 1,
    "profile.skills": 1,
    # `technical_skills` is the same list again — the Veris mapper assigns one
    # to both — and `languages` and `resume_summary` are read by the job-order
    # matcher alone, which has `MATCH_PROJECTION` below. None of them is on a
    # list row, and together they were a fifth of every page.
    "profile.current_designation": 1,
    "profile.current_company": 1,
    "nationality_check": 1,
    # The search box finds a website applicant by what they typed as well as by
    # what their resume says.
    "website_applications.application_id": 1,
    "website_applications.name": 1,
    "website_applications.email": 1,
    "website_applications.phone": 1,
    # The job a WhatsApp candidate picked. A fresher has no designation, so
    # without these the Role column has nothing to show for them.
    "profile.job_title": 1,
    "profile.job_category": 1,
    "profile.job_preference": 1,
    "job.job": 1,
    "job.job_category": 1,
    "job.job_category_title": 1,
    # Where they want to work: counted on the Overview, and the country the
    # assignment dialog opens on.
    "profile.destination_country": 1,
    "job.country.destination_country": 1,
    "profile.total_experience_years": 1,
    # The list reads one thing from the career: the most recent designation,
    # as the fallback for a candidate whose profile has no `current_designation`.
    # The whole array — every employer, every description — was the single
    # heaviest field on the row at ~1.2 KB, for one string.
    "profile.work_experience": {"$slice": 1},
    # Enough of the attachment to name it and report how it was read.
    "resume.original_filename": 1,
    # Read only long enough to derive `resume_available`. The pointer itself is
    # removed before the row leaves the repository.
    "resume.storage_key": 1,
    "resume.extraction_method": 1,
    "resume.ocr_used": 1,
    # Who sent it — the fallback for a résumé with no name or address in it.
    "source_email.from_name": 1,
    "source_email.from_addr": 1,
    "source_email.to_addr": 1,
    "source_email.subject": 1,
    "source_bot_number": 1,
    "source_bot_id": 1,
    # The agent who sent it, for the label in the candidate list.
    "submitted_by_agent.agent_id": 1,
    "submitted_by_agent.agent_name": 1,
    "submitted_by_agent.contact_name": 1,
    # Allocation and verdict: the staff queue sorts and colours rows by these,
    # and the SLA countdown in the list is `assigned_at` against `viewed_at`.
    "assigned_staff_id": 1,
    "assigned_staff_name": 1,
    "assigned_at": 1,
    "latest_assignment_remark": 1,
    "viewed_at": 1,
    "evaluation_status": 1,
    "evaluation_score": 1,
    "evaluated_at": 1,
    # The staff remarks, so the list can show them without opening the profile.
    # Capped at 1,000 characters when saved, and empty for most of the pool.
    "evaluation_notes": 1,
    # Where the candidate stands with the outside world. The list has to be able
    # to show that somebody is out with a company, or locked to a placement,
    # without opening every profile to find out.
    "recruitment_status": 1,
    "submission_target_type": 1,
    "submission_target_name": 1,
    "submission_date": 1,
    # Which requisition the submission was made against, so Job Orders can
    # show who has already gone to the client on each order.
    "job_order_id": 1,
    "interview_status": 1,
    "offer_status": 1,
    "last_outcome": 1,
    "placement_locked": 1,
    # When the résumé arrived, so a row that has never been allocated can still
    # show how long it has been waiting.
    "ingested_at": 1,
    "processed_at": 1,
    # The same row, for a candidate the bot wrote straight into the collection
    # under its own field names. Without these the projection would strip the
    # only copy of the name, the number and the registration date before
    # `whatsapp_compat.normalize` ever saw the document, and the row would
    # render as the empty placeholder it used to.
    **whatsapp_compat.LIST_PROJECTION,
}

# A list row plus the evidence the job-order matcher scores against. Skills,
# languages, the summary and the full work history are what
# `calculateCandidateMatch` reads; nothing else needs them, so nothing else is
# served them.
MATCH_PROJECTION = {
    **LIST_PROJECTION,
    "profile.technical_skills": 1,
    "profile.languages": 1,
    "profile.resume_summary": 1,
    "profile.work_experience": 1,
}

# The narrowest useful row: identity, state, and when it arrived. For callers
# that only need to enumerate candidates — counts, pickers, exports — and want
# nothing they did not ask for.
MINIMAL_PROJECTION = {
    "_id": 1,
    "candidate_code": 1,
    "status": 1,
    "created_at": 1,
    "profile.full_name": 1,
    "profile.email": 1,
    "profile.phone": 1,
    "profile.confidence": 1,
    # As above, for bot-written records.
    **whatsapp_compat.MINIMAL_PROJECTION,
}

# What the balancer needs to level the collection: who holds each profile and
# whether anyone has touched it. Nothing else — a rebalance reads every document
# in the collection, and the OCR payload would make that a multi-megabyte scan.
REBALANCE_PROJECTION = {
    "_id": 1,
    "assigned_staff_id": 1,
    "assigned_staff_name": 1,
    "viewed_at": 1,
    "evaluation_status": 1,
    "manually_assigned": 1,
    # The latest ownership entry only: it identifies manual moves recorded
    # before `manually_assigned` existed.
    "assignment_history": {"$slice": -1},
    "created_at": 1,
    # Country selects the responsible allocation desk before workload is
    # compared inside that desk.
    "profile.destination_country": 1,
    # A WhatsApp registration still being answered is not placed yet — see
    # `AWAITING_OWNER`.
    "registration.complete": 1,
}

#: A profile that should have an owner and has none.
#:
#: Not simply "no owner": a WhatsApp registration reaches the CRM while the
#: candidate is still answering, often before they have said which country
#: they want. Placing it then puts it on the desk for a blank destination — the
#: other-countries desk — and when they go on to answer "Singapore" the intake
#: will not move a candidate who already has an owner. So an unfinished
#: registration waits, exactly as the intake itself waits (it allocates on the
#: delivery that completes the registration). Records with no `registration`
#: at all — mailbox and upload intake — are complete by definition.
AWAITING_OWNER = {"assigned_staff_id": None, "registration.complete": {"$ne": False}}

# What an SLA alert is written from.
SLA_PROJECTION = {
    "_id": 1,
    "assigned_staff_id": 1,
    "assigned_staff_name": 1,
    "assigned_at": 1,
    "ingested_at": 1,
    "created_at": 1,
    "viewed_at": 1,
    "evaluation_status": 1,
    "profile.full_name": 1,
    "profile.email": 1,
}

# The clock every SLA calculation runs from, in Mongo's own expression language:
# when this profile started waiting. `assigned_at` is the honest answer once
# someone owns it — allocation is what creates the obligation — and the arrival
# time is the fallback, so a profile nobody has been given is not silently
# exempt from the window it has already been sitting in.
SLA_CLOCK_EXPR = {"$ifNull": ["$assigned_at", {"$ifNull": ["$ingested_at", "$created_at"]}]}


def _minimal_row(doc: dict) -> dict:
    """Flatten a minimally-projected document into the listing contract."""
    doc = whatsapp_compat.normalize(doc)
    profile = doc.get("profile") or {}
    return {
        "id": str(doc["_id"]),
        "candidate_code": doc.get("candidate_code") or candidate_code(doc["_id"]),
        "full_name": profile.get("full_name"),
        "email": profile.get("email"),
        "phone": profile.get("phone"),
        "status": doc.get("status"),
        "confidence": profile.get("confidence"),
        "created_at": doc.get("created_at"),
    }


def _scoped(query: Optional[dict], staff_id: Optional[str]) -> dict:
    """Narrow a query to one staff member's own candidates.

    `staff_id` is None for an administrator, who sees the whole collection — so
    the admin path adds no filter rather than a filter that happens to match
    everything.

    Always returns a new dict. The projections and queries in this module are
    shared constants, and scoping one in place would leak one staff member's
    filter into every request that came after it.
    """
    scoped = dict(query or {})
    if staff_id:
        scoped["assigned_staff_id"] = staff_id
    return scoped



def evaluation_log_entry(
    action: str,
    actor: Optional[dict],
    *,
    status: Optional[str] = None,
    score: Optional[int] = None,
    remarks: Optional[str] = None,
    at=None,
) -> dict:
    """One row of `evaluation_history`: what was done, by whom, and with what verdict."""
    from app.core.models import utcnow

    actor = actor or {}
    return {
        "at": at or utcnow(),
        "action": action,
        "status": status,
        "score": score,
        "remarks": remarks,
        "by_user_id": actor.get("id"),
        "by_user_name": actor.get("name") or actor.get("email") or "Unknown user",
        "by_role": actor.get("role"),
    }

class CandidateRepository:
    def __init__(self, collection=None):
        # `is not None`, not `or`: a real pymongo Collection refuses truth-testing.
        self._coll = collection if collection is not None else get_candidates_collection()

    # ---- lookups ---------------------------------------------------------- #
    def find_by_message_id(self, message_id: str) -> Optional[CandidateRecord]:
        doc = self._coll.find_one({"source_email.message_id": message_id})
        return _record(doc) if doc else None

    def find_by_resume_hash(self, resume_hash: Optional[str]) -> Optional[CandidateRecord]:
        # A falsy hash finds nothing rather than everything. CV-less candidates
        # store no `resume_hash` at all, and `{"resume_hash": None}` in MongoDB
        # matches every document where the field is missing — so without this
        # guard, looking up "the candidate with no résumé hash" would return an
        # arbitrary CV-less stranger.
        if not resume_hash:
            return None
        doc = self._coll.find_one({"resume_hash": resume_hash})
        if not doc:
            # A CV a recruiter has since replaced is still this candidate's.
            # Without this, the old file arriving again by email would no
            # longer be recognised and would create the person a second time.
            doc = self._coll.find_one({
                "attachments": {"$elemMatch": {
                    "kind": {"$in": list(SERVER_ATTACHMENT_KINDS)}, "sha256": resume_hash,
                }},
            })
        return _record(doc) if doc else None

    def find_by_idempotency_key(self, key: Optional[str]) -> Optional[CandidateRecord]:
        """The candidate a previous call with this key created, if any."""
        if not key:
            return None
        doc = self._coll.find_one({"idempotency_key": key}) or self._coll.find_one(
            {"idempotency_aliases": key}
        )
        return _record(doc) if doc else None

    def find_bot_document(
        self, wa_id: Optional[str], application_id: Optional[str] = None
    ) -> Optional[CandidateRecord]:
        """The bot's own copy of this conversation, if it reached here first.

        The bot files a finished conversation into this collection directly as
        well as through the intake. Such a row has none of the keys the other
        lookups read, so without this the intake creates the person again
        beside it. Only a row the CRM has not taken over yet is returned.
        """
        digits = "".join(ch for ch in str(wa_id or "") if ch.isdigit())
        ors = [{"waId": digits}] if digits else []
        if application_id:
            ors.append({"applicationId": application_id})
        if not ors:
            return None
        doc = self._coll.find_one(
            {"profile": {"$exists": False}, "$or": ors}, sort=[("_id", ASCENDING)]
        )
        return _record(doc) if doc else None

    def adopt_bot_document(
        self, candidate_id: str, *, idempotency_key: Optional[str], phone_key: Optional[str]
    ) -> bool:
        """Turn the bot's own copy into a CRM record, in place.

        In place because staff may already have reviewed it: the owner, the
        verdict and the history stay where they are. What is added is the
        profile and the keys every later lookup finds the person by.
        """
        doc = self._coll.find_one({**_id_filter(candidate_id), "profile": {"$exists": False}})
        if not doc:
            return False
        shaped = whatsapp_compat.normalize(doc)
        updates = {
            field: shaped[field]
            for field in ("profile", "source", "created_at", "ingested_at")
            if shaped.get(field) is not None
        }
        if idempotency_key:
            updates["idempotency_key"] = idempotency_key
        if phone_key:
            updates["phone_key"] = phone_key
        try:
            result = self._coll.update_one(
                {"_id": doc["_id"], "profile": {"$exists": False}}, {"$set": updates}
            )
        except DuplicateKeyError:
            # Another record already answers for this conversation.
            return False
        if result.modified_count:
            log.info("Candidate %s, filed directly by the bot, is now a CRM record", candidate_id)
        return bool(result.modified_count)

    def list_sharing_number_or_file(
        self, phones: Collection[str], file_hash: Optional[str], limit: int = 50
    ) -> List[CandidateRecord]:
        """Everyone with one of these numbers anywhere on the record, or this CV.

        Possibilities, not matches: families and agents share numbers, and an
        agent sends one file for several people. The caller compares names.
        """
        from app.db.dedup import normalize_phone

        keys = sorted({key for key in map(normalize_phone, phones) if key})
        ors: List[dict] = []
        if keys:
            digits = sorted({"".join(ch for ch in phone if ch.isdigit()) for phone in phones if phone})
            ors += [
                {"phone_key": {"$in": keys}},
                {"contacts.key": {"$in": keys}},
                # The bot's own shape: whole numbers with the country code.
                {"contacts.normalized": {"$in": digits}},
            ]
        if file_hash:
            ors += [
                {"resume_hash": file_hash},
                {"resume.sha256": file_hash},
                {"profile.additional_info.cv_sha256": file_hash},
            ]
        if not ors:
            return []
        cursor = self._coll.find({"$or": ors, "profile": {"$exists": True}}).sort(
            "created_at", ASCENDING
        ).limit(limit)
        return [_record(doc) for doc in cursor]

    def find_by_passport_key(self, key: Optional[str]) -> Optional[CandidateRecord]:
        """The canonical candidate holding this normalized passport number."""
        if not key:
            return None
        doc = self._coll.find_one({"passport_key": key}, sort=[("created_at", ASCENDING)])
        return _record(doc) if doc else None

    def find_by_email_key(self, email_key: Optional[str]) -> Optional[CandidateRecord]:
        """The canonical candidate holding this normalized address.

        Oldest first, for the same reason `find_by_email_or_phone` sorts: the
        oldest record is the one carrying the allocation, the evaluation and the
        documents already filed.
        """
        if not email_key:
            return None
        doc = self._coll.find_one(
            {"email_key": email_key}, sort=[("created_at", ASCENDING)]
        )
        return _record(doc) if doc else None

    def find_by_email_or_phone(
        self, email_key: Optional[str], phone_key: Optional[str]
    ) -> Optional[CandidateRecord]:
        """The person behind this address or number, oldest first.

        The sort is not decoration. One phone number can reach more than one
        document — a candidate the mailbox pipeline ingested from a CV and the
        same candidate registering on WhatsApp, or two records from before this
        check existed — and `find_one` with no sort returns whichever the
        storage engine happens to reach first, which is not stable between
        calls. That made "the same person" resolve to a different record on two
        consecutive submissions, so half a registration landed on each.

        Oldest wins because the oldest is the one with the history hanging off
        it: the allocation, the evaluation, the documents already filed.
        """
        ors = []
        if email_key:
            ors.append({"email_key": email_key})
        if phone_key:
            ors.append({"phone_key": phone_key})
        if not ors:
            return None
        doc = self._coll.find_one({"$or": ors}, sort=[("created_at", ASCENDING)])
        if doc is None:
            # A website applicant's keys come from their resume. What they typed
            # on the form is theirs too, unless somebody holds it outright.
            typed = [{f"website_applications.{key}": value} for part in ors for key, value in part.items()]
            doc = self._coll.find_one({"$or": typed}, sort=[("created_at", ASCENDING)])
        return _record(doc) if doc else None

    def find_by_website_email(self, email_key: Optional[str]) -> Optional[CandidateRecord]:
        """Whoever typed this address on the website, oldest first."""
        if not email_key:
            return None
        doc = self._coll.find_one(
            {"website_applications.email_key": email_key}, sort=[("created_at", ASCENDING)]
        )
        return _record(doc) if doc else None

    def list_by_phone_key(self, phone_key: Optional[str], limit: int = 50) -> List[CandidateRecord]:
        """Everyone on this number, or who typed it on the website, oldest first.

        `find_by_email_or_phone` returns one person. A shared family or agent
        phone has several, and deciding which of them an applicant is means
        looking at all of them.
        """
        if not phone_key:
            return []
        cursor = self._coll.find(
            {"$or": [{"phone_key": phone_key}, {"website_applications.phone_key": phone_key}]}
        ).sort("created_at", ASCENDING).limit(limit)
        return [_record(doc) for doc in cursor]

    def find_by_website_application(self, application_id: Optional[str]) -> Optional[CandidateRecord]:
        """The candidate a website application was already filed under, if any."""
        if not application_id:
            return None
        doc = self._coll.find_one({"website_applications.application_id": application_id})
        return _record(doc) if doc else None

    def add_website_application(
        self,
        candidate_id: str,
        application: "WebsiteApplication",
        *,
        contacts: Sequence["CandidateContact"] = (),
        attachment: Optional["CandidateAttachment"] = None,
    ) -> bool:
        """File one more website application under an existing candidate.

        The application and its file are written together, and only while the
        application is not on the record yet, so a retry adds neither twice.
        Returns False when it was already there or the candidate is gone.
        """
        from app.core.models import utcnow

        push: dict = {"website_applications": application.model_dump(mode="python", exclude_none=True)}
        if attachment is not None:
            push["attachments"] = attachment.model_dump(mode="python")
        result = self._coll.update_one(
            {
                **_id_filter(candidate_id),
                "website_applications.application_id": {"$ne": application.application_id},
            },
            {"$push": push, "$set": {"updated_at": utcnow()}},
        )
        for contact in contacts:
            self._merge_contact(candidate_id, contact)
        return bool(result.modified_count)

    def _merge_contact(self, candidate_id: str, contact: "CandidateContact") -> None:
        """Add a number, or add its sources to the entry that already has it."""
        doc = self._coll.find_one(_id_filter(candidate_id), {"contacts": 1}) or {}
        for index, stored in enumerate(doc.get("contacts") or []):
            known = CandidateContact.model_validate(stored)
            if known.key != contact.key:
                continue
            self._coll.update_one(
                _id_filter(candidate_id),
                {"$set": {
                    f"contacts.{index}.sources": list(dict.fromkeys([*known.sources, *contact.sources])),
                    f"contacts.{index}.last_seen_at": contact.last_seen_at or known.last_seen_at,
                }},
            )
            return
        self._coll.update_one(
            _id_filter(candidate_id),
            {"$push": {"contacts": contact.model_dump(mode="python", exclude_none=True)}},
        )

    def adopt_idempotency_key(self, candidate_id: str, key: Optional[str]) -> bool:
        """Record which conversation this candidate came from, if none is on file.

        Called when the *phone* matched rather than the key: the record exists,
        this submission belongs to it, and nothing yet links the two. Writing
        the key down means the next submission from the same conversation takes
        the direct lookup instead of the phone one.

        Fills a blank only. A record that already carries a key keeps it — that
        key names the conversation which created the record, and this one did
        not — and the new key goes into `idempotency_aliases`, so the person's
        second number is recognised directly from then on. The filter, rather than a read-then-write, is what makes that true
        when two submissions arrive together.

        A `DuplicateKeyError` means another record claimed this key in between.
        That is the sparse unique index doing its job, and it is swallowed: the
        profile refresh this accompanies has already happened and is the half
        that mattered.
        """
        if not key:
            return False
        try:
            result = self._coll.update_one(
                {**_id_filter(candidate_id), "idempotency_key": {"$in": [None, ""]}},
                {"$set": {"idempotency_key": key}},
            )
        except DuplicateKeyError:
            log.info(
                "Idempotency key %s is already held by another candidate; leaving %s as it is",
                key, candidate_id,
            )
            return False
        if result.modified_count:
            return True
        self._coll.update_one(
            {**_id_filter(candidate_id), "idempotency_key": {"$ne": key}},
            {"$addToSet": {"idempotency_aliases": key}},
        )
        return False

    def add_contact(self, candidate_id: str, contact: "CandidateContact") -> None:
        """Keep one more number on the candidate, beside the one they had."""
        self._merge_contact(candidate_id, contact)

    # ---- writes ----------------------------------------------------------- #
    def insert(self, record: CandidateRecord, *, not_same_as: Collection[str] = ()) -> str:
        """Store a new candidate, or return the id of the one they already are.

        `not_same_as` names candidates on the same phone that the caller has
        compared and judged to be other people. The phone check skips them; the
        stronger identities (passport, file, email) still apply.
        """
        # Intake routes check for duplicates before calling insert, but that
        # lookup is not atomic. Two concurrent routes can both see no match.
        # Repeat the identity decision while holding a short distributed lease.
        with _LOCAL_CREATION_LOCK, self._creation_lock(record):
            existing = self._find_insert_duplicate(record, not_same_as)
            if existing:
                log.info(
                    "Candidate insert %s resolved to existing candidate %s",
                    record.id,
                    existing.id,
                )
                return existing.id

            try:
                self._coll.insert_one(record.to_mongo())
            except DuplicateKeyError:
                # Unique indexes remain the final defence. Resolve the winner
                # rather than returning a 500 for a harmless concurrent retry.
                existing = self._find_insert_duplicate(record, not_same_as)
                if existing:
                    return existing.id
                raise
        # The website's applicants are promised that logs do not carry their details.
        label = "website" if record.source == "website" else record.profile.full_name
        log.info("Inserted candidate %s (%s)", record.id, label)
        return record.id

    def _find_insert_duplicate(
        self, record: CandidateRecord, not_same_as: Collection[str] = ()
    ) -> Optional[CandidateRecord]:
        """Resolve identities using the same strengths as all intake routes."""
        # Passport identifies the person even when a stale conversation key
        # points elsewhere. Names are deliberately not identities.
        existing = self.find_by_passport_key(record.passport_key)
        if existing:
            return existing
        existing = self.find_by_idempotency_key(record.idempotency_key)
        if existing:
            return existing
        existing = self.find_by_resume_hash(record.resume_hash)
        if existing:
            return existing
        existing = self.find_by_email_key(record.email_key)
        if existing:
            return existing

        if not record.phone_key:
            return None
        if not_same_as:
            existing = next(
                (c for c in self.list_by_phone_key(record.phone_key) if c.id not in not_same_as),
                None,
            )
        else:
            existing = self.find_by_email_or_phone(None, record.phone_key)
        if not existing:
            return None

        # A shared family/agent phone is valid when the applications carry two
        # distinct email identities. Phone closes the no-email WhatsApp race;
        # it must not override evidence that these are different people.
        if (
            record.email_key
            and existing.email_key
            and record.email_key != existing.email_key
        ):
            return None

        # normalize_phone intentionally compares the national tail. If both
        # records provide full international numbers, keep different country
        # codes separate even when their final ten digits match.
        incoming = _international_phone(record.profile.phone_e164 or record.profile.phone)
        stored = _international_phone(phone_on_record(existing, record.phone_key))
        if incoming and stored and incoming != stored:
            return None
        return existing

    @contextmanager
    def _creation_lock(self, record: CandidateRecord):
        """Hold short Mongo leases for every identity carried by ``record``."""
        identities = {
            f"passport:{record.passport_key}" if record.passport_key else "",
            f"idempotency:{record.idempotency_key}" if record.idempotency_key else "",
            f"resume:{record.resume_hash}" if record.resume_hash else "",
            f"email:{record.email_key}" if record.email_key else "",
            f"phone:{record.phone_key}" if record.phone_key else "",
        }
        # Hash keys so this operational collection never stores contact PII.
        # Sorted acquisition prevents deadlock between multi-identity records.
        lock_ids = sorted(
            hashlib.sha256(value.encode("utf-8")).hexdigest()
            for value in identities
            if value
        )
        if not lock_ids:
            yield
            return

        try:
            lock_collection = self._coll.database[_CREATION_LOCK_COLLECTION]
        except (AttributeError, TypeError):
            # Minimal fake collections have no database. The process-local
            # lock surrounding this context still makes their inserts safe.
            yield
            return

        token = uuid.uuid4().hex
        acquired: list[str] = []
        deadline = time.monotonic() + _CREATION_LOCK_WAIT_SECONDS
        try:
            for lock_id in lock_ids:
                while True:
                    now = datetime.now(timezone.utc)
                    try:
                        lock_collection.insert_one(
                            {
                                "_id": lock_id,
                                "token": token,
                                "expires_at": now
                                + timedelta(seconds=_CREATION_LOCK_TTL_SECONDS),
                            }
                        )
                        acquired.append(lock_id)
                        break
                    except DuplicateKeyError:
                        # Reclaim only a lease whose holder has expired.
                        lock_collection.delete_one(
                            {"_id": lock_id, "expires_at": {"$lte": now}}
                        )
                        if time.monotonic() >= deadline:
                            raise RuntimeError(
                                "Timed out waiting for another candidate intake to finish"
                            )
                        time.sleep(0.02)
            yield
        finally:
            if acquired:
                lock_collection.delete_many(
                    {"_id": {"$in": acquired}, "token": token}
                )

    def claim_passport(
        self,
        candidate_id: str,
        passport_number: Optional[str],
        source: str = "ocr",
    ) -> Optional[str]:
        """Assign a passport identity and return the candidate that owns it.

        The unique index makes this safe when two registrations arrive at the
        same time. If another candidate already owns the number, that
        candidate's id is returned and the requested record is unchanged.
        """
        from app.core.models import utcnow
        from app.db.dedup import normalize_passport

        key = normalize_passport(passport_number)
        if not key:
            return candidate_id
        try:
            result = self._coll.update_one(
                _id_filter(candidate_id),
                {"$set": {
                    "passport_key": key,
                    "passport_key_source": source,
                    "updated_at": utcnow(),
                }},
            )
        except DuplicateKeyError:
            existing = self.find_by_passport_key(key)
            return existing.id if existing else None
        return candidate_id if result.matched_count else None

    def log_evaluation_event(self, candidate_id: str, entry: dict) -> None:
        """Append one entry to the candidate's verdict/review audit trail."""
        self._coll.update_one(_id_filter(candidate_id), {"$push": {"evaluation_history": entry}})

    def update_status(self, candidate_id: str, status: str, duplicate_of: Optional[str] = None) -> None:
        from app.core.models import utcnow

        self._coll.update_one(
            _id_filter(candidate_id),
            {"$set": {"status": status, "duplicate_of": duplicate_of, "updated_at": utcnow()}},
        )

    def _dedup_key_update(
        self, candidate_id: str, profile: CandidateProfile, existing_doc: Optional[dict]
    ) -> tuple[dict, dict, Optional[dict]]:
        """The `$set` and `$unset` halves for `email_key`/`phone_key`.

        Two ways this used to fail a save outright, both on the unique sparse
        `email_key` index (`app/db/mongo.py`):

          * A blank address was written as `email_key: null`. A sparse index
            skips a *missing* field, not a null one, so the first email-less
            candidate saved cleanly and every one after it collided on null —
            which is most WhatsApp and blue-collar candidates.
          * An address another candidate already holds. The startup backfill
            releases the key on the later of two such records, and the next
            edit of that record tried to claim it straight back.

        So a blank key is unset, never nulled, and an address that belongs to
        someone else is saved in the profile but not claimed — the same thing
        the backfill does with an existing collision. The third value is the
        record that holds it, so the caller can say so.
        """
        from app.db.dedup import normalize_email, normalize_phone

        to_set: dict = {}
        to_unset: dict = {}
        conflict: Optional[dict] = None

        email_key = normalize_email(profile.email)
        if email_key:
            owner = self._coll.find_one(
                {"email_key": email_key}, {"_id": 1, "candidate_code": 1}
            )
            this_id = str(existing_doc["_id"]) if existing_doc else candidate_id
            if owner and str(owner["_id"]) != this_id:
                conflict = owner
                to_unset["email_key"] = ""
            else:
                to_set["email_key"] = email_key
        else:
            to_unset["email_key"] = ""

        phone_key = normalize_phone(profile.phone)
        if phone_key:
            to_set["phone_key"] = phone_key
        else:
            to_unset["phone_key"] = ""

        return to_set, to_unset, conflict

    def _write_with_keys(self, candidate_id: str, to_set: dict, to_unset: dict):
        """Apply an update, retrying without `email_key` if it lost a race.

        `_dedup_key_update` looked the address up first, but another save can
        claim it between that read and this write. Losing that race must still
        save the profile; only the key is given up.
        """
        update: dict = {"$set": to_set}
        if to_unset:
            update["$unset"] = to_unset
        try:
            return self._coll.update_one(_id_filter(candidate_id), update)
        except DuplicateKeyError:
            if "email_key" not in to_set:
                raise
            retry_set = {k: v for k, v in to_set.items() if k != "email_key"}
            update = {"$set": retry_set, "$unset": {**to_unset, "email_key": ""}}
            return self._coll.update_one(_id_filter(candidate_id), update)

    def update_profile(self, candidate_id: str, profile: CandidateProfile) -> Optional[dict]:
        """Save an edited profile.

        Returns the other candidate already holding this profile's email
        address (`_id` and `candidate_code`), or None. The edit is saved either
        way; see `_dedup_key_update`.
        """
        from app.core.models import utcnow

        # Ensure work_experience items have both title and designation set
        if profile.work_experience:
            for exp in profile.work_experience:
                if exp.designation and not exp.title:
                    exp.title = exp.designation
                elif exp.title and not exp.designation:
                    exp.designation = exp.title

        profile_dump = profile.model_dump(mode="python")

        # `raw_ocr` is the extractor's verbatim output, not a mirror of the
        # edited profile. It used to be rewritten here on every save — the
        # profile was copied into `raw_ocr["profile"]`, which on the next save
        # was copied in again *inside* that copy, so the document grew a nested
        # doll of itself and the Raw JSON tab no longer showed what Veris
        # returned. The stored payload is now immutable: an edit changes
        # `profile`, never `raw_ocr`.
        existing_doc = self._coll.find_one(_id_filter(candidate_id))
        stored_raw = existing_doc.get("raw_ocr") if existing_doc else None
        if not isinstance(stored_raw, dict) or not stored_raw:
            stored_raw = getattr(profile, "raw_ocr", None)

        # Both copies of the payload (record-level and profile-level) must stay
        # byte-identical; the incoming profile carries whatever the browser sent
        # back, so the stored one wins.
        profile_dump["raw_ocr"] = stored_raw if isinstance(stored_raw, dict) and stored_raw else None

        key_set, key_unset, conflict = self._dedup_key_update(candidate_id, profile, existing_doc)
        update_dict = {
            "profile": profile_dump,
            **key_set,
            "updated_at": utcnow(),
        }
        if isinstance(stored_raw, dict) and stored_raw:
            update_dict["raw_ocr"] = stored_raw

        self._write_with_keys(candidate_id, update_dict, key_unset)
        return conflict

    def replace_extraction(self, candidate_id: str, profile: CandidateProfile) -> bool:
        """Overwrite the parsed profile *and* the verbatim payload behind it.

        Deliberately not `update_profile`. That one is the human edit path and
        protects `raw_ocr` from being overwritten, which is right: an edit
        changes what a recruiter sees, never what the extractor said. This is
        the opposite operation — the document has been read again, so both the
        profile and the payload it was derived from are replaced together, and
        leaving the old payload in place would make the record describe an
        extraction that no longer produced it.

        Used when a profile was built by a degraded path (a Veris outage
        falling back to the heuristic parser) and the file can now be read
        properly. The original upload is never touched.
        """
        from app.core.models import utcnow

        for exp in profile.work_experience or []:
            if exp.designation and not exp.title:
                exp.title = exp.designation
            elif exp.title and not exp.designation:
                exp.designation = exp.title

        payload = profile.model_dump(mode="python")
        raw = payload.get("raw_ocr") if isinstance(payload.get("raw_ocr"), dict) else None

        # The same key rules as a human edit: a re-read that finds no address,
        # or one another candidate holds, must not fail on the email index.
        existing = self._coll.find_one(_id_filter(candidate_id), {"_id": 1})
        key_set, key_unset, conflict = self._dedup_key_update(candidate_id, profile, existing)
        if conflict:
            log.warning(
                "Re-read profile for %s carries an email already on %s; key not claimed",
                candidate_id, conflict.get("_id"),
            )
        result = self._write_with_keys(
            candidate_id,
            {"profile": payload, "raw_ocr": raw, **key_set, "updated_at": utcnow()},
            key_unset,
        )
        if result.matched_count:
            log.info("Replaced the extraction for candidate %s", candidate_id)
        return bool(result.matched_count)

    #: Profile fields a re-registration is allowed to refresh.
    #
    #: An allow-list, not a deny-list, and that direction is the whole point.
    #: Adding a field to `CandidateProfile` must not silently make it writable
    #: by anyone who re-runs the bot's flow — a new field is not refreshable
    #: until somebody decides it is and puts it here.
    WHATSAPP_REFRESHABLE_FIELDS = (
        "full_name",
        "phone",
        "phone_e164",
        "location",
        "city",
        "country",
        "destination_country",
        "job_preference",
        "job_category",
        "job_id",
        "job_title",
        "course_or_trade",
        "state_preference",
        "available_from",
        "job_answers",
        "trade_skills",
        "skills",
        "languages",
        "education",
        "total_experience_band",
        "total_experience_years",
        "passport_number",
        "passport_expiry",
        # ---- read off the CV -------------------------------------------- #
        # A résumé sent over WhatsApp is parsed into the same shape a résumé
        # sent by email is, and until these were listed here that parse was
        # arriving and being dropped: the candidate's employers, their
        # education and their certificates were all in the submission and none
        # of them were written. A recruiter opening a WhatsApp candidate saw
        # six fields where an emailed one showed a career.
        #
        # `education` is not repeated here: it is already listed above, where it
        # has always been, and the field is the same one.
        "work_experience",
        "certifications",
        "licenses",
        "projects",
        "achievements",
        "technical_skills",
        "phone_numbers",
        "current_company",
        "current_designation",
        "resume_summary",
        "linkedin_url",
        "github_url",
        "portfolio_url",
        "additional_info",
        "raw_ocr",
    )

    def refresh_whatsapp_profile(self, candidate_id: str, profile: CandidateProfile) -> None:
        """Update the facts a candidate can restate, and nothing else.

        Someone who walks through the bot a second time — because they changed
        their mind about a destination, or simply started over — is telling us
        about *themselves*. They are not telling us anything about how the
        agency has assessed them.

        So this writes profile fields and stops. `evaluation_status`,
        `evaluation_score`, `evaluation_notes`, `assigned_staff_id`,
        `viewed_at`: none of them appear below, and none of them can be reached
        from here. That is deliberate and it is the most important property of
        this method. A recruiter who spent twenty minutes assessing someone and
        marked them `rejected` must not find them back in the queue as `pending`
        because the candidate reopened WhatsApp — and an SLA clock must not
        restart on a profile that was reviewed last week.

        Only fields with a real value are written. A second registration that
        skipped a question must not blank the answer the first one captured.
        """
        from app.core.models import utcnow
        from app.db.dedup import normalize_email, normalize_phone

        incoming = profile.model_dump(mode="python")
        updates: dict = {}

        for field in self.WHATSAPP_REFRESHABLE_FIELDS:
            value = incoming.get(field)
            if value in (None, "", [], {}):
                continue
            updates[f"profile.{field}"] = value

        if not updates:
            return

        # The dedup keys are derived, so they follow whatever the phone became.
        if profile.phone:
            updates["phone_key"] = normalize_phone(profile.phone)
        email_key = normalize_email(profile.email)
        if email_key:
            # `email_key` is unique, and an address somebody else already holds
            # used to fail the whole delivery: the person's answers and their CV
            # never arrived. Such an address is simply not claimed.
            owner = self._coll.find_one({"email_key": email_key}, {"_id": 1})
            if owner is None or str(owner["_id"]) == str(candidate_id):
                updates["email_key"] = email_key

        updates["updated_at"] = utcnow()
        self._write_with_keys(candidate_id, updates, {})
        log.info("Refreshed WhatsApp profile fields on candidate %s", candidate_id)

    def set_nationality_check(self, candidate_id: str, check: Optional[NationalityCheck]) -> None:
        """Mark a candidate for a nationality check, or take the mark off."""
        change = (
            {"$set": {"nationality_check": check.model_dump(mode="python")}}
            if check else {"$unset": {"nationality_check": ""}}
        )
        self._coll.update_one(_id_filter(candidate_id), change)

    def set_source_bot(self, candidate_id: str, *, number: str = "", phone_number_id: str = "") -> None:
        """Record which receiving WhatsApp business line produced the candidate."""
        from app.core.models import utcnow

        said = {}
        if number.strip():
            said["source_bot_number"] = number.strip()
        if phone_number_id.strip():
            said["source_bot_id"] = phone_number_id.strip()
        if not said:
            return
        # Another line whose number was not sent: the old line's must not stay.
        if "source_bot_number" not in said:
            self._coll.update_one(
                {**_id_filter(candidate_id), "source_bot_id": {"$ne": said["source_bot_id"]}},
                {"$unset": {"source_bot_number": ""}},
            )
        self._coll.update_one(_id_filter(candidate_id), {"$set": {**said, "updated_at": utcnow()}})

    def refresh_whatsapp_sections(
        self,
        candidate_id: str,
        *,
        registration=None,
        job=None,
    ) -> None:
        """Update the two sections the conversation owns, and nothing else.

        The same rule `refresh_whatsapp_profile` follows, for the same reason:
        what the candidate says about themselves may be restated as often as
        they like, and what the agency decided about them may not be touched
        from here at all. These two objects are entirely the bot's — a
        registration's progress and the answers it collected about the job — so
        they are replaced wholesale rather than merged field by field. Merging
        would make an answer the candidate changed impossible to unset: someone
        who corrects "strict" to "any country" would keep the strict flag
        forever.

        Absent means "not sent", never "cleared". A caller that has nothing to
        say about a section leaves it exactly as it was, which is what lets an
        older bot — or a delivery built before these sections existed — go on
        working against this endpoint without erasing what a newer one wrote.
        """
        from app.core.models import utcnow

        updates: dict = {}
        if registration is not None:
            updates["registration"] = registration.model_dump(mode="python")
        if job is not None:
            updates["job"] = job.model_dump(mode="python")

        if not updates:
            return

        updates["updated_at"] = utcnow()
        self._coll.update_one(_id_filter(candidate_id), {"$set": updates})
        log.info("Refreshed WhatsApp sections on candidate %s: %s",
                 candidate_id, ", ".join(k for k in updates if k != "updated_at"))

    def attach_shared_resume(self, candidate_id: str, resume: "StoredResume") -> bool:
        """Attach a CV that may also be another candidate's.

        Agents and families send one file for several people, so two people
        holding the same file is ordinary. Each has to be able to be opened. The
        first keeps `resume_hash`, which is unique and says whose file an
        emailed copy belongs to; the second gets the file without it.
        """
        from app.core.models import utcnow

        try:
            return self.attach_resume(candidate_id, resume)
        except DuplicateKeyError:
            result = self._coll.update_one(
                _id_filter(candidate_id),
                {
                    "$set": {"resume": resume.model_dump(mode="python"), "updated_at": utcnow()},
                    "$unset": {"resume_hash": ""},
                },
            )
            log.info("Candidate %s has the same resume file as another candidate", candidate_id)
            return bool(result.matched_count)

    def attach_resume(self, candidate_id: str, resume: "StoredResume") -> bool:
        """Hang a stored résumé on a candidate that already exists.

        Used when the file arrives after the person does — an exempt candidate
        who sent a CV anyway, or one who sends it later. `resume_hash` is set
        from the same digest, because that field is what the unique index reads
        and a résumé recorded without one is a résumé the duplicate check cannot
        see.

        A `DuplicateKeyError` here means this exact file is already on another
        candidate. It is raised rather than swallowed: silently leaving the
        record without the résumé it was just given is the kind of quiet failure
        that gets discovered months later, and the caller can say something
        useful about it.

        Returns False when the candidate does not exist.
        """
        from app.core.models import utcnow

        result = self._coll.update_one(
            _id_filter(candidate_id),
            {
                "$set": {
                    "resume": resume.model_dump(mode="python"),
                    "resume_hash": resume.sha256,
                    "updated_at": utcnow(),
                }
            },
        )
        if result.matched_count:
            log.info("Attached resume %s to candidate %s", resume.storage_key, candidate_id)
        return bool(result.matched_count)

    def replace_resume(
        self,
        candidate_id: str,
        resume: "StoredResume",
        previous: Optional["CandidateAttachment"],
    ) -> bool:
        """Make `resume` the candidate's CV, keeping the one it replaces.

        The old CV is pushed onto `attachments` as a `previous_cv` in the same
        write that installs the new one, so there is no moment at which the
        record holds neither. It is kept rather than dropped because a reviewer
        may already have judged the candidate on it, and because an emailed
        candidate's passport and Aadhaar pages are cut out of that very file.

        Raises `DuplicateKeyError` when the new file is already another
        candidate's CV — `resume_hash` is unique. Returns False when the
        candidate does not exist.
        """
        from app.core.models import utcnow

        update: dict = {
            "$set": {
                "resume": resume.model_dump(mode="python"),
                "resume_hash": resume.sha256,
                "updated_at": utcnow(),
            }
        }
        if previous is not None:
            update["$push"] = {"attachments": previous.model_dump(mode="python")}
        result = self._coll.update_one(_id_filter(candidate_id), update)
        if result.matched_count:
            log.info("Replaced resume on candidate %s with %s", candidate_id, resume.storage_key)
        return bool(result.matched_count)

    def add_attachment(self, candidate_id: str, attachment: "CandidateAttachment") -> bool:
        """Append one attachment. Returns False when the candidate does not exist."""
        from app.core.models import utcnow

        result = self._coll.update_one(
            _id_filter(candidate_id),
            {
                "$push": {"attachments": attachment.model_dump(mode="python")},
                "$set": {"updated_at": utcnow()},
            },
        )
        return bool(result.matched_count)

    def remove_attachment(self, candidate_id: str, attachment_id: str) -> bool:
        """Take one attachment off the record. The stored file is the caller's."""
        from app.core.models import utcnow

        result = self._coll.update_one(
            _id_filter(candidate_id),
            {
                "$pull": {"attachments": {"id": attachment_id}},
                "$set": {"updated_at": utcnow()},
            },
        )
        return bool(result.modified_count)

    def mark_auto_reply_sent(self, candidate_id: str) -> None:
        from app.core.models import utcnow

        self._coll.update_one(
            _id_filter(candidate_id),
            {
                "$set": {"auto_reply_sent": True, "updated_at": utcnow()},
                # The error from an attempt that has since succeeded is history,
                # not state, and leaving it on the record makes a candidate who
                # *did* get their reply look like one who did not.
                "$unset": {"auto_reply_error": ""},
            },
        )

    def record_auto_reply_failure(self, candidate_id: str, error: str) -> int:
        """Count one failed send and keep why. Returns the new attempt count.

        The count is what stops the sweep retrying a permanently bad address on
        every cycle for ever — a candidate who applied with a typo in their own
        email otherwise costs an SMTP connection a minute, indefinitely.
        """
        from app.core.models import utcnow

        updated = self._coll.find_one_and_update(
            _id_filter(candidate_id),
            {
                "$inc": {"auto_reply_attempts": 1},
                "$set": {"auto_reply_error": (error or "")[:500], "updated_at": utcnow()},
            },
            projection={"auto_reply_attempts": 1},
            return_document=ReturnDocument.AFTER,
        )
        return int((updated or {}).get("auto_reply_attempts", 0))

    def find_awaiting_auto_reply(
        self, limit: int = 50, max_attempts: int = 5, grace_seconds: int = 0,
    ) -> List[CandidateRecord]:
        """Ingested candidates who are still owed their auto-reply.

        The guarantee behind "a candidate in the database gets a reply". Sending
        happens off the ingestion path, so it can be interrupted by a redeploy,
        an SMTP outage or a broker hiccup; this is what notices and finishes the
        job on the next cycle rather than leaving it to somebody running the CLI
        by hand.

        Four conditions, and each excludes a candidate who must *not* be mailed:

        * `status: "ingested"` — a record held for review has not earned a
          reply, and the pipeline applies the same rule at ingest time;
        * `auto_reply_sent` not true — the flag is written only by a send that
          returned, so this is exactly the set still owed;
        * under the attempt ceiling — see `record_auto_reply_failure`;
        * a real `source_email.from_addr`. WhatsApp and manual-intake
          candidates are stored with `source_email: None`, so this is what keeps
          the sweep on the mail side of the house where it belongs.

        `grace_seconds` excludes records touched too recently to judge — see
        `auto_reply_grace_seconds`. A send in flight on another worker looks
        identical to one that failed, and the only thing separating them is how
        long ago the record was last written.
        """
        query: dict = {
            "status": "ingested",
            "auto_reply_sent": {"$ne": True},
        }
        if grace_seconds and grace_seconds > 0:
            from datetime import timedelta

            from app.core.models import utcnow

            query["updated_at"] = {"$lt": utcnow() - timedelta(seconds=int(grace_seconds))}
        cursor = (
            self._coll.find(
                {
                    **query,
                    # `$not/$gte` rather than `$lt`, and the difference is the
                    # whole sweep: `$lt` does not match a document where the
                    # field is *absent*, and it is absent on every candidate
                    # written before this existed — which is all of them. The
                    # first run would have found nobody and looked like it had
                    # nothing to do.
                    "auto_reply_attempts": {"$not": {"$gte": int(max_attempts)}},
                    "source_email.from_addr": {"$regex": "@"},
                }
            )
            .sort("created_at", 1)
            .limit(max(1, int(limit)))
        )
        return [CandidateRecord.from_mongo(d) for d in cursor]

    def set_storage_backend(self, candidate_id: str, backend: str) -> None:
        """Record where this candidate's file now lives.

        Written when a résumé is moved or recovered into a different backend, so
        the download reaches for it in the right place first instead of
        rediscovering the move on every click.
        """
        from app.core.models import utcnow

        self._coll.update_one(
            _id_filter(candidate_id),
            {"$set": {"resume.storage_backend": backend, "updated_at": utcnow()}},
        )


    # ---- read APIs (extension seam for search/dashboard) ------------------ #
    def list_candidates(self, limit: int = 50, skip: int = 0) -> List[CandidateRecord]:
        """Whole documents, validated. For the CLI and scripts, not for the API.

        A list page served from this pays for the OCR payload twice over —
        once out of Atlas, once through Pydantic. `list_summaries` is what the
        `/candidates` endpoint uses.
        """
        cursor = self._coll.find().sort("created_at", -1).skip(skip).limit(limit)
        return [CandidateRecord.from_mongo(d) for d in cursor]

    def list_summaries(
        self,
        limit: int = 50,
        skip: int = 0,
        minimal: bool = False,
        query: Optional[dict] = None,
        staff_id: Optional[str] = None,
        projection: Optional[dict] = None,
        extra_projection: Optional[dict] = None,
    ) -> List[dict]:
        """A page of list rows, projected in the database.

        Returns plain dicts rather than `CandidateRecord`s, and deliberately so:
        a projected document is not a whole record, and validating it back into
        one would either fail on the missing required fields or force them to be
        made optional everywhere. The shape mirrors the record — `id` where
        Mongo has `_id` — so a list row reads the same as a detail response for
        the fields it does carry.

        `staff_id` narrows the page to that person's own candidates; None is an
        administrator and sees everything.

        `projection` replaces the row's fields outright, for a caller that reads
        a different set of them — the job-order matcher scores on evidence no
        list row carries. `extra_projection` adds fields one screen needs on top
        of the shared row, without widening it for every other caller.
        """
        fields = MINIMAL_PROJECTION if minimal else (projection or LIST_PROJECTION)
        if extra_projection and not minimal:
            fields = {**fields, **extra_projection}
        cursor = (
            self._coll.find(_scoped(query, staff_id), fields)
            .sort("created_at", -1)
            .skip(skip)
            .limit(limit)
        )
        if minimal:
            return [_minimal_row(doc) for doc in cursor]

        rows = []
        for doc in cursor:
            doc = whatsapp_compat.normalize(doc)
            doc["id"] = str(doc.pop("_id"))
            doc["candidate_code"] = doc.get("candidate_code") or candidate_code(doc["id"])
            resume = doc.get("resume")
            doc["resume_available"] = bool(
                isinstance(resume, dict) and resume.get("storage_key")
            )
            if isinstance(resume, dict):
                # Storage locators are private implementation details. The UI
                # gets the answer it needs, never the key used to reach it.
                resume.pop("storage_key", None)
            rows.append(doc)
        return rows

    def get_summary(
        self, candidate_id: str, extra_projection: Optional[dict] = None,
    ) -> Optional[dict]:
        """One candidate as a list row, for a screen refreshing a single line."""
        rows = self.list_summaries(
            limit=1, query=_id_filter(candidate_id), extra_projection=extra_projection,
        )
        return rows[0] if rows else None

    def get(self, candidate_id: str) -> Optional[CandidateRecord]:
        doc = self._coll.find_one(_id_filter(candidate_id))
        if not doc:
            return None
        # A bot-written document is mapped into the CRM's shape before it is
        # validated — unmapped it has no `profile` at all, which is a required
        # field, so the read would raise rather than return the candidate.
        return CandidateRecord.from_mongo(whatsapp_compat.normalize(doc))

    def delete(self, candidate_id: str) -> bool:
        res = self._coll.delete_one(_id_filter(candidate_id))
        return res.deleted_count > 0

    def record_deletion(self, record: CandidateRecord) -> None:
        """Persist only fingerprints needed to prevent automated resurrection.

        The candidate document itself is hard-deleted.  This deliberately does
        not retain their name, phone, email, profile, CV or identity data.
        """
        from app.core.models import utcnow

        doc = {
            "_id": record.id,
            "source": record.source,
            "idempotency_fingerprint": _fingerprint(record.idempotency_key),
            "phone_fingerprint": _fingerprint(record.phone_key),
            "email_fingerprint": _fingerprint(record.email_key),
            # A resume hash is already a one-way SHA-256 content fingerprint.
            "resume_hash": record.resume_hash or (record.resume.sha256 if record.resume else None),
            "message_fingerprint": _fingerprint(
                record.source_email.message_id if record.source_email else None
            ),
            "deleted_at": utcnow(),
        }
        self._coll.database[CANDIDATE_DELETIONS_COLLECTION].replace_one(
            {"_id": record.id},
            {key: value for key, value in doc.items() if value is not None},
            upsert=True,
        )

    def discard_deletion(self, candidate_id: str) -> None:
        """Rollback helper when the authoritative candidate delete fails."""
        self._coll.database[CANDIDATE_DELETIONS_COLLECTION].delete_one({"_id": candidate_id})

    def was_deleted(
        self,
        *,
        idempotency_key: Optional[str] = None,
        phone_key: Optional[str] = None,
        email_key: Optional[str] = None,
        resume_hash: Optional[str] = None,
        message_id: Optional[str] = None,
    ) -> bool:
        """Whether any stable signal belongs to a hard-deleted candidate."""
        candidates = [
            ("idempotency_fingerprint", _fingerprint(idempotency_key)),
            ("phone_fingerprint", _fingerprint(phone_key)),
            ("email_fingerprint", _fingerprint(email_key)),
            ("resume_hash", (resume_hash or "").strip() or None),
            ("message_fingerprint", _fingerprint(message_id)),
        ]
        query = [{field: value} for field, value in candidates if value]
        if not query:
            return False
        return self._coll.database[CANDIDATE_DELETIONS_COLLECTION].count_documents(
            {"$or": query}, limit=1
        ) > 0

    def delete_related(self, candidate_id: str) -> dict:
        """Hard-delete database rows owned by a candidate.

        Returns storage pointers captured before the identity rows disappear so
        the route can remove the underlying GridFS/local files afterwards.
        """
        from app.config import settings

        db = self._coll.database
        identity_names = (
            settings.mongo_aadhaar_collection,
            settings.mongo_passport_collection,
            settings.mongo_document_collection,
        )
        storage_refs: list[dict] = []
        identity_deleted = 0
        for name in identity_names:
            collection = db[name]
            for doc in collection.find({"candidate_id": candidate_id}, {"file": 1}):
                file = doc.get("file") or {}
                if file.get("storage_key"):
                    storage_refs.append({
                        "storage_backend": file.get("storage_backend"),
                        "storage_key": file["storage_key"],
                        "shared_with_resume": bool(file.get("shared_with_resume")),
                    })
            identity_deleted += collection.delete_many({"candidate_id": candidate_id}).deleted_count

        notifications_deleted = db["notifications"].delete_many(
            {"candidate_id": candidate_id}
        ).deleted_count
        alerts_deleted = db["sla_alerts"].delete_many(
            {"candidate_id": candidate_id}
        ).deleted_count
        state_deleted = db["ingestion_state"].delete_many(
            {"candidate_id": candidate_id}
        ).deleted_count
        return {
            "identity_records": identity_deleted,
            "notifications": notifications_deleted,
            "sla_alerts": alerts_deleted,
            "ingestion_state": state_deleted,
            "storage_refs": storage_refs,
        }

    def count(self, query: Optional[dict] = None, staff_id: Optional[str] = None) -> int:
        return self._coll.count_documents(_scoped(query, staff_id))

    # ---- allocation -------------------------------------------------------- #
    def assign(
        self, candidate_id: str, staff_id: str, staff_name: Optional[str] = None,
        *, assignment_event: Optional[dict] = None, manual: bool = False,
        guard: Optional[dict] = None,
    ) -> bool:
        """Hand one profile to a staff member, clearing any prior review state.

        `manual` records that a person chose this owner. The balancer never
        moves such a profile on its own (see `balancer._is_pinned`); an
        automatic placement clears the flag.

        `guard` is extra filter the document must still match at write time.
        Automatic callers decide from a snapshot read moments earlier; the guard
        makes the write compare-and-set, so a manual assignment that lands in
        between is not overwritten. Returns False when the guard no longer holds.

        The clear is deliberate and is what makes a profile "locked" to its
        current owner once someone has opened or judged it: moving it would
        throw that work away, so the balancer refuses to (see
        `app.assignment.balancer._is_locked`). Anything that calls this on a
        reviewed profile is asking for the verdict to be reset.
        """
        from app.core.models import utcnow

        now = utcnow()
        update = {"$set": {
            "assigned_staff_id": staff_id,
            "assigned_staff_name": staff_name,
            "assigned_at": now,
            "viewed_at": None,
            "evaluation_status": "pending",
            "evaluation_score": None,
            "evaluation_notes": None,
            "evaluated_at": None,
            "evaluated_by": None,
            "callback_at": None,
            "manually_assigned": manual,
            "updated_at": now,
        }}
        if assignment_event:
            update["$set"]["latest_assignment_remark"] = assignment_event["remarks"]
            update["$push"] = {"assignment_history": {**assignment_event, "at": now}}
        res = self._coll.update_one(
            {**_id_filter(candidate_id), **(guard or {})},
            update,
        )
        return res.matched_count > 0

    def reassign(
        self,
        candidate_id: str,
        staff_id: str,
        staff_name: Optional[str] = None,
        *,
        assignment_event: Optional[dict] = None,
        guard: Optional[dict] = None,
    ) -> bool:
        """Change who owns a profile, keeping everything already done to it.

        The counterpart to `assign`, and the difference is the whole point:
        `assign` clears the verdict because it is placing fresh work, while this
        moves work that has already been started. It exists for re-homing
        profiles stranded on a deleted account — that profile has been read and
        judged, and handing it to someone else must not throw that away and
        restart the clock, or deleting an account would quietly destroy the
        evaluations that account had produced.

        `viewed_at` is deliberately left alone too, so the SLA record of when it
        was first opened survives the move.
        """
        from app.core.models import utcnow

        now = utcnow()
        update = {"$set": {
                "assigned_staff_id": staff_id,
                "assigned_staff_name": staff_name,
                "reassigned_at": now,
                "updated_at": now,
            }}
        if assignment_event:
            if assignment_event.get("remarks"):
                update["$set"]["latest_assignment_remark"] = assignment_event["remarks"]
            update["$push"] = {"assignment_history": {**assignment_event, "at": now}}
        res = self._coll.update_one({**_id_filter(candidate_id), **(guard or {})}, update)
        return res.matched_count > 0

    # ---- leave cover ------------------------------------------------------- #
    def hand_over_for_cover(
        self,
        *,
        from_staff_id: str,
        to_staff_id: str,
        to_staff_name: Optional[str],
        permission_id: str,
        remarks: str,
    ) -> List[Any]:
        """Lend a staff member's unfinished queue to their leave cover.

        Only work nobody has judged yet moves, and it moves with `reassign`
        semantics: whatever was already read stays read. Each profile carries a
        `leave_cover` stamp naming the leave and its real owner, so the day's
        settlement (`settle_leave_cover`) can find exactly these profiles and
        nothing else. `manually_assigned` is set for the day so the balancer does
        not re-level the lent work away from the cover; the previous value is
        kept in the stamp and restored afterwards.

        Returns the `_id`s that moved.
        """
        from app.core.models import utcnow

        now = utcnow()
        moved: List[Any] = []
        rows = self._coll.find(
            {
                "assigned_staff_id": from_staff_id,
                "evaluation_status": {"$in": [None, "pending"]},
                "placement_locked": {"$ne": True},
                "leave_cover": None,
            },
            {"_id": 1, "assigned_staff_name": 1, "manually_assigned": 1},
        )
        for row in rows:
            res = self._coll.update_one(
                # Compare-and-set: a profile judged or moved since the read stays put.
                {"_id": row["_id"], "assigned_staff_id": from_staff_id,
                 "evaluation_status": {"$in": [None, "pending"]}, "leave_cover": None},
                {
                    "$set": {
                        "assigned_staff_id": to_staff_id,
                        "assigned_staff_name": to_staff_name,
                        "reassigned_at": now,
                        "manually_assigned": True,
                        "latest_assignment_remark": remarks,
                        "leave_cover": {
                            "permission_id": permission_id,
                            "owner_staff_id": from_staff_id,
                            "owner_staff_name": row.get("assigned_staff_name"),
                            "cover_staff_id": to_staff_id,
                            "previous_manual": bool(row.get("manually_assigned")),
                            "handed_at": now,
                        },
                        "updated_at": now,
                    },
                    "$push": {"assignment_history": {
                        "type": "leave_cover", "from_staff_id": from_staff_id,
                        "to_staff_id": to_staff_id, "to_staff_name": to_staff_name,
                        "remarks": remarks, "at": now,
                    }},
                },
            )
            if res.modified_count:
                moved.append(row["_id"])
        return moved

    def settle_leave_cover(self, permission_id: str) -> Dict[str, int]:
        """End one leave cover: finished work stays done, the rest goes home.

        A profile the cover judged during the day is complete and stays with
        them — it is their work now. Anything still pending goes back to the
        staff member who was on leave. Profiles someone moved by hand during
        the day are no longer the cover's to return and are only unstamped.
        """
        from app.core.models import utcnow

        now = utcnow()
        completed = returned = released = 0
        rows = self._coll.find(
            {"leave_cover.permission_id": permission_id},
            {"_id": 1, "assigned_staff_id": 1, "evaluation_status": 1, "leave_cover": 1},
        )
        for row in rows:
            stamp = row.get("leave_cover") or {}
            pending = (row.get("evaluation_status") or "pending") == "pending"
            still_with_cover = row.get("assigned_staff_id") == stamp.get("cover_staff_id")
            if pending and still_with_cover:
                self._coll.update_one(
                    {"_id": row["_id"], "leave_cover.permission_id": permission_id},
                    {
                        "$set": {
                            "assigned_staff_id": stamp.get("owner_staff_id"),
                            "assigned_staff_name": stamp.get("owner_staff_name"),
                            "reassigned_at": now,
                            "manually_assigned": bool(stamp.get("previous_manual")),
                            "latest_assignment_remark": "Returned after leave cover: not completed by the cover.",
                            "updated_at": now,
                        },
                        "$unset": {"leave_cover": ""},
                        "$push": {"assignment_history": {
                            "type": "leave_cover_return",
                            "from_staff_id": stamp.get("cover_staff_id"),
                            "to_staff_id": stamp.get("owner_staff_id"),
                            "to_staff_name": stamp.get("owner_staff_name"),
                            "remarks": "Pending work returned to its owner after the leave day.",
                            "at": now,
                        }},
                    },
                )
                returned += 1
            else:
                unset: Dict[str, Any] = {"$unset": {"leave_cover": ""}}
                if still_with_cover:
                    unset["$set"] = {"manually_assigned": bool(stamp.get("previous_manual")), "updated_at": now}
                self._coll.update_one({"_id": row["_id"]}, unset)
                if still_with_cover:
                    completed += 1
                else:
                    released += 1
        return {"completed": completed, "returned": returned, "released": released}

    def list_owned_by(self, staff_id: str) -> List[dict]:
        """One staff member's profiles, oldest first, projected for allocation."""
        cursor = (
            self._coll.find({"assigned_staff_id": staff_id}, REBALANCE_PROJECTION)
            .sort("created_at", 1)
        )
        return list(cursor)

    def list_unassigned(self) -> List[dict]:
        """Profiles awaiting an owner, oldest first — the queue auto-allocation drains."""
        cursor = (
            self._coll.find(AWAITING_OWNER, REBALANCE_PROJECTION)
            .sort("created_at", 1)
        )
        return list(cursor)

    def list_orphaned(self, known_staff_ids: Sequence[str]) -> List[dict]:
        """Profiles pointing at an account that no longer exists, oldest first.

        The row form of `orphaned_count`, and it has to use the same predicate:
        the console reports the count and then re-homes what this returns, so a
        banner that says three and a re-home that finds two would never clear.
        """
        cursor = (
            self._coll.find(
                {"assigned_staff_id": {"$nin": [None, *known_staff_ids]}},
                REBALANCE_PROJECTION,
            )
            .sort("created_at", 1)
        )
        return list(cursor)

    def workload_counts(self) -> Dict[str, Dict[str, int]]:
        """`{staff_id: {assigned, evaluated, unviewed}}`, aggregated in Mongo.

        Only staff who hold something appear. A staff member with no candidates
        has no documents to group, so callers must read a missing key as zero
        rather than as unknown — a brand-new account is exactly the one every
        incoming résumé should be going to.
        """
        pipeline = [
            {"$match": {"assigned_staff_id": {"$ne": None}}},
            {"$group": {
                "_id": "$assigned_staff_id",
                "assigned": {"$sum": 1},
                # Anything that is not "pending" is a recorded verdict.
                "evaluated": {"$sum": {"$cond": [
                    {"$eq": [{"$ifNull": ["$evaluation_status", "pending"]}, "pending"]}, 0, 1,
                ]}},
                "unviewed": {"$sum": {"$cond": [{"$ifNull": ["$viewed_at", False]}, 0, 1]}},
            }},
        ]
        counts: Dict[str, Dict[str, int]] = {}
        for row in self._coll.aggregate(pipeline):
            counts[row["_id"]] = {
                "assigned": row.get("assigned", 0),
                "evaluated": row.get("evaluated", 0),
                "unviewed": row.get("unviewed", 0),
            }
        return counts

    def last_auto_assignments(self) -> Dict[str, float]:
        """`{staff_id: epoch seconds of their latest automatic assignment}`.

        What the round-robin reads to know whose turn it is: whoever was given a
        candidate longest ago goes next, and someone never given one (a new
        account) is absent and so goes first. Hand-placed profiles do not count
        as a turn — an admin choosing an owner must not use up theirs.
        """
        pipeline = [
            {"$match": {
                "assigned_staff_id": {"$ne": None},
                "manually_assigned": {"$ne": True},
                "assigned_at": {"$type": "date"},
            }},
            {"$group": {"_id": "$assigned_staff_id", "last": {"$max": "$assigned_at"}}},
        ]
        out: Dict[str, float] = {}
        for row in self._coll.aggregate(pipeline):
            moment = row["last"]
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            out[row["_id"]] = moment.timestamp()
        return out

    def list_for_rebalance(self) -> List[dict]:
        """Every candidate, oldest first, projected down to the allocation fields.

        Oldest first because a rebalance deals the movable profiles out in order
        and the result has to be reproducible; an unordered scan would place the
        same collection differently on every run.
        """
        cursor = self._coll.find({}, REBALANCE_PROJECTION).sort("created_at", 1)
        return list(cursor)

    def unassigned_count(self) -> int:
        """Profiles awaiting an owner — invisible to every staff dashboard.

        Unfinished WhatsApp registrations are not counted: they are not waiting
        for an owner yet (see `AWAITING_OWNER`).
        """
        return self._coll.count_documents(AWAITING_OWNER)

    def orphaned_count(self, known_staff_ids: Sequence[str]) -> int:
        """Profiles pointing at an account that no longer exists.

        A deactivated staff member still owns their work, so only ids that are
        gone from the roster entirely count here. Nothing but a rebalance clears
        these, which is why the console surfaces the number.
        """
        return self._coll.count_documents(
            {"assigned_staff_id": {"$nin": [None, *known_staff_ids]}}
        )

    def staff_workload(self, staff: Sequence[Any]) -> List[dict]:
        """One workload row per staff member, zero-filled, for the admin console."""
        counts = self.workload_counts()
        rows = []
        for member in staff:
            tally = counts.get(member.id, {})
            assigned = tally.get("assigned", 0)
            evaluated = tally.get("evaluated", 0)
            row = member.to_public()
            row.update({
                "assigned": assigned,
                "evaluated": evaluated,
                "unviewed": tally.get("unviewed", 0),
                "pending": assigned - evaluated,
                # Precomputed so the progress bar cannot divide by zero.
                "progress": round(evaluated / assigned * 100) if assigned else 0,
            })
            rows.append(row)
        return rows

    # ---- evaluation -------------------------------------------------------- #
    def mark_viewed(self, candidate_id: str, staff_id: Optional[str] = None) -> bool:
        """Stamp the first open. Returns True only the first time.

        `viewed_at: None` is part of the query rather than a read-then-write, so
        two tabs opening the same profile cannot both claim to be the first and
        the SLA stop-clock records when the owner actually looked at it.
        """
        from app.core.models import utcnow

        now = utcnow()
        res = self._coll.update_one(
            _scoped({**_id_filter(candidate_id), "viewed_at": None}, staff_id),
            {"$set": {"viewed_at": now, "updated_at": now}},
        )
        return res.modified_count > 0

    def save_evaluation(
        self,
        candidate_id: str,
        staff_id: Optional[str],
        status: str,
        score: Optional[int] = None,
        notes: Optional[str] = None,
        actor: Optional[dict] = None,
        callback_at: Optional[datetime] = None,
        keep_callback: bool = False,
    ) -> Optional[CandidateRecord]:
        """Record a verdict, and count it as a view if the profile was never opened.

        Returns None when the id does not exist *or* belongs to someone else —
        the caller cannot tell which, and that is the isolation rule: a staff
        member must not be able to probe for other people's candidates.

        The phone writes `callback_at` with every outcome it records: the time
        the recruiter picked, or nothing. The CRM passes `keep_callback`, and
        leaves it alone: a call back is scheduled and marked done in its own
        section of the profile (`/candidates/{id}/callback`), so recording a
        verdict there no longer wipes one.
        """
        from app.core.models import utcnow

        now = utcnow()
        updates = {
            "evaluation_status": status,
            "evaluation_score": score,
            "evaluation_notes": notes,
            "evaluated_at": now,
            "evaluated_by": staff_id,
            "updated_at": now,
        }
        if not keep_callback:
            updates["callback_at"] = callback_at
        entry = evaluation_log_entry("evaluated", actor, status=status, score=score, remarks=notes, at=now)
        res = self._coll.update_one(
            _scoped(_id_filter(candidate_id), staff_id),
            {"$set": updates, "$push": {"evaluation_history": entry}},
        )
        if res.matched_count == 0:
            return None

        # Judging a profile is looking at it; without this the SLA sweep would
        # keep reporting an evaluated profile as never opened.
        self._coll.update_one(
            {**_id_filter(candidate_id), "viewed_at": None}, {"$set": {"viewed_at": now}}
        )
        return self.get(candidate_id)

    def record_reassignment(self, candidate_id: str, event: dict, updates: dict) -> Optional[CandidateRecord]:
        """Move a candidate between countries/offices/desks and log both sides.

        Written into `assignment_history` rather than a parallel list, because
        it is the same question a reader is asking — "how did this candidate end
        up here?" — and two timelines answer it twice, differently. The entry
        carries `type: "reassignment"`; entries written before this existed have
        no `type` and are ownership changes, which is what they were.
        """
        result = self._coll.update_one(
            _id_filter(candidate_id),
            {"$set": dict(updates), "$push": {"assignment_history": event}},
        )
        return self.get(candidate_id) if result.matched_count else None

    def record_recruitment_event(
        self,
        candidate_id: str,
        event: dict,
        updates: dict,
        *,
        may_change_placement_lock: bool = False,
    ) -> Optional[CandidateRecord]:
        """Append a lifecycle event and update its current projection atomically.

        `may_change_placement_lock` is the guard requirement 13 asks for. A
        placement lock says a person has accepted an offer and is committed;
        only an explicit offer decision may set or clear it. Every other
        transition — an outcome recorded late, a correction, a second interview
        note — passes `False`, so `placement_locked` is stripped from the update
        before it reaches the database and cannot be flipped as a side effect.

        The write is a single atomic update: the projection and the history
        entry move together, so a reader never sees a status whose history entry
        has not been written yet.
        """
        from app.core.models import utcnow

        now = utcnow()
        changes = {**updates, "updated_at": now}
        if not may_change_placement_lock:
            changes.pop("placement_locked", None)
        # `recruitment_history` is appended to, never assigned: a caller passing
        # it in $set would silently replace the audit trail with one entry.
        changes.pop("recruitment_history", None)
        update = {"$set": changes, "$push": {"recruitment_history": {**event, "at": now}}}
        result = self._coll.update_one(_id_filter(candidate_id), update)
        return self.get(candidate_id) if result.matched_count else None

    def find_sla_breaches(self, cutoff: datetime, staff_id: Optional[str] = None) -> List[dict]:
        """Assigned profiles, waiting since before `cutoff`, unopened or unjudged.

        "Waiting since" is `SLA_CLOCK_EXPR`, not `assigned_at` alone. A record
        allocated by an older build carries no `assigned_at`, and matching on
        that field directly excluded exactly the profiles that had been sitting
        longest — the sweep reported them as fine because it could not see when
        their clock had started.

        Still restricted to profiles somebody owns: an SLA is a promise a named
        person has not kept, and an alert against nobody names nobody to chase.
        Unallocated profiles are counted separately, on the admin console.

        `staff_id` narrows the sweep to one person's own queue, so a staff
        member can be shown the same overdue list the console shows about them
        — computed here, once, rather than approximated again in the browser.
        """
        owner: dict = {"$ne": None} if staff_id is None else staff_id
        return list(self._coll.find(
            {
                "assigned_staff_id": owner,
                "$expr": {"$lte": [SLA_CLOCK_EXPR, cutoff]},
                "$or": [
                    {"viewed_at": None},
                    {"evaluation_status": {"$in": [None, "pending"]}},
                ],
            },
            SLA_PROJECTION,
        ))
