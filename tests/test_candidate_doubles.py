"""Joining the doubles: one record left, nothing lost, and a way back."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import mongomock
import pytest
from bson import ObjectId

from app import candidate_doubles as doubles

T = datetime(2026, 12, 20, 9, tzinfo=timezone.utc)


@pytest.fixture
def coll():
    collection = mongomock.MongoClient(tz_aware=True).db.candidates
    for field in ("resume_hash", "idempotency_key", "passport_key"):
        collection.create_index([(field, 1)], unique=True, sparse=True)
    return collection


def record(coll, _id, phone, name="Asha Verma", **extra):
    profile = {"full_name": name, "phone": phone, "phone_e164": phone, **extra.pop("profile", {})}
    coll.insert_one({"_id": _id, "candidate_code": f"CAN-{_id}", "profile": profile, "created_at": T,
                     "phone_key": phone[-10:], "idempotency_key": f"whatsapp/1/{phone[1:]}", **extra})


def bot_copy(coll, phone="+919000000001", name="Asha Verma", **extra):
    _id = ObjectId()
    coll.insert_one({"_id": _id, "candidate_code": "CAN-BOT", "waId": phone[1:], "fullName": name,
                     "applicationId": "ADR-1", **extra})
    return _id


def run(coll):
    pairs, unclear = doubles.find(coll)
    return [doubles.join(coll, *pair) for pair in pairs], unclear


def test_the_bots_copy_is_joined_and_the_later_decision_and_desk_stay(coll):
    record(coll, "a", "+919000000001", registration={"application_id": "ADR-1"}, evaluation_status="rejected",
           evaluated_at=T, assigned_staff_id="s1", evaluation_history=[{"at": T, "action": "one"}])
    copy = bot_copy(coll, evaluation_status="shortlisted", evaluated_at=T + timedelta(days=1),
                    assigned_staff_id="s2", evaluation_history=[{"at": T + timedelta(days=1), "action": "two"}])
    coll.database.notifications.insert_one({"_id": "n", "candidate_id": str(copy)})
    before = list(coll.find())

    assert run(coll) == ([True], 0)
    row = coll.find_one()
    assert coll.count_documents({}) == 1 and row["_id"] == "a"
    assert row["evaluation_status"] == "shortlisted" and row["assigned_staff_id"] == "s2"
    assert [e["action"] for e in row["evaluation_history"]] == ["one", "two"]
    assert coll.database.notifications.find_one()["candidate_id"] == "a"

    assert doubles.undo(coll) == 1
    after = {str(d["_id"]): {k: v for k, v in d.items() if k != "updated_at"} for d in coll.find()}
    assert after == {str(d["_id"]): d for d in before}
    assert coll.database.notifications.find_one()["candidate_id"] == str(copy)


def test_an_earlier_decision_does_not_replace_a_later_one(coll):
    record(coll, "a", "+919000000001", registration={"application_id": "ADR-1"}, evaluation_status="rejected",
           evaluated_at=T, assigned_staff_id="s1")
    bot_copy(coll, evaluation_status="shortlisted", evaluated_at=T - timedelta(days=1), assigned_staff_id="s2")
    run(coll)
    row = coll.find_one()
    assert row["evaluation_status"] == "rejected" and row["assigned_staff_id"] == "s1"


def test_three_records_of_one_person_become_one(coll):
    """The case it was written for: two numbers, one CV, and the bot's copy."""
    record(coll, "a", "+919000000001", resume={"sha256": "f"}, resume_hash="f",
           contacts=[{"number": "919000000002", "normalized": "919000000002", "sources": ["resume"]}])
    record(coll, "b", "+919000000002", registration={"application_id": "ADR-1"},
           profile={"additional_info": {"cv_sha256": "f"}})
    bot_copy(coll, "+919000000002")
    assert run(coll) == ([True, True], 0)
    row = coll.find_one()
    assert coll.count_documents({}) == 1 and row["_id"] == "a" and row["resume"]["sha256"] == "f"
    # The next message from the second number finds the record that stayed.
    assert row["idempotency_aliases"] == ["whatsapp/1/919000000002"]
    doubles.undo(coll)
    assert coll.count_documents({}) == 3


@pytest.mark.parametrize("other", [
    {"name": "Ravi Kumar"},
    {"profile": {"date_of_birth": "1999-01-01"}},
    {"passport_key": "Z7654321"},
])
def test_people_who_only_share_a_file_stay_apart(coll, other):
    record(coll, "a", "+919000000001", resume={"sha256": "f"}, passport_key="Z1234567",
           profile={"date_of_birth": "1990-05-05"})
    extra = dict(other)
    extra["profile"] = {"additional_info": {"cv_sha256": "f"}, **extra.get("profile", {})}
    record(coll, "b", "+919000000002", **extra)
    run(coll)
    assert coll.count_documents({}) == 2


def test_somebody_with_only_the_bots_copy_is_left_alone(coll):
    bot_copy(coll)
    assert doubles.find(coll) == ([], 0)


def test_a_refused_cv_is_given_back(coll, monkeypatch):
    from app.core.models import StoredResume
    import app.services.resume_store as store
    import app.storage.factory as factory

    held = dict(original_filename="cv.pdf", mime_type="application/pdf", size=1, sha256="f",
                storage_backend="local", storage_key="a/cv.pdf")
    record(coll, "a", "+919000000001", resume=held, resume_hash="f")
    record(coll, "b", "+919000000002", name="Ravi Kumar", profile={"additional_info": {"cv_sha256": "f"}})
    monkeypatch.setattr(factory, "get_storage_backend", lambda name: type("B", (), {"load": lambda self, key: b"x"})())
    monkeypatch.setattr(store, "store_resume", lambda candidate_id, **k: StoredResume(
        **{**held, "storage_key": f"{candidate_id}/cv.pdf"}))
    assert doubles.give_back_cvs(coll, False) == {"can be given back": 1}
    assert "resume" not in coll.find_one({"_id": "b"})
    assert doubles.give_back_cvs(coll, True) == {"given back": 1}
    assert coll.find_one({"_id": "b"})["resume"]["storage_key"] == "b/cv.pdf"
