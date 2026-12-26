"""One submission from the website, filed exactly once.

The website sends each submission again until it gets a final answer, so this
keeps a small ledger keyed on the website's own id:

    result set        finished: every repeat gets the same answer
    started_at set    being worked on now (or by an attempt that died)
    neither           failed for a reason that may pass: the next attempt works

`first_seen_at` never changes. It is what "OCR has been down for six hours" is
measured from (`candidates.OCR_PATIENCE`).

The records are repeat-safe on their own as well (`website/<application id>` is
unique on each), so an attempt that dies after saving leaves nothing to undo.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.core.models import utcnow
from app.db.b2b_enquiries import record_website_enquiry
from app.db.general_queries import record_query
from app.logging_config import get_logger
from app.services.candidate_upload_intake import UploadedDocument
from app.website.candidates import TryLater, submit_candidate
from app.website.payload import SHORT, Submission

log = get_logger(__name__)

COLLECTION = "website_submissions"

#: An attempt older than this has died, and the next one takes over. Longer than
#: the website waits (5 minutes) and than OCR takes.
STALE = timedelta(minutes=15)


def receive(
    submission: Submission,
    upload: Optional[UploadedDocument],
    *,
    repository,
    users,
    database,
    now: Optional[datetime] = None,
    parser=None,
) -> Dict[str, Any]:
    """File one submission, or say what became of it. See the contract for answers."""
    now = now or utcnow()
    ledger = database[COLLECTION]
    claim = uuid.uuid4().hex
    row = _claim(ledger, submission, claim, now)
    if row is None:
        known = ledger.find_one({"_id": submission.application_id}) or {}
        return known.get("result") or _answer(submission, "processing")

    try:
        answer = _file(submission, upload, repository=repository, users=users, database=database,
                       first_seen_at=row["first_seen_at"], now=now, parser=parser)
    except TryLater as exc:
        _release(ledger, submission, claim)
        log.info("Website submission %s has to wait (%s)", submission.application_id, exc.code)
        return _answer(submission, "error", code=exc.code, message=exc.message)
    except BaseException:
        _release(ledger, submission, claim)
        raise

    stored = ledger.update_one(
        {"_id": submission.application_id, "claim": claim},
        {"$set": {"result": answer, "finished_at": utcnow(), "started_at": None}})
    if not stored.matched_count:
        # This attempt was taken for dead and another one finished the work.
        answer = (ledger.find_one({"_id": submission.application_id}) or {}).get("result") or answer
    log.info("Website submission %s: %s %s", submission.application_id, answer["status"],
             answer["code"] or answer["reference"] or "")
    return answer


def _claim(ledger, submission: Submission, claim: str, now: datetime) -> Optional[Dict[str, Any]]:
    """Take this submission, in one write. None when it is finished or taken."""
    try:
        return ledger.find_one_and_update(
            {"_id": submission.application_id, "result": None,
             "$or": [{"started_at": None}, {"started_at": {"$lt": now - STALE}}]},
            {"$set": {"claim": claim, "started_at": now, "kind": submission.kind},
             "$setOnInsert": {"first_seen_at": now}, "$inc": {"attempts": 1}},
            upsert=True, return_document=ReturnDocument.AFTER,
        )
    except DuplicateKeyError:
        # It is there but did not match, so the upsert tried to add it again.
        return None


def _release(ledger, submission: Submission, claim: str) -> None:
    ledger.update_one({"_id": submission.application_id, "claim": claim}, {"$set": {"started_at": None}})


def _answer(submission: Submission, status: str, *, reference: Optional[str] = None,
            code: Optional[str] = None, message: str = "") -> Dict[str, Any]:
    return {"status": status, "kind": submission.kind, "reference": reference, "code": code, "message": message}


# --------------------------------------------------------------------------- #
#  Where each kind goes
# --------------------------------------------------------------------------- #
def _file(submission: Submission, upload, *, repository, users, database, first_seen_at, now, parser):
    if submission.kind == "candidate":
        return submit_candidate(submission, upload, repository=repository, users=users, database=database,
                                first_seen_at=first_seen_at, now=now, parser=parser)
    fields = {
        "idempotency_key": f"website/{submission.application_id}",
        "email": submission.email, "phone": submission.phone, "city": submission.city,
        "country": submission.country,
    }
    if submission.kind == "query":
        record, _ = record_query({
            **fields, "form": submission.form, "name": submission.name, "whatsapp": submission.whatsapp,
            "state": submission.state, "submitted_at": submission.submitted_at,
            "type": submission.query.type, "message": submission.query.message,
            "looking_for": submission.query.looking_for, "answered": submission.query.answered,
        }, database=database, users=users)
    else:
        record, _ = record_website_enquiry(
            {**fields, **_employer_fields(submission)}, database=database, users=users)
    # A repeat answers "created" too: it is the answer the first attempt lost.
    return _answer(submission, "created", reference=record["id"])


def _employer_fields(submission: Submission) -> Dict[str, Any]:
    employer = submission.employer
    roles, requirement = employer.roles_needed or "", employer.message or ""
    if len(roles) > SHORT:
        # The title column holds a title. The full list stays with the request.
        requirement = "\n\n".join(part for part in (requirement, f"Roles needed: {roles}") if part)
    return {
        "party_type": "client", "contact_name": submission.name, "company_name": employer.company,
        "destination_country": employer.hiring_country, "job_title": roles[:SHORT].strip(),
        "needed_by": employer.hiring_timeframe, "requirement": requirement,
    }
