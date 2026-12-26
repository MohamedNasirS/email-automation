"""The website's submissions, exactly as its server builds them.

`fixtures/website_submissions.json` is a copy of the website repository's
`server/test/fixtures/crm-submissions.json`, where the same file is checked
against the code that builds them. Change both together.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.test_website_submissions import post, world  # noqa: F401  (the fixture)

CASES = {case["submission"]["application_id"]: case for case in json.loads(
    (Path(__file__).parent / "fixtures" / "website_submissions.json").read_text(encoding="utf-8"))}


def send(world, application_id):
    from tests.website_world import PDF

    case = CASES[application_id]
    answer = post(world, case["submission"], file=PDF if case["resumeFile"] else None)
    assert answer.status_code == 200, answer.text
    assert answer.json()["status"] == "created"
    return case["submission"], answer.json()


def test_every_case_is_covered_here():
    assert set(CASES) == {"web-job-1", "web-seeker-1", "web-seeker-2", "web-consult-1", "web-contact-1",
                          "web-contact-2", "web-employer-1"}


def test_a_job_application(world):
    sent, answer = send(world, "web-job-1")
    [candidate] = world.candidates()
    [application] = candidate.website_applications
    assert (answer["kind"], answer["reference"]) == ("candidate", candidate.candidate_code)
    assert candidate.source == "website"
    assert (candidate.profile.full_name, candidate.profile.email) == ("RAVI K", "old@example.com")
    for field in ("name", "email", "phone", "whatsapp", "city", "state", "country"):
        assert getattr(application, field) == sent.get(field)
    assert (application.form, application.job_id, application.job_title, application.job_country) == (
        "job", "ORD-173-8837", "Pipe Welder", "Qatar")
    assert application.submitted_at.isoformat() == "2026-12-26T08:59:00+00:00"
    assert application.resume_filename == "ravi-cv.pdf" and application.resume_outcome == "read"


def test_a_jobseeker_with_a_resume_is_named_by_the_resume(world):
    send(world, "web-seeker-1")
    [candidate] = world.candidates()
    assert candidate.profile.full_name == "RAVI K"
    assert candidate.website_applications[0].job_title == "Electrician"


@pytest.mark.parametrize("application_id", ["web-seeker-2", "web-consult-1", "web-contact-1"])
def test_a_question(world, application_id):
    sent, answer = send(world, application_id)
    [stored] = world.database["general_queries"].find()
    assert (answer["kind"], answer["reference"]) == ("query", stored["id"])
    for field in ("name", "email", "phone", "city", "form"):
        assert (stored.get(field) or None) == sent[field], field
    for field in ("type", "message", "looking_for"):
        assert (stored.get(field) or None) == sent["query"][field], field
    assert stored["assigned_staff_id"] == "anitha" and stored["status"] == "new"
    assert world.candidates() == []


def test_an_older_question_resolved_on_the_website(world):
    sent, _ = send(world, "web-contact-2")
    [stored] = world.database["general_queries"].find()
    assert (stored["name"], stored["message"]) == (sent["name"], sent["query"]["message"])
    assert (stored["status"], stored["assigned_staff_id"]) == ("closed", "anitha")
    assert stored["received_at"].isoformat() == "2026-03-18T08:59:00+00:00"


def test_an_employer_request(world):
    sent, answer = send(world, "web-employer-1")
    [stored] = world.database["b2b_enquiries"].find()
    assert (answer["kind"], answer["reference"]) == ("employer", stored["id"])
    assert (stored["contact_name"], stored["company_name"], stored["destination_country"], stored["job_title"],
            stored["needed_by"], stored["requirement"], stored["source"]) == (
        "Khalid A", "Gulf Steel", "Qatar", "20 welders, 5 fitters", "Within 1 month", "Refinery shutdown.", "website")
