"""Candidate records that come from the website: the model and its storage."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import mongomock
import pytest
from pydantic import ValidationError

from app.core.models import (
    CandidateAttachment,
    CandidateContact,
    CandidateProfile,
    CandidateRecord,
    SourceEmail,
    WebsiteApplication,
)
from app.db.dedup import normalize_email, normalize_phone
from app.db.repository import CandidateRepository

NOW = datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def repository():
    return CandidateRepository(mongomock.MongoClient(tz_aware=True)["website_test"]["candidates"])


def person(candidate_id, name="Ravi Kumar", email=None, phone=None, *, age_days=0, **extra):
    return CandidateRecord(
        id=candidate_id, source="website",
        profile=CandidateProfile(is_resume=False, full_name=name, email=email, phone=phone),
        email_key=normalize_email(email), phone_key=normalize_phone(phone),
        created_at=NOW - timedelta(days=age_days), **extra,
    )


def application(application_id="app-1", **extra):
    return WebsiteApplication(application_id=application_id, form="job", received_at=NOW, **extra)


def test_website_candidate_needs_no_resume():
    record = person("c1")
    assert record.source == "website"
    assert record.resume is None


def test_website_candidate_cannot_carry_source_email():
    with pytest.raises(ValidationError, match="source_email"):
        person("c1", source_email=SourceEmail(message_id="m", thread_id="t", from_addr="a@example.com"))


def test_a_record_finds_its_website_application(repository):
    repository.insert(person("c1", website_applications=[application("app-1", job_title="Welder")]))
    found = repository.find_by_website_application("app-1")
    assert found.id == "c1"
    assert found.website_applications[0].job_title == "Welder"
    assert repository.find_by_website_application("app-2") is None
    assert repository.find_by_website_application(None) is None


def test_adding_the_same_application_twice_is_one_entry(repository):
    repository.insert(person("c1"))
    assert repository.add_website_application("c1", application("app-1")) is True
    assert repository.add_website_application("c1", application("app-1")) is False
    assert repository.add_website_application("c1", application("app-2")) is True
    assert [a.application_id for a in repository.get("c1").website_applications] == ["app-1", "app-2"]


def test_an_attachment_is_added_with_its_application(repository):
    repository.insert(person("c1"))
    attachment = CandidateAttachment(
        id="att-1", kind="website_resume", original_filename="cv.pdf", mime_type="application/pdf",
        size=3, sha256="abc", storage_backend="local", storage_key="k",
    )
    repository.add_website_application("c1", application("app-1"), attachment=attachment)
    repository.add_website_application("c1", application("app-1"), attachment=attachment)
    assert [a.id for a in repository.get("c1").attachments] == ["att-1"]


def test_contacts_merge_on_number_and_keep_both_sources(repository):
    repository.insert(person("c1", contacts=[
        CandidateContact(value="98765 43210", key="9876543210", sources=["resume"], first_seen_at=NOW),
    ]))
    repository.add_website_application("c1", application("app-1"), contacts=[
        CandidateContact(value="+91 98765 43210", key="9876543210", sources=["website"], last_seen_at=NOW),
        CandidateContact(value="+91 90000 11111", key="9000011111", sources=["whatsapp"]),
    ])
    contacts = {c.key: c for c in repository.get("c1").contacts}
    assert sorted(contacts["9876543210"].sources) == ["resume", "website"]
    assert contacts["9876543210"].value == "98765 43210"
    assert contacts["9000011111"].sources == ["whatsapp"]


def test_everyone_on_a_shared_phone_is_listed_oldest_first(repository):
    repository.insert(person("father", "Kumar", "k@example.com", "9876543210", age_days=9))
    repository.insert(person("son", "Ravi", "r@example.com", "+91 9876543210", age_days=3))
    repository.insert(person("other", "Meera", "m@example.com", "9000011111"))
    assert [c.id for c in repository.list_by_phone_key("9876543210")] == ["father", "son"]
    assert repository.list_by_phone_key(None) == []


def test_typed_details_find_the_applicant_when_nobody_holds_them(repository):
    """Email intake, WhatsApp and admin upload all ask through this one lookup."""
    typed = application("app-1", email_key="typed@example.com", phone_key="9090909090")
    repository.insert(person("applicant", "Ravi", "resume@example.com", "9876543210", website_applications=[typed]))
    assert repository.find_by_email_or_phone("typed@example.com", None).id == "applicant"
    assert repository.find_by_email_or_phone(None, "9090909090").id == "applicant"
    assert repository.find_by_email_or_phone("nobody@example.com", "9111111111") is None
    # Somebody whose own number it is comes first.
    repository.insert(person("holder", "Meera", "m@example.com", "9090909090"), not_same_as=["applicant"])
    assert repository.find_by_email_or_phone(None, "9090909090").id == "holder"


def test_a_list_row_carries_what_was_typed_so_the_search_box_finds_it(repository):
    typed = application("app-1", name="Ravi Kumar", email="t@example.com", phone="90909 09090", city="Chennai")
    repository.insert(person("c1", "RAVI K", website_applications=[typed]))
    [row] = repository.list_summaries()
    assert row["website_applications"] == [
        {"application_id": "app-1", "name": "Ravi Kumar", "email": "t@example.com", "phone": "90909 09090"}]


def test_insert_merges_on_phone_by_default(repository):
    repository.insert(person("old", phone="9876543210", age_days=5))
    assert repository.insert(person("new", "Someone Else", "s@example.com", "9876543210")) == "old"


def test_insert_respects_two_people(repository):
    repository.insert(person("old", phone="9876543210", age_days=5))
    new = person("new", "Someone Else", "s@example.com", "9876543210")
    assert repository.insert(new, not_same_as=["old"]) == "new"
    assert len(repository.list_by_phone_key("9876543210")) == 2


def test_two_people_does_not_hide_a_third_who_matches(repository):
    repository.insert(person("other", "Kumar", phone="9876543210", age_days=9))
    repository.insert(person("same", "Ravi", phone="9876543210", age_days=3), not_same_as=["other"])
    new = person("new", "Ravi", "r@example.com", "9876543210")
    assert repository.insert(new, not_same_as=["other"]) == "same"


def test_a_resume_filed_as_a_website_attachment_is_recognised_again(repository):
    repository.insert(person("c1", attachments=[CandidateAttachment(
        id="att-1", kind="website_resume", original_filename="cv.pdf", mime_type="application/pdf",
        size=3, sha256="filehash", storage_backend="local", storage_key="k",
    )]))
    assert repository.find_by_resume_hash("filehash").id == "c1"
