"""Phone calls tracked by the Call CRM Android app.

A recruiter signs in on the app with their CRM email and password once. The
app gets a device token in return and, from then on, uploads every call the
phone makes or receives — number, direction, timing, the rep's outcome and,
when the phone captured one, the recording — to `POST /api/mobile/calls`.

Two kinds of caller, two kinds of credential
--------------------------------------------
* The app authenticates with `X-Api-Key: <device token>`. Tokens are issued by
  `POST /api/mobile/login`, stored only as a SHA-256 hash, and live until the
  device signs out or someone revokes it from the CRM. A session token would
  not do here: it expires in hours, and a phone uploading at 2 a.m. after a
  late call has nobody to sign in again.
* CRM staff read calls and recordings with their normal browser session
  (`current_user`), with the same visibility as payroll: an administrator sees
  everyone, a branch manager their branch, staff only themselves.

Uploads are idempotent on the app's `client_call_id`. The phone retries until
it hears back, so the same call can arrive twice; the second copy answers 409
with the stored `server_call_id`, which the app treats as success. The one
exception is a recording that reached the phone after the call was uploaded:
a repeat upload that carries audio for a call stored without any is attached
(200) instead of refused.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import uuid
from datetime import date, datetime, time, timedelta, timezone
from pathlib import PurePath
from typing import Literal, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from pymongo import ASCENDING, DESCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

from app import login_limit
from app.api.routes import current_user, users
from app.branches import can_see
from app.db.dedup import normalize_phone
from app.db.mongo import ensure_index, get_db
from app.db.users import ADMIN_ROLE, MANAGER_ROLES
from app.logging_config import get_logger
from app.storage.factory import get_storage_backend

log = get_logger(__name__)

router = APIRouter(prefix="/api/mobile", tags=["mobile"])

DEVICES = "mobile_devices"
CALLS = "mobile_calls"

#: Recordings above this are refused with 413. A 30-minute call is ~15 MB at
#: the app's 64 kbps; phone recorders that save at 128 kbps double that.
MAX_RECORDING_BYTES = 80 * 1024 * 1024

DISPOSITIONS = ["interested", "callback", "not_interested", "not_reachable", "wrong_number", "dnd"]

#: The business runs on Indian time; a timestamp the app sends without an
#: offset (older builds did) is read as local, and day filters use local days.
LOCAL_ZONE = ZoneInfo("Asia/Kolkata")

AUDIO_TYPES = {
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "mp3": "audio/mpeg",
    "amr": "audio/amr",
    "aac": "audio/aac",
    "wav": "audio/wav",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "3gp": "audio/3gpp",
}

DEVICE_NOT_SIGNED_IN = "Device not signed in"


def _devices():
    return get_db()[DEVICES]


def _calls():
    return get_db()[CALLS]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _iso(value) -> Optional[str]:
    if isinstance(value, datetime):
        return value.replace(tzinfo=value.tzinfo or timezone.utc).isoformat()
    return value


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.replace(tzinfo=LOCAL_ZONE)
    return value.astimezone(timezone.utc)


def _user_shape(user) -> dict:
    """The account as the app needs it — never the password hash or grants.

    `phone` is the mobile number on the account, so the app can pick the work
    SIM by itself when one of the phone's SIMs carries that number.
    """
    public = user.to_public()
    return {key: public.get(key) for key in ("id", "name", "email", "role", "branch", "staff_code", "phone")}


def _public_call(doc: dict) -> dict:
    row = dict(doc)
    row["id"] = row.pop("_id")
    recording = row.get("recording")
    row["has_recording"] = bool(recording)
    if recording:
        row["recording"] = {
            key: recording.get(key) for key in ("content_type", "size", "sha256", "format", "source")
        }
    for key in ("started_at", "ended_at", "follow_up_at", "created_at", "updated_at"):
        row[key] = _iso(row.get(key))
    return row


def _public_device(doc: dict) -> dict:
    row = {key: value for key, value in doc.items() if key != "token_hash"}
    row["id"] = row.pop("_id")
    for key in ("created_at", "last_seen_at", "revoked_at"):
        row[key] = _iso(row.get(key))
    return row


# --------------------------------------------------------------------------- #
#  Device sign-in
# --------------------------------------------------------------------------- #
class MobileLogin(BaseModel):
    email: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=1024)
    device_id: str = Field(min_length=1, max_length=128)
    device_name: str = Field(default="", max_length=200)
    app_version: str = Field(default="", max_length=50)


def current_device(x_api_key: str | None = Header(default=None)) -> dict:
    """Resolve `X-Api-Key` to a signed-in device and its account, or 401.

    The account is re-read on every call, so deactivating someone or taking
    away their CRM access stops their phone uploading at once — no need to
    hunt down and revoke each device separately.
    """
    token = (x_api_key or "").strip()
    if not token:
        raise HTTPException(status_code=401, detail=DEVICE_NOT_SIGNED_IN)
    digest = _token_hash(token)
    device = _devices().find_one({"token_hash": digest, "revoked": False})
    if not device or not hmac.compare_digest(str(device.get("token_hash", "")), digest):
        raise HTTPException(status_code=401, detail=DEVICE_NOT_SIGNED_IN)
    user = users.get(device["user_id"])
    if not user or not user.active or not user.crm_access:
        raise HTTPException(status_code=401, detail=DEVICE_NOT_SIGNED_IN)
    _devices().update_one({"_id": device["_id"]}, {"$set": {"last_seen_at": _now()}})
    return {"device": device, "user": user}


def phone_session(x_api_key: str | None = Header(default=None)) -> dict:
    """`current_device`, or a demo phone (`app.mobile_demo`): then the answer has `demo`.

    Only for an endpoint that answers a demo phone from made-up data.
    """
    from app import mobile_demo

    token = (x_api_key or "").strip()
    if token.startswith(mobile_demo.TOKEN_PREFIX):
        return mobile_demo.session(token)
    return current_device(x_api_key)


@router.post("/login")
def mobile_login(payload: MobileLogin) -> dict:
    """Exchange CRM credentials for a long-lived device token."""
    # Shares the web sign-in's lockout, so the phone is not a way around it.
    user = login_limit.authenticate(users, payload.email, payload.password)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid email or password")
    if not user.active:
        raise HTTPException(status_code=401, detail="This account is inactive")
    return issue_device_token(user, payload.device_id, payload.device_name, payload.app_version)


def issue_device_token(user, device_id: str, device_name: str, app_version: str) -> dict:
    """Sign a phone in as `user`: a new device token, and the reply the app expects.

    Shared by password sign-in and QR pairing (`app.mobile_pairing`), so both
    leave the same device record behind and an admin revokes either the same way.
    """
    token = secrets.token_urlsafe(32)
    now = _now()
    device_id = device_id.strip()
    # A phone handed to a colleague: the previous holder's token on this
    # device is gone with the app's storage, so close it rather than leave a
    # credential nobody holds still valid.
    _devices().update_many(
        {"device_id": device_id, "user_id": {"$ne": user.id}, "revoked": False},
        {"$set": {"revoked": True, "revoked_at": now, "revoked_reason": "signed in as another user"}},
    )
    _devices().find_one_and_update(
        {"user_id": user.id, "device_id": device_id},
        {
            "$set": {
                "user_name": user.name,
                "branch": user.branch or "",
                "device_name": device_name.strip(),
                "app_version": app_version.strip(),
                "token_hash": _token_hash(token),
                "revoked": False,
                "revoked_at": None,
                "last_seen_at": now,
            },
            "$setOnInsert": {"_id": uuid.uuid4().hex, "created_at": now},
        },
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    log.info("Mobile device %s signed in as %s", device_id, user.id)
    return {"token": token, "device_id": device_id, "user": _user_shape(user)}


@router.get("/me")
def mobile_me(ctx: dict = Depends(phone_session)) -> dict:
    from app import mobile_demo

    device = ctx["device"]
    return {
        "user": mobile_demo.user_shape() if ctx.get("demo") else _user_shape(ctx["user"]),
        "device": {"device_id": device.get("device_id"), "device_name": device.get("device_name", "")},
    }


@router.post("/logout")
def mobile_logout(ctx: dict = Depends(phone_session)) -> dict:
    if ctx.get("demo"):
        from app import mobile_demo

        mobile_demo.sign_out(ctx)
        return {"status": "signed_out"}
    _devices().update_one(
        {"_id": ctx["device"]["_id"]},
        {"$set": {"revoked": True, "revoked_at": _now(), "revoked_reason": "signed out"}},
    )
    return {"status": "signed_out"}


@router.get("/config")
def mobile_config(ctx: dict = Depends(current_device)) -> dict:
    return {"dispositions": DISPOSITIONS, "max_recording_mb": MAX_RECORDING_BYTES // (1024 * 1024)}


# --------------------------------------------------------------------------- #
#  Call upload
# --------------------------------------------------------------------------- #
class CallMetadata(BaseModel):
    model_config = ConfigDict(extra="ignore")

    client_call_id: str = Field(min_length=1, max_length=64)
    direction: Literal["incoming", "outgoing", "missed", "rejected", "unknown"] = "unknown"
    phone_number: str = Field(default="", max_length=64)
    contact_name: Optional[str] = Field(default=None, max_length=200)
    started_at: datetime
    ended_at: Optional[datetime] = None
    duration_sec: int = Field(default=0, ge=0, le=7 * 24 * 3600)
    sim_slot: Optional[int] = Field(default=None, ge=0, le=16)
    app_version: str = Field(default="", max_length=50)
    disposition: Optional[str] = Field(default=None, max_length=50)
    notes: Optional[str] = Field(default=None, max_length=4000)
    follow_up_at: Optional[datetime] = None
    has_recording: bool = False
    recording_format: Optional[str] = Field(default=None, max_length=10)
    recording_source: Optional[Literal["phone", "mic"]] = None
    recording_sha256: Optional[str] = None
    recording_bytes: Optional[int] = Field(default=None, ge=0)

    @field_validator("client_call_id")
    @classmethod
    def _strip_id(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("client_call_id must not be blank")
        return value

    @field_validator("phone_number")
    @classmethod
    def _strip_phone(cls, value: str) -> str:
        return (value or "").strip()

    @field_validator("recording_sha256")
    @classmethod
    def _hex_digest(cls, value: Optional[str]) -> Optional[str]:
        if value in (None, ""):
            return None
        value = value.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", value):
            raise ValueError("recording_sha256 must be 64 hex characters")
        return value


def _parse_metadata(raw: str) -> CallMetadata:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="metadata is not valid JSON")
    if not isinstance(data, dict):
        raise HTTPException(status_code=422, detail="metadata must be a JSON object")
    try:
        return CallMetadata.model_validate(data)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error.get('loc', ())) or 'metadata'}: {error.get('msg', 'invalid')}"
            for error in exc.errors()
        )
        raise HTTPException(status_code=422, detail=f"invalid metadata — {problems}")


def _audio_format(meta: CallMetadata, upload: UploadFile) -> str:
    candidate = (meta.recording_format or PurePath(upload.filename or "").suffix.lstrip(".")).lower()
    candidate = re.sub(r"[^a-z0-9]", "", candidate)[:8]
    return candidate or "bin"


def _read_recording(meta: CallMetadata, upload: UploadFile | None) -> Optional[dict]:
    """The recording's bytes and description, or None when nothing was sent."""
    if upload is None or not upload.filename:
        return None
    data = upload.file.read(MAX_RECORDING_BYTES + 1)
    if len(data) > MAX_RECORDING_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Recording must be {MAX_RECORDING_BYTES // (1024 * 1024)} MB or smaller.",
        )
    if not data:
        return None
    digest = hashlib.sha256(data).hexdigest()
    if meta.recording_sha256 and not hmac.compare_digest(digest, meta.recording_sha256):
        raise HTTPException(status_code=422, detail="recording checksum mismatch")
    fmt = _audio_format(meta, upload)
    content_type = AUDIO_TYPES.get(fmt)
    if not content_type:
        sent = (upload.content_type or "").lower()
        content_type = sent if sent.startswith("audio/") else "application/octet-stream"
    return {
        "data": data,
        "content_type": content_type,
        "size": len(data),
        "sha256": digest,
        "format": fmt,
        "source": meta.recording_source,
    }


