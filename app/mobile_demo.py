"""A reusable demo sign-in for the PlaceDesk Calls app, for Google Play's reviewers.

Google needs a sign-in that always works, and the app's own QR lasts two
minutes. With MOBILE_DEMO_CODE set, a QR holding that code signs any phone in
as a demo recruiter. Remove the setting and restart to switch it off: every
phone signed in with it is refused from then on.

The demo recruiter is not a CRM account. It exists only here, so the CRM can't
allocate a real candidate to it and nobody can sign in to the web CRM with it.
Its candidates are the made-up ones below. The calls its phone sends are
checked and thrown away, and its answers are kept only on that phone's demo
record, which MongoDB drops when it has gone unused for DEVICE_KEPT_FOR.

Only the endpoints that take `mobile_calls.phone_session` accept a demo phone.
Everything else takes `current_device`, which has never heard of its token.

The QR for the code: `python scripts/make_demo_qr.py`.
"""
from __future__ import annotations

import hmac
import secrets
from datetime import datetime, timedelta
from typing import Optional

from fastapi import HTTPException
from pymongo import ASCENDING

from app import mobile_calls as mobile
from app.config import settings
from app.db.dedup import normalize_phone
from app.db.mongo import ensure_index
from app.db.users import STAFF_ROLE, User
from app.logging_config import get_logger

log = get_logger(__name__)

DEMO_DEVICES = "mobile_demo_devices"
#: A real device token is URL-safe base64, which has no colon, so the two can't be confused.
TOKEN_PREFIX = "demo:"
#: A shorter code could be guessed; it is ignored, as if none were set.
MIN_CODE_LENGTH = 24
DEVICE_KEPT_FOR = timedelta(days=60)

DEMO_USER = User(
    id="play-demo", email="demo@placedesk.in", name="Demo Recruiter", role=STAFF_ROLE, branch="Demo", keywords=[],
)


def _demo_devices():
    return mobile.get_db()[DEMO_DEVICES]


def _code() -> str:
    code = (settings.mobile_demo_code or "").strip()
    return code if len(code) >= MIN_CODE_LENGTH else ""


def is_demo_code(code: str) -> bool:
    expected = _code()
    return bool(expected) and hmac.compare_digest(code.encode("utf-8"), expected.encode("utf-8"))


def user_shape() -> dict:
    """The account as the app needs it. `demo` lets the app finish setup without a matching SIM."""
    return {**mobile._user_shape(DEMO_USER), "demo": True}


def sign_in(device_id: str) -> dict:
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    now = mobile._now()
    device_id = device_id.strip()
    _demo_devices().replace_one(
        {"_id": device_id},
        {"token_hash": mobile._token_hash(token), "created_at": now, "last_seen_at": now, "answers": {}},
        upsert=True,
    )
    log.info("Demo sign-in on device %s", device_id)
    return {"token": token, "device_id": device_id, "user": user_shape()}


def session(token: str) -> dict:
    """The demo phone holding `token`, or 401: unknown, signed out, or the demo is switched off."""
    now = mobile._now()
    device = _code() and _demo_devices().find_one_and_update(
        {"token_hash": mobile._token_hash(token)}, {"$set": {"last_seen_at": now}},
    )
    if not device:
        raise HTTPException(status_code=401, detail=mobile.DEVICE_NOT_SIGNED_IN)
    return {"device": {**device, "device_id": device["_id"], "device_name": ""}, "user": DEMO_USER, "demo": True}


def sign_out(ctx: dict) -> None:
    _demo_devices().delete_one({"_id": ctx["device"]["_id"]})


# --------------------------------------------------------------------------- #
#  The made-up desk
# --------------------------------------------------------------------------- #
def _candidate(number: int, name: str, job: str, country: str, hours_ago: float, now: datetime, **fields) -> dict:
    # The 90000 block is not issued, so a reviewer who taps Call rings nobody.
    phone = f"+9190000{70000 + number}"
    at = now - timedelta(hours=hours_ago)
    return {
        "_id": f"demo-{number}",
        "candidate_code": f"DEMO-{number:03d}",
        "profile": {"full_name": name, "phone": phone, "phone_e164": phone, "job_title": job, "destination_country": country},
        "phone_key": normalize_phone(phone),
        "evaluation_status": "pending",
        "assigned_staff_id": DEMO_USER.id,
        "assigned_staff_name": DEMO_USER.name,
        "assigned_at": at,
        "created_at": at,
        "updated_at": at,
        **fields,
    }


def candidates(ctx: dict) -> list[dict]:
    """The demo desk as candidate documents, with this phone's own answers applied."""
    now = mobile._now()
    rows = [
        _candidate(1, "Demo Priya", "Staff Nurse", "UAE", 3, now),
        _candidate(2, "Demo Arjun", "Electrician", "Qatar", 5, now),
        _candidate(3, "Demo Meena", "Accountant", "Oman", 26, now),
        _candidate(
            4, "Demo Suresh", "Welder", "Kuwait", 50, now,
            evaluation_status="callback", evaluated_at=now - timedelta(hours=3),
            callback_at=now - timedelta(minutes=10), evaluation_notes="Phone call: asked to be called back",
        ),
        _candidate(
            5, "Demo Fathima", "Teacher", "Bahrain", 75, now,
            evaluation_status="callback", evaluated_at=now - timedelta(hours=1),
            callback_at=now + timedelta(hours=4), evaluation_notes="Phone call: in a meeting",
        ),
        _candidate(
            6, "Demo Karthik", "Driver", "UAE", 100, now,
            evaluation_status="shortlisted", evaluated_at=now - timedelta(hours=20),
        ),
    ]
    answers = ctx["device"].get("answers") or {}
    return [{**row, **answers.get(row["_id"], {})} for row in rows]


def find(ctx: dict, candidate_id: Optional[str], phone_number: Optional[str]) -> Optional[dict]:
    key = normalize_phone(phone_number)
    for row in candidates(ctx):
        if row["_id"] == candidate_id if candidate_id else key and row["phone_key"] == key:
            return row
    if candidate_id:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return None


def answer(ctx: dict, candidate_id: str, fields: dict) -> None:
    """Keeps an answer for this phone only. `candidate_id` comes from `find`, never from the request."""
    _demo_devices().update_one({"_id": ctx["device"]["_id"]}, {"$set": {f"answers.{candidate_id}": fields}})


def ensure_demo_indexes() -> None:
    devices = _demo_devices()
    ensure_index(devices, [("token_hash", ASCENDING)], "mobile_demo_token", unique=True)
    ensure_index(
        devices, [("last_seen_at", ASCENDING)], "mobile_demo_ttl", expireAfterSeconds=int(DEVICE_KEPT_FOR.total_seconds()),
    )
