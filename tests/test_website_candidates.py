"""A website job application becomes a candidate, or joins the one it belongs to."""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.core.exceptions import AIParseError, ForeignNationalityError
from app.website.candidates import TryLater, submit_candidate
from app.website.payload import Submission
from tests.website_world import NOW, SINGAPORE_DESK_EMAIL, Ocr, World, file_hash, job_application, pdf

OCR_DOWN = AIParseError("service unavailable")


@pytest.fixture
def world(monkeypatch):
    world = World(monkeypatch)
    world.account("anitha")
    world.account("divya")
    world.account("boss", role="admin")
    return world


def submit(world, ocr=None, upload="default", *, first_seen_at=NOW, now=NOW, **changes):
    ocr = ocr or Ocr()
    return submit_candidate(
        Submission.model_validate(job_application(**changes)), pdf() if upload == "default" else upload,
        repository=world.repository, users=world.users, database=world.database,
        first_seen_at=first_seen_at, now=now, parser=ocr,
    )


# ---- a new applicant ------------------------------------------------------ #
def test_a_readable_resume_creates_an_assigned_candidate(world):
    answer = submit(world, Ocr(born="14/03/1990"))
    [candidate] = world.candidates()
    assert (answer["status"], answer["kind"], answer["reference"]) == ("created", "candidate", candidate.candidate_code)
    assert candidate.source == "website"
    assert candidate.status == "ingested"
    assert candidate.resume.sha256 == file_hash() and candidate.cv_required
    assert world.files.saved[candidate.resume.storage_key]
    assert candidate.assigned_staff_id in {"anitha", "divya"}
    assert world.alerts(candidate.assigned_staff_id) == [("candidate_assigned", "Ravi Kumar was allocated to you.")]
    assert world.whatsapp == [(candidate.id, candidate.assigned_staff_id)]


def test_typed_details_win_and_the_resumes_are_kept(world):
    submit(world)
    [candidate] = world.candidates()
    assert (candidate.profile.full_name, candidate.profile.email, candidate.profile.phone) == (
        "Ravi Kumar", "ravi@example.com", "+91 98765 43210")
    assert candidate.profile.skills == ["Welding"]
    assert {c.key: c.sources for c in candidate.contacts} == {
        "9876543210": ["website"], "9123456789": ["whatsapp"], "9000011111": ["resume"]}
    [application] = candidate.website_applications
    assert application.resume_email == "old@example.com"
    assert (application.job_id, application.job_title, application.job_country) == ("ORD-1", "Welder", "Qatar")
    assert application.resume_outcome == "read"


def test_the_same_number_for_phone_and_whatsapp_is_one_contact(world):
    submit(world, Ocr(phone=None), whatsapp="98765 43210")
    [candidate] = world.candidates()
    assert [(c.key, c.sources) for c in candidate.contacts] == [("9876543210", ["website", "whatsapp"])]


def test_an_unknown_name_comes_from_the_resume(world):
    submit(world, form="jobseeker", name=None)
    assert world.candidates()[0].profile.full_name == "RAVI K"


def test_the_date_of_birth_stays_off_the_profile(world):
    submit(world, Ocr(born="14/03/1990"))
    [candidate] = world.candidates()
    assert candidate.website_applications[0].date_of_birth == "1990-03-14"
    assert getattr(candidate.profile, "date_of_birth", None) is None
    assert "1990" not in str(candidate.profile.additional_info)


def test_a_foreign_national_is_refused_and_admins_are_told(world):
    answer = submit(world, Ocr(error=ForeignNationalityError("nationality: Nepal")))
    assert (answer["status"], answer["code"]) == ("refused", "foreign_nationality")
    assert world.candidates() == [] and world.files.saved == {}
    [(kind, message)] = world.alerts("boss")
    assert kind == "candidate_rejected" and "Nepal" in message


@pytest.mark.parametrize("ocr, code", [
    (Ocr(is_resume=False), "not_a_resume"),
    (Ocr(confidence=0.01), "unclear"),
    (Ocr(full_name=None), "no_name"),
    (Ocr(email=None, phone=None), "no_contact"),
])
def test_an_unusable_file_still_creates_the_candidate_for_review(world, ocr, code):
    assert submit(world, ocr)["status"] == "created"
    [candidate] = world.candidates()
    assert (candidate.status, candidate.profile.confidence) == ("needs_review", 0.0)
    assert (candidate.profile.full_name, candidate.profile.email) == ("Ravi Kumar", "ravi@example.com")
    assert candidate.resume is None
    [attachment] = candidate.attachments
    assert (attachment.kind, attachment.sha256) == ("website_resume", file_hash())
    assert candidate.website_applications[0].resume_outcome == code
    assert candidate.assigned_staff_id