def _store_recording(server_call_id: str, recording: dict) -> dict:
    key = f"mobile_calls/{server_call_id}/recording.{recording['format']}"
    get_storage_backend().save(key, recording["data"], recording["content_type"])
    return {
        "key": key,
        "content_type": recording["content_type"],
        "size": recording["size"],
        "sha256": recording["sha256"],
        "format": recording["format"],
        "source": recording["source"],
    }


def _answer_existing(existing: dict, user, recording: Optional[dict]) -> JSONResponse:
    """A repeat of a call already stored: attach late audio, else 409."""
    server_call_id = existing["_id"]
    if recording and not existing.get("recording") and existing.get("user_id") == user.id:
        stored = _store_recording(server_call_id, recording)
        result = _calls().update_one(
            {"_id": server_call_id, "recording": None},
            {"$set": {"recording": stored, "updated_at": _now()}},
        )
        if result.modified_count:
            log.info("Attached late recording to mobile call %s", server_call_id)
            return JSONResponse(
                status_code=200, content={"server_call_id": server_call_id, "status": "recording_attached"}
            )
    return JSONResponse(status_code=409, content={"server_call_id": server_call_id, "status": "duplicate"})


@router.post("/calls")
def upload_call(
    metadata: str = Form(...),
    recording: UploadFile | None = File(default=None),
    ctx: dict = Depends(phone_session),
) -> JSONResponse:
    """One call from the phone, with its recording when it has one."""
    meta = _parse_metadata(metadata)
    if ctx.get("demo"):
        # A reviewer's own calls: nothing of them is kept.
        return JSONResponse(status_code=201, content={"server_call_id": uuid.uuid4().hex, "status": "stored"})
    user = ctx["user"]
    device = ctx["device"]
    audio = _read_recording(meta, recording)

    existing = _calls().find_one({"client_call_id": meta.client_call_id})
    if existing:
        return _answer_existing(existing, user, audio)

    server_call_id = uuid.uuid4().hex
    stored = _store_recording(server_call_id, audio) if audio else None
    now = _now()
    doc = {
        "_id": server_call_id,
        "client_call_id": meta.client_call_id,
        "user_id": user.id,
        "user_name": user.name,
        "branch": user.branch or "",
        "device_id": device.get("device_id"),
        "direction": meta.direction,
        "phone_number": meta.phone_number,
        "phone_normalized": normalize_phone(meta.phone_number),
        "contact_name": (meta.contact_name or "").strip() or None,
        "started_at": _as_utc(meta.started_at),
        "ended_at": _as_utc(meta.ended_at),
        "follow_up_at": _as_utc(meta.follow_up_at),
        "duration_sec": meta.duration_sec,
        "sim_slot": meta.sim_slot,
        "disposition": meta.disposition,
        "notes": meta.notes,
        "app_version": meta.app_version,
        "recording": stored,
        "created_at": now,
        "updated_at": now,
    }
    try:
        _calls().insert_one(doc)
    except DuplicateKeyError:
        # The same call raced in on another connection. Ours is the copy to
        # drop, audio included, and the answer is the one the winner gets.
        if stored:
            try:
                get_storage_backend().delete(stored["key"])
            except Exception as exc:  # An orphaned file is not worth failing the reply.
                log.warning("Could not remove duplicate recording %s: %s", stored["key"], exc)
        existing = _calls().find_one({"client_call_id": meta.client_call_id})
        if existing:
            return _answer_existing(existing, user, audio)
        raise
    log.info(
        "Mobile call %s stored for %s (%s, %ss, recording=%s)",
        server_call_id, user.id, meta.direction, meta.duration_sec, bool(stored),
    )
    return JSONResponse(status_code=201, content={"server_call_id": server_call_id, "status": "stored"})


