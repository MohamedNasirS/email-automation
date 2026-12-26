"""A resume that is plainly from Pakistan but never says "Nationality: Pakistani".

The general rule lets every resume in that does not state a nationality, so that
Indians working in the Gulf are not turned away for a Dubai address. That
reasoning does not carry over to Pakistan: Indians do not live there. The desk
decided on 26 December 2026 that such a resume is refused, as long as nothing on
it is Indian. Every other country keeps the general rule.
"""
from __future__ import annotations

import pytest

from app.ai.resume_parser import _reconsider_nationality
from app.core.models import CandidateProfile, ExtractedDocument
from app.extraction import resume_nationality as rn
from app.extraction.pakistan_signs import pakistan_signs


def accepted(text: str) -> bool:
    return rn.should_ingest(rn.detect_resume_nationality(text))[0]


@pytest.mark.parametrize("text", [
    "Ali Khan\nWelder\nAddress: House 4, Karachi, Pakistan",
    "Ali Khan\nPermanent Address :\nStreet 9, Lahore",
    "Ali Khan\nAddress: House 4, Street 9,\nGulshan, Karachi",
    "Ali Khan\nDomicile: Sindh",
    "Ali Khan\nHouse 4, Karachi\n+92 300 1234567",
    "Ali Khan\nKarachi\nMobile: 0300-1234567",
    "Ali Khan\nLahore Board, 2008\nMobile: 923001234567",
    "Ali Khan\nPlace of Birth: Lahore\nCNIC: 35202-1234567-1",
    "Ali Khan\nManama, Bahrain +973 3312 3456\nMatric, Lahore Board\nSteel fixer, Karachi 2012-2016",
    "Ali Khan\nAddress: Hyderabad, Sindh\nWelder",
    "Ali Khan\nKarachi\n+92 300 1234567\nLanguages: Urdu, English, Hindi",
])
def test_a_resume_from_pakistan_is_refused(text):
    verdict = rn.detect_resume_nationality(text)

    assert (verdict.verdict, verdict.country_code) == (rn.FOREIGN, "PAK")
    ok, reason = rn.should_ingest(verdict)
    assert ok is False
    assert "Pakistan" in reason


@pytest.mark.parametrize("text", [
    # One sign is not enough: an employer, a client or a reference.
    "Ravi Kumar\nDubai UAE +971 50 123 4567\nClient: Pakistan Association Dubai",
    "Ravi Kumar\nDubai UAE +971 50 123 4567\nReference: Mr Ali +92 300 1234567",
    "Ravi Kumar\nDubai\nSite engineer, Karachi, Sindh, Pakistan",
    "Ravi Kumar\nDubai\nAddress:\nClient: Karachi Shipyard",
    # Nothing Pakistani at all.
    "Ravi Kumar\nDubai UAE +971 50 123 4567\nWelder",
    "",
])
def test_one_sign_is_not_enough(text):
    assert accepted(text)


@pytest.mark.parametrize("indian", [
    "Nationality: Indian", "India", "Indian Army", "+91 98765 43210", "9876543210", "098765 43210",
    "919876543210", "Aadhaar: yes", "Chennai", "Tamil Nadu", "Kerala", "Ludhiana, Punjab",
    "Hyderabad, Telangana", "Hyderabad", "Languages: Malayalam, English",
    "987 654 3210", "9876 543 210", "98 76 54 32 10", "+91-987-654-3210", "0 98765 43210",
    "CBSE, 2008", "ICSE", "ITI Fitter", "I.T.I. Electrician", "SSLC", "PAN card",
    "Passport No: M1234567",
])
def test_anything_indian_keeps_the_candidate(indian):
    text = f"Ravi Kumar\n{indian}\nAddress: Karachi, Pakistan\n+92 300 1234567\nLahore"

    assert pakistan_signs(text) == []
    assert accepted(text)


