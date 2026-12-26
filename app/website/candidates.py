"""A job application from the website becomes a candidate.

Either a new one, or another application on the record of somebody already on
file (`people.find_person`). The profile is what the resume says. What the
applicant typed is kept with the application, answers whatever the resume leaves
out, and when the resume is no use it is enough by itself, with the record
marked for review.

Every step can be repeated. The website retries until it hears back, and a retry
after a crash halfway finds what the first attempt made and finishes it.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from pymongo.errors import DuplicateKeyError

from app.assignment.balancer import assign_candidate, pick_owner_for_destination
from app.core.crm_ids import candidate_code
from app.core.models import (
    CandidateAttachment,
    CandidateContact,
    CandidateProfile,
    CandidateRecord,
    Education,
    WebsiteApplication,
    WorkExperience,
    utcnow,
)
from app.db.dedup import normalize_email, normalize_phone, sha256_hex
from app.logging_config import get_logger
from app.notifications import (
    notify_candidate_assigned,
    notify_candidate_reapplied,
    notify_candidate_rejected,
)
from app.services.candidate_upload_intake import (
    UploadedDocument,
    _rollback_created_candidate,
    route_embedded_identity_documents,
)
from app.services.resume_store import ResumeRejected, store_attachment, store_resume
from app.website.payload import Submission
from app.website.people import find_person
from app.website.resume import ResumeRead, read_resume, unnamed

log = get_logger(__name__)

#: How long an application waits for OCR before it is filed without it.
OCR_PATIENCE = timedelta(hours=6)

#: Below this the CRM marks a record for review, as admin upload does.
REVIEW_BELOW = 0.55

#: The same ceiling the profile screen puts on attachments.
MAX_ATTACHMENTS = 40

#: One question each. The form answers all of it or none: Dubai from the resume
#: and Chennai from the form would be an address nobody has.
_ANSWERED_TOGETHER = (
    ("location", "city", "country"),
    ("total_experience_years", "total_experience_band"),
)

_BLANK = (None, "", [])

#: About the reading of a resume, not about the person.
_NOT_ANSWERS = ("is_resume", "confidence", "raw_ocr", "additional_info")


class TryLater(Exception):
    """Nothing was filed and nothing is wrong with the application."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code
        self.message = message


def submit_candidate(
    payload: Submission,
    upload: Optional[UploadedDocument],
    *,
    repository,
    users,
    database,
    first_seen_at: datetime,
    now: Optional[datetime] = None,
    parser=None,
) -> Dict[str, Any]:
    """File one application. Returns the answer the website stores."""
    now = now or utcnow()
    key = f"website/{payload.application_id}"

    done = repository.find_by_idempotency_key(key) or repository.find_by_website_application(payload.application_id)
    if done:
        created = done.idempotency_key == key
        if created and not done.assigned_staff_id:
            _assign_new(done, repository, users)
        return _answer("created" if created else "updated", done)

    destination = _destination(payload, database)
    resume_hash = sha256_hex(upload.data) if upload else None
    typed = {"name": payload.name, "email": payload.email, "phone": payload.phone}

    # The same file or address settles it, and then a resume is only worth
    # reading if they have none. A phone alone does not: the resume may carry a
    # date of birth that says otherwise.
    match, others = find_person(repository, database, **typed, resume_hash=resume_hash)
    certain = match is not None and match.reason in ("file", "email")

    read: Optional[ResumeRead] = None
    if upload and not (certain and match.record.resume):
        read = read_resume(upload, parser=parser)
        if read.outcome == "unavailable" and now - first_seen_at < OCR_PATIENCE:
            raise TryLater(read.code or "ocr_unavailable", read.message)
        if read.outcome == "refused":
            return _refuse(payload, read, users)

    if read and read.profile and not certain:
        match, others = _match_with_resume(repository, database, typed, resume_hash, read)

    application = _application(payload, read, now, destination, had_file=upload is not None)
    if match:
        return _add_to(match.record, application, payload, upload, read, repository, users, destination, now)

    record, created = _create(
        key, application, payload, upload, read, repository, others, destination, now)
    if not created:
        # Somebody with the same identity was filed while this one was read.
        if record.idempotency_key == key:
            return _answer("created", record)
        return _add_to(record, application, payload, upload, read, repository, users, destination, now)

    _assign_new(record, repository, users)
    if read and read.outcome == "read" and record.resume:
        route_embedded_identity_documents(
            unnamed(upload), candidate_id=record.id, storage_key=record.resume.storage_key,
            provider="website", account_id="website", message_id=key,
            attachment_id=resume_hash or record.id, extracted=read.extracted,
        )
    log.info("Website application %s created candidate %s", payload.application_id, record.id)
    return _answer("created", record)