class CallPatch(BaseModel):
    disposition: Optional[str] = Field(default=None, max_length=50)
    notes: Optional[str] = Field(default=None, max_length=4000)
    follow_up_at: Optional[datetime] = None


@router.patch("/calls/{client_call_id}")
def update_call(client_call_id: str, payload: CallPatch, ctx: dict = Depends(current_device)) -> dict:
    """The rep's outcome and notes, tagged after the call was uploaded."""
    updates: dict = {"updated_at": _now()}
    for field in payload.model_fields_set:
        value = getattr(payload, field)
        updates[field] = _as_utc(value) if field == "follow_up_at" else value
    result = _calls().update_one(
        {"client_call_id": client_call_id[:64], "user_id": ctx["user"].id}, {"$set": updates}
    )
    if not result.matched_count:
        raise HTTPException(status_code=404, detail="Call not found")
    return {"status": "updated"}


# --------------------------------------------------------------------------- #
#  CRM staff: reading calls and managing devices
# --------------------------------------------------------------------------- #
def _visible_user_ids(user: dict) -> Optional[set[str]]:
    """Whose calls this session may read; None means everyone (admin)."""
    if user.get("role") == ADMIN_ROLE:
        return None
    visible = {user["id"]}
    if user.get("role") in MANAGER_ROLES:
        manager = users.get(user["id"])
        visible.update(
            employee.id for employee in users.list_employees()
            if can_see(manager, employee, users)
        )
    return visible