@pytest.mark.parametrize("text", [
    "Place of Birth: Kathmandu\nAddress: Kathmandu, Nepal\nMobile: +977 9812345678",
    "Address: Deira, Dubai, UAE\nMobile: +971 50 123 4567",
    "Address: Manama, Bahrain\nMobile: +973 3312 3456",
])
def test_every_other_country_keeps_the_general_rule(text):
    assert accepted(text)


def test_the_same_page_read_twice_is_not_two_signs():
    """The second look reads the local text and the OCR text together."""
    once = "Ravi Kumar\nDubai\nClient: Karachi Shipyard, Pakistan\n"
    assert accepted(once * 3)


def test_an_indian_passport_settles_it():
    indian = rn.pn.NationalityVerdict(verdict=rn.INDIAN, country_code="IND", confidence=0.9)
    verdict = rn.detect_resume_nationality(
        "Address: Karachi, Pakistan\n+92 300 1234567", passport_verdicts={2: indian})

    assert verdict.verdict == rn.INDIAN


def test_the_reason_does_not_repeat_personal_details():
    reason = rn.detect_resume_nationality(
        "Ali Khan\nAddress: House 4, Karachi\nCNIC 35202-1234567-1\n+92 300 1234567").describe()

    assert "1234567" not in reason and "House 4" not in reason


def test_it_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(rn.settings, "resume_refuse_pakistan_signs", False)
    assert accepted("Address: Karachi, Pakistan\n+92 300 1234567")


# --------------------------------------------------------------------------- #
#  The address the OCR service read
# --------------------------------------------------------------------------- #
def _read_locally() -> ExtractedDocument:
    return ExtractedDocument(text="Spray painter.", method="pdf_text", char_count=14, nationality_accepted=True)


def test_the_address_the_service_read_counts():
    out = _reconsider_nationality(_read_locally(), {"contact": {"address": "House 4,\nKarachi, Pakistan"}}, "")

    assert out.nationality_accepted is False
    assert "Pakistan" in out.nationality_reason


def test_an_address_elsewhere_changes_nothing():
    for address in ("Deira, Dubai, UAE", "Anna Nagar, Chennai, India", None, {"city": "Karachi"}):
        out = _reconsider_nationality(_read_locally(), {"contact": {"address": address}}, "")
        assert out.nationality_accepted is True


# --------------------------------------------------------------------------- #
#  The two doors that ignored what the second look found
# --------------------------------------------------------------------------- #
class RefusedOnTheSecondLook:
    """What `parse_file` returns when only the OCR service saw the nationality."""

    def parse_file(self, _data, _filename):
        return (
            CandidateProfile(is_resume=True, confidence=0.9, full_name="Ali Khan", phone="+971501234567",
                             additional_info={"extraction_source": "veris_ocr_api"}),
            ExtractedDocument(text="x", method="veris_resume_api", char_count=1, nationality_accepted=False,
                              nationality_reason="rejected: other nationality (Pakistan)"),
        )


def test_a_website_resume_refused_on_the_second_look_is_refused():
    from app.website.resume import read_resume
    from tests.test_website_resume import PDF

    from unittest.mock import patch
    with patch("app.website.resume.settings.veris_ocr_api_key", "test-key"):
        read = read_resume(PDF, parser=RefusedOnTheSecondLook())

    assert (read.outcome, read.code) == ("refused", "foreign_nationality")


def test_a_staff_upload_refused_on_the_second_look_is_refused():
    from unittest.mock import patch

    from app.services.candidate_upload_intake import CandidateUploadError, intake_uploaded_candidate
    from tests.test_candidate_upload_intake import MemoryRepository, upload

    repository = MemoryRepository()
    with patch("app.services.candidate_upload_intake.settings.veris_ocr_api_key", "test-key"):
        with pytest.raises(CandidateUploadError) as raised:
            intake_uploaded_candidate(resume=upload("ali.pdf", b"resume"), repository=repository,
                                      uploader_id="admin-1", parser=RefusedOnTheSecondLook())

    assert raised.value.code == "foreign_nationality"
    assert repository.records == {}