def test_a_file_the_crm_cannot_store_does_not_lose_the_applicant(world):
    submit(world, upload=pdf(b"PK\x03\x04", "cv.zip", "application/zip"))
    [candidate] = world.candidates()
    assert candidate.status == "needs_review" and candidate.attachments == []


def test_while_ocr_is_down_nothing_is_created(world):
    with pytest.raises(TryLater) as waiting:
        submit(world, Ocr(error=OCR_DOWN), now=NOW + timedelta(hours=5, minutes=59))
    assert waiting.value.code == "ocr_unavailable"
    assert world.candidates() == [] and world.files.saved == {}


def test_after_six_hours_without_ocr_the_candidate_is_created_anyway(world):
    submit(world, Ocr(error=OCR_DOWN), now=NOW + timedelta(hours=6))
    [candidate] = world.candidates()
    assert (candidate.status, candidate.profile.confidence) == ("needs_review", 0.0)
    assert candidate.resume.sha256 == file_hash()
    assert candidate.resume.ocr_used is False


@pytest.mark.parametrize("missing, outcome", [(False, "none"), (True, "missing")])
def test_no_resume_creates_a_candidate_for_review(world, missing, outcome):
    submit(world, upload=None, file_missing=missing, details={
        "experience_years": "6", "current_employer": "Acme", "linkedin": "linkedin.com/in/ravi",
        "education": [{"degree": "ITI", "institution": "Govt ITI", "year": "2012"}],
        "experience": [{"title": "Welder", "company": "Acme", "years": "2014-2020"}],
    })
    [candidate] = world.candidates()
    profile = candidate.profile
    assert (candidate.status, profile.confidence) == ("needs_review", 0.0)
    assert (profile.city, profile.country, profile.job_title) == ("Chennai", "India", "Welder")
    assert (profile.total_experience_years, profile.current_company) == (6.0, "Acme")
    assert (profile.education[0].degree, profile.work_experience[0].designation) == ("ITI", "Welder")
    assert candidate.website_applications[0].resume_outcome == outcome


# ---- where the job is ----------------------------------------------------- #
def test_the_job_orders_country_is_the_destination(world):
    world.account("sreya", email=SINGAPORE_DESK_EMAIL)
    world.database["job_orders"].insert_one({"id": "ORD-1", "destinationCountry": "Singapore"})
    submit(world, Ocr(destination_country="Kuwait"))
    [candidate] = world.candidates()
    assert candidate.profile.destination_country == "Singapore"
    assert candidate.assigned_staff_id == "sreya"


def test_otherwise_the_country_the_website_sent(world):
    submit(world, Ocr(destination_country="Kuwait"))
    assert world.candidates()[0].profile.destination_country == "Qatar"


def test_an_unknown_destination_is_left_blank(world):
    submit(world, Ocr(destination_country="Kuwait", destination_countries=["Kuwait"]),
           job={"title": "Welder"}, country="Malaysia")
    [candidate] = world.candidates()
    assert candidate.profile.destination_country is None
    assert candidate.profile.destination_countries == []


# ---- somebody already on file --------------------------------------------- #
def test_identity_pages_are_looked_for_without_naming_the_applicant(world, monkeypatch):
    """That step logs the file name, and people name files after themselves."""
    looked_in = []
    monkeypatch.setattr("app.website.candidates.route_embedded_identity_documents",
                        lambda upload, **details: looked_in.append((upload, details["candidate_id"])))
    submit(world, upload=pdf(filename="Ravi Kumar 9876543210.pdf"))
    [candidate] = world.candidates()
    assert looked_in == [(pdf(filename="resume.pdf"), candidate.id)]
    assert candidate.resume.original_filename == "Ravi_Kumar_9876543210.pdf"


def test_an_edit_made_while_the_resume_was_read_is_kept(world):
    """OCR takes minutes, and a recruiter may be on the same candidate."""
    known = world.known(name=None, phone=None, resume=False)  # found by email, before the resume is read

    class RecruiterEditsMeanwhile(Ocr):
        def parse_file(self, data, filename):
            now_known = world.repository.get(known.id).profile
            now_known.full_name, now_known.current_company = "Ravi Kumar S", "Gulf Steel"
            world.repository.update_profile(known.id, now_known)
            return super().parse_file(data, filename)

    submit(world, RecruiterEditsMeanwhile(born="14/03/1990"))
    [candidate] = world.candidates()
    assert (candidate.profile.full_name, candidate.profile.current_company) == ("Ravi Kumar S", "Gulf Steel")
    assert candidate.profile.phone == "+91 98765 43210"
    assert candidate.resume