# --------------------------------------------------------------------------- #
#  Who it is, and what they applied for
# --------------------------------------------------------------------------- #
def _match_with_resume(repository, database, typed, resume_hash, read: ResumeRead):
    """Compare again now that the resume is read: typed details, then its own."""
    found = read.profile
    known = {"name": typed["name"], "resume_name": found.full_name, "birth_date": read.birth_date}
    match, others = find_person(
        repository, database, email=typed["email"] or found.email, phone=typed["phone"],
        resume_hash=resume_hash, **known,
    )
    if match:
        return match, others
    match, more = find_person(
        repository, database, email=found.email or typed["email"], phone=found.phone, **known,
    )
    return match, list(dict.fromkeys([*others, *more]))


def _destination(payload: Submission, database) -> Optional[str]:
    """Where the job is: the CRM's own order first, else what the website sent.

    Never the applicant's address, and never the resume's guess. It decides
    which desk the candidate goes to, so unknown has to stay unknown.
    """
    if payload.job.id:
        order = database["job_orders"].find_one({"id": payload.job.id}, {"destinationCountry": 1}) or {}
        country = str(order.get("destinationCountry") or "").strip()
        if country:
            return country
    return payload.job.country


def _application(payload, read, now, destination, *, had_file: bool) -> WebsiteApplication:
    if read:
        outcome = "read" if read.outcome == "read" else read.code
    elif had_file:
        outcome = "kept"  # filed beside the resume they already have, unread
    else:
        outcome = "missing" if payload.file_missing else "none"
    found = read.profile if read else None
    resume_email = found.email if found else None
    if normalize_email(resume_email) == normalize_email(payload.email):
        resume_email = None
    return WebsiteApplication(
        application_id=payload.application_id, form=payload.form or "job",
        submitted_at=payload.submitted_at, received_at=now,
        job_id=payload.job.id, job_title=payload.job.title, job_country=destination,
        name=payload.name, email=payload.email, phone=payload.phone, whatsapp=payload.whatsapp,
        city=payload.city, state=payload.state, country=payload.country,
        details={k: v for k, v in payload.details.model_dump(exclude_none=True).items() if v},
        email_key=normalize_email(payload.email), phone_key=normalize_phone(payload.phone),
        resume_email=resume_email,
        date_of_birth=read.birth_date.isoformat() if read and read.birth_date else None,
        resume_filename=payload.resume_name, resume_outcome=outcome,
    )


def _contacts(payload: Submission, read: Optional[ResumeRead], now: datetime) -> List[CandidateContact]:
    """Every number that reaches them, each once, with where it came from."""
    numbers: List[Tuple[Optional[str], str]] = [(payload.phone, "website"), (payload.whatsapp, "whatsapp")]
    if read and read.profile:
        numbers += [(n, "resume") for n in (read.profile.phone, *read.profile.phone_numbers)]
    found: Dict[str, CandidateContact] = {}
    for value, source in numbers:
        contact_key = normalize_phone(value)
        if not contact_key:
            continue
        contact = found.setdefault(contact_key, CandidateContact(
            value=value, key=contact_key, first_seen_at=now, last_seen_at=now))
        if source not in contact.sources:
            contact.sources.append(source)
    return list(found.values())


