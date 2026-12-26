"""Reading a website resume: a bad file and a busy service are different answers.

A bad file means the candidate is created from what they typed, now. A busy
service means try again later. Admin upload reports both the same way.
"""
from __future__ import annotations

import logging
import subprocess
from datetime import date
from pathlib import Path

import pytest

from app.config import settings
from app.core.exceptions import (
    AIParseError,
    ForeignNationalityError,
    TextExtractionError,
    UnsupportedFileTypeError,
)
from app.core.models import CandidateProfile, ExtractedDocument
from app.extraction.jobs import OCRJobError
from app.services.candidate_upload_intake import UploadedDocument
from app.website.resume import read_resume

PDF = UploadedDocument(data=b"%PDF-1.4 resume", filename="cv.pdf", mime_type="application/pdf")
OLD_WORD = UploadedDocument(
    data=b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1 a resume", filename="Ravi Kumar.DOC", mime_type="application/msword")


class Parser:
    def __init__(self, *, error=None, **profile):
        self.error = error
        self.given = None
        self.profile = {
            "is_resume": True, "confidence": 0.9, "full_name": " Ravi Kumar ", "email": "ravi@example.com",
            "phone": "+91 98765 43210", "skills": ["Welding"],
            "additional_info": {"extraction_source": "veris_ocr_api",
                                "personal_info": {"date_of_birth": "14/03/1990"}},
            "raw_ocr": {"pages": ["everything"]}, **profile,
        }

    def parse_file(self, data, filename):
        self.given = (data, filename)
        if self.error:
            raise self.error
        return CandidateProfile(**self.profile), ExtractedDocument(text="cv", method="veris_resume_api", ocr_used=True)


@pytest.fixture(autouse=True)
def ocr_configured(monkeypatch):
    monkeypatch.setattr(settings, "veris_ocr_api_key", "key")


def caused_by(cause):
    error = AIParseError("could not read")
    error.__cause__ = cause
    return error


def test_a_good_resume_is_read_and_curated():
    read = read_resume(PDF, parser=Parser())
    assert (read.outcome, read.code) == ("read", None)
    assert read.profile.full_name == "Ravi Kumar"
    assert read.profile.skills == ["Welding"]
    assert read.profile.raw_ocr is None
    assert read.birth_date == date(1990, 3, 14)
    assert read.extracted.method == "veris_resume_api"


@pytest.mark.parametrize("missing", [{"full_name": None}, {"email": None, "phone": None}])
def test_a_resume_without_a_name_or_contact_is_still_read(missing):
    """They typed those on the website. The rest of the resume still counts."""
    read = read_resume(PDF, parser=Parser(**missing))
    assert (read.outcome, read.profile.skills) == ("read", ["Welding"])


def test_a_foreign_national_is_refused():
    read = read_resume(PDF, parser=Parser(error=ForeignNationalityError("nationality: Nepal")))
    assert (read.outcome, read.code) == ("refused", "foreign_nationality")
    assert "Nepal" in read.message


@pytest.mark.parametrize("parser, code", [
    (Parser(is_resume=False), "not_a_resume"),
    (Parser(confidence=0.01), "unclear"),
    (Parser(full_name=None, email=None, phone=None), "unclear"),
    (Parser(additional_info={"extraction_source": "heuristic_fallback"}), "unclear"),
    (Parser(error=UnsupportedFileTypeError("doc")), "unreadable_file"),
    (Parser(error=TextExtractionError("empty")), "unreadable_file"),
    (Parser(error=caused_by(OCRJobError("bad file", retryable=False))), "unreadable_file"),
])
def test_a_bad_file_is_unusable(parser, code):
    read = read_resume(PDF, parser=parser)
    assert (read.outcome, read.code, read.profile) == ("unusable", code, None)


@pytest.mark.parametrize("error", [
    caused_by(OCRJobError("busy", retryable=True)),
    caused_by(OCRJobError("key rejected", retryable=False, status=401)),
    caused_by(OCRJobError("no such job", retryable=False, status=404)),
    caused_by(TimeoutError("timed out")),
    caused_by(ConnectionError("refused")),
    AIParseError("An accepted OCR job is still processing"),
    TimeoutError("timed out"),
    RuntimeError("anything else"),
])
def test_a_service_problem_is_temporary(error):
    read = read_resume(PDF, parser=Parser(error=error))
    assert (read.outcome, read.code) == ("unavailable", "ocr_unavailable")


def test_without_an_ocr_key_it_is_temporary(monkeypatch):
    monkeypatch.setattr(settings, "veris_ocr_api_key", "")
    assert read_resume(PDF, parser=Parser()).outcome == "unavailable"


def test_a_file_type_the_crm_does_not_take_is_never_sent_to_ocr():
    zipped = UploadedDocument(data=b"PK\x03\x04 zip", filename="cv.zip", mime_type="application/zip")
    read = read_resume(zipped, parser=Parser(error=AssertionError("OCR was called")))
    assert (read.outcome, read.code) == ("unusable", "unreadable_file")


# ---- old Word files ------------------------------------------------------- #
@pytest.fixture
def libreoffice(monkeypatch):
    """LibreOffice, writing whatever `convert` returns."""
    def install(convert):
        def run(command, **_kwargs):
            converted = convert(Path(command[-1]).read_bytes())
            if converted is not None:
                (Path(command[command.index("--outdir") + 1]) / "resume.docx").write_bytes(converted)
        monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
        monkeypatch.setattr("subprocess.run", run)
    return install


def test_an_old_word_file_is_converted_so_that_ocr_can_read_it(libreoffice):
    libreoffice(lambda data: b"PK as docx: " + data[-8:])
    parser = Parser()
    read = read_resume(OLD_WORD, parser=parser)
    assert read.outcome == "read"
    assert parser.given == (b"PK as docx: a resume", "resume.docx")


def broken(_data):
    raise subprocess.CalledProcessError(1, "soffice")


def endless(_data):
    raise subprocess.TimeoutExpired("soffice", 120)


@pytest.mark.parametrize("convert", [broken, endless, lambda _data: None])
def test_an_old_word_file_that_cannot_be_converted_is_unusable(libreoffice, convert):
    libreoffice(convert)
    read = read_resume(OLD_WORD, parser=Parser(error=AssertionError("OCR was called")))
    assert (read.outcome, read.code) == ("unusable", "unreadable_file")


def test_an_old_word_file_without_libreoffice_is_unusable(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _name: None)
    read = read_resume(OLD_WORD, parser=Parser(error=AssertionError("OCR was called")))
    assert (read.outcome, read.code) == ("unusable", "unreadable_file")


# ---- what the logs say ---------------------------------------------------- #
def test_the_reader_is_not_told_the_applicants_name():
    """Every step of the reader logs the file name, and people name files after themselves."""
    parser = Parser()
    read_resume(UploadedDocument(data=PDF.data, filename="Ravi Kumar 9876543210.PDF", mime_type="application/pdf"),
                parser=parser)
    assert parser.given == (PDF.data, "resume.pdf")


def test_the_real_parser_logs_no_name_or_address(monkeypatch, caplog):
    from app.extraction import text_extractor
    from app.extraction.jobs import AsyncOCRJobClient, JobHandle, JobOutcome

    found = {"name": "Ravi Kumar", "email": "ravi@example.com", "phone": "9876543210", "skills": ["Welding"],
             "total_experience_human": "3 years"}
    monkeypatch.setattr(text_extractor, "extract_text", lambda *_args: ExtractedDocument(
        text="Curriculum vitae", method="pdf_text", is_resume=True))
    monkeypatch.setattr(AsyncOCRJobClient, "run", lambda *_args, **_kwargs: (
        JobHandle("job-1", "resume", "succeeded"), JobOutcome("job-1", "resume", "succeeded", result=found)))
    caplog.set_level(logging.DEBUG)

    read = read_resume(UploadedDocument(data=PDF.data, filename="Ravi Kumar.pdf", mime_type="application/pdf"))
    assert (read.outcome, read.profile.full_name) == ("read", "Ravi Kumar")
    assert "successfully parsed" in caplog.text
    for secret in ("Ravi", "ravi@example.com", "9876543210"):
        assert secret not in caplog.text


def test_the_reader_does_not_log_personal_details(caplog):
    read_resume(PDF, parser=Parser(error=RuntimeError("ravi@example.com said no")))
    assert "ravi@example.com" not in caplog.text
