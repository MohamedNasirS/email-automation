"""Mail from a suppressed sender stays in the inbox, and can be let back in."""
import mongomock
import pytest
from fastapi.testclient import TestClient

from app.api import routes
from app.core.models import Attachment, EmailMessage
from app.db import email_suppressions
from app.db.ledger import IngestLedger
from app.ingestion.pipeline import AttachmentResult, IngestionPipeline
from app.ingestion.runner import IngestionRunner
from tests.test_pipeline_redelivery import FakeRepo, FakeStorage


class Mailbox:
    """An inbox of one unread mail that records whatever is done to it."""

    def __init__(self, from_addr):
        self.from_addr, self.touched, self.opened = from_addr, [], 0

    def search_message_ids(self, query=None, max_results=None):
        return ["box:1"]

    def get_message(self, message_id):
        self.opened += 1
        return EmailMessage(
            message_id=message_id, thread_id="t", from_addr=self.from_addr, subject="My resume",
            attachments=[Attachment(filename="cv.pdf", mime_type="application/pdf", size=3,
                                    attachment_id="a", data=b"pdf")],
        )

    def mark_read(self, message_id):
        self.touched.append("read")

    def apply_label(self, message_id, label, **_):
        self.touched.append(label)


@pytest.fixture
def poll(monkeypatch):
    ledger_rows = mongomock.MongoClient(tz_aware=True)["t"]["ledger"]
    monkeypatch.setattr(email_suppressions, "get_ledger_collection", lambda: ledger_rows)
    pipeline = IngestionPipeline(FakeRepo(), FakeStorage(), object(), IngestLedger(ledger_rows))
    pipeline.repo.unassigned_count = lambda: 0
    # A picture that is no resume: read, refused, and so moved out of the inbox.
    monkeypatch.setattr(pipeline, "_process_attachment",
                        lambda email, att, gmail: AttachmentResult(att.filename, "not_resume"))
    monkeypatch.setattr("app.ingestion.pipeline.notify_candidate_rejected", lambda **_: None)
    return lambda box: IngestionRunner(clients=[box], pipeline=pipeline).run_once(query="")


def test_other_mail_is_still_moved(poll):
    box = Mailbox("someone@vendor.com")
    poll(box)
    assert box.touched == ["read", "Resumes/Processed"]


@pytest.mark.parametrize("entry", ["Accounts@Vendor.com", "@vendor.com", "vendor.com"])
def test_a_suppressed_sender_is_left_alone_and_not_opened_again(poll, entry):
    email_suppressions.add_sender(entry)
    box = Mailbox("accounts@vendor.com")
    summary = poll(box)
    assert summary.skipped == 1 and "email suppression list" in summary.results[0].reason
    poll(box)
    assert box.touched == [] and box.opened == 1


def test_removing_a_sender_lets_the_waiting_mail_in(poll):
    entry = email_suppressions.add_sender("@vendor.com")
    box = Mailbox("accounts@vendor.com")
    poll(box)
    assert email_suppressions.delete_sender(entry["id"]) is True
    poll(box)
    assert box.touched == ["read", "Resumes/Processed"]
    assert email_suppressions.delete_sender(entry["id"]) is False


def test_mail_is_not_moved_when_the_list_cannot_be_read(poll, monkeypatch):
    def down():
        raise RuntimeError("database is down")
    monkeypatch.setattr(email_suppressions, "collection", down)
    box = Mailbox("accounts@vendor.com")
    assert poll(box).errors == 1
    assert box.touched == []


def test_who_an_entry_covers():
    email_suppressions.add_sender("one@gmail.com")
    email_suppressions.add_sender("@vendor.com")
    covered = email_suppressions.suppressed_by
    assert covered("One <ONE@gmail.com>") == "one@gmail.com"
    assert covered("anyone@vendor.com") == "@vendor.com"
    for other in ("two@gmail.com", "a@notvendor.com", "a@vendor.com.example.org", "", None):
        assert covered(other) is None


@pytest.mark.parametrize("text", ["", "vendor", "a b@vendor.com", "@", "a@b", "gmail.com", "@Gmail.com"])
def test_what_cannot_be_added(text):
    with pytest.raises(ValueError):
        email_suppressions.add_sender(text)
    assert email_suppressions.list_senders() == []


def test_the_api_needs_data_management(monkeypatch):
    routes.app.dependency_overrides.clear()
    client = TestClient(routes.app)
    assert client.get("/email-suppressions").status_code == 401
    user = {"id": "u", "email": "admin@example.com", "role": "staff", "pages": ["candidates"]}
    routes.app.dependency_overrides[routes.current_user] = lambda: user
    try:
        assert client.get("/email-suppressions").status_code == 404
        assert client.post("/email-suppressions", json={"sender": "a@vendor.com"}).status_code == 404
        user["pages"] = ["data-management"]
        monkeypatch.setattr(email_suppressions, "get_ledger_collection",
                            lambda: mongomock.MongoClient()["t"]["ledger"])
        added = client.post("/email-suppressions", json={"sender": "A@vendor.com", "label": "Vendor"})
        assert added.status_code == 201
        assert added.json()["item"]["sender"] == "a@vendor.com"
        assert added.json()["item"]["created_by"] == "admin@example.com"
        assert client.post("/email-suppressions", json={"sender": "a@vendor.com"}).status_code == 409
        assert "candidates too" in client.post("/email-suppressions", json={"sender": "gmail.com"}).json()["detail"]
        entry = client.get("/email-suppressions").json()["items"][0]["id"]
        assert client.delete(f"/email-suppressions/{entry}").status_code == 200
        assert client.delete(f"/email-suppressions/{entry}").status_code == 404
    finally:
        routes.app.dependency_overrides.clear()
