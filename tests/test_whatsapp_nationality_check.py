"""WhatsApp candidates are marked for staff, never refused: the bot is mid-chat."""
from __future__ import annotations

from app.core.models import CandidateProfile, CandidateRecord
from app.db.repository import LIST_PROJECTION
from app.services.nationality_check import nationality_check, update_nationality_check
from tests.test_whatsapp_intake import FakeRepo, client, post_candidate  # noqa: F401 - `client` is a fixture


def profile(**over) -> CandidateProfile:
    return CandidateProfile(**{"full_name": "Ali Khan", "phone": "+97333123456", "country": "Bahrain", **over})


def test_a_stated_nationality_on_the_cv_is_marked():
    check = nationality_check(profile(raw_ocr={"personal_info": {"nationality": "Pakistani"}}))
    assert check.country == "Pakistan"
    assert check.reasons


def test_living_in_pakistan_is_marked():
    assert nationality_check(profile(phone="+923001234567", country="Pakistan")).country == "Pakistan"
    assert nationality_check(profile(location="House 4, Karachi")).country == "Pakistan"


def test_schools_and_jobs_on_the_cv_count():
    check = nationality_check(profile(
        education=[{"institution": "Lahore Board", "degree": "Matric"}],
        work_experience=[{"company": "ABC", "location": "Karachi"}],
    ))
    assert check.country == "Pakistan"


def test_other_candidates_are_not_marked():
    assert nationality_check(profile()) is None
    assert nationality_check(profile(phone="+919876543210", country="India")) is None
    # An Indian who lists a Pakistani employer.
    assert nationality_check(profile(phone="+919876543210", country="UAE", work_experience=[
        {"company": "Karachi Shipyard", "location": "Lahore"}])) is None


def test_where_they_want_to_work_is_not_where_they_are_from():
    assert nationality_check(profile(destination_country="Pakistan", state_preference="Karachi",
                                     job_preference="Driver in Lahore")) is None


class CheckRepo(FakeRepo):
    def set_nationality_check(self, candidate_id, check):
        self.candidates[candidate_id].nationality_check = check


def saved(repo, **over) -> CandidateRecord:
    record = CandidateRecord(id="c1", source=over.pop("source", "whatsapp"), cv_required=False, profile=profile(**over))
    repo.candidates[record.id] = record
    return record


def test_the_mark_is_saved_and_removed_again():
    repo = CheckRepo()
    record = saved(repo, country="Pakistan")
    update_nationality_check(repo, "c1")
    assert record.nationality_check.country == "Pakistan"

    record.profile.country, record.profile.phone = "India", "+919876543210"
    update_nationality_check(repo, "c1")
    assert record.nationality_check is None


def test_a_failure_never_reaches_the_bot():
    class Broken:
        def get(self, _id):
            raise RuntimeError("database down")

    update_nationality_check(Broken(), "c1")


def test_the_bot_still_gets_its_normal_answer(client):  # noqa: F811
    marks = {}
    client.fake_repo.set_nationality_check = lambda candidate_id, check: marks.update({candidate_id: check})

    answer = post_candidate(client, full_name="Ali Khan", phone="+923001234567", phone_e164="+923001234567",
                            country="Pakistan")

    assert answer.status_code == 201
    assert marks[answer.json()["candidate_id"]].country == "Pakistan"


def test_an_indian_candidate_is_not_written_to(client):  # noqa: F811
    marks = {}
    client.fake_repo.set_nationality_check = lambda candidate_id, check: marks.update({candidate_id: check})

    assert post_candidate(client).status_code == 201
    assert marks == {}


def test_the_list_carries_the_mark():
    assert LIST_PROJECTION["nationality_check"] == 1


def test_the_repository_stores_and_clears_it():
    import mongomock

    from app.db.repository import CandidateRepository
    from app.core.models import NationalityCheck

    collection = mongomock.MongoClient()["test"]["candidates"]
    repo = CandidateRepository(collection)
    collection.insert_one({"_id": "c1", "source": "whatsapp", "profile": {"full_name": "Ali Khan"}})

    repo.set_nationality_check("c1", NationalityCheck(country="Pakistan", reasons=["home address in Pakistan"]))
    assert collection.find_one({"_id": "c1"})["nationality_check"]["country"] == "Pakistan"
    repo.set_nationality_check("c1", None)
    assert "nationality_check" not in collection.find_one({"_id": "c1"})
