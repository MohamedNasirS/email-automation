"""One person, one record, and a CV that can always be opened.

Three ways a WhatsApp candidate used to end up twice in the directory, and the
two ways their CV went missing. Every name and number here is made up.
"""
from __future__ import annotations

import mongomock
import pytest
from bson import ObjectId
from pymongo import ASCENDING

import app.services.candidate_intake as intake_mod
from app.core.models import CandidateProfile, RegistrationState, StoredResume, utcnow
from app.db.repository import CandidateRepository
from app.services.candidate_intake import intake_whatsapp_candidate

FIRST, SECOND = "+919000000001", "+919000000002"
CV = "a" * 64


@pytest.fixture
def coll(monkeypatch):
    collection = mongomock.MongoClient().db.candidates
    for field in ("resume_hash", "email_key", "idempotency_key"):
        collection.create_index([(field, ASCENDING)], unique=True, sparse=True)
    monkeypatch.setattr(intake_mod, "assign_candidate", lambda *a, **k: None)
    return collection


def cv(owner="x", digest=CV):
    return StoredResume(original_filename="cv.pdf", mime_type="application/pdf", size=3,
                        sha256=digest, storage_backend="local", storage_key=f"{owner}/cv.pdf")


def send(coll, phone, name="Asha Verma", resume=None, app_id=None, complete=False, **profile):
    return intake_whatsapp_candidate(
        profile=CandidateProfile(full_name=name, phone=phone, phone_e164=phone, **profile),
        idempotency_key=f"whatsapp/1/{phone.lstrip('+')}",
        registration=RegistrationState(complete=complete, application_id=app_id),
        resume=resume, repo=CandidateRepository(coll),
    )


def with_cv_number(coll, number=SECOND):
    """Somebody on file whose CV carries a second number."""
    first = send(coll, FIRST)
    coll.update_one({"_id": first.candidate_id}, {"$set": {"contacts": [
        {"number": number, "normalized": number.lstrip("+"), "sources": ["resume"]},
    ]}})
    return first


# ---- the same person, writing from their other number --------------------- #
def test_the_number_on_the_cv_and_the_same_name_is_the_same_person(coll):
    first = with_cv_number(coll)
    second = send(coll, SECOND)
    assert (second.candidate_id, second.created) == (first.candidate_id, False)
    assert coll.count_documents({}) == 1


def test_the_second_number_is_kept_beside_the_first(coll):
    first = with_cv_number(coll)
    send(coll, SECOND)
    send(coll, SECOND, name="Asha V")          # Recognised by its own key from now on.
    row = coll.find_one({"_id": first.candidate_id})
    assert row["phone_key"] == FIRST[-10:] and row["profile"]["phone"] == FIRST
    assert row["idempotency_aliases"] == [f"whatsapp/1/{SECOND[1:]}"]
    assert coll.count_documents({}) == 1


def test_a_shared_number_with_another_name_is_another_person(coll):
    with_cv_number(coll)
    assert send(coll, SECOND, name="Ravi Verma").created


def test_the_same_cv_and_name_is_the_same_person(coll):
    first = send(coll, FIRST, resume=cv())
    assert send(coll, SECOND, additional_info={"cv_sha256": CV}).candidate_id == first.candidate_id


def test_a_different_birth_date_keeps_two_people_apart(coll):
    send(coll, FIRST, resume=cv(), date_of_birth="1990-01-05")
    assert send(coll, SECOND, additional_info={"cv_sha256": CV}, date_of_birth="1997-08-20").created


def test_a_one_word_name_needs_the_birth_date_too(coll):
    send(coll, FIRST, name="Kumar", resume=cv())
    assert send(coll, SECOND, name="Kumar", additional_info={"cv_sha256": CV}).created


def test_the_same_name_alone_is_never_enough(coll):
    send(coll, FIRST)
    assert send(coll, SECOND).created


# ---- the bot's own copy --------------------------------------------------- #
def bot_copy(coll, **extra):
    row = {"_id": ObjectId(), "waId": FIRST[1:], "phone": FIRST[1:], "fullName": "Asha Verma",
           "applicationId": "ADR-1", "source": "whatsapp", "status": "verified",
           "registeredAt": utcnow(), "candidate_code": "CAN-BOT", **extra}
    coll.insert_one(row)
    return str(row["_id"])


def test_the_bots_own_copy_becomes_the_record_with_its_review_kept(coll):
    copy = bot_copy(coll, assigned_staff_id="s1", evaluation_status="shortlisted")
    result = send(coll, FIRST, app_id="ADR-1", resume=cv(), complete=True)
    assert (result.candidate_id, result.created) == (copy, False)
    record = CandidateRepository(coll).get(copy)
    assert coll.count_documents({}) == 1
    assert record.evaluation_status == "shortlisted" and record.assigned_staff_id == "s1"
    assert record.resume.sha256 == CV and record.registration.application_id == "ADR-1"
    assert record.candidate_code == "CAN-BOT"
    # And found the ordinary way from then on.
    assert send(coll, FIRST, app_id="ADR-1").candidate_id == copy


def test_a_bot_copy_of_somebody_else_is_left_alone(coll):
    copy = bot_copy(coll)
    assert send(coll, SECOND, app_id="ADR-2").created
    assert "profile" not in coll.find_one({"_id": ObjectId(copy)})


# ---- the CV ---------------------------------------------------------------- #
def test_two_people_with_one_file_can_both_be_opened(coll):
    first = send(coll, FIRST, resume=cv("a"))
    second = send(coll, SECOND, name="Ravi Kumar", resume=cv("b"))
    assert second.created and second.candidate_id != first.candidate_id
    repo = CandidateRepository(coll)
    assert repo.get(second.candidate_id).resume.storage_key == "b/cv.pdf"
    assert repo.find_by_resume_hash(CV).id == first.candidate_id


def test_a_shared_file_sent_later_is_attached_too(coll):
    send(coll, FIRST, resume=cv("a"))
    second = send(coll, SECOND, name="Ravi Kumar")
    send(coll, SECOND, name="Ravi Kumar", resume=cv("b"))
    row = coll.find_one({"_id": second.candidate_id})
    assert row["resume"]["storage_key"] == "b/cv.pdf" and "resume_hash" not in row


def test_an_email_somebody_else_holds_does_not_fail_the_delivery(coll):
    coll.insert_one({"_id": "other", "email_key": "agent@example.com", "created_at": utcnow(),
                     "profile": {"full_name": "Other", "email": "agent@example.com"}})
    first = send(coll, FIRST)
    send(coll, FIRST, email="agent@example.com", city="Chennai", resume=cv())
    row = coll.find_one({"_id": first.candidate_id})
    assert row["profile"]["city"] == "Chennai"
    assert "email_key" not in row and row["resume"]["sha256"] == CV
