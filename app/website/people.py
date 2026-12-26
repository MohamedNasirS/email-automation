"""Whether a website applicant is somebody the CRM already knows.

    same file or email                                    the same person
    same phone and name, different emails                 the same person
    same phone, different names, different emails         two people
    same phone, and either side has no email              the same person
    name alone                                            never counts

A phone match is overruled when both dates of birth are known and differ: two
cousins called Ravi can share the family's phone. This applies to website
applications only; email and WhatsApp intake keep their own rules.

An applicant has two names, the typed one and the resume's, and so does a
candidate who came from the website. Either counts, and so do the email and
phone typed on an earlier application.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

from app.config import settings
from app.core.models import CandidateProfile, CandidateRecord
from app.db.dedup import normalize_email, normalize_phone
from app.db.repository import CandidateRepository, _international_phone, phone_on_record
from app.logging_config import get_logger

log = get_logger(__name__)

_NUMERIC_DATES = ("%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%m/%d/%Y", "%m-%d-%Y")
_WRITTEN_DATES = ("%d %B %Y", "%d %b %Y", "%B %d %Y", "%b %d %Y")
_BIRTH_LABEL = re.compile(r"^\W*(d\W*o\W*b|date\s*of\s*birth|birth\s*date)\b\W*(.*)$", re.IGNORECASE)


@dataclass(frozen=True)
class Match:
    record: CandidateRecord
    #: "file", "email" or "phone".
    reason: str


# --------------------------------------------------------------------------- #
#  Names
# --------------------------------------------------------------------------- #
def _letters(name: Optional[str]) -> str:
    """The name without capitals, spaces or punctuation. Marks are kept, because
    Tamil and Arabic names are not readable without them."""
    text = unicodedata.normalize("NFKC", name or "").casefold()
    return "".join(ch for ch in text if unicodedata.category(ch)[0] in "LMN")


def same_name(a: Optional[str], b: Optional[str]) -> bool:
    """Whether two names are written the same. A blank matches nothing."""
    left, right = _letters(a), _letters(b)
    return bool(left) and left == right


# --------------------------------------------------------------------------- #
#  Dates of birth
# --------------------------------------------------------------------------- #
def full_date(value: Any) -> Optional[date]:
    """A complete date of birth, day first when that is ambiguous, or None.

    A year or a month alone is not enough to tell two people apart, so it reads
    as unknown.
    """
    if isinstance(value, datetime):
        found: Optional[date] = value.date()
    elif isinstance(value, date):
        found = value
    else:
        found = _parse(str(value or ""))
    if found is None or not 1900 < found.year <= date.today().year:
        return None
    return found


def _parse(text: str) -> Optional[date]:
    text = text.strip()
    if text[:10].count("-") == 2 and "T" in text:
        text = text[:10]
    written = re.sub(r"(?<=\d)(st|nd|rd|th)\b", "", text, flags=re.IGNORECASE)
    written = " ".join(re.split(r"[\s,\-/.]+", written)).strip()
    for candidate, patterns in ((text, _NUMERIC_DATES), (written, _WRITTEN_DATES)):
        for pattern in patterns:
            try:
                return datetime.strptime(candidate, pattern).date()
            except ValueError:
                continue
    return None


def birth_dates_differ(a: Optional[date], b: Optional[date]) -> bool:
    """True only when both are known and cannot be the same day misread.

    04/03 and 03/04 are the same date written two ways, so a swapped day and
    month does not separate anybody.
    """
    if a is None or b is None or a == b:
        return False
    return not (a.year == b.year and a.month == b.day and a.day == b.month)


def _dates_in(block: Any) -> Iterable[Any]:
    """Every value in an OCR block that is labelled as a date of birth."""
    if isinstance(block, dict):
        for key, value in block.items():
            if _BIRTH_LABEL.match(str(key).replace("_", " ")):
                yield value
    elif isinstance(block, list):
        for line in block:
            found = _BIRTH_LABEL.match(line) if isinstance(line, str) else None
            if found:
                yield found.group(2)


def _birth_date_in(payload: Optional[Dict[str, Any]]) -> Optional[date]:
    if not isinstance(payload, dict):
        return None
    for block in (payload, *(payload.get(key) for key in (
        "personal_info", "personal_details", "personal_details_raw", "passport_details",
    ))):
        for value in _dates_in(block):
            found = full_date(value)
            if found:
                return found
    return None


def applicant_birth_date(profile: CandidateProfile) -> Optional[date]:
    """The date of birth OCR read off a resume, or None."""
    return _birth_date_in(profile.additional_info) or _birth_date_in(profile.raw_ocr)


def known_birth_date(record: CandidateRecord, database) -> Optional[date]:
    """The date of birth on file for an existing candidate, or None.

    Their documents first, then the resume details kept with the record, then
    whatever an earlier website application carried.
    """
    try:
        for name in (settings.mongo_passport_collection, settings.mongo_aadhaar_collection):
            for document in database[name].find(
                {"candidate_id": record.id}, {"date_of_birth": 1, "check_digits_valid": 1}
            ):
                # Failed check digits mean a misread character, perhaps in the date.
                if document.get("check_digits_valid") is False:
                    continue
                found = full_date(document.get("date_of_birth"))
                if found:
                    return found
    except Exception as exc:  # noqa: BLE001 - unknown is a safe answer here
        log.warning("Could not read identity documents of candidate %s: %s", record.id, exc)

    return (
        applicant_birth_date(record.profile)
        or _birth_date_in(record.raw_ocr)
        or full_date(getattr(record.profile, "date_of_birth", None))
        or next((d for d in (full_date(a.date_of_birth) for a in record.website_applications) if d), None)
    )


# --------------------------------------------------------------------------- #
#  The decision
# --------------------------------------------------------------------------- #
def _different_numbers(phone: Optional[str], record: CandidateRecord) -> bool:
    """The last ten digits agree but the country codes do not."""
    mine = _international_phone(phone)
    theirs = _international_phone(phone_on_record(record, normalize_phone(phone)))
    return bool(mine and theirs and mine != theirs)


def _named_alike(names: Iterable[Optional[str]], record: CandidateRecord) -> bool:
    held = [record.profile.full_name, *(a.name for a in record.website_applications)]
    return any(same_name(mine, theirs) for mine in names for theirs in held)


def find_person(
    repository: CandidateRepository,
    database,
    *,
    name: Optional[str],
    email: Optional[str],
    phone: Optional[str],
    resume_name: Optional[str] = None,
    resume_hash: Optional[str] = None,
    birth_date: Optional[date] = None,
) -> Tuple[Optional[Match], List[str]]:
    """The candidate this applicant is, and who shares their phone but is not them.

    The second value goes to `CandidateRepository.insert(not_same_as=...)`,
    whose own phone check would otherwise merge them after all.
    """
    record = repository.find_by_resume_hash(resume_hash)
    if record:
        return Match(record, "file"), []
    email_key = normalize_email(email)
    record = repository.find_by_email_key(email_key) or repository.find_by_website_email(email_key)
    if record:
        return Match(record, "email"), []

    names = (name, resume_name)
    same: List[CandidateRecord] = []
    others: List[str] = []
    for record in repository.list_by_phone_key(normalize_phone(phone)):
        enough = _named_alike(names, record) or not email_key or not record.email_key
        if (
            enough
            and not _different_numbers(phone, record)
            and not birth_dates_differ(birth_date, known_birth_date(record, database))
        ):
            same.append(record)
        else:
            others.append(record.id)

    if not same:
        return None, others
    # Oldest first already; a matching name is better evidence than a blank email.
    best = next((r for r in same if _named_alike(names, r)), same[0])
    return Match(best, "phone"), others
