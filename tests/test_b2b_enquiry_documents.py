"""The files of a B2B enquiry: filed once, opened by the right people, removed with it.

The bytes here are made up. Nothing in this file is, or looks like, a real card.
"""
from __future__ import annotations

from unittest.mock import patch

import mongomock
import pytest
from fastapi.testclient import TestClient

# At module scope for the reason given in `tests/test_b2b_enquiries.py`.
from app.api.routes import app as fastapi_app
from app.api.routes import current_user
from app.storage.local import LocalStorageBackend

SERVICE = {"X-Service-Key": "test-service-key-12345"}
PDF = b"%PDF-1.4 a made-up certificate"
JPEG = b"\xff\xd8\xff a blank picture"


@pytest.fixture
def crm(tmp_path):
    db = mongomock.MongoClient(tz_aware=True)["b2b_documents_test"]
    storage = LocalStorageBackend(tmp_path)
    session = {"id": "u1", "email": "u1@agency.test", "name": "U", "role": "admin", "pages": ["b2b-enquiries"]}
    with patch("app.config.settings.whatsapp_service_key", SERVICE["X-Service-Key"]), \
         patch("app.db.b2b_enquiries.get_db", return_value=db), \
         patch("app.db.mongo.get_db", return_value=db), \
         patch("app.services.enquiry_documents.get_storage_backend", return_value=storage), \
         patch("app.services.identity_files.get_storage_backend", return_value=storage), \
         patch("app.notifications.publish_work_changed") as changed:
        fastapi_app.dependency_overrides[current_user] = lambda: session
        client = TestClient(fastapi_app)
        client.db, client.session, client.changed = db, session, changed
        client.files = lambda: [p for p in tmp_path.rglob("*") if p.is_file()]
        yield client
        fastapi_app.dependency_overrides.clear()


def file_enquiry(crm) -> str:
    response = crm.post("/b2b-enquiries", headers=SERVICE, json={
        "idempotency_key": "whatsapp/b2b/919000000001", "contact_name": "Asha Verma",
        "phone": "+919000000001", "party_type": "unspecified",
    })
    assert response.status_code in (200, 201), response.text
    return response.json()["enquiry_id"]


def send(crm, enquiry_id, kind="company_certificate", data=PDF, mime="application/pdf", headers=SERVICE):
    return crm.post(f"/b2b-enquiries/{enquiry_id}/documents/{kind}", headers=headers,
                    files={"file": ("1234-enrolment.pdf", data, mime)})


def fetch(crm, enquiry_id, kind="company_certificate"):
    return crm.get(f"/b2b-enquiries/{enquiry_id}/documents/{kind}/file")


def test_both_files_can_be_opened_from_the_enquiry(crm):
    enquiry_id = file_enquiry(crm)
    assert send(crm, enquiry_id).status_code == 200
    assert send(crm, enquiry_id, "aadhaar_front", JPEG, "image/jpeg").status_code == 200

    listed = crm.get("/b2b-enquiries").json()["items"]
    assert len(listed) == 1
    assert listed[0]["party_type"] == "unspecified"
    assert set(listed[0]["documents"]) == {"company_certificate", "aadhaar_front"}

    certificate = fetch(crm, enquiry_id)
    assert (certificate.status_code, certificate.content) == (200, PDF)
    card = fetch(crm, enquiry_id, "aadhaar_front")
    assert (card.status_code, card.content) == (200, JPEG)
    assert card.headers["content-type"] == "image/jpeg"


def test_where_a_file_is_stored_and_what_it_was_called_never_leave(crm):
    enquiry_id = file_enquiry(crm)
    send(crm, enquiry_id)
    for response in (crm.get(f"/b2b-enquiries/{enquiry_id}"), crm.get("/b2b-enquiries"), fetch(crm, enquiry_id)):
        everything = response.text + str(response.headers)
        assert "storage_key" not in everything and "1234-enrolment" not in everything
    assert all("1234-enrolment" not in str(path) for path in crm.files())


