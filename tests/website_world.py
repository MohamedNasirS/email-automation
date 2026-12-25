"""An in-memory CRM for the website tests: real repositories over mongomock.

Only the edges are faked: OCR, file storage, live events and the WhatsApp bot.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import mongomock

from app.core.models import CandidateProfile, CandidateRecord, ExtractedDocument, StoredResume
from app.db.dedup import normalize_email, normalize_phone, sha256_hex
from app.db.repository import CandidateRepository
from app.db.users import UserRepository
from app.services.candidate_upload_intake import UploadedDocument

NOW = datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc)
PDF = b"%PDF-1.4 a resume"
SINGAPORE_DESK_EMAIL = "sreya.adira@gmail.com"


class Files:
    """Where resumes are stored."""

    name = "local"

    def __init__(self):
        self.saved: dict[str, bytes] = {}

    def save(self, key, data, content_type=None):
        self.saved[key] = data

    def delete(self, key):
        self.saved.pop(key, None)


class Ocr:
    """Stands in for `ResumeParser`; `calls` says whether OCR was used."""

    def __init__(self, *, error=None, born=None, **profile):
        self.error, self.calls = error, 0
        self.profile = {
            "is_resume": True, "confidence": 0.9, "full_name": "RAVI K", "email": "old@example.com",
            "phone": "+91 90000 11111", "skills": ["Welding"], **profile,
        }
        info = {"extraction_source": "veris_ocr_api"}
        if born:
            info["personal_info"] = {"date_of_birth": born}
        self.profile["additional_info"] = info

    def parse_file(self, _data, _filename):
        self.calls += 1
        if self.error:
            raise self.error
        return CandidateProfile(**self.profile), ExtractedDocument(text="cv", method="veris_resume_api", ocr_used=True)


class World:
    def __init__(self, monkeypatch):
        from app.config import settings
        from app.db import mongo

        self.database = mongomock.MongoClient(tz_aware=True)["website_world"]
        self.repository = CandidateRepository(self.database["candidates"])
        self.users = UserRepository(self.database["users"])
        self.files = Files()
        self.events: list[dict] = []
        self.whatsapp: list[tuple[str, str]] = []

        monkeypatch.setattr(settings, "veris_ocr_api_key", "key")
        monkeypatch.setattr(mongo, "get_db", lambda: self.database)
        for module in ("app.db.notifications", "app.db.users", "app.db.b2b_enquiries", "app.db.repository",
                       "app.db.general_queries"):
            monkeypatch.setattr(f"{module}.get_db", lambda: self.database)
        self._monkeypatch = monkeypatch
        monkeypatch.setattr("app.services.resume_store.get_storage_backend", lambda *_: self.files)
        monkeypatch.setattr("app.services.candidate_upload_intake.get_storage_backend", lambda *_: self.files)
        monkeypatch.setattr("app.api.websocket.publish_event", lambda event: self.events.append(event) or True)
        monkeypatch.setattr("app.notifications.relay_assignment",
                            lambda candidate, staff: self.whatsapp.append((candidate, staff)) or True)

    # ---- accounts --------------------------------------------------------- #
    def account(self, user_id, name=None, *, role="staff", active=True, crm_access=True, email=None, grants=()):
        self.database["users"].insert_one({
            "_id": user_id, "name": name or user_id.title(), "email": email or f"{user_id}@example.com",
            "role": role, "active": active, "crm_access": crm_access, "page_grants": list(grants),
            "created_at": NOW,
        })
        return self.users.get(user_id)

    def as_user(self, user_id):
        return self.users.get(user_id).to_public()

    def client(self, user_id):
        """The API as one signed-in account sees it. One client at a time."""
        from fastapi.testclient import TestClient

        from app.api import routes

        for module in ("app.api.routes", "app.general_queries", "app.website.api"):
            self._monkeypatch.setattr(f"{module}.users", self.users)
        self._monkeypatch.setitem(routes.app.dependency_overrides, routes.current_user, lambda: self.as_user(user_id))
        return TestClient(routes.app)

    # ---- what happened ---------------------------------------------------- #
    def candidates(self):
        return [CandidateRecord.from_mongo(doc) for doc in self.database["candidates"].find().sort("created_at", 1)]

    def alerts(self, user_id):
        return [(note["type"], note["message"]) for note in self.database["notifications"].find({"user_id": user_id})]

    def known(self, candidate_id="old", name="Ravi Kumar", email="ravi@example.com", phone="98765 43210",
              *, resume=True, owner="anitha", **extra):
        """A candidate already in the CRM, by email intake unless told otherwise."""
        stored = StoredResume(
            original_filename="old.pdf", mime_type="application/pdf", size=3, sha256=f"hash-{candidate_id}",
            storage_backend="local", storage_key=f"old/{candidate_id}.pdf",
        ) if resume else None
        profile = {"confidence": 0.9, "full_name": name, "email": email, "phone": phone, **extra.pop("profile", {})}
        self.repository.insert(CandidateRecord(**{
            "id": candidate_id, "source": "upload" if resume else "manual",
            "profile": CandidateProfile(**profile),
            "resume": stored, "resume_hash": stored.sha256 if stored else None,
            "email_key": normalize_email(email), "phone_key": normalize_phone(phone),
            "assigned_staff_id": owner, "assigned_staff_name": (owner or "").title() or None,
            "created_at": NOW - timedelta(days=30), **extra,
        }))
        return self.repository.get(candidate_id)


def pdf(data=PDF, filename="ravi-cv.pdf", mime_type="application/pdf"):
    return UploadedDocument(data=data, filename=filename, mime_type=mime_type)


def file_hash(data=PDF):
    return sha256_hex(data)


def job_application(application_id="app-1", **changes):
    return {
        "application_id": application_id, "kind": "candidate", "form": "job",
        "submitted_at": "2026-12-26T08:59:00Z",
        "name": "Ravi Kumar", "email": "ravi@example.com", "phone": "+91 98765 43210",
        "whatsapp": "+91 91234 56789", "city": "Chennai", "state": "Tamil Nadu", "country": "India",
        "job": {"id": "ORD-1", "title": "Welder", "country": "Qatar"},
        "resume_name": "ravi-cv.pdf", **changes,
    }