# --------------------------------------------------------------------------- #
#  The profile
# --------------------------------------------------------------------------- #
def _years(value: Optional[str]) -> Optional[float]:
    match = re.fullmatch(r"\s*(\d{1,2}(?:\.\d)?)\s*(?:years?|yrs?)?\s*", value or "", re.IGNORECASE)
    return float(match.group(1)) if match else None


def _typed_profile(payload: Submission) -> CandidateProfile:
    """Everything the form asked, as a profile."""
    details = payload.details
    years = _years(details.experience_years)
    return CandidateProfile(
        is_resume=False, confidence=0.0,
        full_name=payload.name, email=payload.email, phone=payload.phone,
        location=", ".join(p for p in (payload.city, payload.state, payload.country) if p) or None,
        city=payload.city, country=payload.country,
        job_title=payload.job.title, job_preference=payload.job.title,
        current_company=details.current_employer, linkedin_url=details.linkedin,
        total_experience_years=years,
        total_experience_band=details.experience_years if years is None else None,
        education=[Education(degree=e.degree, institution=e.institution, passing_year=e.year)
                   for e in details.education],
        work_experience=[WorkExperience(designation=w.title, title=w.title, company=w.company,
                                        duration_human=w.years)
                         for w in details.experience],
    )


def _fill_blanks(profile: CandidateProfile, extra: CandidateProfile, *, only=None) -> CandidateProfile:
    """`profile`, with whatever it does not say taken from `extra`."""
    filled = profile.model_copy(deep=True)
    for name in only or CandidateProfile.model_fields:
        if name in _NOT_ANSWERS:
            continue
        if getattr(filled, name) in _BLANK and getattr(extra, name) not in _BLANK:
            setattr(filled, name, getattr(extra, name))
    return filled


def _fill_from_form(profile: CandidateProfile, typed: CandidateProfile) -> CandidateProfile:
    """`profile`, with the questions it leaves open answered from the form."""
    answers = typed.model_copy()
    for question in _ANSWERED_TOGETHER:
        if any(getattr(profile, name) not in _BLANK for name in question):
            for name in question:
                setattr(answers, name, None)
    return _fill_blanks(profile, answers)


def _typed_before(application: WebsiteApplication) -> CandidateProfile:
    return _typed_profile(Submission(
        application_id=application.application_id, kind="candidate",
        name=application.name, email=application.email, phone=application.phone,
        city=application.city, state=application.state, country=application.country,
        job={"title": application.job_title}, details=application.details,
    ))


def _with_first_resume(record: CandidateRecord, found: CandidateProfile, repository) -> CandidateProfile:
    """The profile of somebody already here, now that there is a resume to read.

    A recruiter's entries stay. On a record the website made, whatever is still
    exactly as typed on the form was never a recruiter's, so the resume's answer
    replaces it.
    """
    holder = repository.find_by_email_key(normalize_email(found.email))
    if holder and holder.id != record.id:
        found = found.model_copy(update={"email": None})  # one address, one candidate

    profile, typed = record.profile.model_copy(deep=True), []
    if record.source == "website":
        typed = [_typed_before(application) for application in record.website_applications]
    for name in CandidateProfile.model_fields:
        value = getattr(profile, name)
        if name not in _NOT_ANSWERS and value not in _BLANK and any(value == getattr(t, name) for t in typed):
            setattr(profile, name, [] if isinstance(value, list) else None)
    profile = _fill_blanks(profile, found)
    for answers in typed:
        profile = _fill_from_form(profile, answers)
    profile.is_resume = True
    profile.confidence = max(profile.confidence, found.confidence)
    return profile


def _new_profile(payload: Submission, read: Optional[ResumeRead], destination: Optional[str]) -> CandidateProfile:
    typed = _typed_profile(payload)
    profile = typed
    if read and read.profile:
        profile = _fill_from_form(read.profile, typed)
    profile.destination_country = destination
    profile.destination_countries = [destination] if destination else []
    return profile


