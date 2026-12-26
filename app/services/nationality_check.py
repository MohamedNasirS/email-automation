"""Mark a WhatsApp candidate whose nationality staff should check.

The same rule that refuses an emailed resume, run over what the bot sent. The
bot is in the middle of a conversation, so nobody is refused here: the candidate
is kept, and the list and the profile say "Check nationality".
"""
from __future__ import annotations

from typing import Any, Iterator, List, Optional

from app.config import settings
from app.core.models import CandidateProfile, NationalityCheck
from app.extraction import resume_nationality as rn
from app.logging_config import get_logger

log = get_logger(__name__)

#: What describes the person. Where they want to work is left out on purpose.
_ABOUT_THE_PERSON = (
    "phone", "phone_e164", "phone_numbers", "resume_summary", "current_company",
    "languages", "certifications", "achievements", "licenses", "projects",
    "education", "work_experience", "raw_ocr",
)


def _strings(value: Any) -> Iterator[str]:
    """Every piece of text inside a value. Numbers are skipped: an OCR
    confidence such as 0.9876543210 reads as an Indian mobile number."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def nationality_check(profile: CandidateProfile) -> Optional[NationalityCheck]:
    """The mark this candidate should carry, or None."""
    if not settings.resume_india_only:
        return None
    values = profile.model_dump(mode="python")
    lines: List[str] = [
        f"Address : {' '.join(str(values[key]).split())}"
        for key in ("location", "city", "country") if values.get(key)
    ]
    if isinstance(values.get("raw_ocr"), dict):
        lines.append(rn.evidence_from_service(values["raw_ocr"]))
    for key in _ABOUT_THE_PERSON:
        lines.extend(_strings(values.get(key)))

    verdict = rn.detect_resume_nationality("\n".join(lines))
    if not verdict.is_foreign:
        return None
    return NationalityCheck(country=verdict.country, reasons=verdict.evidence)


def update_nationality_check(repo, candidate_id: str) -> None:
    """Bring the saved mark up to date. Never raises: the bot needs its answer."""
    try:
        record = repo.get(candidate_id)
        if record is None or record.source != "whatsapp":
            return
        check = nationality_check(record.profile)
        if check != record.nationality_check:
            repo.set_nationality_check(candidate_id, check)
    except Exception as exc:  # noqa: BLE001 - the candidate is already saved
        log.warning("Could not check the nationality of candidate %s (%s)", candidate_id, type(exc).__name__)