def _may_view_call(user: dict, doc: dict) -> bool:
    visible = _visible_user_ids(user)
    return visible is None or doc.get("user_id") in visible


def _local_day_start(day: date) -> datetime:
    return datetime.combine(day, time.min, LOCAL_ZONE).astimezone(timezone.utc)


@router.get("/calls")
def list_calls(
    user_id: str | None = Query(default=None, max_length=64),
    direction: str | None = Query(default=None, pattern="^(incoming|outgoing|missed|rejected|unknown)$"),
    phone: str | None = Query(default=None, max_length=64),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=500),
    user: dict = Depends(current_user),
) -> dict:
    """Calls newest first: everyone's for admins, the branch's for managers, own for staff."""
    query: dict = {}
    visible = _visible_user_ids(user)
    if user_id:
        if visible is not None and user_id not in visible:
            return {"items": []}
        query["user_id"] = user_id
    elif visible is not None:
        query["user_id"] = {"$in": sorted(visible)}
    if direction:
        query["direction"] = direction
    if phone:
        normalized = normalize_phone(phone)
        if not normalized:
            return {"items": []}
        query["phone_normalized"] = normalized
    if date_from or date_to:
        window: dict = {}
        if date_from:
            window["$gte"] = _local_day_start(date_from)
        if date_to:
            window["$lt"] = _local_day_start(date_to + timedelta(days=1))
        query["started_at"] = window
    rows = _calls().find(query).sort("started_at", DESCENDING).limit(limit)
    return {"items": [_public_call(row) for row in rows]}


