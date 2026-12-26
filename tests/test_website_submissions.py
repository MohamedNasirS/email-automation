"""POST /website/submissions: the only way in for the website."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta

import pytest
from app.api import routes  # noqa: F401  (opens a Mongo client; see test_general_queries)
from app.core.exceptions import AIParseError
from app.website import submissions
from app.website.payload import Submission
from tests.website_world import NOW, PDF, Ocr, World, file_hash, job_application, pdf

KEY = "website-key-1234567890"


@pytest.fixture
def world(monkeypatch):
    world = World(monkeypatch)
    world.account("anitha")
    world.account("boss", role="admin")
    world.ocr = Ocr()
    monkeypatch.setattr("app.config.settings.website_service_key", KEY)
    monkeypatch.setattr("app.config.settings.whatsapp_service_key", "bot-key-1234567890")
    monkeypatch.setattr("app.website.resume.ResumeParser", lambda: world.ocr)
    world.api = world.client("boss")
    monkeypatch.setattr("app.website.api.repo", lambda: world.repository)
    return world


def post(world, payload=None, *, file=PDF, key=KEY, raw=None, **changes):
    payload = payload or job_application(**changes)
    files = {"payload": (None, raw if raw is not None else json.dumps(payload))}
    if file is not None:
        files["file"] = ("ravi-cv.pdf", file, "application/pdf")
    return world.api.post("/website/submissions", files=files, headers={"X-Website-Key": key} if key else {})


def query(application_id="q-1", **changes):
    return {"application_id": application_id, "kind": "query", "form": "contact", "name": "Priya S",
            "email": "priya@example.com", "phone": "+91 90000 22222", "city": "Chennai",
            "query": {"type": "visa", "message": "How long does a Dubai visa take?"}, **changes}


def employer(application_id="e-1", **changes):
    return {"application_id": application_id, "kind": "employer", "form": "employer", "name": "Khalid A",
            "email": "khalid@gulf.example", "employer": {
                "company": "Gulf Steel", "hiring_country": "Qatar", "roles_needed": "Welders, fitters",
                "hiring_timeframe": "Within 1 month", "message": "Refinery shutdown."}, **changes}


def count(world, name):
    return world.database[name].count_documents({})


# ---- the key --------------------------------------------------------------- #
@pytest.mark.parametrize("key", [None, "", "wrong", "bot-key-1234567890"])
def test_only_the_websites_key_opens_it(world, key):
    assert post(world, key=key).status_code == 401
    assert count(world, "candidates") == count(world, "website_submissions") == 0


@pytest.mark.parametrize("key", [None, "", KEY])
def test_with_no_key_configured_it_refuses_everything(world, monkeypatch, key):
    monkeypatch.setattr("app.config.settings.website_service_key", "")
    assert post(world, key=key).status_code == 401


def test_the_websites_key_opens_nothing_else(world):
    answer = world.api.post("/b2b-enquiries", json={"idempotency_key": "x", "contact_name": "y"},
                            headers={"X-Service-Key": KEY, "X-Website-Key": KEY})
    assert answer.status_code == 401


def test_a_bad_key_is_refused_before_the_body_is_read(world):
    sent = []

    async def body_must_not_be_read():
        raise AssertionError("the body was read")

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "http_version": "1.1", "method": "POST", "path": "/website/submissions",
             "raw_path": b"/website/submissions", "query_string": b"", "scheme": "http",
             "server": ("test", 80), "client": ("test", 1), "root_path": "",
             "headers": [(b"content-type", b"multipart/form-data; boundary=x"), (b"x-website-key", b"wrong")]}
    asyncio.run(routes.app(scope, body_must_not_be_read, send))
    assert sent[0]["status"] == 401


# ---- the payload ------------------------------------------------------------ #
@pytest.mark.parametrize("raw", [
    "not json", "[]", '"text"', "", '{"kind": "candidate"}', '{"application_id": "a-1"}',
    '{"application_id": "a-1", "kind": "visa"}', '{"application_id": "", "kind": "query"}',
])
def test_a_malformed_request_is_422(world, raw):
    assert post(world, raw=raw).status_code == 422
    assert count(world, "website_submissions") == 0


def test_a_body_that_is_not_a_form_is_422(world):
    answer = world.api.post("/website/submissions", json=job_application(), headers={"X-Website-Key": KEY})
    assert answer.status_code == 422


def test_a_422_does_not_repeat_what_was_sent(world):
    answer = post(world, raw=json.dumps({"kind": "candidate", "email": "ravi@example.com"}))
    assert answer.status_code == 422 and "ravi@example.com" not in answer.text


# ---- each kind -------------------------------------------------------------- #
def test_an_application_becomes_a_candidate(world):
    body = post(world).json()
    [candidate] = world.candidates()
    assert body == {"status": "created", "kind": "candidate", "reference": candidate.candidate_code,
                    "code": None, "message": ""}
    assert candidate.resume.sha256 == file_hash() and candidate.assigned_staff_id == "anitha"
    assert candidate.resume.original_filename == "ravi-cv.pdf"


def test_a_question_becomes_a_general_query(world):
    body = post(world, query(), file=None).json()
    [stored] = world.database["general_queries"].find()
    assert body == {"status": "created", "kind": "query", "reference": stored["id"], "code": None, "message": ""}
    assert (stored["type"], stored["message"], stored["city"], stored["form"]) == (
        "visa", "How long does a Dubai visa take?", "Chennai", "contact")
    assert stored["idempotency_key"] == "website/q-1" and stored["assigned_staff_id"] == "anitha"


def test_an_older_question_already_answered_is_filed_closed(world):
    asked = {"type": "visa", "message": "How long?", "answered": True}
    post(world, query(submitted_at="2026-03-18T09:00:00Z", query=asked), file=None)
    [stored] = world.database["general_queries"].find()
    assert (stored["status"], stored["received_at"].date().isoformat()) == ("closed", "2026-03-18")


@pytest.mark.parametrize("answered", ["yes", 1, None, {}])
def test_only_a_plain_true_means_answered(world, answered):
    post(world, query(query={"message": "How long?", "answered": answered}), file=None)
    assert world.database["general_queries"].find_one()["status"] == "new"


def test_an_employer_request_becomes_a_b2b_enquiry(world):
    body = post(world, employer(), file=None).json()
    [stored] = world.database["b2b_enquiries"].find()
    assert (body["status"], body["kind"], body["reference"]) == ("created", "employer", stored["id"])
    assert (stored["contact_name"], stored["email"], stored["company_name"]) == (
        "Khalid A", "khalid@gulf.example", "Gulf Steel")
    assert (stored["destination_country"], stored["job_title"], stored["needed_by"], stored["requirement"]) == (
        "Qatar", "Welders, fitters", "Within 1 month", "Refinery shutdown.")
    assert stored["headcount"] is None and stored["source"] == "website"


def test_a_long_list_of_roles_is_kept_whole(world):
    roles = "Welder, " * 60
    post(world, employer(employer={"roles_needed": roles, "message": "Refinery shutdown."}), file=None)
    [stored] = world.database["b2b_enquiries"].find()
    assert len(stored["job_title"]) <= 200
    assert stored["requirement"] == f"Refinery shutdown.\n\nRoles needed: {roles.strip()}"


def test_a_refusal_is_an_answer(world, monkeypatch):
    from app.core.exceptions import ForeignNationalityError
    world.ocr.error = ForeignNationalityError("Nepal")
    body = post(world).json()
    assert (body["status"], body["code"], body["reference"]) == ("refused", "foreign_nationality", None)
    assert post(world).json() == body and world.ocr.calls == 1


# ---- repeats ------------------------------------------------------------------ #
@pytest.mark.parametrize("payload, collection", [
    (job_application(), "candidates"), (query(), "general_queries"), (employer(), "b2b_enquiries")])
def test_a_repeat_gets_the_same_answer_and_makes_nothing(world, payload, collection):
    first = post(world, payload).json()
    alerts = count(world, "notifications")
    assert post(world, payload).json() == first
    assert count(world, collection) == 1 and count(world, "notifications") == alerts


@pytest.mark.parametrize("payload, collection", [
    (job_application(), "candidates"), (query(), "general_queries"), (employer(), "b2b_enquiries")])
def test_a_crash_after_saving_is_finished_by_the_retry(world, payload, collection):
    first = post(world, payload).json()
    # As if the process died between storing the record and storing the answer.
    world.database["website_submissions"].update_one(
        {}, {"$set": {"result": None, "started_at": NOW - timedelta(days=1)}})
    assert post(world, payload).json() == first and count(world, collection) == 1


def receive(world, *, now=NOW, ocr=None, **changes):
    return submissions.receive(
        Submission.model_validate(job_application(**changes)), pdf(), repository=world.repository,
        users=world.users, database=world.database, now=now, parser=ocr or world.ocr)


def test_a_second_request_while_the_first_runs_is_told_to_wait(world):
    answers = []

    class Slow(Ocr):
        def parse_file(self, *args):
            answers.append(receive(world, now=NOW + timedelta(minutes=14)))
            return super().parse_file(*args)

    assert receive(world, ocr=Slow())["status"] == "created"
    assert answers == [{"status": "processing", "kind": "candidate", "reference": None, "code": None, "message": ""}]


def test_an_attempt_that_died_is_taken_over_after_15_minutes(world):
    world.database["website_submissions"].insert_one(
        {"_id": "app-1", "result": None, "first_seen_at": NOW, "started_at": NOW, "claim": "dead"})
    assert receive(world, now=NOW + timedelta(minutes=15))["status"] == "processing"
    assert receive(world, now=NOW + timedelta(minutes=15, seconds=1))["status"] == "created"


def test_an_attempt_that_was_taken_over_cannot_overwrite_the_answer(world):
    class Overtaken(Ocr):
        def parse_file(self, *args):
            receive(world, now=NOW + timedelta(minutes=20))
            return super().parse_file(*args)

    first = receive(world, ocr=Overtaken())
    assert len(world.candidates()) == 1
    assert receive(world, now=NOW + timedelta(minutes=21)) == {**first, "status": "created"}


# ---- when something is down -------------------------------------------------- #
def test_ocr_being_down_is_temporary_and_the_retry_does_the_work(world):
    world.ocr.error = AIParseError("down")
    body = receive(world)
    assert (body["status"], body["code"], body["reference"]) == ("error", "ocr_unavailable", None)
    [row] = world.database["website_submissions"].find()
    assert row["result"] is None and row["started_at"] is None
    world.ocr.error = None
    assert receive(world, now=NOW + timedelta(minutes=1))["status"] == "created"


def test_the_six_hours_count_from_the_first_arrival(world):
    world.ocr.error = AIParseError("down")
    for minutes in (0, 60, 359):
        assert receive(world, now=NOW + timedelta(minutes=minutes))["status"] == "error"
    assert receive(world, now=NOW + timedelta(hours=6))["status"] == "created"
    assert world.candidates()[0].status == "needs_review"


def test_an_unexpected_failure_is_a_5xx_and_can_be_retried_at_once(world, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("disk full for ravi@example.com")
    with monkeypatch.context() as patch:
        patch.setattr("app.website.submissions.submit_candidate", broken)
        answer = post(world)
    assert answer.status_code == 500 and "ravi@example.com" not in answer.text
    assert post(world).json()["status"] == "created"


# ---- odd input ----------------------------------------------------------------- #
def test_long_and_tamil_text_is_kept(world):
    tamil = "வணக்கம், எனக்கு வேலை வேண்டும். "
    assert post(world, query(query={"message": tamil * 30}), file=None).json()["status"] == "created"
    post(world, query("q-2", query={"message": "x" * 20_000}, name="n" * 5_000), file=None)
    first, second = world.database["general_queries"].find().sort("_id", 1)
    assert first["message"] == (tamil * 30).strip()
    assert len(second["message"]) == 10_000 and len(second["name"]) == 200


def test_unknown_fields_are_ignored(world):
    assert post(world, query(shoe_size=9, query={"message": "Hi", "mood": "happy"}), file=None).json()["status"] == "created"
    assert "shoe_size" not in world.database["general_queries"].find_one()


def test_a_file_over_10_mb_is_left_out(world):
    assert post(world, file=b"%PDF" + b"0" * (10 * 1024 * 1024)).json()["status"] == "created"
    [candidate] = world.candidates()
    assert candidate.resume is None and candidate.status == "needs_review" and world.ocr.calls == 0
    assert candidate.website_applications[0].resume_outcome == "missing"


def test_a_file_of_exactly_10_mb_is_read(world):
    post(world, file=b"%PDF" + b"0" * (10 * 1024 * 1024 - 4))
    assert world.candidates()[0].resume and world.ocr.calls == 1


def test_an_old_filename_with_a_path_is_only_a_name(world):
    files = {"payload": (None, json.dumps(job_application(resume_name="../../etc/ravi cv.pdf"))),
             "file": ("../../etc/passwd.pdf", PDF, "application/pdf")}
    world.api.post("/website/submissions", files=files, headers={"X-Website-Key": KEY})
    [key] = world.files.saved
    assert ".." not in key


def test_logs_hold_no_personal_details(world, caplog):
    caplog.set_level(logging.DEBUG)
    world.ocr.error = AIParseError("down")
    post(world)
    world.ocr.error = None
    post(world), post(world, query(), file=None), post(world, employer(), file=None)
    text = caplog.text.lower()
    for secret in ("ravi", "98765", "priya", "90000", "dubai", "khalid", "refinery", KEY):
        assert secret not in text, secret
