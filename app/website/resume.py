"""Read a website resume, and say what went wrong when it can't be read.

Admin upload reports every failed read with one code, which is fine for a person
who can press the button again. Here the difference decides what happens next:

    read         use it
    unusable     the file is the problem, so create the candidate from what they
                 typed and let a recruiter look. A resume that only lacks a name
                 or a contact is read: they typed those.
    refused      read, and declined under the nationality rule
    unavailable  the service is the problem, so try again later
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Optional

from app.ai.resume_parser import ResumeParser
from app.config import settings
from app.core.exceptions import (
    AIParseError,
    ForeignNationalityError,
    TextExtractionError,
    UnsupportedFileTypeError,
)
from app.core.models import CandidateProfile, ExtractedDocument
from app.extraction.jobs import OCRJobError
from app.extraction.resume_nationality import refuse_foreign_candidate
from app.extraction.text_extractor import doc_to_docx
from app.logging_config import get_logger
from app.services.candidate_upload_intake import UploadedDocument, _curated_profile
from app.services.resume_store import ResumeRejected, validate_resume
from app.website.people import applicant_birth_date

log = get_logger(__name__)

#: The OCR client calls these permanent, which is true of the request and not of
#: the file: a rejected key would otherwise make every resume look unreadable.
_SERVICE_STATUSES = frozenset({401, 402, 403, 404})


@dataclass(frozen=True)
class ResumeRead:
    #: "read", "unusable", "refused" or "unavailable".
    outcome: str
    code: Optional[str] = None
    message: str = ""
    profile: Optional[CandidateProfile] = None
    extracted: Optional[ExtractedDocument] = None
    birth_date: Optional[date] = None


def unnamed(upload: UploadedDocument) -> UploadedDocument:
    """The same file as "resume.pdf": every step of the reader logs the name it
    is given, and people name their resume after themselves."""
    return replace(upload, filename=f"resume{Path(upload.filename).suffix.lower()}")


def _for_ocr(upload: UploadedDocument) -> UploadedDocument:
    """The file as the OCR service takes it, which is not as an old Word file."""
    upload = unnamed(upload)
    if not upload.filename.endswith(".doc"):
        return upload
    try:
        return replace(upload, data=doc_to_docx(upload.data), filename="resume.docx")
    except subprocess.SubprocessError as exc:
        raise TextExtractionError("The old Word file could not be converted.") from exc


def _unusable(code: str, message: str) -> ResumeRead:
    return ResumeRead("unusable", code, message)


def _unavailable() -> ResumeRead:
    return ResumeRead("unavailable", "ocr_unavailable", "The OCR service did not answer.")


def _file_is_at_fault(error: Exception) -> bool:
    if isinstance(error, (UnsupportedFileTypeError, TextExtractionError)):
        return True
    cause = error.__cause__ if isinstance(error, AIParseError) else None
    return isinstance(cause, OCRJobError) and not cause.retryable and cause.status not in _SERVICE_STATUSES


def read_resume(upload: UploadedDocument, *, parser=None) -> ResumeRead:
    """Send one resume through OCR. Never raises."""
    try:
        validate_resume(upload.data, upload.mime_type, upload.filename)
    except ResumeRejected as exc:
        return _unusable("unreadable_file", exc.message)
    if not settings.veris_ocr_api_key:
        log.warning("A website resume is waiting: VERIS_OCR_API_KEY is not set")
        return _unavailable()

    try:
        readable = _for_ocr(upload)
        parsed, extracted = (parser or ResumeParser()).parse_file(readable.data, readable.filename)
        # `parse_file` raises on what it knew before OCR. What OCR then found is
        # only carried on the result.
        if parsed.is_resume:
            refuse_foreign_candidate(readable.filename, extracted)
    except ForeignNationalityError as exc:
        return ResumeRead("refused", "foreign_nationality", str(exc))
    except Exception as exc:  # noqa: BLE001 - sorted into the two answers above
        # The type only: the message can quote the resume.
        log.warning("A website resume could not be read (%s)", type(exc).__name__)
        if _file_is_at_fault(exc):
            return _unusable("unreadable_file", "The file could not be read.")
        return _unavailable()

    if not parsed.is_resume:
        return _unusable("not_a_resume", "The file is not a resume.")
    # Veris answered and found neither a name nor a contact, so the parser fell
    # back to guessing. (A Veris failure raises instead, and is handled above.)
    if (parsed.additional_info or {}).get("extraction_source") != "veris_ocr_api":
        return _unusable("unclear", "OCR found no usable details in the file.")
    if parsed.confidence < settings.min_ingest_confidence:
        return _unusable("unclear", "The file is too unclear to read.")

    birth_date = applicant_birth_date(parsed)
    profile = _curated_profile(parsed)
    if not (profile.full_name or profile.email or profile.phone):
        return _unusable("unclear", "OCR found no usable details in the file.")
    return ResumeRead("read", profile=profile, extracted=extracted, birth_date=birth_date)