def test_an_existing_candidate_keeps_owner_and_resume(world):
    world.known()
    ocr = Ocr()
    answer = submit(world, ocr)
    [candidate] = world.candidates()
    assert (answer["status"], answer["reference"]) == ("updated", candidate.candidate_code)
    assert ocr.calls == 0
    assert candidate.resume.sha256 == "hash-old"
    assert [a.kind for a in candidate.attachments] == ["website_resume"]
    assert candidate.website_applications[0].job_title == "Welder"
    assert candidate.source == "upload"
    assert candidate.assigned_staff_id == "anitha"
    assert world.alerts("anitha") == [("candidate_reapplied", "Ravi Kumar applied again for Welder, Qatar")]
    assert world.whatsapp == []


def test_the_same_file_again_is_not_attached_twice(world):
    submit(world, application_id="app-1")
    submit(world, application_id="app-2")
    [candidate] = world.candidates()
    assert candidate.attachments == []
    assert len(candidate.website_applications) == 2


def test_an_existing_candidate_without_a_resume_gets_one(world):
    world.known(resume=False, profile={"skills": [], "current_company": "Acme", "city": "Madurai"})
    submit(world, Ocr(current_company="Other Ltd", city="Chennai", total_experience_years=6.0))
    [candidate] = world.candidates()
    assert candidate.resume.sha256 == file_hash()
    assert candidate.resume_hash == file_hash()
    assert candidate.profile.skills == ["Welding"]
    assert candidate.profile.total_experience_years == 6.0
    assert (candidate.profile.current_company, candidate.profile.city) == ("Acme", "Madurai")


def test_a_resume_arriving_later_ends_the_review(world):
    submit(world, upload=None, application_id="app-1")
    submit(world, application_id="app-2")
    [candidate] = world.candidates()
    assert (candidate.status, candidate.profile.confidence) == ("ingested", 0.9)


def test_the_nationality_rule_applies_to_an_existing_candidates_first_resume(world):
    world.known(resume=False)
    answer = submit(world, Ocr(error=ForeignNationalityError("nationality: Nepal")))
    assert answer["status"] == "refused"
    assert world.repository.get("old").resume is None


@pytest.mark.parametrize("owner", [None, "gone", "left"])
def test_a_candidate_without_a_working_owner_is_assigned_again(world, owner):
    world.account("left", active=False)
    world.known(owner=owner, evaluation_status="shortlisted")
    submit(world)
    [candidate] = world.candidates()
    assert candidate.assigned_staff_id in {"anitha", "divya"}
    if owner:
        assert candidate.evaluation_status == "shortlisted"
    assert world.alerts(candidate.assigned_staff_id) == [
        ("candidate_reapplied", "Ravi Kumar applied again for Welder, Qatar. They are now yours.")]
    assert world.whatsapp == [("old", candidate.assigned_staff_id)]


def test_same_phone_and_name_with_a_new_email_is_the_same_person(world):
    world.known(email="first@example.com")
    submit(world)
    [candidate] = world.candidates()
    assert candidate.profile.email == "first@example.com"
    assert candidate.website_applications[0].email == "ravi@example.com"


@pytest.mark.parametrize("email", ["first@example.com", None])
def test_different_dates_of_birth_make_two_people(world, email):
    world.known(email=email, profile={"additional_info": {"personal_info": {"date_of_birth": "01/01/1970"}}})
    assert submit(world, Ocr(born="14/03/1990"))["status"] == "created"
    assert len(world.candidates()) == 2


def test_a_known_candidate_is_found_by_the_email_on_the_resume(world):
    world.known(email="old@example.com", phone="90909 09090")
    assert submit(world)["status"] == "updated"
    assert len(world.candidates()) == 1


def test_the_resumes_number_alone_does_not_merge_two_emails(world):
    world.known(name="Agent Office", email="agent@example.com", phone="90000 11111")
    assert submit(world, Ocr(email=None))["status"] == "created"
    assert len(world.candidates()) == 2


# ---- retries -------------------------------------------------------------- #
def test_replay_after_a_crash_returns_the_same_candidate(world):
    first = submit(world)
    world.database["candidates"].update_one({}, {"$set": {"assigned_staff_id": None}})
    ocr = Ocr()
    assert submit(world, ocr) == first
    [candidate] = world.candidates()
    assert ocr.calls == 0
    assert candidate.assigned_staff_id


def test_replaying_an_update_adds_nothing(world):
    world.known()
    first = submit(world)
    assert submit(world) == first
    [candidate] = world.candidates()
    assert len(candidate.website_applications) == 1 and len(candidate.attachments) == 1
    assert len(world.alerts("anitha")) == 1


def test_with_no_staff_the_candidate_is_still_created(world):
    world.database["users"].delete_many({"role": "staff"})
    assert submit(world)["status"] == "created"
    assert world.candidates()[0].assigned_staff_id is None


def test_a_failing_alert_does_not_fail_the_application(world, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("no alerts today")
    monkeypatch.setattr("app.website.candidates.notify_candidate_assigned", broken)
    assert submit(world)["status"] == "created"