def test_an_enquiry_without_files_says_so(crm):
    assert crm.get(f"/b2b-enquiries/{file_enquiry(crm)}").json()["documents"] == {}


def test_a_repeat_keeps_one_file_and_a_new_one_replaces_it(crm):
    enquiry_id = file_enquiry(crm)
    send(crm, enquiry_id)
    send(crm, enquiry_id)
    assert len(crm.files()) == 1
    send(crm, enquiry_id, data=PDF + b" again")
    assert len(crm.files()) == 1
    assert fetch(crm, enquiry_id).content == PDF + b" again"


def test_filing_the_enquiry_again_keeps_its_files(crm):
    enquiry_id = file_enquiry(crm)
    send(crm, enquiry_id)
    assert file_enquiry(crm) == enquiry_id
    assert fetch(crm, enquiry_id).status_code == 200
    assert crm.db["b2b_enquiries"].count_documents({}) == 1


def test_an_identity_card_opens_for_administrators_only(crm):
    enquiry_id = file_enquiry(crm)
    for kind in ("company_certificate", "aadhaar_front", "aadhaar_back", "id_proof"):
        send(crm, enquiry_id, kind)
    crm.session["role"] = "manager"
    assert fetch(crm, enquiry_id).status_code == 200
    for kind in ("aadhaar_front", "aadhaar_back", "id_proof"):
        assert fetch(crm, enquiry_id, kind).status_code == 403, kind


def test_someone_without_the_page_finds_nothing(crm):
    enquiry_id = file_enquiry(crm)
    send(crm, enquiry_id)
    crm.session.update(role="staff", pages=["candidates"])
    assert fetch(crm, enquiry_id).status_code == 404


def test_only_the_bot_can_send_a_file(crm):
    enquiry_id = file_enquiry(crm)
    assert send(crm, enquiry_id, headers={}).status_code == 401
    assert send(crm, enquiry_id, headers={"X-Service-Key": "wrong"}).status_code == 401
    fastapi_app.dependency_overrides.clear()
    assert crm.get(f"/b2b-enquiries/{enquiry_id}/documents/company_certificate/file",
                   headers=SERVICE).status_code == 401


@pytest.mark.parametrize("data,mime", [
    (b"", "application/pdf"),
    (b"<html>", "text/html"),
    (b"x" * (20 * 1024 * 1024 + 1), "application/pdf"),
], ids=["empty", "a web page", "too large"])
def test_a_file_that_cannot_be_a_document_is_refused(crm, data, mime):
    enquiry_id = file_enquiry(crm)
    assert send(crm, enquiry_id, data=data, mime=mime).status_code == 422
    assert crm.files() == []


def test_an_enquiry_that_is_gone_is_told_apart_from_an_unknown_kind(crm):
    gone = send(crm, "ENQ-NOPE")
    assert (gone.status_code, gone.json()["code"]) == (404, "enquiry_not_found")
    unknown = send(crm, file_enquiry(crm), "selfie")
    assert unknown.status_code == 404 and "code" not in unknown.json()


def test_deleting_the_enquiry_deletes_its_files(crm):
    enquiry_id = file_enquiry(crm)
    send(crm, enquiry_id)
    send(crm, enquiry_id, "aadhaar_front", JPEG, "image/jpeg")
    assert len(crm.files()) == 2
    assert crm.delete(f"/b2b-enquiries/{enquiry_id}").status_code == 200
    assert crm.files() == []


def test_a_file_missing_from_storage_says_so(crm):
    enquiry_id = file_enquiry(crm)
    send(crm, enquiry_id)
    for path in crm.files():
        path.unlink()
    assert fetch(crm, enquiry_id).status_code == 404


def test_open_screens_are_told(crm):
    enquiry_id = file_enquiry(crm)
    send(crm, enquiry_id)
    assert [call.args[:2] for call in crm.changed.call_args_list] == [("b2b_enquiries_changed", enquiry_id)] * 2
