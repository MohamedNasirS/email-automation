"""Linking a phone to a CRM account with a QR code.

The web CRM shows a QR code to a signed-in user (`POST /api/mobile/pairing`).
The PlaceDesk Calls app scans it and trades it for a device token
(`POST /api/mobile/pairing/claim`), so nobody types a password on the phone.

The code in the QR is a one-time secret: valid for two minutes, usable once,
tied to the user who opened it, and stored only as a SHA-256 hash. Opening a
new QR retires the user's earlier unused ones, so only the code on screen
works. The token the phone gets is the same kind `POST /api/mobile/login`
issues, so the device is listed and revoked like any other.

The spec's second check, a missed call from the user's registered number to
prove the phone holds the work SIM, needs an inbound number from a telephony
provider and is not done here yet.
"""
from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from pymongo import ASCENDING, ReturnDocument

from app import mobile_calls as mobile
from app import mobile_demo
from app.api.routes import current_user
from app.db.mongo import ensure_index
from app.logging_config import get_logger

log = get_logger(__name__)

router = APIRouter(prefix="/api/mobile", tags=["mobile"])

PAIRINGS = "mobile_pairings"
PAIRING_TTL = timedelta(minutes=2)
#: What the QR holds before the code, so the app can tell a pairing QR from any other.
QR_PREFIX = "placedesk-pair:"

QR_EXPIRED = "This QR code has expired or was already used. Show a new one in the CRM."


def _pairings():
    # Through mobile_calls, so tests that point it at an in-memory database cover this too.
    return mobile.get_db()[PAIRINGS]


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _segno():
    """The QR library, imported here so the CRM still starts on a server without it."""
    try:
        import segno
    except ImportError:
        return None
    return segno


@router.post("/pairing")
def create_pairing(user: dict = Depends(current_user)) -> dict:
    """A fresh QR code that links a phone to the signed-in account."""
    segno = _segno()
    if segno is None:
        raise HTTPException(
            status_code=503,
            detail="QR codes need the segno package on the CRM server (pip install segno).",
        )
    now = mobile._now()
    _pairings().update_many(
        {"user_id": user["id"], "used_at": None, "expires_at": {"$gt": now}},
        {"$set": {"expires_at": now, "superseded": True}},
    )
    code = secrets.token_urlsafe(24)
    pairing_id = uuid.uuid4().hex
    expires_at = now + PAIRING_TTL
    _pairings().insert_one(
        {
            "_id": pairing_id,
            "code_hash": mobile._token_hash(code),
            "user_id": user["id"],
            "created_at": now,
            "expires_at": expires_at,
            "used_at": None,
        }
    )
    payload = QR_PREFIX + code
    return {
        "pairing_id": pairing_id,
        "qr_payload": payload,
        # An SVG data URI the CRM page shows as an <img>.
        "qr_svg": segno.make(payload, error="m").svg_data_uri(scale=6, border=2, dark="#0b1220", light="#ffffff"),
        "expires_at": expires_at.isoformat(),
        "ttl_seconds": int(PAIRING_TTL.total_seconds()),
    }


@router.get("/pairing/{pairing_id}")
def pairing_status(pairing_id: str, user: dict = Depends(current_user)) -> dict:
    """Whether the phone has scanned it yet, so the CRM page can say so."""
    doc = _pairings().find_one({"_id": pairing_id[:64], "user_id": user["id"]})
    if not doc:
        raise HTTPException(status_code=404, detail="Pairing not found")
    if doc.get("used_at"):
        return {"status": "linked", "device_name": doc.get("device_name") or "", "linked_at": mobile._iso(doc["used_at"])}
    if _aware(doc.get("expires_at")) <= mobile._now():
        return {"status": "expired"}
    return {"status": "pending", "expires_at": mobile._iso(doc.get("expires_at"))}


class PairingClaim(BaseModel):
    code: str = Field(min_length=1, max_length=256)
    device_id: str = Field(min_length=1, max_length=128)
    device_name: str = Field(default="", max_length=200)
    app_version: str = Field(default="", max_length=50)


@router.post("/pairing/claim")
def claim_pairing(payload: PairingClaim) -> dict:
    """Trade a scanned QR code for a device token. 410 if it is expired, used or unknown."""
    code = payload.code.strip()
    if code.startswith(QR_PREFIX):
        code = code[len(QR_PREFIX):]
    if mobile_demo.is_demo_code(code):
        return mobile_demo.sign_in(payload.device_id)
    now = mobile._now()
    # One atomic step, so two phones scanning the same QR can't both get in.
    doc = _pairings().find_one_and_update(
        {"code_hash": mobile._token_hash(code), "used_at": None, "expires_at": {"$gt": now}},
        {"$set": {"used_at": now, "device_id": payload.device_id.strip(), "device_name": payload.device_name.strip()}},
        return_document=ReturnDocument.AFTER,
    )
    if not doc:
        raise HTTPException(status_code=410, detail=QR_EXPIRED)
    user = mobile.users.get(doc["user_id"])
    if not user or not user.active or not user.crm_access:
        raise HTTPException(status_code=401, detail="This account can't use the CRM")
    log.info("Pairing %s claimed by device %s", doc["_id"], payload.device_id.strip())
    return mobile.issue_device_token(user, payload.device_id, payload.device_name, payload.app_version)


def ensure_pairing_indexes() -> None:
    pairings = mobile.get_db()[PAIRINGS]
    ensure_index(pairings, [("code_hash", ASCENDING)], "mobile_pairing_code", unique=True)
    ensure_index(pairings, [("user_id", ASCENDING), ("expires_at", ASCENDING)], "mobile_pairing_user")
    # Spent and expired codes are worthless after a day; Mongo drops them.
    ensure_index(pairings, [("expires_at", ASCENDING)], "mobile_pairing_ttl", expireAfterSeconds=24 * 3600)