# --------------------------------------------------------------------------- #
#  Filing
# --------------------------------------------------------------------------- #
def _store_as_resume(candidate_id: str, upload: UploadedDocument, read: ResumeRead):
    stored = store_resume(candidate_id=candidate_id, data=upload.data, filename=upload.filename,
                          mime_type=upload.mime_type, discriminator=uuid.uuid4().hex[:8])
    if read.extracted:
        stored.extraction_method = read.extracted.method
        stored.ocr_used = True
    return stored


def _store_beside(candidate_id: str, upload: UploadedDocument, payload: Submission) -> Optional[CandidateAttachment]:
    """Keep a file that is not their CV. None when the CRM can't store its type."""
    try:
        return store_attachment(
            candidate_id=candidate_id, data=upload.data, filename=upload.filename,
            mime_type=upload.mime_type, kind="website_resume",
            label=f"Applied for {payload.job.title}"[:120] if payload.job.title else None,
            uploaded_by=None, uploaded_by_name=None,
        )
    except ResumeRejected as exc:
        log.info("A website file was not kept (%s)", exc.code)
        return None


def _create(key, application, payload, upload, read, repository, others, destination, now):
    """Store a new candidate. Returns the record, and whether it is new."""
    candidate_id = uuid.uuid4().hex
    resume = attachment = None
    try:
        if upload and read:
            if read.outcome in ("read", "unavailable"):
                try:
                    resume = _store_as_resume(candidate_id, upload, read)
                except ResumeRejected:
                    resume = None
            else:
                attachment = _store_beside(candidate_id, upload, payload)

        profile = _new_profile(payload, read, destination)
        record = CandidateRecord(
            id=candidate_id, source="website", profile=profile,
            resume=resume, resume_hash=resume.sha256 if resume else None,
            attachments=[attachment] if attachment else [],
            email_key=normalize_email(profile.email), phone_key=normalize_phone(profile.phone),
            contacts=_contacts(payload, read, now), website_applications=[application],
            idempotency_key=key, cv_required=resume is not None,
            status="needs_review" if profile.confidence < REVIEW_BELOW or not profile.full_name else "ingested",
            ingested_at=now, processed_at=now, created_at=now, updated_at=now,
        )
        stored_id = repository.insert(record, not_same_as=others)
    except Exception:
        _discard(repository, candidate_id, resume, attachment)
        raise
    if stored_id != candidate_id:
        _discard(repository, candidate_id, resume, attachment)
        return repository.get(stored_id), False
    return record, True


def _discard(repository, candidate_id, resume, attachment) -> None:
    files = [attachment.model_dump(mode="python")] if attachment else []
    _rollback_created_candidate(repository, candidate_id, resume, files)


def _add_to(record: CandidateRecord, application, payload, upload, read, repository, users, destination, now):
    """File the application under a candidate who is already here."""
    # Reading a resume takes minutes, and a recruiter may have edited them since.
    record = repository.get(record.id) or record
    profile = record.profile
    kept_as_resume = False
    if upload and read and not record.resume and read.outcome in ("read", "unavailable"):
        kept_as_resume = _give_resume(record, upload, read, repository)
        if kept_as_resume and read.profile:
            profile = _with_first_resume(record, read.profile, repository)
    # Blank ways to reach them are filled; what a recruiter already has is not touched.
    profile = _fill_blanks(profile, _typed_profile(payload), only=("full_name", "email", "phone"))
    if profile != record.profile:
        repository.update_profile(record.id, profile)
    if kept_as_resume and record.status == "needs_review" and profile.confidence >= REVIEW_BELOW:
        repository.update_status(record.id, "ingested")

    attachment = None
    if upload and not kept_as_resume:
        held = {a.sha256 for a in record.attachments} | ({record.resume.sha256} if record.resume else set())
        if sha256_hex(upload.data) not in held and len(record.attachments) < MAX_ATTACHMENTS:
            attachment = _store_beside(record.id, upload, payload)

    added = repository.add_website_application(
        record.id, application, contacts=_contacts(payload, read, now), attachment=attachment)
    if added:
        _tell_owner(record, profile, application, repository, users, destination)
    log.info("Website application %s added to candidate %s", payload.application_id, record.id)
    return _answer("updated", record)