@router.get("/calls/{server_call_id}/recording")
def call_recording(server_call_id: str, user: dict = Depends(current_user)) -> Response:
    doc = _calls().find_one({"_id": server_call_id})
    if not doc or not doc.get("recording") or not _may_view_call(user, doc):
        raise HTTPException(status_code=404, detail="Recording not found")
    recording = doc["recording"]
    data = get_storage_backend().load(recording["key"])
    filename = f"call-{server_call_id}.{recording.get('format') or 'bin'}"
    return Response(
        content=data,
        media_type=recording.get("content_type") or "application/octet-stream",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )


@router.get("/devices")
def list_devices(user: dict = Depends(current_user)) -> dict:
    """Signed-in phones: every one for admins, otherwise the caller's own."""
    query = {} if user.get("role") == ADMIN_ROLE else {"user_id": user["id"]}
    rows = _devices().find(query, {"token_hash": 0}).sort("last_seen_at", DESCENDING).limit(500)
    return {"items": [_public_device(row) for row in rows]}


@router.delete("/devices/{device_doc_id}")
def revoke_device(device_doc_id: str, user: dict = Depends(current_user)) -> dict:
    """Sign a phone out remotely — a lost handset, or someone who has left."""
    doc = _devices().find_one({"_id": device_doc_id})
    if not doc or (user.get("role") != ADMIN_ROLE and doc.get("user_id") != user["id"]):
        raise HTTPException(status_code=404, detail="Device not found")
    _devices().update_one(
        {"_id": device_doc_id},
        {"$set": {"revoked": True, "revoked_at": _now(), "revoked_by": user["id"], "revoked_reason": "revoked"}},
    )
    return {"status": "revoked"}


def ensure_mobile_call_indexes() -> None:
    devices = get_db()[DEVICES]
    ensure_index(devices, [("token_hash", ASCENDING)], "mobile_device_token", unique=True)
    ensure_index(devices, [("user_id", ASCENDING), ("device_id", ASCENDING)], "mobile_device_user_device", unique=True)
    calls = get_db()[CALLS]
    ensure_index(calls, [("client_call_id", ASCENDING)], "mobile_call_client_id", unique=True)
    ensure_index(calls, [("user_id", ASCENDING), ("started_at", DESCENDING)], "mobile_call_user_started")
    ensure_index(calls, [("started_at", DESCENDING)], "mobile_call_started")
    ensure_index(calls, [("phone_normalized", ASCENDING)], "mobile_call_phone")
    from app.mobile_pairing import ensure_pairing_indexes

    ensure_pairing_indexes()
    from app.mobile_demo import ensure_demo_indexes

    ensure_demo_indexes()