def _give_resume(record, upload, read, repository) -> bool:
    try:
        stored = _store_as_resume(record.id, upload, read)
    except ResumeRejected:
        return False
    try:
        return repository.attach_resume(record.id, stored)
    except DuplicateKeyError:
        # The very same file is somebody else's CV. Keep it beside, not as theirs.
        log.warning("The resume sent by candidate %s is already another candidate's", record.id)
        return False


# --------------------------------------------------------------------------- #
#  Owners and alerts. Neither may fail an application that is already filed.
# --------------------------------------------------------------------------- #
def _public(record: CandidateRecord, profile: Optional[CandidateProfile] = None) -> dict:
    profile = profile or record.profile
    return {"id": record.id, "full_name": profile.full_name, "email": profile.email}


def _assign_new(record: CandidateRecord, repository, users) -> None:
    try:
        placed = assign_candidate(record.id, record.profile, repo=repository, users=users, only_if_unassigned=True)
        if placed.assigned:
            notify_candidate_assigned(placed.staff_id, _public(record), staff_name=placed.staff_name or "", users=users)
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not assign website candidate %s (%s)", record.id, type(exc).__name__)


def _working_owner(record, repository, users, destination) -> Tuple[Optional[str], bool]:
    """Who has this candidate, and whether they have only just been given them."""
    current = users.get(record.assigned_staff_id) if record.assigned_staff_id else None
    if current and current.active and current.crm_access:
        return current.id, False
    country = record.profile.destination_country or destination or ""
    if not record.assigned_staff_id:
        placed = assign_candidate(record.id, {"destination_country": country}, repo=repository, users=users,
                                  only_if_unassigned=True)
        return placed.staff_id, placed.assigned
    # Their owner left. `reassign` keeps the reviews already done.
    chosen = pick_owner_for_destination(country, repo=repository, users=users)
    if chosen is None:
        return None, False
    moved = repository.reassign(
        record.id, chosen.id, chosen.name,
        assignment_event={
            "from_staff_id": record.assigned_staff_id, "from_staff_name": record.assigned_staff_name,
            "to_staff_id": chosen.id, "to_staff_name": chosen.name,
            "by_user_id": None, "by_user_name": "System", "reason": "owner_unavailable",
            "remarks": "Applied again on the website; the previous owner's account is no longer active",
        },
        guard={"assigned_staff_id": record.assigned_staff_id},
    )
    return (chosen.id, True) if moved else (None, False)


def _tell_owner(record, profile, application, repository, users, destination) -> None:
    try:
        owner, newly = _working_owner(record, repository, users, destination)
        if owner:
            notify_candidate_reapplied(
                owner, _public(record, profile), job_title=application.job_title,
                country=application.job_country, newly_assigned=newly,
            )
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not tell anyone candidate %s applied again (%s)", record.id, type(exc).__name__)


def _refuse(payload: Submission, read: ResumeRead, users) -> Dict[str, Any]:
    try:
        notify_candidate_rejected(
            reason=read.message, filename=payload.resume_name or "A resume from the website",
            from_addr=payload.email or payload.name or "",
            title="Candidate rejected — other nationality", users=users,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not announce a refused website application (%s)", type(exc).__name__)
    return {"status": "refused", "kind": "candidate", "reference": None,
            "code": read.code, "message": read.message}


def _answer(status: str, record: CandidateRecord) -> Dict[str, Any]:
    return {"status": status, "kind": "candidate", "code": None, "message": "",
            "reference": record.candidate_code or candidate_code(record.id)}
