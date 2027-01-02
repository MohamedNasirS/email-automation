"""FastAPI application — REST seam for the future recruiter dashboard / frontend.

Deliberately minimal for now: health, candidate list/detail, resume download, and
a manual poll trigger. Search, filtering, ranking, JD-matching, scoring, and auth
all slot in here later without touching the ingestion pipeline.

Run:
    uvicorn app.api.routes:app --reload --port 8000
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from datetime import date as date_type
from typing import Any, Literal

from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    UploadFile,
)
from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.config import settings
from app.core.models import (
    ATTACHMENT_KINDS,
    SERVER_ATTACHMENT_KINDS,
    EVALUATION_STATUSES,
    OUTCOME_TO_EVALUATION_STATUS,
    OUTCOMES_RETURNING_TO_POOL,
    CandidateAttachment,
    CandidateProfile,
    CandidateRecord,
    JobSection,
    RegistrationState,
    utcnow,
)
from app.core.crm_ids import candidate_code
from app.core.security import create_token, read_token, verify_service_key
from app import login_limit
from app.whatsapp.groups import (
    GroupIntakeDisabled,
    GroupIntakeError,
    GroupMessage,
    GroupRegistry,
    route_group_message,
)
from app.assignment.balancer import (
    DESK_LABELS,
    allocate_unassigned,
    assign_candidate,
    desk_for_candidate,
    desk_for_staff,
    is_staff_eligible,
    pick_owner_for_destination,
    rebalance_all,
    redistribute_from_staff,
    rehome_orphans,
)
from app.db.directory_feed import DirectoryFeed
from app.db.mongo import ensure_indexes
from app.db.notifications import NotificationRepository
from app.db.repository import CandidateRepository, evaluation_log_entry
from app.db.dedup import normalize_email, normalize_phone
from app.policy.cv_policy import (
    JOB_CATEGORIES,
    is_cv_required,
    known_job_ids,
    policy_version,
)
from app.services.candidate_intake import IntakeError, intake_whatsapp_candidate
from app.services.whatsapp_reply_policy import reply_policy as whatsapp_reply_policy
from app.services.identity_intake import file_documents as file_identity_documents
from app.services.nationality_check import update_nationality_check
from app.services.resume_store import ResumeRejected, store_attachment, store_resume
from app.mapping_pipeline import (
    MappingError,
    build_entry as build_mapping_entry,
    build_view as build_mapping_view,
    check_answerable as check_mapping_answerable,
    closed_by_pipeline_release,
    row_job_order,
    skip_entry as mapping_skip_entry,
    updated_pipeline as updated_mapping_pipeline,
)
from app.db.users import (
    ACTION_PERMISSIONS,
    ADMIN_ROLE,
    EMPLOYEE_ROLES,
    ROLES,
    STAFF_ROLE,
    UserRepository,
    actions_for,
    ensure_demo_accounts,
    ensure_seed_user,
    ensure_rafi_manager,
    remove_legacy_demo_staff,
)
from app.branches import BRANCHES, add_branch, all_branches, remove_branch, with_branch
from app.notifications import notify_candidate_assigned
from app.staff_whatsapp import WhatsAppChatError, fetch_candidate_chat, relay_assignment
from app.storage.factory import get_storage_backend
from app.tasks import sla_checker
from app.api.websocket import router as websocket_router

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError, PyMongoError, ServerSelectionTimeoutError
from fastapi.requests import Request
from fastapi.responses import JSONResponse

from app.logging_config import get_logger

log = get_logger(__name__)

app = FastAPI(
    title="Resume Ingestion API",
    version="0.1.0",
    description="Structured candidate profiles ingested from resume emails.",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # Response headers are hidden from JavaScript unless they are named here,
    # and `Content-Disposition` is where the server puts the filename. Without
    # it every download is saved under the caller's fallback name — so a
    # passport cut out of a bundle arrives as "resume.pdf".
    expose_headers=["Content-Disposition"],
    # The CRM is served from another address than this API, so a browser asks
    # permission before each new URL it reads. That is a whole round trip per
    # request; two hours is the longest Chrome will remember the answer.
    max_age=7200,
)
# The candidate directory is the largest thing the CRM reads, and it is
# repetitive JSON: compressed, it crosses the network several times smaller.
# Small responses are left alone, where compressing costs more than it saves.
app.add_middleware(GZipMiddleware, minimum_size=1024)

app.include_router(websocket_router)


@app.exception_handler(ServerSelectionTimeoutError)
async def mongo_timeout_exception_handler(request: Request, exc: ServerSelectionTimeoutError):
    return JSONResponse(
        status_code=503,
        content={"detail": "Database connection timeout. Please verify internet connection or MongoDB Atlas IP whitelist."},
    )


@app.exception_handler(PyMongoError)
async def mongo_exception_handler(request: Request, exc: PyMongoError):
    return JSONResponse(
        status_code=500,
        content={"detail": f"Database operation failed: {exc}"},
    )


@app.on_event("startup")
def _require_auth_secret() -> None:
    """Refuse to serve while the session-signing secret is the built-in default.

    The default sits in app/config.py, so with it anyone who has read the code
    can sign a token the API accepts as any user, admin included. Failing here
    turns a forgotten AUTH_SECRET into a deploy that will not start rather than
    a silent hole. The test suite runs on the default by design.
    """
    if _under_test():
        return
    default = type(settings).model_fields["auth_secret"].default
    if not settings.auth_secret or settings.auth_secret == default:
        raise RuntimeError(
            "AUTH_SECRET is not set, or is still the built-in default. Set it to a long "
            "random value (python -c \"import secrets; print(secrets.token_urlsafe(48))\") "
            "and restart."
        )


@app.on_event("startup")
def _seed_admin() -> None:
    """Create the initial admin account once. Never resets an existing one."""
    try:
        ensure_seed_user(settings.admin_email, settings.admin_password)
    except Exception:  # noqa: BLE001
        pass

    try:
        if ensure_rafi_manager():
            log.info("Promoted branch managers (Rafi, Noorul)")
    except Exception:  # noqa: BLE001
        pass

    # Older releases recreated a "Staff Reviewer" demo account on every boot.
    # Remove that exact legacy account and place any unread work with the real
    # roster; reviewed work stays orphaned so its history is not destroyed.
    try:
        removed_staff_id = remove_legacy_demo_staff()
        if removed_staff_id:
            redistribute_from_staff(removed_staff_id, repo=repo(), users=users)
    except Exception:  # noqa: BLE001 — account cleanup must not stop the API
        pass

    # The account the login screen advertises. Separate from the operator's own
    # admin above, and create-only: changing a demo password must survive a
    # restart.
    if settings.demo_accounts_enabled:
        try:
            ensure_demo_accounts(
                settings.demo_admin_email,
                settings.demo_admin_password,
            )
        except Exception:  # noqa: BLE001
            pass


def _under_test() -> bool:
    """True inside pytest.

    The test suite builds a `TestClient`, which runs this startup — and a
    background poller started there would reach the real mailboxes and the real
    Veris account from a unit test. The check is explicit rather than clever
    because the consequence of getting it wrong is billed work.
    """
    import sys

    return "pytest" in sys.modules


@app.on_event("startup")
async def _startup() -> None:
    import asyncio
    import logging

    logger = logging.getLogger("uvicorn.error")

    # Run ensure_indexes() in a daemon thread so the port opens immediately.
    # The database is remote, and this costs ~10 round-trips — one per index
    # across several collections — which under --reload was enough to push
    # startup past 30 s, holding ERR_CONNECTION_REFUSED open the whole time.
    # A warning on failure is still emitted; startup itself never blocks.
    def _run_indexes() -> None:
        try:
            ensure_indexes()
        except Exception as exc:
            logger.warning("MongoDB index creation deferred: %s", exc)

    t = threading.Thread(target=_run_indexes, daemon=True, name="index-bootstrap")
    t.start()

    # Ingestion runs on worker threads and, when a worker is up, in a separate
    # process. Neither has an event loop of its own, so the loop that owns the
    # WebSockets has to be handed over here or nothing can ever be pushed to a
    # browser — which is why an ingested candidate used to need a page reload.
    from app.api import websocket as ws

    ws.set_publisher_loop(asyncio.get_running_loop())
    asyncio.create_task(ws.relay_redis_events())

    # The 24/7 mail poll. There is no Sync button, so this is the only thing
    # that reads the mailboxes; it runs here whether or not a worker is up, and
    # beat does not poll mail at all (see `app/ingestion/autopoll.py`).
    if settings.mail_autopoll_enabled and not _under_test():
        from app.ingestion import autopoll

        asyncio.create_task(autopoll.run_forever())

    # The WhatsApp inbox's catch-up loop: webhooks stored but not finished,
    # files not yet fetched. Only where the inbox can receive anything at all:
    # from Meta (the app secret), or from the bot's copy (the service key).
    if (settings.whatsapp_app_secret or settings.whatsapp_service_key) and not _under_test():
        from app.inbox import worker as inbox_worker

        asyncio.create_task(inbox_worker.run_forever())

    # The staff call report, sent once a day. Here for the same reason: a
    # deployment without a beat still sends it.
    if settings.call_report_enabled and not _under_test():
        from app import call_report

        asyncio.create_task(call_report.run_forever())

    try:
        from app.tasks.locks import INLINE_POLL_LOCK, get_redis
        client = get_redis()
        client.ping()
        client.delete(f"lock:{INLINE_POLL_LOCK}")
        # The URL carries the Redis password; log only where it points.
        import re
        logger.info("Redis connected successfully (%s)", re.sub(r"//[^@/]*@", "//***@", settings.redis_url))
    except Exception as err:
        logger.info("Redis status: local direct execution mode active (Redis lock fallback: %s)", err)


@app.on_event("shutdown")
def _logout_of_mailboxes() -> None:
    """End this process's mail sessions on the way out.

    The inline poll and the auto-reply sweep both run in here, so this process
    holds logged-in IMAP and SMTP connections of its own. A LOGOUT now keeps a
    restart from leaving them counted against the account until Zoho expires
    them — the same cleanup the Celery worker does for its children.
    """
    from app.email_client.factory import close_email_clients

    close_email_clients()


def repo() -> CandidateRepository:
    return CandidateRepository()


def _json_rows(payload: dict) -> Response:
    """A long list, serialised here rather than by FastAPI.

    Returned as a dict, a page of rows is walked field by field in Python on
    the event loop, holding up every other request while it runs. This writes
    the same JSON several times faster, on this request's own thread.
    """
    return Response(
        content=json.dumps(
            payload, default=jsonable_encoder, ensure_ascii=False,
            allow_nan=False, separators=(",", ":"),
        ),
        media_type="application/json",
    )


# On a stored candidate, but read by nothing in the directory. The first job is
# the exception: the list falls back to its designation, so that alone is kept.
_UNLISTED_FIELDS = (
    "resume_hash", "processed_at", "auto_reply_sent",
    "employers", "registeredAt", "firstContactAt",
)


def _directory_row(row: dict) -> dict:
    """A list row without the parts no list shows: about a third of the download."""
    row = {key: value for key, value in row.items() if key not in _UNLISTED_FIELDS}
    profile = row.get("profile")
    if isinstance(profile, dict):
        profile = {key: value for key, value in profile.items() if key != "phone_numbers"}
        jobs = profile.get("work_experience")
        if isinstance(jobs, list):
            profile["work_experience"] = [
                {"designation": job.get("designation")} for job in jobs[:1] if isinstance(job, dict)
            ]
        row["profile"] = profile
    return row


def _candidate_pool_query() -> dict:
    return {"placement_locked": {"$ne": True}}


def _candidate_pool_rows(limit: int, skip: int) -> list[dict]:
    # The matcher scores on skills, languages, the summary and the work history,
    # which an ordinary list row no longer carries.
    from app.db.repository import MATCH_PROJECTION

    return repo().list_summaries(
        limit=limit, skip=skip, staff_id=None,
        query=_candidate_pool_query(), projection=MATCH_PROJECTION,
    )


# A limit of 0 is Mongo's "no limit": both feeds compare the whole list.
_directory_feed = DirectoryFeed(
    lambda: [_directory_row(row) for row in repo().list_summaries(limit=0)]
)
_pool_feed = DirectoryFeed(lambda: _candidate_pool_rows(limit=0, skip=0))


def _overview_columns(rows: list[dict]) -> dict:
    """What the Overview counts, a column at a time, with no candidate's details.

    A few thousand rows of this is a few dozen kilobytes, where the list itself
    is over a megabyte: each column repeats a handful of values, so it is sent
    as those values once and a number per candidate.
    """
    def destination(row: dict) -> str | None:
        profile, job = row.get("profile"), row.get("job")
        country = job.get("country") if isinstance(job, dict) else None
        return (
            (profile.get("destination_country") if isinstance(profile, dict) else None)
            or (country.get("destination_country") if isinstance(country, dict) else None)
            or None
        )

    def created(row: dict) -> str | None:
        at = row.get("created_at")
        # To the second: the fraction is most of the bytes and none of the chart.
        return at.isoformat(timespec="seconds") if isinstance(at, datetime) else at

    readers = {
        "status": lambda row: row.get("status"),
        "source": lambda row: row.get("source"),
        "evaluation_status": lambda row: row.get("evaluation_status"),
        "evaluated": lambda row: bool(row.get("evaluated_at")),
        "recruitment_status": lambda row: row.get("recruitment_status"),
        "placement_locked": lambda row: bool(row.get("placement_locked")),
        "assigned": lambda row: bool(row.get("assigned_staff_id")),
        "assigned_staff_name": lambda row: row.get("assigned_staff_name"),
        "destination": destination,
    }
    columns = {}
    for name, read in readers.items():
        seen: dict = {}
        index = [seen.setdefault(read(row), len(seen)) for row in rows]
        columns[name] = {"values": list(seen), "index": index}
    return {"count": len(rows), "created_at": [created(row) for row in rows], "columns": columns}


def _changes_response(feed: DirectoryFeed, since: str) -> Response:
    changes = feed.changes(since)
    if changes is None:
        return _json_rows({"reset": True})
    return _json_rows({"reset": False, **changes._asdict()})


# --------------------------------------------------------------------------- #
#  Auth
# --------------------------------------------------------------------------- #
users = UserRepository()


class LoginRequest(BaseModel):
    email: str
    password: str


def current_user(
    authorization: str | None = Header(default=None),
    token: str | None = Query(default=None),
) -> dict:
    """Resolve `Authorization: Bearer <token>` or `?token=<token>` into a user, or 401."""
    raw_token = ""
    if authorization and authorization.lower().startswith("bearer "):
        raw_token = authorization[7:].strip()
    elif token:
        raw_token = token.strip()
    subject = read_token(raw_token, settings.auth_secret)
    if not subject:
        raise HTTPException(status_code=401, detail="Not authenticated")
    user = users.get(subject)
    if not user:
        raise HTTPException(status_code=401, detail="Account no longer exists")
    if not user.crm_access:
        raise HTTPException(status_code=401, detail="This account has no CRM access")
    # Also ends sessions already open when the account was deactivated.
    if not user.active:
        raise HTTPException(status_code=401, detail="This account has been deactivated")
    return user.to_public()


def require_admin(user: dict = Depends(current_user)) -> dict:
    if user.get("role") != ADMIN_ROLE:
        raise HTTPException(status_code=403, detail="Super Admin role required")
    return user


def _has_page(user: dict, *pages: str) -> bool:
    """Whether this session may reach at least one named application page."""
    if user.get("role") == ADMIN_ROLE:
        return True
    declared = user.get("pages")
    if declared is None:
        # Compatibility for service/tests and tokens created before `pages`
        # was embedded in the public user shape: derive the role defaults.
        from app.db.users import pages_for

        declared = pages_for(user.get("role", STAFF_ROLE), user.get("page_grants") or [])
    allowed = set(declared)
    # Sessions issued before My Candidates and Candidates became one page may
    # still carry the old id until their next refresh.
    if "my-queue" in allowed:
        allowed.add("candidates")
    return any(page in allowed for page in pages)


def require_page(*pages: str):
    """FastAPI dependency for a page-level permission.

    Missing access is deliberately a 404. A user who was not granted a section
    must not be able to distinguish its API from an endpoint that does not
    exist, which matches the navigation removing the section altogether.
    """
    def dependency(user: dict = Depends(current_user)) -> dict:
        if not _has_page(user, *pages):
            raise HTTPException(status_code=404, detail="Not found")
        return user

    return dependency


def _has_action(user: dict, *actions: str) -> bool:
    """Whether this account may perform at least one named high-impact action."""
    if user.get("role") == ADMIN_ROLE:
        return True
    declared = user.get("actions")
    if declared is None:
        declared = actions_for(user.get("role", STAFF_ROLE), user.get("action_grants") or [])
    allowed = set(declared)
    return any(action in allowed for action in actions)


def require_action(*actions: str):
    """Require an action grant without coupling it to navigation access."""
    def dependency(user: dict = Depends(current_user)) -> dict:
        if not _has_action(user, *actions):
            raise HTTPException(status_code=404, detail="Not found")
        return user

    return dependency


def _staff_scope(user: dict) -> str | None:
    """Return the staff_id when scoped to a staff member, or None for admin."""
    return user["id"] if user.get("role") == STAFF_ROLE else None


def _owned_or_404(candidate_id: str, user: dict):
    """Require allocation ownership for staff review and modification actions."""
    record = repo().get(candidate_id)
    if not record:
        raise HTTPException(status_code=404, detail="Candidate not found")
    if user.get("role") == STAFF_ROLE and record.assigned_staff_id != user["id"]:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return record


def _readable_or_404(candidate_id: str, user: dict, context: str | None = None):
    """Page grants permit profile reads regardless of allocation.

    The context is only a request to use that page's permission, never a grant
    in itself. Mutating routes continue to use `_owned_or_404`.
    """
    page = "job-orders" if context == "job-orders" else "candidates"
    if not _has_page(user, page):
        raise HTTPException(status_code=404, detail="Not found")
    record = repo().get(candidate_id)
    if not record:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return record


@app.post("/auth/login")
def login(payload: LoginRequest) -> dict:
    # 429 after repeated wrong passwords for this email; see app.login_limit.
    user = login_limit.authenticate(users, payload.email, payload.password)
    if not user:
        # One message for both cases, so the response cannot be used to work
        # out which email addresses have accounts.
        raise HTTPException(status_code=401, detail="Invalid email or password")

    token = create_token(
        subject=user.id,
        secret=settings.auth_secret,
        ttl_seconds=settings.auth_token_ttl_hours * 3600,
    )
    return {
        "token": token,
        "user": user.to_public(),
        "expires_in": settings.auth_token_ttl_hours * 3600,
    }


@app.get("/auth/demo-accounts")
def demo_accounts() -> dict:
    """The quick-fill button on the login screen.

    One way in, and it is the admin console — the staff account exists and signs
    in normally, it is just not published here. This endpoint is
    unauthenticated, so anything it lists is a credential handed to whoever
    loads the page; turning demo mode off has to silence it completely rather
    than merely hide the button.
    """
    if not settings.demo_accounts_enabled:
        return {"enabled": False, "accounts": []}

    return {
        "enabled": True,
        "accounts": [
            {
                "role": "admin",
                "label": "Super Admin",
                "description": "Full access: allocation, staff accounts and SLA.",
                "email": settings.admin_email,
                "password": settings.admin_password,
            },
        ],
    }


@app.get("/config")
def get_ui_config(_user: dict = Depends(current_user)) -> dict:
    """UI configuration (SLA threshold, auto-assign flag)."""
    return {
        "sla_threshold_hours": settings.sla_threshold_hours,
        "auto_assign_enabled": settings.auto_assign_enabled,
    }


@app.get("/auth/me")
def whoami(user: dict = Depends(current_user)) -> dict:
    """Used by the frontend on load to decide whether a stored token is valid."""
    return {"user": user}


class ProfilePhotoRequest(BaseModel):
    photo: str = Field(max_length=400_000)


@app.put("/auth/me/photo")
def save_profile_photo(payload: ProfilePhotoRequest, user: dict = Depends(current_user)) -> dict:
    """Share the signed-in user's cropped avatar with account lists."""
    import base64
    import binascii
    from io import BytesIO
    from PIL import Image, UnidentifiedImageError

    prefix = "data:image/jpeg;base64,"
    if not payload.photo.startswith(prefix):
        raise HTTPException(status_code=400, detail="A cropped JPEG photo is required")
    try:
        image = base64.b64decode(payload.photo[len(prefix):], validate=True)
    except binascii.Error as exc:
        raise HTTPException(status_code=400, detail="Invalid photo data") from exc
    if len(image) > 300_000:
        raise HTTPException(status_code=400, detail="Photo must be a JPEG smaller than 300 KB")
    try:
        with Image.open(BytesIO(image)) as opened:
            if opened.format != "JPEG" or opened.size != (256, 256):
                raise ValueError("Expected a 256 px JPEG thumbnail")
            opened.verify()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Photo must be a valid 256 px JPEG") from exc
    saved = users.set_profile_photo(user["id"], payload.photo)
    if not saved:
        raise HTTPException(status_code=404, detail="Account not found")
    return {"user": saved.to_public()}


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "candidates": repo().count()}


@app.get("/candidates")
def list_candidates(
    limit: int = Query(50, ge=1, le=1000),
    skip: int = Query(0, ge=0),
    view: str = Query(
        "list",
        pattern="^(list|minimal)$",
        description="'list' for the directory row; 'minimal' for id/name/email/"
                    "phone/status/confidence/created_at only.",
    ),
    with_total: bool = Query(
        True,
        description="False skips counting the collection. A client fetching "
                    "pages in parallel already has the total from its first page.",
    ),
    scope: Literal["mine", "all"] = Query(
        "mine", description="Owner's queue by default; 'all' browses every profile.",
    ),
    user: dict = Depends(require_page("candidates")),
) -> Response:
    """A page of candidates, projected in the database and scoped to the caller.

    Never the whole document. The OCR payload alone — stored twice per record,
    under `raw_ocr` and again under `profile.raw_ocr` — put megabytes into a
    200-row response that the frontend was re-fetching every five seconds. Full
    profiles come from `GET /candidates/{id}`, one candidate at a time, when
    something actually opens one.

    Staff can browse every profile with `scope=all`, while the default keeps
    their allocated review queue. Reading never changes a candidate's owner.

    The first page of the whole directory carries a `cursor` for
    `GET /candidates/changes`, taken before the page is read so that nothing
    written in between is missed.
    """
    repository = repo()
    staff_id = _staff_scope(user) if scope == "mine" else None
    cursor = _directory_feed.cursor() if scope == "all" and skip == 0 and view == "list" else None
    items = repository.list_summaries(
        limit=limit, skip=skip, minimal=view == "minimal", staff_id=staff_id
    )
    if view == "list":
        items = [_directory_row(row) for row in items]

    # A first page that came back short *is* the whole collection, so counting it
    # again is a second round trip to Atlas for an answer already in hand — and
    # against a remote cluster the round trip, not the work, is the response
    # time. Any other page still has to ask.
    if skip == 0 and len(items) < limit:
        total = len(items)
    elif with_total:
        total = repository.count(staff_id=staff_id)
    else:
        total = None

    return _json_rows({
        "total": total,
        "count": len(items),
        "items": items,
        "cursor": cursor,
    })


@app.get("/candidates/overview")
def candidate_overview(_user: dict = Depends(require_page("candidates"))) -> Response:
    """The figures behind the Overview, without waiting for the directory."""
    return _json_rows(_overview_columns(_directory_feed.rows()))


@app.get("/candidates/changes")
def list_candidate_changes(
    since: str = Query(max_length=64),
    _user: dict = Depends(require_page("candidates")),
) -> Response:
    """What moved in the whole directory after `since`: changed rows and removed ids.

    `reset: true` means the caller has to download the list again.
    """
    return _changes_response(_directory_feed, since)


@app.get("/candidates/{candidate_id}")
def get_candidate(
    candidate_id: str,
    user: dict = Depends(require_page("candidates", "job-orders")),
    context: Literal["job-orders"] | None = None,
) -> dict:
    """The whole record, OCR payload included. The only place that serves it."""
    record = _readable_or_404(candidate_id, user, context)
    return record.model_dump(mode="json")


@app.get("/candidates/{candidate_id}/whatsapp-chat")
def get_candidate_whatsapp_chat(
    candidate_id: str,
    user: dict = Depends(require_page("candidates", "job-orders")),
    context: Literal["job-orders"] | None = None,
) -> dict:
    """Proxy the candidate's protected bot transcript into the CRM."""
    record = _readable_or_404(candidate_id, user, context)
    key_parts = str(record.idempotency_key or "").split("/")
    wa_id = key_parts[2] if len(key_parts) >= 3 and key_parts[0] == "whatsapp" else ""
    if not wa_id and record.source == "whatsapp":
        wa_id = str(record.profile.phone_e164 or record.profile.phone or "")
    wa_id = "".join(character for character in wa_id if character.isdigit())
    if not wa_id:
        return {"available": False, "reason": "not_whatsapp", "sessions": []}

    try:
        chat = fetch_candidate_chat(wa_id)
    except WhatsAppChatError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if not chat:
        return {"available": False, "reason": "not_found", "sessions": []}
    return {"available": True, **chat}


def _attachment_response(data: bytes, mime_type: str | None, filename: str) -> Response:
    """A download, named so every browser gets the name right.

    Both header forms, because they fail in opposite directions: the plain one
    mangles anything non-ASCII, and the `filename*` one is ignored by enough
    old clients to matter. Quotes are stripped rather than escaped — a quote in
    a filename is worth nothing and a quote that terminates the header early is
    worth a broken download.
    """
    import urllib.parse

    name = (filename or "download").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ord(ch) >= 32 and ord(ch) != 127) or "download"
    # HTTP headers must be Latin-1 encodable. Keep Unicode in filename* and
    # supply an ASCII fallback for browsers that only understand filename.
    safe = name.encode("ascii", "replace").decode("ascii").replace('"', "").replace("'", "")
    # `UTF-8''<pct-encoded>` — the two quotes are the empty language tag RFC
    # 5987 requires between the charset and the name, not a stray pair.
    extended = f"UTF-8''{urllib.parse.quote(name, safe='')}"
    return Response(
        content=data,
        media_type=mime_type or "application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{safe}"; filename*={extended}'
        },
    )


@app.get("/candidates/{candidate_id}/resume")
def download_resume(
    candidate_id: str,
    user: dict = Depends(require_page("candidates", "job-orders")),
    context: Literal["job-orders"] | None = None,
) -> Response:
    from app.services.resume_recovery import recover_from_email

    record = _readable_or_404(candidate_id, user, context)
    if not record.resume or not record.resume.storage_key:
        raise HTTPException(status_code=404, detail="Candidate resume attachment not found")
    
    backend_name = record.resume.storage_backend or settings.storage_backend
    data = None
    unavailable = False
    for name in (backend_name, "local" if backend_name == "gridfs" else "gridfs"):
        try:
            data = get_storage_backend(name).load(record.resume.storage_key)
            break
        except FileNotFoundError:
            continue
        except Exception as exc:
            unavailable = True
            log.warning("Resume storage %s unavailable for candidate %s: %s", name, candidate_id, exc)
    if data is None:
        data = recover_from_email(record)
    if data is None:
        if unavailable:
            raise HTTPException(status_code=503, detail="The resume could not be read just now. Try again.")
        raise HTTPException(
            status_code=404,
            detail="The original resume file could not be found in storage or recovered from email. Please upload it again.",
        )
    
    return _attachment_response(
        data,
        record.resume.mime_type,
        record.resume.original_filename or "resume.pdf",
    )


def _post_delete_cleanup(
    storage_key: str | None,
    message_ids: list[str],
    identity: dict | None = None,
    storage_backend: str | None = None,
    linked_storage: list[dict] | None = None,
) -> None:
    """Slow, best-effort cleanup for a deleted candidate.

    Runs after the response is sent: building a Gmail service refreshes the
    OAuth token and then costs more round trips per message, so several seconds
    of network time would otherwise be charged to the caller. Neither step
    changes what the API returned, and both are safe to lose.
    """
    storage_refs = list(linked_storage or [])
    if storage_key:
        storage_refs.append({
            "storage_key": storage_key,
            "storage_backend": storage_backend,
            "shared_with_resume": False,
        })

    deleted_keys: set[tuple[str, str]] = set()
    for item in storage_refs:
        key = item.get("storage_key")
        backend_name = item.get("storage_backend") or settings.storage_backend
        if not key or item.get("shared_with_resume"):
            continue
        identity_key = (backend_name, key)
        if identity_key in deleted_keys:
            continue
        try:
            get_storage_backend(backend_name).delete(key)
            deleted_keys.add(identity_key)
        except Exception as err:
            log.warning("Could not delete stored candidate file %s: %s", key, err)

    if message_ids:
        try:
            from app.email_client import get_all_email_clients

            clients = get_all_email_clients()
            # Where the message can still be found once it has been filed: its
            # UID died with the first move, so the Message-ID header (and the
            # subject/sender pair behind it) is what locates it now.
            where = {k: v for k, v in (identity or {}).items() if isinstance(v, str) and v.strip()}

            filed = 0
            for message_id in message_ids:
                for client in clients:
                    try:
                        # Deleted first: on a folder-based account that single
                        # move is both halves of the change — it takes the mail
                        # out of Processed and puts it in Deleted at once, so it
                        # can never be seen carrying both labels or neither.
                        if settings.gmail_deleted_label:
                            if client.apply_label(
                                message_id, settings.gmail_deleted_label, **where
                            ):
                                filed += 1
                        if settings.gmail_processed_label:
                            client.remove_label(message_id, settings.gmail_processed_label, **where)
                    except Exception as err:  # noqa: BLE001
                        log.warning(
                            "Error re-labeling message %s on client %s: %s",
                            message_id, getattr(client, "imap_username", "client"), err,
                        )

            # The same résumé is usually delivered to every mailbox but ingested
            # from one, so `filed` is normally lower than the message count.
            # Zero is the case worth seeing: nothing was re-filed anywhere, and
            # a copy is still sitting in Processed.
            if filed:
                log.info(
                    "Filed %d message copy/copies as '%s' after candidate deletion",
                    filed, settings.gmail_deleted_label,
                )
            else:
                log.warning(
                    "Deleted a candidate but found none of its %d message(s) on any "
                    "configured account: %s",
                    len(message_ids), where.get("rfc_message_id") or message_ids,
                )
        except Exception as err:
            log.warning("Could not re-label messages %s: %s", message_ids, err)


@app.delete("/candidates/{candidate_id}")
@app.delete("/api/v1/candidates/{candidate_id}")
def delete_candidate(
    candidate_id: str,
    background: BackgroundTasks,
    _user: dict = Depends(require_admin),
) -> dict:
    repository = repo()
    rec = repository.get(candidate_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Candidate not found")

    msg_id = rec.source_email.message_id if rec.source_email else None
    res_hash = rec.resume.sha256 if (rec.resume and rec.resume.sha256) else rec.resume_hash

    # Record privacy-safe source fingerprints first. The full candidate is still
    # hard-deleted; this tiny tombstone is what prevents Gmail or the WhatsApp
    # bot from recreating the person on their next retry.
    record_deletion = getattr(repository, "record_deletion", None)
    if callable(record_deletion):
        try:
            record_deletion(rec)
        except Exception as err:
            log.exception("Could not record deletion guard for candidate %s", candidate_id)
            raise HTTPException(
                status_code=500,
                detail=f"Candidate was not deleted because suppression could not be recorded: {err}",
            ) from err

    try:
        removed = repository.delete(candidate_id)
    except Exception as err:
        discard_deletion = getattr(repository, "discard_deletion", None)
        if callable(discard_deletion):
            try:
                discard_deletion(candidate_id)
            except Exception:  # noqa: BLE001 - retain the original delete error
                log.exception("Could not roll back candidate deletion guard %s", candidate_id)
        log.exception("Deleting candidate %s failed", candidate_id)
        raise HTTPException(status_code=500, detail=f"Failed to delete candidate: {err}") from err

    if not removed:
        # A duplicate/concurrent DELETE won the race. The candidate is gone
        # either way, so report success instead of a spurious 500.
        log.info("Candidate %s was already deleted by a concurrent request", candidate_id)

    from app.db.ledger import IngestLedger

    ledger = IngestLedger()

    # Read the ledger before retiring it: the same resume often arrives on
    # several emails, and every one of them has to be retired or the next poll
    # brings the candidate back.
    message_ids = ledger.message_ids_for_candidate(candidate_id, resume_hash=res_hash)
    if msg_id and msg_id not in message_ids:
        message_ids.append(msg_id)

    # Tombstone the emails, free the file. The Gmail label alone is not enough:
    # its effect on search lags by a minute or more, and a poll inside that
    # window re-ingested the candidate that was just deleted.
    cleared = ledger.retire_candidate(candidate_id, message_ids, resume_hash=res_hash)

    related = {
        "identity_records": 0,
        "notifications": 0,
        "sla_alerts": 0,
        "ingestion_state": 0,
        "storage_refs": [],
    }
    delete_related = getattr(repository, "delete_related", None)
    if callable(delete_related):
        try:
            related = delete_related(candidate_id)
        except Exception as err:
            log.exception("Candidate %s was deleted but related-row cleanup failed", candidate_id)
            raise HTTPException(
                status_code=500,
                detail=f"Candidate deleted, but related database cleanup failed: {err}",
            ) from err

    # Their WhatsApp chats in the inbox go with them: the messages and the
    # files they sent are theirs as much as the profile is. Best-effort, like
    # the storage cleanup below: the candidate is already gone.
    try:
        from app.inbox import events as inbox_events

        inbox_events.purge_chats({"candidate_id": candidate_id})
    except Exception as err:  # noqa: BLE001
        log.warning("Candidate %s deleted, but their inbox chats were not: %s", candidate_id, err)

    storage_key = rec.resume.storage_key if rec.resume else None
    storage_backend = rec.resume.storage_backend if rec.resume else None
    source = rec.source_email
    identity = {
        # `thread_id` is where the IMAP client stores the RFC822 Message-ID.
        "rfc_message_id": getattr(source, "thread_id", "") or "",
        "subject": getattr(source, "subject", "") or "",
        "from_addr": getattr(source, "from_addr", "") or "",
    } if source else {}
    # Attachments and replaced CVs live in storage too, and are this
    # candidate's alone — they go with the record.
    attachment_refs = [
        {
            "storage_key": item.storage_key,
            "storage_backend": item.storage_backend,
            "shared_with_resume": False,
        }
        for item in rec.attachments
        if item.storage_key
    ]
    background.add_task(
        _post_delete_cleanup,
        storage_key,
        message_ids,
        identity,
        storage_backend,
        [*(related.get("storage_refs") or []), *attachment_refs],
    )

    return {
        "status": "success",
        "message": f"Candidate {candidate_id} deleted permanently",
        "cleared_entries": cleared,
        "deleted_related": {
            key: related.get(key, 0)
            for key in ("identity_records", "notifications", "sla_alerts", "ingestion_state")
        },
    }


# Single-flight guard for the inline poll. The Celery path takes a Redis lock;
# this path had none, so two overlapping requests each ran a full batch over the
# same messages. Both would miss the dedup check, one would ingest, and the
# other — finishing later — reported the candidate as an existing duplicate. The
# UI showed that second summary: "Ingested=0" for a poll that had just added a
# profile.
#
# The guard is Redis-backed, because a `threading.Lock` only ever covered one
# process: two API containers behind a load balancer both drained the same
# mailbox and both paid for the same extraction. It falls back to an in-process
# lock when Redis does not answer — see `locks.claim_inline_poll`.

# Inline cycles, run on a thread and tracked here so the request that starts one
# can hand back a task id instead of holding the socket open.
#
# Without a worker, "sync" ran the whole batch inside the POST: IMAP login, the
# attachment download, local OCR of every page, two Veris round trips and the
# LLM — nearly three minutes on one real bundle, with the browser blocked on a
# single request for all of it. The work takes as long as it takes; what it must
# not do is take that long *in front of the user*. The frontend already knows
# how to wait on a task id, so this reuses that path exactly.
#
# Bounded, because a session that syncs all afternoon must not grow it forever.
_inline_tasks: "OrderedDict[str, dict]" = OrderedDict()
_inline_tasks_lock = threading.Lock()
_INLINE_TASK_HISTORY = 32


def _inline_task_set(task_id: str, payload: dict) -> None:
    with _inline_tasks_lock:
        _inline_tasks[task_id] = payload
        _inline_tasks.move_to_end(task_id)
        while len(_inline_tasks) > _INLINE_TASK_HISTORY:
            _inline_tasks.popitem(last=False)


def _inline_task_get(task_id: str) -> dict | None:
    with _inline_tasks_lock:
        found = _inline_tasks.get(task_id)
        return dict(found) if found else None


def _collect_pending_identity_jobs() -> None:
    """Finish the extractions the batch could not wait out.

    An identity job that outlives `identity_job_wait_seconds` is not lost: it is
    left "pending" with its job id recorded, and the beat reconciler collects it
    on the next sweep. That is the whole design — except that beat runs on a
    Celery worker, and this code path exists precisely because there is no
    worker. So nothing ever swept, and a passport whose extraction had succeeded
    at the service was never written to the record.

    A real bundle showed it exactly: an eighteen-page passport submitted at
    12:45:19, given up on at 12:46:02 as "still running", and then never
    collected by anything.

    So the inline path runs the sweep itself, with a budget of its own and
    widening gaps between passes — the job is already running, and asking more
    often does not make it finish sooner.
    """
    from app.tasks.reconciler import reconcile_once

    deadline = time.monotonic() + settings.inline_reconcile_budget_seconds
    wait = max(0.0, settings.inline_reconcile_interval_seconds)
    while True:
        # Swept first, waited after. Nothing is pending on the great majority of
        # cycles, and those must not be charged a delay to discover it.
        try:
            report = reconcile_once()
        except Exception as exc:  # noqa: BLE001 — a failed sweep is not a failed batch
            log.warning("Inline reconciler sweep failed: %s", exc)
            return
        if report.get("completed") or report.get("failed") or report.get("abandoned"):
            log.info("Inline reconciler collected: %s", {
                k: v for k, v in report.items() if k != "details" and v
            })
        if not report.get("still_running"):
            return
        if time.monotonic() + wait >= deadline:
            break
        time.sleep(wait)
        wait = min(wait * 1.5, 30.0)

    log.info(
        "Identity job(s) still running after %.0fs; they keep their job id and "
        "will be collected by the next sweep",
        settings.inline_reconcile_budget_seconds,
    )


def _start_inline_poll(query: str | None) -> dict:
    """Run one cycle on a background thread and return its task id at once."""
    from app.ingestion.runner import IngestionRunner
    from app.tasks.jobs import drain_mailbox

    task_id = f"inline-{uuid.uuid4().hex}"

    from app.tasks.locks import claim_inline_poll

    claim = claim_inline_poll()
    if claim is None:
        # Already running, here or on another server. Reported as a finished
        # cycle that did nothing rather than as a failure: the frontend retries
        # a FAILURE by running the batch again inline, which is the one thing
        # that must not happen while a batch is in flight over the same messages.
        log.info("Inline poll declined: another cycle is already running")
        _inline_task_set(task_id, {
            "task_id": task_id, "state": "SUCCESS", "ready": True, "mode": "inline",
            "result": {
                "fetched": 0, "processed": 0, "skipped": 0, "suppressed": 0,
                "errors": 0, "ingested_candidates": 0, "results": [],
                "skipped_reason": "Another poll cycle is already running.",
            },
        })
        return _inline_task_get(task_id) or {}

    _inline_task_set(task_id, {
        "task_id": task_id, "state": "PENDING", "ready": False, "mode": "inline",
    })

    def _run() -> None:
        try:
            # One shared drain for every poll path — see
            # `app.tasks.jobs.drain_mailbox`. This loop used to live here, and
            # that is how the Celery path came to stop after a single batch
            # while this one emptied the mailbox: the same idea written twice,
            # and only one of the two kept right.
            def _progress(running: dict) -> None:
                _inline_task_set(task_id, {
                    "task_id": task_id, "state": "PENDING", "ready": False,
                    "mode": "inline", "result": running,
                })

            combined_summary = drain_mailbox(
                IngestionRunner(), query=query, on_progress=_progress,
            )

            _collect_pending_identity_jobs()
            try:
                from app.ingestion.pipeline import flush_pending_auto_replies

                flush_pending_auto_replies()
            except Exception as exc:  # noqa: BLE001 — a sweep is not the cycle
                log.warning("Auto-reply sweep after the inline poll failed: %s", exc)
            _inline_task_set(task_id, {
                "task_id": task_id, "state": "SUCCESS", "ready": True,
                "mode": "inline", "result": combined_summary,
            })
        except Exception as exc:  # noqa: BLE001 — reported, never raised into the thread
            log.exception("Inline poll cycle failed")
            _inline_task_set(task_id, {
                "task_id": task_id, "state": "FAILURE", "ready": True,
                "mode": "inline", "error": str(exc),
            })
        finally:
            claim.release()

    threading.Thread(target=_run, name=f"inline-poll-{task_id[-8:]}", daemon=True).start()
    return {"task_id": task_id, "state": "PENDING", "mode": "inline"}


@app.post("/ingest/poll")
def trigger_poll(query: str | None = None, _user: dict = Depends(require_admin)) -> dict:
    """Run one Gmail poll cycle inline and return its summary.

    Blocks for the whole batch (OCR + LLM per attachment), so it only suits
    small inboxes and local testing. Prefer `/ingest/poll/async` when a worker
    is running; this stays as the no-worker fallback.
    """
    from app.ingestion.runner import IngestionRunner
    from app.tasks.jobs import drain_mailbox

    from app.tasks.locks import claim_inline_poll

    claim = claim_inline_poll()
    if claim is None:
        log.info("Inline poll declined: another cycle is already running")
        return {
            "fetched": 0, "processed": 0, "skipped": 0, "suppressed": 0,
            "errors": 0, "ingested_candidates": 0, "results": [],
            "skipped_reason": "Another poll cycle is already running.",
        }

    try:
        # Drains, like every other poll path. This one holds the request open
        # for the whole thing, which is why it is documented as the fallback
        # for small inboxes — but doing a single batch here while the other
        # two emptied the mailbox is precisely the inconsistency that let a
        # backlog sit untouched behind a Sync that reported success.
        return drain_mailbox(IngestionRunner(), query=query)
    finally:
        claim.release()


def _local_ocr_report() -> dict:
    """Which OCR engines this host has, without letting a missing one 500 the page."""
    try:
        from app.extraction import local_ocr

        return dict(local_ocr.engine_report())
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}


def _public_email_accounts(accounts: list[dict]) -> list[dict]:
    """Return only the non-secret mailbox facts the Settings UI needs.

    ``email_accounts`` contains passwords and connection details, so the API
    must build a new, deliberately small object instead of returning a lightly
    filtered copy of each account.
    """
    public: list[dict] = []
    seen: set[str] = set()
    for account in accounts:
        address = str(
            account.get("imap_username")
            or account.get("smtp_username")
            or account.get("account")
            or ""
        ).strip()
        key = address.casefold()
        if not address or key in seen:
            continue
        seen.add(key)
        provider = str(account.get("provider") or settings.email_provider or "smtp_imap")
        configured = bool(
            address
            and (
                account.get("imap_password")
                or account.get("smtp_password")
                or provider.casefold() == "gmail"
            )
        )
        public.append(
            {
                "address": address,
                "provider": provider,
                "configured": configured,
            }
        )
    return public


@app.get("/ingest/rules")
def ingest_rules(_user: dict = Depends(require_admin)) -> dict:
    """The pipeline configuration visible to administrators in Settings.

    Read-only and deliberately hand-listed rather than dumped from `settings`:
    the settings object holds mailbox passwords and API keys, and a blanket
    serialisation would put them on a web page the first time someone adds a
    field. Credentials are reported only as "is this configured", never by value.
    """
    from app import mailboxes

    email_accounts = _public_email_accounts(mailboxes.accounts())
    primary_account = email_accounts[0]["address"] if email_accounts else ""
    return {
        "provider": settings.email_provider,
        "mailbox": {
            # The address is shown so a recruiter can confirm which inbox is
            # being drained; the password behind it never leaves the server.
            "account": primary_account,
            "configured": bool(email_accounts and email_accounts[0]["configured"]),
            # Every inbox the automation actually polls. User-management email
            # addresses intentionally do not belong in this list.
            "accounts": email_accounts,
            "inbox_folder": settings.imap_folder,
            "processed_folder": settings.imap_processed_folder,
            "deleted_folder": settings.imap_deleted_folder,
            "gmail_query": settings.gmail_query,
        },
        # Whether anything reads the mailboxes without being asked. Worth
        # stating on the rules screen: "no résumé has appeared" means something
        # very different when the answer is "nothing has looked".
        "polling": {
            "automatic": settings.mail_autopoll_enabled,
            "interval_seconds": (
                settings.mail_poll_interval_seconds if settings.mail_autopoll_enabled else None
            ),
            "trigger": "timer" if settings.mail_autopoll_enabled else "manual sync only",
        },
        "gates": {
            "detector_min_score": settings.detector_min_score,
            "inspect_all_documents": settings.inspect_all_documents,
            "min_image_attachment_bytes": settings.min_image_attachment_bytes,
            "min_ingest_confidence": settings.min_ingest_confidence,
        },
        "attachments": {"accepted_extensions": settings.resume_extensions},
        "ignored_senders": settings.ignore_sender_fragments,
        "ocr": {
            "provider": "Veris",
            "min_text_chars": settings.ocr_min_text_chars,
            "max_pages": settings.ocr_max_pages,
            # Not a setting: every page is read, always. Stopping at the first
            # résumé is what left the identity documents behind it unread.
            "full_document": True,
            "provider_configured": bool(settings.veris_ocr_api_key),
            "refine_resume_pages": settings.veris_refine_resume_pages,
            # What this host can actually read with. The single most useful
            # thing to check when a scanned résumé comes back empty.
            "local": _local_ocr_report(),
        },
        "extraction": {
            "model": settings.openai_model,
            "configured": bool(settings.openai_api_key),
        },
        "auto_reply": {"enabled": settings.auto_reply_enabled},
    }


# ---- Background ingestion ------------------------------------------------- #
# ---- Multipass OCR state machine ------------------------------------------ #
@app.get("/ingest/ocr-state")
def ocr_state(_user: dict = Depends(require_admin)) -> dict:
    """How much OCR work is in flight, and how much of it is stuck.

    One number matters more than the rest: `abandoned`. Everything else drains
    on its own — a queued job finishes, a failed one is retried by the
    reconciler — but an abandoned row is waiting for a person.
    """
    from app.db.ingestion_state import IngestionStateStore

    try:
        counts = IngestionStateStore().status_counts()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"Ingestion state unavailable: {exc}")

    queue: dict = {}
    if settings.veris_ocr_api_key:
        from app.extraction.jobs import AsyncOCRJobClient

        # Never fatal: this is the OCR service reporting on itself, and the
        # local state above is still worth serving when it cannot be reached.
        with AsyncOCRJobClient() as client:
            queue = client.queue_stats()

    from app.extraction import ocr_gateway

    return {
        "rows": counts,
        "in_flight": counts["received"] + counts["submitting"] + counts["running"],
        "needs_review": counts["abandoned"],
        "ocr_queue": queue,
        # This process's own view: how many jobs it has in flight, how long
        # submissions waited for a slot, and the p50/p95 of a whole extraction.
        # `queue_wait_ms` near zero with a high `total_ms` means Veris is the
        # bottleneck and raising `veris_max_inflight_jobs` will not help.
        "throughput": ocr_gateway.snapshot(),
        "config": {
            "async_jobs": settings.ocr_async_jobs_enabled,
            "multipass": settings.multipass_extraction_enabled,
            "max_attempts": settings.ocr_job_max_attempts,
            "stuck_after_seconds": settings.reconciler_stuck_after_seconds,
            "max_inflight_jobs": settings.veris_max_inflight_jobs,
            "ingestion_workers": settings.ingestion_max_workers,
            "fast_poll_seconds": settings.ocr_job_fast_poll_seconds,
        },
    }


@app.get("/ingest/ocr-state/review")
def ocr_review_queue(limit: int = 100, _user: dict = Depends(require_admin)) -> dict:
    """The rows that exhausted their retries and now need a human."""
    from app.tasks.reconciler import review_queue

    try:
        return {"items": review_queue(limit)}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"Ingestion state unavailable: {exc}")


@app.get("/ingest/checkpoints/review")
def intake_review_queue(limit: int = 100, _user: dict = Depends(require_admin)) -> dict:
    """Candidate-write failures whose automatic intake retries were stopped."""
    from app.db.ingestion_checkpoints import IngestionCheckpointStore

    try:
        return {"items": IngestionCheckpointStore().review_queue(limit)}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"Intake checkpoints unavailable: {exc}")


@app.post("/ingest/checkpoints/{checkpoint_id}/retry")
def retry_intake_checkpoint(checkpoint_id: str, _user: dict = Depends(require_admin)) -> dict:
    """Resume quarantined intake, reusing any unexpired saved extraction."""
    from app.db.ingestion_checkpoints import IngestionCheckpointStore

    store = IngestionCheckpointStore()
    if not store.reset_for_retry(checkpoint_id):
        raise HTTPException(status_code=404, detail="No quarantined intake checkpoint with that id.")
    return {"checkpoint_id": checkpoint_id, "status": "retry"}


@app.post("/ingest/ocr-state/reconcile")
def run_reconciler(limit: int | None = None, _user: dict = Depends(require_admin)) -> dict:
    """Run a reconciler sweep now, inline, instead of waiting for beat.

    Admin-only and synchronous: it re-submits OCR work and therefore spends
    money, so it is not something a staff account triggers by refreshing a page.
    """
    from app.tasks.reconciler import reconcile_once

    try:
        return reconcile_once(limit)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"Reconciler failed: {exc}")


@app.post("/ingest/ocr-state/{row_id}/retry")
def retry_ocr_row(row_id: str, _user: dict = Depends(require_admin)) -> dict:
    """Put one abandoned row back in the queue. The next sweep picks it up."""
    from app.db.ingestion_state import IngestionStateStore

    store = IngestionStateStore()
    if not store.reset_for_retry(row_id):
        raise HTTPException(
            status_code=404,
            detail="No abandoned ingestion row with that id (only abandoned rows can be retried).",
        )
    return {"row_id": row_id, "status": "received"}


@app.get("/candidates/{candidate_id}/identity")
def candidate_identity_documents(
    candidate_id: str,
    user: dict = Depends(require_page("candidates", "job-orders")),
    context: Literal["job-orders"] | None = None,
) -> dict:
    """The Aadhaar and passport read out of this candidate's application.

    Numbers are masked unless the caller is an administrator. A recruiter needs
    to know the document is on file and reads correctly; the full Aadhaar number
    is a different question with a different answer.
    """
    from app.db.identity_records import find_for_candidate
    from app.extraction import ocr_notes
    from app.services import identity_files

    # Use the same read permission as the profile; masking still applies below.
    record = _readable_or_404(candidate_id, user, context)

    try:
        found = find_for_candidate(candidate_id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"Identity records unavailable: {exc}")

    is_admin = user.get("role") == ADMIN_ROLE

    def _may_download(doc: dict) -> bool:
        """An Aadhaar scan is the full Aadhaar number, in a picture.

        The number itself is masked for everyone but an administrator in
        `_clean` below, and serving the card would hand back exactly what the
        masking withholds. A passport is a different judgement: its number is
        on the candidate record already, and overseas placement is decided on
        whether it is in date.
        """
        return is_admin or doc.get("document_type") != "aadhaar"

    def _clean(doc: dict) -> dict:
        doc = dict(doc)
        # The raw OCR payload carries the unmasked number in a dozen places.
        doc.pop("raw", None)

        # Records written before the split have one mixed `warnings` array and
        # no `extraction_notes` at all, so the screen would show a clean scan's
        # six recovery messages — a page straightened, an MRZ found — in warning
        # ink. Split on the way out rather than migrating: the rule is one
        # function either way, it costs a pass over a handful of strings, and a
        # backfill would have to be re-run for every record the service wrote
        # while it was in flight.
        if "extraction_notes" not in doc:
            notes, warnings = ocr_notes.split_service_messages(doc.get("warnings"))
            doc["extraction_notes"] = notes
            doc["warnings"] = warnings
        if not is_admin:
            doc.pop("aadhaar_number", None)
            doc.pop("vid", None)
            doc.pop("raw_mrz", None)

        # Whether there is a scan to download, answered here rather than
        # guessed at in the browser. The screen offering a button that can only
        # 404 is the same mistake the résumé button already avoids, and the
        # facts it turns on — a `file` block, a bundle to re-cut, the caller's
        # role — are all on this side of the wire.
        doc["file_available"] = _may_download(doc) and identity_files.available(record, doc)
        # A storage key is an implementation detail and a thing to probe. The
        # name, type and size are what a recruiter is shown before clicking.
        block = doc.get("file")
        if isinstance(block, dict):
            doc["file"] = {
                key: block.get(key)
                for key in ("filename", "mime_type", "size", "sha256")
                if block.get(key) is not None
            }
        return doc

    return {
        "candidate_id": candidate_id,
        "aadhaar": [_clean(d) for d in found["aadhaar"]],
        "passport": [_clean(d) for d in found["passport"]],
    }


@app.get("/candidates/{candidate_id}/identity/{document_type}/{record_id}/file")
def download_identity_document(
    candidate_id: str,
    document_type: str,
    record_id: str,
    user: dict = Depends(require_page("candidates", "job-orders")),
    context: Literal["job-orders"] | None = None,
) -> Response:
    """The Aadhaar or passport scan itself, as a download.

    The row above it says what an extractor read. This is the page it read it
    off, which is what a documentation officer checking a digit actually needs
    — and, for the email pipeline, it is cut out of the stored bundle on the
    way past rather than kept as a second copy. See `app/services/identity_files`.

    An Aadhaar is administrators only, for the same reason the number is masked
    for everybody else: the card is the number.
    """
    from app.db.identity_records import DOCUMENT_TYPES, find_one
    from app.services import identity_files

    if document_type not in DOCUMENT_TYPES:
        raise HTTPException(
            status_code=404,
            detail=f"'{document_type}' is not an identity document type",
        )

    record = _readable_or_404(candidate_id, user, context)

    if document_type == "aadhaar" and user.get("role") != ADMIN_ROLE:
        raise HTTPException(
            status_code=403,
            detail=(
                "An Aadhaar scan carries the full Aadhaar number, which is "
                "masked for anyone who is not an administrator. Ask an "
                "administrator for the card."
            ),
        )

    try:
        doc = find_one(candidate_id, document_type, record_id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"Identity records unavailable: {exc}")
    if not doc:
        raise HTTPException(
            status_code=404, detail=f"No {document_type} record with that id for this candidate"
        )

    try:
        found = identity_files.load(record, doc)
    except identity_files.IdentityFileUnavailable as exc:
        # 503, not 404. The scan is on file; storage would not answer just now.
        # Reporting that as "not found" told a recruiter the document did not
        # exist because Mongo timed out — and the retry that works leaves no
        # trace that the first answer was wrong.
        log.warning(
            "Identity file for candidate %s (%s %s) is temporarily unreadable: %s",
            candidate_id, document_type, record_id, exc,
        )
        raise HTTPException(
            status_code=503,
            detail=f"The {document_type} scan could not be read just now — {exc}. Try again.",
        )
    except identity_files.IdentityFileMissing as exc:
        raise HTTPException(
            status_code=404, detail=f"The {document_type} scan could not be served — {exc}"
        )
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "Identity file for candidate %s (%s %s) could not be built: %s",
            candidate_id, document_type, record_id, exc,
        )
        raise HTTPException(
            status_code=500, detail=f"The {document_type} scan could not be built: {exc}"
        )

    return _attachment_response(found.data, found.mime_type, found.filename)


@app.get("/ingest/workers")
def ingest_workers(_user: dict = Depends(require_admin)) -> dict:
    """Lets the frontend pick the async path only when it will actually work."""
    from app.tasks.health import workers_online

    return {"available": workers_online()}


@app.post("/ingest/poll/async")
def trigger_poll_async(query: str | None = None, _user: dict = Depends(require_admin)) -> dict:
    """Queue a poll cycle on a worker, or run it here when there is no worker.

    Two shapes come back, and the caller tells them apart by which fields are
    present:

    Either way the answer is ``{"task_id": ..., "state": "PENDING"}`` and the
    caller asks ``GET /ingest/tasks/{task_id}`` until it is ready. With a worker
    the cycle runs there; without one it runs on a thread in this process, and
    ``mode: "inline"`` says which — but the client does not have to care.

    It used to run the whole batch inside this request when there was no worker
    and return the finished summary. That is why pressing Sync appeared to hang:
    the browser held one request open through IMAP, OCR, Veris and the LLM —
    close to three minutes on a thirty-page bundle. The work still takes as long
    as it takes; it no longer takes that long in front of the user.
    """
    from app.tasks.health import reset_cache, workers_online

    if not workers_online():
        log.info("No ingestion worker is running; polling inline on a background thread")
        return _start_inline_poll(query)

    from app.tasks.jobs import run_poll_cycle

    try:
        async_result = run_poll_cycle.delay(query)
    except Exception as exc:  # noqa: BLE001
        # The ping passed but the enqueue did not — the broker died in between,
        # so the memoised "yes" is now wrong. Drop it rather than serve it for
        # the rest of its TTL.
        reset_cache()
        raise HTTPException(status_code=503, detail=f"Could not queue the poll: {exc}")

    return {"task_id": async_result.id, "state": "PENDING"}


@app.get("/ingest/tasks/{task_id}")
def ingest_task_status(task_id: str, _user: dict = Depends(require_admin)) -> dict:
    """Poll a queued cycle. `result` is the batch summary once state is SUCCESS.

    Inline cycles are answered from this process and never reach Celery — which
    is the point: with no worker there is no result backend to ask, and that is
    exactly when the inline path is in use.
    """
    inline = _inline_task_get(task_id)
    if inline is not None:
        return inline
    if task_id.startswith("inline-"):
        # The process that ran it has been restarted, or it aged out of the
        # ring. Either way there is no answer coming, and saying so beats
        # letting the client wait out its ten-minute deadline.
        raise HTTPException(
            status_code=404,
            detail="That poll ran in a server process that has since restarted. "
                   "Refresh to see what was ingested.",
        )

    try:
        from app.tasks.celery_app import celery_app

        async_result = celery_app.AsyncResult(task_id)
        state = async_result.state
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"Result backend unavailable: {exc}")

    payload: dict = {"task_id": task_id, "state": state, "ready": state in ("SUCCESS", "FAILURE")}

    if state == "SUCCESS":
        payload["result"] = async_result.result
    elif state == "FAILURE":
        err_obj = async_result.result
        err_str = str(err_obj) if err_obj is not None else "Worker task execution failed"
        if isinstance(err_obj, KeyError) or "NotRegistered" in type(err_obj).__name__ or (err_str.startswith("'") and err_str.endswith("'")):
            err_str = f"Task {err_str} is not registered on Celery worker. Restart worker with: celery -A app.tasks.celery_app worker --loglevel=INFO --concurrency=4"
        payload["error"] = err_str

    return payload


@app.put("/candidates/{candidate_id}")
def update_candidate_profile(
    candidate_id: str,
    profile: CandidateProfile,
    user: dict = Depends(require_page("candidates")),
) -> dict:
    """Update a candidate profile within the caller's candidate scope.

    Administrators may edit any candidate. Staff may edit only the candidates
    assigned to them, using the same 404 isolation as profile viewing.
    """
    repository = repo()
    _owned_or_404(candidate_id, user)
    conflict = repository.update_profile(candidate_id, profile)
    updated_record = repository.get(candidate_id)
    body = updated_record.model_dump(mode="json")
    if conflict:
        # Saved — but the address already identifies someone else, so it was
        # not taken as this candidate's dedup key. Said rather than hidden: two
        # records sharing an email is usually one person entered twice.
        other = conflict.get("candidate_code") or candidate_code(str(conflict.get("_id")))
        body["notice"] = (
            f"Saved. {profile.email} is already on candidate {other}, so it is "
            "not used to match duplicates for this one — check whether they are "
            "the same person."
        )
    return body


#: More than this on one candidate is not a document set, it is a misuse of
#: the record as a file share — and every one of them rides on each detail read.
MAX_ATTACHMENTS_PER_CANDIDATE = 40


def _uploader(user: dict) -> tuple[str, str]:
    return user["id"], user.get("name") or user.get("email") or "Unknown"


def _discard_stored(backend_name: str | None, key: str | None) -> None:
    """Best-effort removal of a file the record never came to point at."""
    if not key:
        return
    try:
        get_storage_backend(backend_name or settings.storage_backend).delete(key)
    except Exception as exc:  # noqa: BLE001 - an orphan file is harmless
        log.warning("Could not remove unused stored file %s: %s", key, exc)


@app.put("/candidates/{candidate_id}/resume")
def replace_candidate_resume(
    candidate_id: str,
    file: UploadFile = File(...),
    user: dict = Depends(require_page("candidates")),
) -> dict:
    """Upload a newer CV for a candidate the caller may edit.

    The CRM user's counterpart to the bot's `POST /candidates/{id}/resume`,
    and deliberately different from it: that one attaches a first CV and never
    replaces, because nobody is watching. Here a recruiter is, and an updated
    CV is the whole point. The file it replaces is kept as a `previous_cv`
    attachment, never deleted, so a verdict formed on it can still be checked
    against it and an emailed candidate's identity pages can still be cut from
    it.

    Same ownership rule as editing the profile: staff may replace the CV only
    on candidates allocated to them.
    """
    repository = repo()
    record = _owned_or_404(candidate_id, user)
    data = file.file.read()

    from app.db.dedup import sha256_hex

    if record.resume and data and record.resume.sha256 == sha256_hex(data):
        body = record.model_dump(mode="json")
        body["notice"] = "That file is already the CV on record — nothing was changed."
        return body

    try:
        stored = store_resume(
            candidate_id=candidate_id,
            data=data,
            filename=file.filename,
            mime_type=file.content_type,
            discriminator=uuid.uuid4().hex[:8],
        )
    except ResumeRejected as exc:
        raise HTTPException(status_code=422, detail=exc.message) from exc

    previous = None
    if record.resume and record.resume.storage_key:
        previous = CandidateAttachment(
            id=uuid.uuid4().hex,
            kind="previous_cv",
            label="Previous CV",
            original_filename=record.resume.original_filename,
            mime_type=record.resume.mime_type,
            size=record.resume.size,
            sha256=record.resume.sha256,
            storage_backend=record.resume.storage_backend,
            storage_key=record.resume.storage_key,
            # Stamped when it stopped being the CV, which is what a reader of
            # the list needs to know about it.
            uploaded_at=utcnow(),
        )

    try:
        replaced = repository.replace_resume(candidate_id, stored, previous)
    except DuplicateKeyError:
        _discard_stored(stored.storage_backend, stored.storage_key)
        owner = repository.find_by_resume_hash(stored.sha256)
        where = f" ({owner.candidate_code})" if owner and owner.candidate_code else ""
        raise HTTPException(
            status_code=409,
            detail=f"This exact file is already the CV of another candidate{where}.",
        )
    if not replaced:
        _discard_stored(stored.storage_backend, stored.storage_key)
        raise HTTPException(status_code=404, detail="Candidate not found")

    actor_id, actor_name = _uploader(user)
    log.info("CV replaced on candidate %s by %s (%s)", candidate_id, actor_name, actor_id)
    return repository.get(candidate_id).model_dump(mode="json")


@app.post("/candidates/{candidate_id}/attachments", status_code=201)
def add_candidate_attachment(
    candidate_id: str,
    file: UploadFile = File(...),
    kind: str = Form(default="other"),
    label: str = Form(default=""),
    user: dict = Depends(require_page("candidates")),
) -> dict:
    """Attach a certificate, letter, photo or other document to a candidate."""
    if kind not in ATTACHMENT_KINDS or kind in SERVER_ATTACHMENT_KINDS:
        raise HTTPException(status_code=422, detail="Choose what kind of document this is.")
    if len(label) > 120:
        raise HTTPException(status_code=422, detail="Keep the description under 120 characters.")

    repository = repo()
    record = _owned_or_404(candidate_id, user)
    if len(record.attachments) >= MAX_ATTACHMENTS_PER_CANDIDATE:
        raise HTTPException(
            status_code=409,
            detail=f"This candidate already has {MAX_ATTACHMENTS_PER_CANDIDATE} attachments.",
        )

    actor_id, actor_name = _uploader(user)
    try:
        attachment = store_attachment(
            candidate_id=candidate_id,
            data=file.file.read(),
            filename=file.filename,
            mime_type=file.content_type,
            kind=kind,
            label=label,
            uploaded_by=actor_id,
            uploaded_by_name=actor_name,
        )
    except ResumeRejected as exc:
        raise HTTPException(status_code=422, detail=exc.message) from exc

    if not repository.add_attachment(candidate_id, attachment):
        _discard_stored(attachment.storage_backend, attachment.storage_key)
        raise HTTPException(status_code=404, detail="Candidate not found")
    return repository.get(candidate_id).model_dump(mode="json")


@app.get("/candidates/{candidate_id}/attachments/{attachment_id}")
def download_candidate_attachment(
    candidate_id: str,
    attachment_id: str,
    user: dict = Depends(require_page("candidates", "job-orders")),
    context: Literal["job-orders"] | None = None,
) -> Response:
    """One attachment's bytes. Readable by whoever may read the profile."""
    record = _readable_or_404(candidate_id, user, context)
    attachment = next((item for item in record.attachments if item.id == attachment_id), None)
    if not attachment:
        raise HTTPException(status_code=404, detail="Attachment not found")

    backend_name = attachment.storage_backend or settings.storage_backend
    unavailable = False
    for name in (backend_name, "local" if backend_name == "gridfs" else "gridfs"):
        try:
            data = get_storage_backend(name).load(attachment.storage_key)
            return _attachment_response(data, attachment.mime_type, attachment.original_filename)
        except FileNotFoundError:
            continue
        except Exception as exc:  # noqa: BLE001
            unavailable = True
            log.warning("Attachment storage %s unavailable for %s: %s", name, candidate_id, exc)
    if unavailable:
        raise HTTPException(status_code=503, detail="The file could not be read just now. Try again.")
    raise HTTPException(status_code=404, detail="The file is no longer in storage.")


@app.delete("/candidates/{candidate_id}/attachments/{attachment_id}")
def delete_candidate_attachment(
    candidate_id: str,
    attachment_id: str,
    user: dict = Depends(require_page("candidates")),
) -> dict:
    """Remove an attachment that was added by mistake.

    Staff may remove only what they uploaded themselves, on a candidate they
    own; an administrator may remove any. A replaced CV cannot be removed by
    anyone: it is the evidence a past verdict rests on, and for an emailed
    candidate the file their passport and Aadhaar pages are cut from.
    """
    repository = repo()
    record = _owned_or_404(candidate_id, user)
    attachment = next((item for item in record.attachments if item.id == attachment_id), None)
    if not attachment:
        raise HTTPException(status_code=404, detail="Attachment not found")
    if attachment.kind == "previous_cv":
        raise HTTPException(status_code=409, detail="A replaced CV is kept on record and cannot be removed.")
    if user.get("role") != ADMIN_ROLE and attachment.uploaded_by != user["id"]:
        raise HTTPException(status_code=403, detail="Only the person who uploaded this file, or an administrator, can remove it.")

    if repository.remove_attachment(candidate_id, attachment_id):
        _discard_stored(attachment.storage_backend, attachment.storage_key)
    return repository.get(candidate_id).model_dump(mode="json")


@app.post("/candidates/upload", status_code=201)
def create_candidate_from_uploads(
    resume: UploadFile | None = File(default=None),
    aadhaar: list[UploadFile] | None = File(default=None),
    passport: list[UploadFile] | None = File(default=None),
    full_name: str = Form(default=""),
    email: str = Form(default=""),
    phone: str = Form(default=""),
    job_id: str = Form(default=""),
    destination_country: list[str] = Form(default=[]),
    uploader: dict = Depends(require_page("candidate-entry")),
) -> dict:
    """Create a candidate manually, with optional VeriIS document extraction.

    Recruiter-entered job and country preferences are resolved against active
    taxonomy rows. Uploaded files remain optional and the response contains
    only curated projections, never VeriIS' raw payload.

    `destination_country` is repeated once per country the recruiter picked —
    a candidate open to Saudi Arabia and Qatar is one submission with two of
    them. The field keeps its singular name because a form that sent one value
    before still sends a valid submission now; the first entry remains the
    primary country every downstream rule reads.
    """
    from app.services.candidate_upload_intake import (
        CandidateUploadError,
        UploadedDocument,
        intake_uploaded_candidate,
    )

    def uploaded(file: UploadFile, fallback: str) -> UploadedDocument:
        return UploadedDocument(
            data=file.file.read(),
            filename=file.filename or fallback,
            mime_type=file.content_type or "application/octet-stream",
        )

    def uploaded_many(files: list[UploadFile] | None, fallback: str) -> list[UploadedDocument]:
        if len(files or []) > 2:
            document_type = fallback.removesuffix(".jpg").capitalize()
            raise CandidateUploadError(
                f"Upload no more than two {document_type} files.",
                code=f"too_many_{document_type.lower()}_files",
            )
        return [uploaded(file, fallback) for file in (files or [])]

    from app.db.taxonomy import get_job, list_countries

    chosen_job = None
    if job_id.strip():
        chosen_job = get_job(job_id.strip())
        if not chosen_job or not chosen_job.get("active", True):
            raise HTTPException(status_code=422, detail="Select an active job preference.")

    # Resolved in the order they were picked and de-duplicated by name, so the
    # first one is the primary country and a repeated pick does not produce the
    # same country twice.
    chosen_countries: list[str] = []
    active_countries = (
        list_countries(active_only=True)
        if any(entry.strip() for entry in destination_country)
        else []
    )
    for entry in destination_country:
        requested_country = entry.strip().casefold()
        if not requested_country:
            continue
        chosen_country = next(
            (
                country
                for country in active_countries
                if requested_country
                in {
                    str(country.get("id") or "").casefold(),
                    str(country.get("name") or "").casefold(),
                }
            ),
            None,
        )
        if not chosen_country:
            raise HTTPException(status_code=422, detail="Select an active country preference.")
        name = str(chosen_country.get("name") or "")
        if name and name not in chosen_countries:
            chosen_countries.append(name)

    repository = repo()
    try:
        result = intake_uploaded_candidate(
            resume=uploaded(resume, "resume.pdf") if resume else None,
            aadhaar=uploaded_many(aadhaar, "aadhaar.jpg"),
            passport=uploaded_many(passport, "passport.jpg"),
            repository=repository,
            uploader_id=str(uploader.get("id") or ""),
            full_name=full_name,
            email=email,
            phone=phone,
            job_id=str(chosen_job.get("id") or "") if chosen_job else None,
            job_title=str(chosen_job.get("title") or "") if chosen_job else None,
            destination_countries=chosen_countries,
        )
    except CandidateUploadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    # A staff member entering a candidate owns that review. Admin uploads join
    # the normal least-loaded queue. Allocation failure cannot invalidate
    # completed OCR/storage.
    try:
        assigned_staff_id = ""
        assigned_staff_name = ""
        if (
            uploader.get("role") == STAFF_ROLE
            and is_staff_eligible(uploader, result.candidate.profile)
        ):
            assigned_staff_id = str(uploader.get("id") or "")
            assigned_staff_name = str(
                uploader.get("name") or uploader.get("email") or "Staff"
            )
            repository.assign(
                result.candidate.id,
                assigned_staff_id,
                assigned_staff_name,
                manual=True,
            )
        else:
            assignment = assign_candidate(
                result.candidate.id, result.candidate.profile, repo=repository,
                only_if_unassigned=True,
            )
            if assignment.assigned:
                assigned_staff_id = assignment.staff_id or ""
                assigned_staff_name = assignment.staff_name or ""
        if assigned_staff_id:
            notify_candidate_assigned(
                assigned_staff_id,
                {
                    "id": result.candidate.id,
                    "full_name": result.candidate.profile.full_name,
                    "email": result.candidate.profile.email,
                },
                staff_name=assigned_staff_name,
            )
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not allocate uploaded candidate %s: %s", result.candidate.id, exc)

    stored = repository.get(result.candidate.id) or result.candidate
    candidate = stored.model_dump(mode="json", exclude={"raw_ocr"})
    if isinstance(candidate.get("profile"), dict):
        candidate["profile"].pop("raw_ocr", None)
        candidate["profile"].pop("additional_info", None)
    processed = [
        *(["resume"] if resume else []),
        *(["aadhaar"] if aadhaar else []),
        *(["passport"] if passport else []),
    ]
    processed.extend(kind for kind in result.embedded_documents if kind not in processed)
    return {
        "candidate": candidate,
        "identity": result.identity,
        "processed": processed,
        "ocr_provider": "VeriIS" if (resume or aadhaar or passport) else "manual",
    }


@app.post("/candidates/import", status_code=201)
def import_existing_candidate(
    record_json: str = Form(...),
    resume_file: UploadFile | None = File(default=None),
    allow_missing_resume: bool = Form(default=False),
    _user: dict = Depends(require_admin),
) -> dict:
    """Import an existing candidate without paying for a second extraction.

    This is the database-migration path, not the ordinary candidate-entry
    path. The complete, already-validated record travels as JSON and the
    original resume travels as multipart bytes. The hash stored on the record
    must match those bytes, so an import cannot quietly attach the wrong CV.

    A legacy record whose file was already lost can still be preserved when an
    administrator explicitly sets ``allow_missing_resume``. Its metadata stays
    on the record and downloads correctly report the missing file; inventing a
    replacement document would be worse than an honest 404.
    """
    try:
        record = CandidateRecord.model_validate_json(record_json)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid candidate record: {exc}") from exc

    repository = repo()
    if repository.get(record.id):
        return JSONResponse(
            status_code=409,
            content={
                "detail": "A candidate with this id already exists.",
                "candidate_id": record.id,
            },
        )

    existing_hash = repository.find_by_resume_hash(record.resume_hash)
    if existing_hash:
        return JSONResponse(
            status_code=409,
            content={
                "detail": "This resume is already attached to another candidate.",
                "candidate_id": existing_hash.id,
            },
        )

    if resume_file is not None and record.resume is None:
        raise HTTPException(status_code=422, detail="The record has no resume metadata.")
    if record.resume is not None and resume_file is None and not allow_missing_resume:
        raise HTTPException(
            status_code=422,
            detail="The original resume file is required unless allow_missing_resume is true.",
        )

    backend = None
    stored_key = None
    resume_stored = False
    if record.resume is not None:
        backend = get_storage_backend()
        filename = os.path.basename(
            (record.resume.original_filename or "resume.bin").replace("\\", "/")
        )
        stored_key = f"imports/{record.id}/{record.resume.sha256[:16]}_{filename}"
        record.resume.storage_backend = backend.name
        record.resume.storage_key = stored_key

        if resume_file is not None:
            payload = resume_file.file.read()
            digest = hashlib.sha256(payload).hexdigest()
            if digest != record.resume.sha256 or digest != record.resume_hash:
                raise HTTPException(
                    status_code=422,
                    detail="The uploaded resume does not match the record's SHA-256 hash.",
                )
            record.resume.size = len(payload)
            backend.save(stored_key, payload, content_type=record.resume.mime_type)
            resume_stored = True

    try:
        inserted_id = repository.insert(record)
        if inserted_id != record.id:
            raise DuplicateKeyError("candidate import resolved to an existing record")
    except DuplicateKeyError as exc:
        if resume_stored and backend is not None and stored_key is not None:
            try:
                backend.delete(stored_key)
            except Exception:  # noqa: BLE001 - preserve the conflict response
                log.exception("Could not roll back imported resume %s", stored_key)
        raise HTTPException(status_code=409, detail="The candidate conflicts with an existing record.") from exc

    return {
        "status": "imported",
        "candidate_id": record.id,
        "resume_stored": resume_stored,
    }


@app.post("/admin/database/consolidate-adira")
def consolidate_legacy_database(
    confirm: str = Form(...),
    _user: dict = Depends(require_admin),
) -> dict:
    """Move the legacy ``Adira`` database into canonical ``resume_ats``.

    The confirmation phrase is deliberately specific because a successful
    verified merge drops the legacy database. The operation is idempotent: if
    a request is retried before the drop, same-id rows are replaced and unique
    rows are merged rather than duplicated.
    """
    if confirm != "MOVE_ADIRA_TO_RESUME_ATS":
        raise HTTPException(status_code=400, detail="Invalid database consolidation confirmation.")

    from app.db.consolidation import consolidate_adira_into_resume_ats
    from app.db.mongo import get_client

    result = consolidate_adira_into_resume_ats(get_client(), drop_legacy=True)
    if not result["verified"] or not result["legacy_dropped"]:
        raise HTTPException(status_code=500, detail={"message": "Database consolidation incomplete", **result})
    return result


@app.post("/candidates/{candidate_id}/verify")
def verify_candidate(candidate_id: str, user: dict = Depends(require_page("candidates"))) -> dict:
    """Verify a reviewed profile only after compulsory remarks were saved.

    Staff may complete the review of profiles allocated to them; admins may
    complete any. Un-verifying stays admin-only.
    """
    repository = repo()
    record = _owned_or_404(candidate_id, user)
    if not (record.evaluation_notes or "").strip():
        raise HTTPException(
            status_code=422,
            detail="Candidate remarks are required before completing the review.",
        )
    repository.update_status(candidate_id, "verified")
    repository.log_evaluation_event(candidate_id, evaluation_log_entry(
        "completed", user,
        status=record.evaluation_status, score=record.evaluation_score, remarks=record.evaluation_notes,
    ))
    updated_record = repository.get(candidate_id)
    return updated_record.model_dump(mode="json")


@app.post("/candidates/{candidate_id}/unverify")
def unverify_candidate(candidate_id: str, user: dict = Depends(require_admin)) -> dict:
    """Return a verified profile to its pre-verification review state."""
    repository = repo()
    record = repository.get(candidate_id)
    if not record:
        raise HTTPException(status_code=404, detail="Candidate not found")
    if record.status != "verified":
        raise HTTPException(status_code=409, detail="Candidate is not verified")

    restored_status = "needs_review" if record.profile.confidence < 0.55 else "ingested"
    repository.update_status(candidate_id, restored_status)
    repository.log_evaluation_event(candidate_id, evaluation_log_entry("reopened", user))
    updated_record = repository.get(candidate_id)
    return updated_record.model_dump(mode="json")


# ---- Sourcing Clients DB Endpoints ---------------------------------------- #
@app.get("/sourcing-clients")
def list_sourcing_clients(
    _user: dict = Depends(require_page("sourcing", "job-orders")),
) -> dict:
    from app.db.mongo import get_db
    from app.destination_groups import public_groups

    coll = get_db()["sourcing_clients"]
    items = list(coll.find({}, {"_id": 0}))
    # The agent form's "Job destination countries" choices, with the countries
    # each covers so the form can fold an agent's older single countries into
    # their group. Kept here, beside the rows, so there is one list to edit.
    return {"items": items, "destination_groups": public_groups()}


@app.post("/sourcing-clients")
def create_sourcing_client(client_data: dict, _user: dict = Depends(require_page("sourcing"))) -> dict:
    from app.db.mongo import get_db
    coll = get_db()["sourcing_clients"]
    client_id = client_data.get("id")
    if client_id:
        coll.replace_one({"id": client_id}, client_data, upsert=True)
    else:
        coll.insert_one(client_data)
    return {"status": "ok", "record": client_data}


@app.delete("/sourcing-clients/{client_id}")
def delete_sourcing_client(client_id: str, _user: dict = Depends(require_page("sourcing"))) -> dict:
    from app.db.mongo import get_db
    coll = get_db()["sourcing_clients"]
    coll.delete_one({"id": client_id})
    return {"status": "deleted", "id": client_id}


# ---- Job Orders DB Endpoints --------------------------------------------- #
@app.get("/job-orders")
def list_job_orders(_user: dict = Depends(require_page("job-orders"))) -> dict:
    from app.db.mongo import get_db
    coll = get_db()["job_orders"]
    items = list(coll.find({}, {"_id": 0}))
    return {"items": items}


@app.get("/job-orders/candidate-pool")
def list_job_order_candidate_pool(
    limit: int = Query(default=2000, ge=1, le=2000),
    skip: int = Query(default=0, ge=0),
    _user: dict = Depends(require_page("job-orders")),
) -> Response:
    """Candidates available for requisitions, regardless of current owner.

    A staff member's assigned review queue remains scoped to their allocation.
    Job Orders is a separately granted collaboration surface: someone filling
    a requisition must be able to shortlist a suitable candidate even when a
    different staff member currently owns that candidate's review.

    A page at a time: `total` counts everybody available, so a caller knows
    when there is more to read. The first page carries a `cursor` for
    `GET /job-orders/candidate-pool/changes`.
    """
    cursor = _pool_feed.cursor() if skip == 0 else None
    items = _candidate_pool_rows(limit, skip)
    total = (
        len(items) if skip == 0 and len(items) < limit
        else repo().count(_candidate_pool_query())
    )
    return _json_rows({"total": total, "count": len(items), "items": items, "cursor": cursor})


@app.get("/job-orders/candidate-pool/changes")
def list_job_order_candidate_pool_changes(
    since: str = Query(max_length=64),
    _user: dict = Depends(require_page("job-orders")),
) -> Response:
    """The pool's version of `GET /candidates/changes`.

    A candidate locked to a placement leaves the pool, and is reported as removed.
    """
    return _changes_response(_pool_feed, since)


def _assignable_staff() -> list[dict]:
    """Active staff and managers who sign in to the CRM: id, name, phone and role only."""
    from app.db.users import MANAGER_ROLES, STAFF_ROLE

    people = [
        *users.list_staff(include_inactive=False),
        *users.list_managers(include_inactive=False),
    ]
    items = [
        {
            "id": person.id,
            "name": (person.name or person.email or "").strip(),
            "phone": (person.phone or "").strip(),
            "role": person.role,
        }
        for person in people
        if person.role in (STAFF_ROLE, *MANAGER_ROLES) and person.crm_access is not False
    ]
    items.sort(key=lambda item: item["name"].lower())
    return items


@app.get("/job-orders/assignees")
def list_job_order_assignees(_user: dict = Depends(require_page("job-orders", "sourcing"))) -> dict:
    """Who can handle a Sourcing Hub agent, for the staff dropdowns.

    Active staff and managers who sign in to the CRM, with their phone number,
    and nothing else about them: the Sourcing Hub and Job Orders pages reach
    this without the Staff or Users pages, so it must not hand out what those
    pages guard. (The path is from when job orders had a staff member.)
    """
    return {"items": _assignable_staff()}


class AgentStaffAssignment(BaseModel):
    agent_id: str = Field(min_length=1, max_length=120)
    staff_id: str = Field(min_length=1, max_length=120)


class AgentStaffAssignmentsIn(BaseModel):
    assignments: list[AgentStaffAssignment] = Field(min_length=1, max_length=500)


@app.post("/sourcing-clients/handling-staff")
def assign_agents_handling_staff(
    payload: AgentStaffAssignmentsIn,
    _user: dict = Depends(require_page("sourcing")),
) -> dict:
    """Assign Sourcing Hub agents to the staff members who handle them, several at once.

    Only `handlingStaff` changes on each agent, so nothing else on the record
    is overwritten from a stale screen. The staff member is looked up here, by
    id, among the people the dropdowns offer, and saved as id, name and phone.
    """
    from app.db.mongo import get_db

    staff_by_id = {person["id"]: person for person in _assignable_staff()}
    unknown = sorted({a.staff_id for a in payload.assignments if a.staff_id not in staff_by_id})
    if unknown:
        raise HTTPException(
            status_code=422,
            detail="These staff members cannot be assigned (not found, inactive or without CRM access): "
            + ", ".join(unknown),
        )

    coll = get_db()["sourcing_clients"]
    updated: list[dict] = []
    skipped: list[str] = []
    for assignment in payload.assignments:
        person = staff_by_id[assignment.staff_id]
        staff = {"id": person["id"], "name": person["name"], "phone": person["phone"]}
        record = coll.find_one_and_update(
            {"id": assignment.agent_id, "type": {"$regex": r"^\s*agent\s*$", "$options": "i"}},
            {"$set": {"handlingStaff": staff}},
            projection={"_id": 0},
            return_document=ReturnDocument.AFTER,
        )
        if record is None:
            skipped.append(assignment.agent_id)
        else:
            updated.append(record)
    return {"updated": updated, "skipped": skipped}


@app.post("/job-orders")
def create_job_order(order_data: dict, _user: dict = Depends(require_page("job-orders"))) -> dict:
    from app.db.mongo import get_db
    from app.agent_whatsapp import start_job_order_broadcast

    coll = get_db()["job_orders"]
    order_id = order_data.get("id")
    if order_id:
        # This endpoint upserts, so only a first save is a new job order.
        is_new = coll.find_one({"id": order_id}, {"_id": 1}) is None
        coll.replace_one({"id": order_id}, order_data, upsert=True)
    else:
        is_new = True
        coll.insert_one(order_data)
    if is_new:
        start_job_order_broadcast(order_data)
    return {"status": "ok", "record": order_data}


@app.put("/job-orders/{order_id}")
def update_job_order(order_id: str, order_data: dict, _user: dict = Depends(require_page("job-orders"))) -> dict:
    from app.db.mongo import get_db
    coll = get_db()["job_orders"]
    coll.replace_one({"id": order_id}, order_data, upsert=True)
    return {"status": "updated", "record": order_data}


@app.delete("/job-orders/{order_id}")
def delete_job_order(order_id: str, _user: dict = Depends(require_page("job-orders"))) -> dict:
    from app.db.mongo import get_db
    coll = get_db()["job_orders"]
    coll.delete_one({"id": order_id})
    return {"status": "deleted", "id": order_id}


# ---- Job Orders on the public website ------------------------------------- #
#  adiragroups.com's Current Jobs page reads `GET /public/jobs` — see
#  `app/website_jobs.py`. A poster is uploaded on its own and the order stores
#  the path it comes back with: the screen saves an order whole, so a poster
#  written into it from here would be lost to the next save of a stale copy.
JOB_POSTER_MAX_BYTES = 5 * 1024 * 1024
# JPG and PNG only: the poster is also the picture on the agents' WhatsApp
# message, and WhatsApp's image header takes nothing else (5 MB at most).
_JOB_POSTER_TYPES = {"image/jpeg": "jpg", "image/png": "png"}
# WebP is still served: posters uploaded before the rule above keep working.
_JOB_POSTER_NAME = re.compile(r"^[0-9a-f]{32}\.(jpg|png|webp)$")


def _public_api_base(request: Request) -> str:
    """The address the internet reaches this API at, for posters the website loads.

    `PUBLIC_API_URL` when set. Otherwise the address of this request, preferring
    the proxy's forwarded headers: behind the deployment's reverse proxy the
    socket itself is plain HTTP, and an `http://` image on an HTTPS website is
    mixed content the browser may refuse.
    """
    if settings.public_api_url.strip():
        return settings.public_api_url.strip().rstrip("/")
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip() or request.url.scheme
    host = (
        request.headers.get("x-forwarded-host", "").split(",")[0].strip()
        or request.headers.get("host", "")
        or request.url.netloc
    )
    return f"{proto}://{host}"


@app.get("/public/jobs")
def public_jobs(request: Request) -> Response:
    """Open job orders, as cards for the website's Current Jobs page.

    Unauthenticated: this is the website's own job board. It is read live from
    `job_orders` on every call, so closing an order takes its card down at the
    next page load, and it only ever carries the public fields — never the
    client, the remarks or the candidates (`app/website_jobs.py`). Newest first.
    """
    from app import website_jobs
    from app.db.mongo import get_db

    try:
        orders = list(
            get_db()["job_orders"]
            .find(website_jobs.PUBLISHED_QUERY)
            .sort("_id", -1)
            .limit(500)
        )
    except PyMongoError:
        log.exception("Could not read job orders for the website")
        raise HTTPException(status_code=503, detail="Jobs are temporarily unavailable.") from None
    items = website_jobs.public_jobs(orders, _public_api_base(request))
    return JSONResponse(
        {"items": items, "count": len(items)},
        # A minute at most between closing an order and the card going away,
        # while a busy page is not one database read per visitor.
        headers={"Cache-Control": "public, max-age=60"},
    )


@app.post("/job-orders/posters", status_code=201)
async def upload_job_order_poster(
    file: UploadFile = File(...),
    _user: dict = Depends(require_page("job-orders")),
) -> dict:
    """Store a job poster and return the path the website will load it from."""
    import filetype

    data = await file.read(JOB_POSTER_MAX_BYTES + 1)
    if len(data) > JOB_POSTER_MAX_BYTES:
        raise HTTPException(status_code=413, detail="The poster is larger than 5 MB.")
    kind = filetype.guess(data) if data else None
    extension = _JOB_POSTER_TYPES.get(kind.mime) if kind else None
    if not extension:
        raise HTTPException(status_code=422, detail="The poster must be a JPG or PNG image.")

    name = f"{uuid.uuid4().hex}.{extension}"
    try:
        get_storage_backend().save(f"job-posters/{name}", data, kind.mime)
    except Exception as exc:  # noqa: BLE001 — any storage failure is the same answer to the user
        log.exception("Could not store job poster %s", name)
        raise HTTPException(status_code=503, detail="The poster could not be stored. Try again.") from exc
    return {"url": f"/public/job-posters/{name}", "content_type": kind.mime, "size": len(data)}


@app.get("/public/job-posters/{name}")
def get_job_order_poster(name: str) -> Response:
    """A job poster, for anyone: the website's visitors load it from here.

    Unauthenticated on purpose — a poster is advertising. Only names this API
    generated are accepted, so the route cannot be walked into the rest of the
    storage backend, which holds résumés and identity documents.
    """
    match = _JOB_POSTER_NAME.match(name)
    if not match:
        raise HTTPException(status_code=404, detail="Not found")
    try:
        data = get_storage_backend().load(f"job-posters/{name}")
    except Exception:  # noqa: BLE001 — missing and unreadable look the same from outside
        raise HTTPException(status_code=404, detail="Not found") from None
    media_type = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}[match.group(1)]
    return Response(
        content=data,
        media_type=media_type,
        # The name is new for every upload, so a given address never changes.
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


# --------------------------------------------------------------------------- #
#  B2B Enquiries — the recruiter's side
#
#  A manpower requirement an agent raised over WhatsApp, and what the agency
#  decided to do about it. The bot's own way in is POST /b2b-enquiries down in
#  the integration section; these are the endpoints the screen uses, and they
#  take a staff session.
#
#  The whole list is for accounts granted the B2B Enquiries page. An enquiry
#  carries a company's contact details and its hiring plans, so a user without
#  that page receives the same 404 as an endpoint that does not exist.
#
#  The one exception is work given to them: a request sent through the website is
#  assigned to a staff member on arrival, and a staff member without the page can
#  read those, and change their status and notes. Nothing else.
# --------------------------------------------------------------------------- #


def _b2b_scope(user: dict) -> str | None:
    """Whose enquiries this account is limited to: its own, or None for all."""
    return None if _has_page(user, "b2b-enquiries") else user["id"]


def _b2b_manager(user: dict = Depends(require_page("b2b-enquiries"))) -> dict:
    if user.get("role") == STAFF_ROLE:
        raise HTTPException(status_code=403, detail="Only an admin or a manager can reassign a request")
    return user


def _enquiry_json(doc: dict) -> dict:
    """One enquiry, with its timestamps as ISO strings.

    Mongo hands back `datetime`, the frontend sorts and formats strings, and
    leaving the conversion to whichever encoder happens to run means the same
    field arrives in two shapes depending on the route. Done once, here.
    """
    from datetime import datetime as _dt

    out = {k: v for k, v in doc.items() if k != "_id"}
    for field in ("received_at", "updated_at", "handled_at", "assigned_at"):
        value = out.get(field)
        if isinstance(value, _dt):
            out[field] = value.isoformat()
    # What a screen can use of each file. Where it is stored stays here.
    out["documents"] = {
        kind: {
            "filename": block.get("filename"),
            "mime_type": block.get("mime_type"),
            "size": block.get("size"),
            "received_at": block["received_at"].isoformat()
            if isinstance(block.get("received_at"), _dt) else block.get("received_at"),
        }
        for kind, block in (doc.get("documents") or {}).items()
    }
    return out


class EnquiryPatch(BaseModel):
    """The edits the screen may make. Absent means "leave it alone".

    Every field is optional and `None` is not a value — `update_enquiry` skips
    it. A PATCH that sends only `{"status": "reviewing"}` therefore cannot blank
    the requirement text by omitting it, which is the failure a partial update
    written against a full model produces on its first use.
    """

    model_config = ConfigDict(extra="ignore")

    status: str | None = None
    party_type: str | None = None
    company_name: str | None = None
    contact_name: str | None = None
    phone: str | None = None
    email: str | None = None
    country: str | None = None
    city: str | None = None
    requirement: str | None = None
    job_title: str | None = None
    job_id: str | None = None
    headcount: int | None = None
    destination_country: str | None = None
    salary_budget: str | None = None
    experience_required: str | None = None
    skills: list[str] | None = None
    needed_by: str | None = None
    notes: str | None = None


class EnquiryIn(EnquiryPatch):
    """An enquiry an admin typed in themselves.

    Same fields as the patch, with the one the screen cannot render a row
    without made mandatory. Sourced as `manual` so a phone call logged by hand
    is never mistaken for something the bot heard.
    """

    contact_name: str = Field(min_length=1, max_length=200)


class ConvertEnquiryIn(BaseModel):
    """What the recruiter filled in on the job order before raising it.

    The enquiry supplies the defaults and the recruiter supplies the judgement:
    a title the client will recognise, a real due date, and a headcount they are
    willing to commit to. Sent back here rather than derived, because "40
    welders, before Eid" is not a requisition until somebody has decided what it
    means.
    """

    model_config = ConfigDict(extra="ignore")

    title: str = Field(min_length=1, max_length=200)
    client: str = Field(min_length=1, max_length=200)
    headcount: int = Field(default=1, ge=1)
    salary: str = ""
    skills: list[str] = Field(default_factory=list)
    description: str = ""
    due_date: str = ""
    industry: str = ""
    designation: str = ""
    destination_country: str = ""
    #: "Don't send to agents": raise the order without messaging them.
    skip_agents: bool = False


@app.get("/b2b-enquiries")
def list_b2b_enquiries(
    status: str | None = Query(default=None),
    limit: int = Query(default=500, ge=1, le=2000),
    user: dict = Depends(current_user),
) -> dict:
    """Every enquiry this account may see, newest first, with the per-state counts.

    The counts are computed over the whole collection rather than over the page
    that came back, so the tab that reads "Converted 12" still reads 12 while
    the list is filtered to the four that are new.
    """
    from app.db.b2b_enquiries import STATUSES, list_enquiries, status_counts

    mine = _b2b_scope(user)
    items = [_enquiry_json(doc) for doc in list_enquiries(status=status, staff_id=mine, limit=limit)]
    return {
        "items": items,
        "counts": status_counts(mine),
        "statuses": list(STATUSES),
        "scope": "mine" if mine else "all",
    }


@app.get("/b2b-enquiries/assignees")
def list_b2b_assignees(_user: dict = Depends(_b2b_manager)) -> dict:
    """Who a website request can be given to."""
    return {"items": [{"id": member.id, "name": member.name} for member in users.list_assignable_staff()]}


@app.post("/b2b-enquiries/manual", status_code=201)
def create_manual_b2b_enquiry(payload: EnquiryIn, user: dict = Depends(require_page("b2b-enquiries"))) -> dict:
    """Log an enquiry that arrived some other way — a phone call, an email.

    A separate path from the bot's POST /b2b-enquiries rather than a flag on
    it: that one authenticates a system and this one authenticates a person, and
    the credential is what decides which. Collapsing them would mean a route
    that accepts either, which is a route that accepts the service key for a
    recruiter's action.
    """
    from app.db.b2b_enquiries import record_enquiry

    doc, _created = record_enquiry(payload.model_dump(exclude_none=True), source="manual")
    log.info("B2B enquiry %s logged by %s", doc.get("id"), user.get("email"))
    return {"status": "ok", "enquiry": _enquiry_json(doc)}


@app.get("/b2b-enquiries/{enquiry_id}")
def get_b2b_enquiry(enquiry_id: str, user: dict = Depends(current_user)) -> dict:
    from app.db.b2b_enquiries import get_enquiry

    doc = get_enquiry(enquiry_id, _b2b_scope(user))
    if not doc:
        raise HTTPException(status_code=404, detail="Enquiry not found")
    return _enquiry_json(doc)


@app.get("/b2b-enquiries/{enquiry_id}/documents/{kind}/file")
def download_b2b_document(
    enquiry_id: str, kind: str, user: dict = Depends(current_user)
) -> Response:
    """A company certificate or an identity card the sender gave the bot.

    The card is for administrators only, as it is on a candidate.
    """
    from app.db.b2b_enquiries import get_enquiry
    from app.services import enquiry_documents, identity_files

    doc = get_enquiry(enquiry_id, _b2b_scope(user))
    if not doc:
        raise HTTPException(status_code=404, detail="Enquiry not found")
    if kind in enquiry_documents.RESTRICTED_KINDS and user.get("role") != ADMIN_ROLE:
        raise HTTPException(
            status_code=403,
            detail="An identity card can only be opened by an administrator.",
        )
    block = (doc.get("documents") or {}).get(kind)
    if not block:
        raise HTTPException(status_code=404, detail="This document was not received")

    try:
        data = enquiry_documents.load(block)
    except identity_files.IdentityFileMissing as exc:
        log.warning("The %s of B2B enquiry %s is not in storage: %s", kind, enquiry_id, exc)
        raise HTTPException(status_code=404, detail="The file is no longer in storage") from exc
    except identity_files.IdentityFileUnavailable as exc:
        log.warning("The %s of B2B enquiry %s could not be read: %s", kind, enquiry_id, exc)
        raise HTTPException(
            status_code=503, detail="The file could not be read just now. Try again."
        ) from exc
    return _attachment_response(data, block.get("mime_type"), block.get("filename") or kind)


@app.patch("/b2b-enquiries/{enquiry_id}")
def update_b2b_enquiry(
    enquiry_id: str, payload: EnquiryPatch, user: dict = Depends(current_user)
) -> dict:
    """Edit an enquiry, or move it along.

    `converted` is refused here — it means a job order exists, and the only way
    to make that true is to convert the enquiry, which writes the order's id at
    the same time. A status that claims an order nothing points at is a dead end
    on the screen and a job somebody raises twice.
    """
    from app.db.b2b_enquiries import update_enquiry

    mine = _b2b_scope(user)
    # Without the page, the request's own details are not theirs to rewrite.
    changes = payload.model_dump(exclude_none=True, include={"status", "notes"} if mine else None)
    # Who moved it. Recorded from the session rather than accepted from the
    # body: an audit field a caller can set is not one.
    if changes.get("status") in ("reviewing", "closed"):
        changes.setdefault("handled_by", user.get("email") or "")

    try:
        doc = update_enquiry(enquiry_id, changes, staff_id=mine)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not doc:
        raise HTTPException(status_code=404, detail="Enquiry not found")
    return {"status": "ok", "enquiry": _enquiry_json(doc)}


class AssignEnquiryIn(BaseModel):
    staff_id: str


@app.post("/b2b-enquiries/{enquiry_id}/assign")
def assign_b2b_enquiry(
    enquiry_id: str, payload: AssignEnquiryIn, user: dict = Depends(_b2b_manager)
) -> dict:
    """Give a website request to another staff member. The others have no owner."""
    from app.db.b2b_enquiries import announce, assign_enquiry, describe_sender, get_enquiry

    before = get_enquiry(enquiry_id)
    if not before:
        raise HTTPException(status_code=404, detail="Enquiry not found")
    if before.get("source") != "website":
        raise HTTPException(status_code=409, detail="Only requests from the website have an owner")
    member = next((m for m in users.list_assignable_staff() if m.id == payload.staff_id), None)
    if not member:
        raise HTTPException(status_code=422, detail="Choose an active staff member")

    doc = assign_enquiry(enquiry_id, member)
    if not doc:
        raise HTTPException(status_code=404, detail="Enquiry not found")
    if before.get("assigned_staff_id") != member.id:
        announce(
            doc,
            f"Employer request from {describe_sender(doc)} was given to you by {user.get('name') or 'an admin'}.",
            users=users,
            previous=before.get("assigned_staff_id"),
        )
        log.info("B2B enquiry %s given to %s by %s", enquiry_id, member.id, user.get("id"))
    return {"status": "ok", "enquiry": _enquiry_json(doc)}


@app.post("/b2b-enquiries/{enquiry_id}/convert", status_code=201)
def convert_b2b_enquiry(
    enquiry_id: str, payload: ConvertEnquiryIn, user: dict = Depends(require_page("b2b-enquiries"))
) -> dict:
    """Turn an enquiry into a job order the agency has committed to.

    The order is written first and the enquiry is stamped second. That order
    matters: an order that exists while the enquiry still reads `new` is a
    visible inconsistency a recruiter can resolve by looking at the Job Orders
    screen, whereas an enquiry marked `converted` pointing at an order that was
    never written is a dead end with nothing behind it.

    Converting twice is refused. The second call would raise a second
    requisition for one vacancy, and the recruiter who made it would have no way
    of knowing — both orders look real.
    """
    from app.db.b2b_enquiries import get_enquiry, mark_converted
    from app.db.mongo import get_db

    enquiry = get_enquiry(enquiry_id)
    if not enquiry:
        raise HTTPException(status_code=404, detail="Enquiry not found")
    if enquiry.get("converted_job_order_id"):
        raise HTTPException(
            status_code=409,
            detail=(
                "This enquiry was already converted into job order "
                f"{enquiry['converted_job_order_id']}."
            ),
        )

    order_id = f"JO-{uuid.uuid4().hex[:8].upper()}"
    order = {
        "id": order_id,
        "title": payload.title.strip(),
        "client": payload.client.strip(),
        "headcount": payload.headcount,
        "salary": payload.salary.strip(),
        "skills": [s.strip() for s in payload.skills if s.strip()],
        "description": payload.description.strip(),
        "dueDate": payload.due_date.strip(),
        "status": "OPEN",
        "industry": payload.industry.strip(),
        "designation": payload.designation.strip(),
        "destinationCountry": payload.destination_country.strip(),
        "fulfilledCount": 0,
        "shortlistedCandidateIds": [],
        "rejectedCandidateIds": [],
        # Where this requisition came from, so the Job Orders screen can point
        # back at the conversation that produced it.
        "sourceEnquiryId": enquiry_id,
        **({"skipAgents": True} if payload.skip_agents else {}),
    }
    get_db()["job_orders"].insert_one(dict(order))
    order.pop("_id", None)

    updated = mark_converted(enquiry_id, order_id, handled_by=user.get("email") or "")
    log.info(
        "B2B enquiry %s converted into job order %s by %s",
        enquiry_id,
        order_id,
        user.get("email"),
    )

    from app.agent_whatsapp import start_job_order_broadcast

    start_job_order_broadcast(order)

    return {
        "status": "ok",
        "job_order": order,
        "enquiry": _enquiry_json(updated) if updated else None,
    }


@app.delete("/b2b-enquiries/{enquiry_id}")
def delete_b2b_enquiry(enquiry_id: str, user: dict = Depends(require_page("b2b-enquiries"))) -> dict:
    """Remove an enquiry outright — a duplicate, or a wrong number.

    Deletion, not closure. `closed` is the answer for an enquiry that was real
    and came to nothing, and it is the one a recruiter almost always wants: it
    keeps the record of what was asked for. This is for the enquiries that
    should never have been filed.
    """
    from app.db.b2b_enquiries import delete_enquiry, get_enquiry
    from app.services import enquiry_documents

    doc = get_enquiry(enquiry_id)
    if not doc or not delete_enquiry(enquiry_id):
        raise HTTPException(status_code=404, detail="Enquiry not found")
    enquiry_documents.discard_all(doc)
    log.info("B2B enquiry %s deleted by %s", enquiry_id, user.get("email"))
    return {"status": "deleted", "id": enquiry_id}


# --------------------------------------------------------------------------- #
#  Staff Administration
# --------------------------------------------------------------------------- #
class CreateStaffRequest(BaseModel):
    email: str
    password: str
    name: str | None = None
    keywords: list[str] = Field(default_factory=list)
    # Capped rather than pattern-matched: a country code, spaces, an extension
    # and a second number for the same person all have to fit, and the console
    # only ever displays this or dials it.
    phone: str = Field(default="", max_length=40)


class UpdateStaffRequest(BaseModel):
    email: str | None = None
    name: str | None = None
    keywords: list[str] | None = None
    active: bool | None = None
    password: str | None = None
    phone: str | None = Field(default=None, max_length=40)


@app.get("/staff")
def list_staff(
    include_inactive: bool = Query(True),
    _admin: dict = Depends(require_page("staff")),
) -> dict:
    staff_items = users.list_staff(include_inactive=include_inactive)
    return {
        "count": len(staff_items),
        # `desk` lets the assignment dialog say which desk each person works,
        # so a cross-desk pick is visible before the server refuses it.
        "items": [
            {**with_branch(u, u.to_public()), "desk": desk_for_staff(u)}
            for u in staff_items
        ],
        "branches": _branch_names(),
    }


@app.get("/staff/workload")
def staff_workload(_admin: dict = Depends(require_page("staff"))) -> dict:
    """The workload matrix: one row per staff member or manager, plus totals.

    Every account, deactivated ones included. It used to be the active roster
    only, which meant a deactivated colleague's queue was in no row and in no
    total — the console could neither show that work nor offer to reactivate
    the account holding it, and the candidate pool silently under-reported by
    however much they were carrying. `active` is on each row, so the console
    still knows which accounts new profiles may be routed to.

    `orphaned` is counted against the same whole roster: a deactivated staff
    member still owns their work, so only profiles pointing at an account that
    is gone are unreachable, and nothing but a rebalance brings those back.
    """
    repository = repo()
    # Managers can retain candidate queues after a role change. Keep them in
    # the visible roster while new-profile allocation remains staff-only.
    everyone = users.list_employees(include_inactive=True)
    assignable = [
        member for member in users.list_staff(include_inactive=False)
        if getattr(member, "crm_access", True)
    ]

    # Give an owner to anything ingested while the roster was empty, without
    # waiting to be asked. Deliberately `allocate_unassigned` and not
    # `rebalance_all`: reading this screen must not move work that already
    # belongs to someone, and a full re-level on every page load did exactly
    # that — a staff member's queue could change while they were working it,
    # because an admin opened a dashboard.
    if assignable and repository.unassigned_count() > 0:
        try:
            allocate_unassigned(repo=repository, users=users)
        except Exception as exc:  # noqa: BLE001
            log.warning("Auto-allocation on staff workload fetch failed: %s", exc)

    by_id = {member.id: member for member in everyone}
    items = [with_branch(by_id[row["id"]], row) for row in repository.staff_workload(everyone)]
    roster_ids = [member.id for member in everyone]
    return {
        "items": items,
        "branches": _branch_names(),
        # The whole employee roster, deactivated accounts included. Orphan
        # detection must recognise retained ownership by staff and managers.
        "roster_ids": roster_ids,
        "totals": {
            # Active visible team members; allocation itself remains staff-only.
            "staff": len([member for member in everyone if member.active]),
            "assigned": sum(row["assigned"] for row in items),
            "evaluated": sum(row["evaluated"] for row in items),
            "unassigned": repository.unassigned_count(),
            "orphaned": repository.orphaned_count(roster_ids),
        },
    }


@app.post("/staff")
def create_staff(
    payload: CreateStaffRequest, _admin: dict = Depends(require_page("staff"))
) -> dict:
    """Add a staff account to the roster. Nothing is reallocated.

    Creating an account used to re-level the whole collection on the spot. It no
    longer does: adding a colleague is a roster change, and an admin doing it at
    9am should not thereby reshuffle queues that people are part-way through.
    The new account starts empty and receives its share through the normal
    least-loaded rule as résumés arrive; moving the existing pile is the
    Rebalance control, which is explicit and says what it did.
    """
    try:
        user = users.create_staff(
            email=payload.email,
            password=payload.password,
            name=payload.name,
            keywords=payload.keywords,
            phone=payload.phone,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    log.info(
        "Created staff account %s (%s); existing allocations left untouched",
        user.name, user.email,
    )
    return {"staff": user.to_public()}


def _hand_over_if_gone(user) -> None:
    """Website queries and employer requests go to somebody who can work them.

    Unlike candidates, which stay with a deactivated account, a question nobody
    is reading has a person waiting at the other end of it.
    """
    if user.active and user.crm_access:
        return
    _hand_over_work(user.id)


def _hand_over_work(staff_id: str) -> None:
    from app.assignment.handover import hand_over_open_work

    hand_over_open_work(staff_id, users=users)


@app.patch("/staff/{staff_id}")
def update_staff(
    staff_id: str, payload: UpdateStaffRequest, _admin: dict = Depends(require_page("staff"))
) -> dict:
    try:
        user = users.update_staff(
            staff_id,
            email=payload.email,
            name=payload.name,
            keywords=payload.keywords,
            active=payload.active,
            password=payload.password,
            phone=payload.phone,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not user:
        raise HTTPException(status_code=404, detail="Staff account not found")

    # Deactivating no longer re-levels the collection. A deactivated account can
    # still sign in and still owns its queue — "receives nothing new" is the
    # whole of what deactivation means — so pulling their unread profiles out
    # from under them contradicted both the console's own wording and the rule
    # that rebalancing is an explicit act.
    _hand_over_if_gone(user)
    return {"staff": user.to_public()}


@app.delete("/staff/{staff_id}")
def delete_staff(
    staff_id: str,
    rebalance: bool = Query(True),
    _admin: dict = Depends(require_page("staff")),
) -> dict:
    """Remove a staff account and deal with the queue it leaves behind.

    Splits that queue rather than re-levelling the whole collection: unviewed
    profiles go straight to the least-loaded remaining staff, while anything
    already read or judged is left orphaned so its evaluation survives. The
    admin console reports the orphans and re-homes them on request.

    `rebalance=false` skips the redistribution entirely, leaving the whole queue
    orphaned — for an admin who wants to place it by hand.
    """
    if rebalance and not _has_action(_admin, "reallocate-candidates"):
        raise HTTPException(status_code=404, detail="Not found")

    deleted = users.delete_staff(staff_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Staff account not found")

    outcome = (
        redistribute_from_staff(staff_id, repo=repo(), users=users, actor=_admin)
        if rebalance
        else {"reallocated": 0, "orphaned": repo().count({"assigned_staff_id": staff_id})}
    )
    _hand_over_work(staff_id)
    return {
        "status": "deleted",
        "id": staff_id,
        "reallocated": outcome.get("reallocated", 0),
        "orphaned": outcome.get("orphaned", 0),
    }


# --------------------------------------------------------------------------- #
#  Allocation
# --------------------------------------------------------------------------- #
class AssignRequest(BaseModel):
    staff_id: str
    remarks: str = Field(default="", max_length=1000)
    #: A new destination for the candidate, set in the same step. This is how an
    #: admin hands a candidate to someone on another desk — "interested in
    #: Singapore only, give them to the Singapore desk" — without leaving the
    #: dialog. It runs the audited move `POST /candidates/{id}/reassign` makes,
    #: so the desk rule is not bypassed: the destination moves, with a reason,
    #: and the owner then belongs to the desk that destination needs.
    destination_country: str | None = Field(default=None, max_length=100)


def _desk_mismatch_detail(member, profile) -> str:
    """Why `member` cannot take this candidate, and what would let them."""
    who = member.name or member.email or "This staff member"
    desk = DESK_LABELS.get(desk_for_staff(member), "another desk")
    country = (getattr(profile, "destination_country", None) or "").strip()
    if not country:
        return (
            f"{who} works the {desk}, and this candidate has no destination country "
            "yet. Set the destination country to move them to that desk."
        )
    return (
        f"{who} works the {desk}, but this candidate's destination is {country}. "
        "Change the destination country to move them across desks."
    )


def _announce_assignment(candidate_id: str, record, member) -> bool:
    """Tell the new owner, in the CRM and on WhatsApp. True if the bot took it."""
    notify_candidate_assigned(
        member.id,
        {
            "id": candidate_id,
            "full_name": record.profile.full_name if record else None,
            "email": record.profile.email if record else None,
        },
        staff_name=member.name,
        relay_whatsapp=False,
    )
    return relay_assignment(candidate_id, member.id)


@app.post("/candidates/{candidate_id}/assign")
def assign_candidate_route(
    candidate_id: str,
    payload: AssignRequest,
    _admin: dict = Depends(require_action("reallocate-candidates")),
) -> dict:
    member = users.get(payload.staff_id)
    if not member or not member.active or (
        member.role != STAFF_ROLE and member.id not in {m.id for m in users.list_assignable_staff()}
    ):
        raise HTTPException(status_code=400, detail="Target staff member is not active")

    repository = repo()
    record = repository.get(candidate_id)
    if not record:
        raise HTTPException(status_code=404, detail="Candidate not found")

    remarks = payload.remarks.strip()
    new_country = (payload.destination_country or "").strip()
    old_country = (record.profile.destination_country or "").strip()
    if new_country and new_country.casefold() != old_country.casefold():
        if not remarks:
            raise HTTPException(
                status_code=422,
                detail="Add a remark saying why the destination country is changing.",
            )
        # Same owner: only the destination moves, and their review is left
        # alone — exactly the "unchanged" rule below, for the same reason.
        keeps_owner = record.assigned_staff_id == member.id
        moved = reassign_candidate(
            candidate_id,
            ReassignmentRequest(
                destination_country=new_country,
                staff_id=None if keeps_owner else member.id,
                keep_current_owner=keeps_owner,
                reason=remarks,
            ),
            actor=_admin,
        )
        destination = moved["reassignment"]["to_country"]
        if keeps_owner:
            return {
                "status": "unchanged",
                "candidate_id": candidate_id,
                "assigned_staff_id": member.id,
                "assigned_staff_name": member.name,
                "destination_country": destination,
                "destination_changed": True,
            }
        return {
            "status": "assigned",
            "candidate_id": candidate_id,
            "assigned_staff_id": member.id,
            "assigned_staff_name": member.name,
            "destination_country": destination,
            "destination_changed": True,
            "whatsapp_notified": _announce_assignment(candidate_id, record, member),
        }

    if not is_staff_eligible(member, record.profile):
        raise HTTPException(status_code=400, detail=_desk_mismatch_detail(member, record.profile))

    # Assigning somebody the candidate they already hold is not an assignment.
    # Two things follow from letting it through, and both are destructive:
    # `assign` clears `viewed_at` and the verdict, so a double-click on the
    # button throws away the evaluation that person just wrote; and the
    # notification goes out a second time for work they were told about the
    # first time. Ownership did not change, so nothing happens.
    if record.assigned_staff_id == member.id:
        return {
            "status": "unchanged",
            "candidate_id": candidate_id,
            "assigned_staff_id": member.id,
            "assigned_staff_name": member.name,
        }

    event = {
        "from_staff_id": record.assigned_staff_id,
        "from_staff_name": record.assigned_staff_name,
        "to_staff_id": member.id,
        "to_staff_name": member.name,
        "by_user_id": _admin.get("id"),
        "by_user_name": _admin.get("name") or _admin.get("email"),
        "remarks": remarks,
        "reason": "manual_reassignment",
    }
    repository.assign(
        candidate_id, member.id, member.name, assignment_event=event, manual=True
    )
    whatsapp_notified = _announce_assignment(candidate_id, record, member)
    return {
        "status": "assigned",
        "candidate_id": candidate_id,
        "assigned_staff_id": member.id,
        "assigned_staff_name": member.name,
        "whatsapp_notified": whatsapp_notified,
    }


# --------------------------------------------------------------------------- #
#  Cross-country / office reassignment
#
#  Ordinary allocation keeps a candidate on the desk their destination belongs
#  to, and `POST /candidates/{id}/assign` refuses to break that. It should: a
#  Singapore profile landing on a Gulf recruiter's queue by accident is the
#  mistake the rule exists to catch.
#
#  But a candidate who cannot continue with Singapore and asks for Europe is not
#  an accident, and the desk rule used to leave nowhere for that to go — the
#  only way through was to edit the destination country on the profile until the
#  eligibility check happened to pass, which changed the record with no statement
#  of why and no trail.
#
#  So this is a separate, deliberate operation: it moves destination, office and
#  owner together, demands a reason, and records both sides of every move.
# --------------------------------------------------------------------------- #
class ReassignmentRequest(BaseModel):
    #: Where the candidate is going. Validated against the active country list.
    destination_country: str = Field(min_length=1, max_length=100)
    #: Which of our offices takes them on. Optional: not every agency splits
    #: work by office, and an unset office is left unset rather than guessed.
    office_id: str | None = None
    #: The staff member who will own the review. Optional: left unset, the
    #: candidate is routed to the desk that handles the new destination and
    #: given to whoever there is holding the fewest — which is what "move this
    #: candidate to Europe" normally means.
    staff_id: str | None = None
    #: Set true to move the destination and leave ownership exactly as it is.
    #: For a correction to the country that should not disturb a review already
    #: under way.
    keep_current_owner: bool = False
    #: Required. A reassignment without a reason is an unexplained change to
    #: somebody's file.
    reason: str = Field(min_length=1, max_length=1000)


@app.post("/candidates/{candidate_id}/reassign")
def reassign_candidate(
    candidate_id: str,
    payload: ReassignmentRequest,
    actor: dict = Depends(current_user),
) -> dict:
    """Move a candidate between countries, offices and desks, deliberately.

    Who may do this
    ---------------
    A staff member may change the destination of a candidate **they own**. They
    are the one on the phone when somebody says they can no longer go to
    Singapore and would like Europe, and making them find an administrator to
    record it is how a CRM ends up out of date. `_owned_or_404` scopes them to
    their own queue exactly as every other candidate route does.

    Moving somebody *else's* candidate is reallocation, and still needs the
    `reallocate-candidates` action — that boundary is unchanged.

    Where the candidate lands
    -------------------------
    Changing the destination changes the desk responsible for it, so unless a
    specific owner is named the candidate is routed to the desk that handles the
    new country and given to whoever there is holding the fewest. A staff member
    who moves a candidate to a country their desk does not cover is therefore
    handing them over, which is the point: the candidate follows the work.
    """
    from app.db.taxonomy import get_office, list_countries

    repository = repo()
    record = repository.get(candidate_id)
    if not record:
        raise HTTPException(status_code=404, detail="Candidate not found")

    owns_it = record.assigned_staff_id == actor.get("id")
    if not owns_it and not _has_action(actor, "reallocate-candidates"):
        # 404 rather than 403, matching `_owned_or_404`: a staff member must not
        # be able to tell another person's candidate from one that never existed.
        raise HTTPException(status_code=404, detail="Candidate not found")

    requested = payload.destination_country.strip().casefold()
    country = next(
        (
            row
            for row in list_countries(active_only=True)
            if requested in {
                str(row.get("id") or "").casefold(),
                str(row.get("name") or "").casefold(),
            }
        ),
        None,
    )
    if not country:
        raise HTTPException(status_code=422, detail="Select an active destination country.")

    office = None
    if payload.office_id:
        office = get_office(payload.office_id)
        if not office or not office.get("active", True):
            raise HTTPException(status_code=422, detail="Select an active office.")

    member = None
    auto_routed = False
    if payload.staff_id:
        member = users.get(payload.staff_id)
        if not member or member.role not in EMPLOYEE_ROLES or not member.active:
            raise HTTPException(status_code=400, detail="Target staff member is not active")
    elif not payload.keep_current_owner:
        # Nobody named, so the destination decides. Excluding the current owner
        # means a handover actually hands over when somebody else can take it.
        member = pick_owner_for_destination(
            str(country.get("name") or ""),
            repo=repository,
            users=users,
            exclude_staff_id=record.assigned_staff_id,
        )
        auto_routed = member is not None
        if member and member.id == record.assigned_staff_id:
            # The desk's only recruiter is the one who already holds them: the
            # destination moved, ownership did not, and saying so is clearer
            # than reporting a reassignment to the same person.
            member, auto_routed = None, False

    previous = {
        "country": record.profile.destination_country,
        "office_id": record.office_id,
        "office_name": record.office_name,
        "desk": desk_for_candidate(record.profile),
        "staff_id": record.assigned_staff_id,
        "staff_name": record.assigned_staff_name,
    }
    new_country_name = str(country.get("name") or "")
    # The desk the candidate now belongs to follows their destination. Where a
    # specific owner was named, theirs is the desk that actually holds them, and
    # the two are allowed to differ — that is the whole point of an override.
    new_desk = desk_for_staff(member) if member else desk_for_candidate(
        {"destination_country": new_country_name}
    )
    now = utcnow()
    event = {
        "type": "reassignment",
        "from_country": previous["country"],
        "to_country": new_country_name,
        "from_office_id": previous["office_id"],
        "from_office_name": previous["office_name"],
        "to_office_id": office.get("id") if office else None,
        "to_office_name": office.get("name") if office else None,
        "from_desk": previous["desk"],
        "to_desk": new_desk,
        "from_staff_id": previous["staff_id"],
        "from_staff_name": previous["staff_name"],
        "to_staff_id": member.id if member else previous["staff_id"],
        "to_staff_name": member.name if member else previous["staff_name"],
        # Two different facts, both worth keeping. `desk_changed` says the
        # candidate moved between desks at all — the Singapore desk handed them
        # to the general one. `desk_override` says the new owner is not on the
        # desk their new destination belongs to, which is the rule ordinary
        # allocation refuses to break and the reason this route exists. A move
        # can change desks without overriding anything, which is the ordinary
        # case: a Europe-bound candidate going to a Europe recruiter.
        "desk_changed": previous["desk"] != new_desk,
        # How the new owner was chosen: named by the actor, or picked by the
        # destination. A reader six months later should not have to guess which.
        "auto_routed": auto_routed,
        "desk_override": bool(member) and not is_staff_eligible(
            member, {"destination_country": new_country_name}
        ),
        "by_user_id": actor.get("id"),
        "by_user_name": actor.get("name") or actor.get("email"),
        "reason": payload.reason.strip(),
        "at": now,
    }

    # The new destination leads the preference list, and the countries the
    # candidate also named are kept behind it. `destination_country` is that
    # list's head everywhere else, and a reassignment that moved one without the
    # other would leave the profile screen showing a destination the preference
    # row contradicts.
    reassigned_countries = [new_country_name] + [
        name
        for name in (record.profile.destination_countries or [])
        if name and name.casefold() != new_country_name.casefold()
    ]

    updates: dict = {
        "profile.destination_country": new_country_name,
        "profile.destination_countries": reassigned_countries,
        "office_id": office.get("id") if office else record.office_id,
        "office_name": office.get("name") if office else record.office_name,
        "updated_at": now,
    }
    if member:
        # A new owner starts a fresh review, exactly as `assign` does: the
        # previous reviewer's verdict was about a different placement.
        updates.update(
            assigned_staff_id=member.id,
            assigned_staff_name=member.name,
            assigned_at=now,
            viewed_at=None,
            evaluation_status="pending",
            evaluation_score=None,
            evaluated_at=None,
            evaluated_by=None,
            callback_at=None,
            latest_assignment_remark=payload.reason.strip(),
            # A chosen owner — named or routed by this deliberate move — is not
            # for the balancer to undo.
            manually_assigned=True,
        )

    updated = repository.record_reassignment(candidate_id, event, updates)
    if not updated:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return {
        "status": "reassigned",
        "candidate_id": candidate_id,
        "reassignment": {**event, "at": now.isoformat()},
        "candidate": updated.model_dump(mode="json"),
    }


@app.get("/offices")
def list_office_rows(
    active_only: bool = Query(default=True),
    _user: dict = Depends(current_user),
) -> dict:
    """The offices a candidate can be assigned to."""
    from app.db.taxonomy import list_offices

    items = list_offices(active_only=active_only)
    return {"items": items, "count": len(items)}


@app.post("/offices", status_code=201)
def create_office(payload: dict, _admin: dict = Depends(require_admin)) -> dict:
    from app.db.taxonomy import office_doc, upsert_office

    name = str(payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="An office needs a name.")
    return {"status": "saved", "office": upsert_office(
        office_doc(name=name, country=str(payload.get("country") or ""), created_by=_admin.get("id", ""))
    )}


@app.delete("/offices/{office_id}")
def retire_office(office_id: str, _admin: dict = Depends(require_admin)) -> dict:
    from app.db.taxonomy import delete_office

    if not delete_office(office_id):
        raise HTTPException(status_code=404, detail="Office not found")
    return {"status": "retired", "id": office_id}


@app.post("/candidates/{candidate_id}/auto-assign")
def auto_assign_candidate(
    candidate_id: str,
    _admin: dict = Depends(require_action("reallocate-candidates")),
) -> dict:
    repository = repo()
    record = repository.get(candidate_id)
    if not record:
        raise HTTPException(status_code=404, detail="Candidate not found")

    result = assign_candidate(candidate_id, record.profile, repo=repository)
    if not result.assigned:
        raise HTTPException(status_code=409, detail="No active staff member to assign to")

    notify_candidate_assigned(
        result.staff_id,
        {"id": candidate_id, "full_name": record.profile.full_name, "email": record.profile.email},
        staff_name=result.staff_name,
    )
    return result.to_public()


@app.post("/candidates/rebalance")
def rebalance_candidates(
    _admin: dict = Depends(require_action("reallocate-candidates")),
) -> dict:
    """Level untouched profiles across the roster. Reviewed work stays put."""
    result = rebalance_all(actor=_admin)
    if result.get("status") == "error":
        raise HTTPException(status_code=409, detail=result.get("detail"))
    return result


@app.post("/candidates/rehome-orphans")
def rehome_orphaned_candidates(
    _admin: dict = Depends(require_action("reallocate-candidates")),
) -> dict:
    """Re-home profiles stranded on a deleted account, verdicts intact.

    Separate from `/candidates/rebalance` because it does the opposite thing to
    the same rows: a rebalance refuses to move reviewed profiles, and every
    orphan is reviewed — that is why it was orphaned instead of reallocated when
    the account was deleted. Only this endpoint can clear them.
    """
    result = rehome_orphans(repo=repo(), users=users, actor=_admin)
    if result.get("status") == "error":
        raise HTTPException(status_code=409, detail=result.get("detail"))
    return result


# --------------------------------------------------------------------------- #
#  Evaluation (the staff workspace)
# --------------------------------------------------------------------------- #
class EvaluationRequest(BaseModel):
    status: str = Field(description="One of " + ", ".join(EVALUATION_STATUSES))
    score: int | None = Field(default=None, ge=1, le=5, description="Star rating, 1-5.")
    notes: str | None = None


class CandidateSubmissionRequest(BaseModel):
    target_type: Literal["company", "associate"]
    target_name: str = Field(min_length=1, max_length=200)
    job_order_id: str | None = None
    notes: str = Field(default="", max_length=1000)


class CandidateInterviewRequest(BaseModel):
    status: Literal["scheduled", "completed", "pending", "unavailable"]
    interview_at: datetime | None = None
    notes: str = Field(min_length=1, max_length=1000)


class CandidateOutcomeRequest(BaseModel):
    status: Literal["selected", "on_hold", "rejected", "offer_declined"]
    notes: str = Field(min_length=1, max_length=1000)


class CandidateOfferRequest(BaseModel):
    status: Literal["issued", "accepted", "declined"]
    notes: str = Field(min_length=1, max_length=1000)


def _recruitment_or_404(candidate_id: str, user: dict):
    """Require ownership for staff pipeline changes, independently of reads."""
    _owned_or_404(candidate_id, user)
    record = repo().get(candidate_id)
    if not record:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return record


def _reject_if_placed(record) -> None:
    """A committed placement is not edited by the ordinary pipeline actions.

    Somebody who has accepted an offer is spoken for. Recording a submission, an
    interview or an outcome against them is either a mistake or a decision that
    the placement has fallen through -- and the second has its own door,
    ``POST /candidates/{id}/offer`` with ``declined``, which says so explicitly
    and is the only thing allowed to release the lock.
    """
    if record.placement_locked:
        raise HTTPException(
            status_code=409,
            detail=(
                "This candidate has accepted an offer and is locked to that "
                "placement. Record the offer as declined first if the placement "
                "has fallen through."
            ),
        )


def _actor(user: dict) -> dict:
    return {"actor_id": user["id"], "actor_name": user.get("name") or user.get("email")}


#: Fields that point at the company a candidate is currently with. Cleared
#: together when they are released, so a candidate back in the pool does not
#: keep surfacing on the submission list of the company that passed on them.
_ENGAGEMENT_FIELDS = {
    "submission_target_type": None,
    "submission_target_name": None,
    "submission_date": None,
    "job_order_id": None,
    "interview_status": None,
    "interview_at": None,
}


@app.post("/candidates/{candidate_id}/submit")
def submit_candidate(candidate_id: str, payload: CandidateSubmissionRequest, user: dict = Depends(require_page("job-orders"))) -> dict:
    """Forward a reviewed candidate to a company or an associate."""
    record = _recruitment_or_404(candidate_id, user)
    _reject_if_placed(record)
    # A candidate submitted against a job order is mapped to it. They cannot go
    # to a second order until they are unsubmitted or the first client passes.
    if _mapped_job_order(record) and record.job_order_id != payload.job_order_id:
        raise HTTPException(
            status_code=409,
            detail=(
                f"This candidate is already submitted to job order {record.job_order_id}"
                f"{f' ({record.submission_target_name})' if record.submission_target_name else ''}. "
                "Unsubmit them there first."
            ),
        )
    # Submitting the same person to the same target again is a double-click or a
    # second pair of hands, not a second submission.
    already_submitted = (
        record.recruitment_status in {"submitted_to_company", "submitted_to_associate"}
        and record.submission_target_type == payload.target_type
        and (record.submission_target_name or "").strip().casefold()
        == payload.target_name.strip().casefold()
    )
    if already_submitted:
        when = f" on {record.submission_date:%d %b %Y}" if record.submission_date else ""
        raise HTTPException(
            status_code=409,
            detail=f"This candidate was already submitted to {payload.target_name}{when}.",
        )

    now = utcnow()
    label = "company" if payload.target_type == "company" else "associate"
    updates: dict = {
        "recruitment_status": f"submitted_to_{label}",
        "submission_target_type": payload.target_type,
        "submission_target_name": payload.target_name,
        "submission_date": now,
        "interview_status": "pending",
        "job_order_id": payload.job_order_id,
    }
    # A new engagement starts the Mapped Candidates steps afresh. Answers kept
    # for this same order (a second target on one order) carry on; a closed
    # mapping or one for a different order is history, not a head start.
    pipeline = record.mapping_pipeline or {}
    if pipeline.get("closed_at") or pipeline.get("job_order_id") != payload.job_order_id:
        updates["mapping_pipeline"] = None
    updated = repo().record_recruitment_event(
        candidate_id,
        {"type": "submitted", "target_type": payload.target_type,
         "target_name": payload.target_name, "job_order_id": payload.job_order_id,
         "notes": payload.notes, **_actor(user)},
        updates,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return updated.model_dump(mode="json")


class CandidateUnsubmitRequest(BaseModel):
    job_order_id: str = Field(min_length=1)
    notes: str = Field(default="", max_length=1000)


#: Statuses that mean "sent to the client, nothing further has happened yet".
_SUBMITTED_STATUSES = {"submitted_to_company", "submitted_to_associate"}


def _mapped_job_order(record) -> str | None:
    """The job order this candidate is currently committed to, if any."""
    if record.job_order_id and (record.recruitment_status or "available") != "available":
        return record.job_order_id
    return None


@app.post("/candidates/{candidate_id}/unsubmit")
def unsubmit_candidate(candidate_id: str, payload: CandidateUnsubmitRequest, user: dict = Depends(require_page("job-orders"))) -> dict:
    """Take back a submission made against a job order.

    Only while it is still just a submission: once an interview, outcome or
    offer has been recorded, the client has acted on it and that history is
    changed through those actions instead.
    """
    record = _recruitment_or_404(candidate_id, user)
    _reject_if_placed(record)
    if _mapped_job_order(record) != payload.job_order_id:
        raise HTTPException(status_code=409, detail="This candidate is not submitted to this job order.")
    if record.recruitment_status not in _SUBMITTED_STATUSES:
        raise HTTPException(
            status_code=409,
            detail="The client has already moved this candidate on (interview or outcome recorded); it can no longer be unsubmitted.",
        )
    # An unsubmit says the mapping should not have happened, so its steps go
    # with it rather than lingering as a closed row.
    updated = repo().record_recruitment_event(
        candidate_id,
        {"type": "unsubmitted", "job_order_id": payload.job_order_id,
         "target_name": record.submission_target_name, "notes": payload.notes, **_actor(user)},
        {"recruitment_status": "available", "mapping_pipeline": None, **_ENGAGEMENT_FIELDS},
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return updated.model_dump(mode="json")


@app.post("/candidates/{candidate_id}/interview")
def update_candidate_interview(candidate_id: str, payload: CandidateInterviewRequest, user: dict = Depends(require_page("job-orders"))) -> dict:
    """Track one interview: scheduled, completed, still pending or unavailable."""
    record = _recruitment_or_404(candidate_id, user)
    _reject_if_placed(record)
    # Scheduled, pending and unavailable all mean the same thing for the
    # pipeline: the candidate is with a company and not back in the pool until
    # an outcome says so. Only a completed interview moves them on.
    updated = repo().record_recruitment_event(
        candidate_id,
        {"type": "interview", **payload.model_dump(mode="json"), **_actor(user)},
        {"interview_status": payload.status,
         "interview_at": payload.interview_at,
         "recruitment_status": (
             "interview_completed" if payload.status == "completed" else "interviewing"
         )},
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return updated.model_dump(mode="json")


@app.post("/candidates/{candidate_id}/outcome")
def update_candidate_outcome(candidate_id: str, payload: CandidateOutcomeRequest, user: dict = Depends(require_page("job-orders"))) -> dict:
    """What the company or associate decided after the interview.

    Two rules matter here, and both were previously wrong.

    An outcome never touches the placement lock. `may_change_placement_lock` is
    not passed, so the repository strips the field and no outcome -- however
    malformed the call -- can release somebody who has accepted an offer.

    A rejected or declined candidate returns to the pool straight away, as
    `available`, while the decision itself is kept in `last_outcome`. The status
    says where they are; the outcome says what happened. Writing the outcome
    into the status, as this used to, loses the first fact to record the second
    -- and writing it into `evaluation_status`, which defines neither "selected"
    nor "offer_declined", lost both.
    """
    record = _recruitment_or_404(candidate_id, user)
    _reject_if_placed(record)
    now = utcnow()
    returns_to_pool = payload.status in OUTCOMES_RETURNING_TO_POOL
    updates = _outcome_updates(record, payload.status, now, user)

    updated = repo().record_recruitment_event(
        candidate_id,
        {"type": "outcome", **payload.model_dump(),
         "returned_to_pool": returns_to_pool, **_actor(user)},
        updates,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return updated.model_dump(mode="json")


def _outcome_updates(record, status: str, now: datetime, user: dict) -> dict:
    """The projection a client's decision writes, wherever it is recorded.

    Shared by the outcome endpoint and Mapped Candidates' selection step, so
    the two cannot release a candidate to the pool by different rules.
    """
    returns_to_pool = status in OUTCOMES_RETURNING_TO_POOL
    updates: dict = {
        "recruitment_status": "available" if returns_to_pool else status,
        "last_outcome": status,
        "last_outcome_at": now,
    }
    if returns_to_pool:
        # Kept on screen as a closed mapping before the engagement fields that
        # identify the order are cleared.
        closed = closed_by_pipeline_release(
            record.model_dump(),
            stage="offer" if status == "offer_declined" else "selection",
            reason=status, at=now, actor=_actor(user),
        )
        if closed:
            updates["mapping_pipeline"] = closed
        updates.update(_ENGAGEMENT_FIELDS)
        updates["offer_status"] = None
    # Our reviewer's verdict is only updated where their vocabulary genuinely
    # has the same word. "selected" and "offer_declined" have no equivalent and
    # leave it alone.
    evaluation = OUTCOME_TO_EVALUATION_STATUS.get(status)
    if evaluation:
        updates["evaluation_status"] = evaluation
        # A new verdict ends any call-back the recruiter's phone had scheduled.
        updates["callback_at"] = None
    return updates


def _offer_updates(record, status: str, now: datetime, user: dict) -> dict:
    """The projection an offer decision writes, including the placement lock.

    Callers must pass `may_change_placement_lock=True` to the repository: this
    is the only decision allowed to move it.
    """
    accepted = status == "accepted"
    updates: dict = {"offer_status": status, "placement_locked": accepted}
    if accepted:
        updates.update(recruitment_status="offer_accepted", evaluation_status="hired", callback_at=None)
    elif status == "declined":
        closed = closed_by_pipeline_release(
            record.model_dump(), stage="offer", reason="offer_declined",
            at=now, actor=_actor(user),
        )
        if closed:
            updates["mapping_pipeline"] = closed
        updates.update(
            recruitment_status="available",
            last_outcome="offer_declined",
            last_outcome_at=now,
            **_ENGAGEMENT_FIELDS,
        )
    else:
        updates["recruitment_status"] = "offer_issued"
    return updates


@app.post("/candidates/{candidate_id}/offer")
def update_candidate_offer(candidate_id: str, payload: CandidateOfferRequest, user: dict = Depends(require_page("job-orders"))) -> dict:
    """Issue an offer, or record the answer to one.

    The only endpoint permitted to move `placement_locked`, in either direction.
    Accepting locks the candidate out of new job-order matching; declining
    releases them and returns them to the pool.
    """
    record = _recruitment_or_404(candidate_id, user)
    if payload.status == "issued":
        # A fresh offer to somebody already committed elsewhere is the mistake
        # the lock exists to catch. Answering the standing offer is not.
        _reject_if_placed(record)
    updates = _offer_updates(record, payload.status, utcnow(), user)

    updated = repo().record_recruitment_event(
        candidate_id,
        {"type": "offer", **payload.model_dump(), **_actor(user)},
        updates,
        may_change_placement_lock=True,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return updated.model_dump(mode="json")


# --------------------------------------------------------------------------- #
#  Mapped Candidates
#
#  The job-order steps after a candidate is mapped: resume submitted, interview
#  scheduled, selection, offer, visa (stamping and medical) and travel. The
#  rules are in `app.mapping_pipeline`; these routes scope them to the caller
#  and write the interview, selection and offer answers through the same
#  transitions as the recruitment pipeline above.
# --------------------------------------------------------------------------- #
class MappingStageRequest(BaseModel):
    #: Open the next step without answering this one. Managers and admins only.
    skip: bool = False
    answer: str | None = None
    notes: str = Field(default="", max_length=1000)
    interview_at: datetime | None = None
    stamping: str | None = None
    medical: str | None = None
    travel_date: str | None = None
    travel_time: str | None = None
    flight_number: str | None = Field(default=None, max_length=40)
    airline: str | None = Field(default=None, max_length=80)


#: A candidate on Mapped Candidates: mapped to an order right now, or the
#: closed mapping a rejection left behind.
_MAPPED_QUERY = {
    "$or": [
        {"job_order_id": {"$nin": [None, ""]}, "recruitment_status": {"$nin": [None, "available"]}},
        # `$exists` as well as `$ne`: an unsubmitted candidate's pipeline is
        # null, and not every Mongo implementation agrees that a field under a
        # null parent is missing.
        {"mapping_pipeline.closed_at": {"$exists": True, "$ne": None}},
    ],
}

#: What the screen needs beyond the shared list row.
_MAPPING_PROJECTION = {
    "mapping_pipeline": 1,
    "interview_at": 1,
    "last_outcome_at": 1,
    "profile.destination_country": 1,
}


def _job_order_summaries(order_ids) -> dict:
    """The orders a page of rows refers to, by id.

    Joined here rather than in the browser because a staff member reaching
    Mapped Candidates has no grant on `/job-orders` — they see the orders
    their own candidates are mapped to, and nothing else about the book.
    """
    from app.db.mongo import get_db

    wanted = [order_id for order_id in order_ids if order_id]
    if not wanted:
        return {}
    fields = {
        "_id": 0, "id": 1, "title": 1, "client": 1, "destinationCountry": 1,
        "status": 1, "designation": 1, "headcount": 1, "dueDate": 1,
    }
    return {
        row["id"]: row
        for row in get_db()["job_orders"].find({"id": {"$in": wanted}}, fields)
        if row.get("id")
    }


def _mapping_row(row: dict, orders: dict) -> dict:
    view = build_mapping_view(row)
    row = {key: value for key, value in row.items() if key != "mapping_pipeline"}
    order_id = view["job_order_id"]
    # An order deleted after the mapping still names itself, so the row says
    # which requisition it was rather than going blank.
    row["job_order"] = orders.get(order_id) or {"id": order_id, "missing": True}
    row["mapping"] = view
    return row


@app.get("/mapping/candidates")
def list_mapped_candidates(
    limit: int = Query(default=2000, ge=1, le=5000),
    user: dict = Depends(require_page("mapping-candidates")),
) -> dict:
    """Every mapped candidate the caller may see, with its job order and steps.

    Staff see the candidates allocated to them and nobody else's — the same
    scope as their own review queue. Managers and admins see every mapping.
    """
    rows = repo().list_summaries(
        limit=limit,
        query=_MAPPED_QUERY,
        staff_id=_staff_scope(user),
        extra_projection=_MAPPING_PROJECTION,
    )
    orders = _job_order_summaries({row_job_order(row) for row in rows})
    items = [_mapping_row(row, orders) for row in rows]
    return {"total": len(items), "count": len(items), "items": items}


def _mapping_stage_updates(record, stage: str, entry: dict, now: datetime, user: dict) -> tuple[dict, bool]:
    """The recruitment projection one answered step writes, and whether it moves the lock."""
    answer = entry.get("answer")
    if stage in ("interview", "selection"):
        # Moving an interview or an outcome under somebody already placed is
        # what the lock exists to stop; the offer step is how a placement that
        # fell through is released.
        _reject_if_placed(record)
    if stage == "interview":
        if answer == "scheduled":
            return {
                "interview_status": "scheduled",
                "interview_at": entry["interview_at"],
                "recruitment_status": "interviewing",
            }, False
        return {"interview_status": "pending", "interview_at": None}, False
    if stage == "selection":
        updates = _outcome_updates(record, answer, now, user)
        if answer == "selected":
            # A decision implies the interview took place.
            updates["interview_status"] = "completed"
        return updates, False
    if stage == "offer":
        return _offer_updates(record, "accepted" if answer == "accepted" else "declined", now, user), True
    return {}, False


@app.post("/mapping/candidates/{candidate_id}/stages/{stage}")
def record_mapping_stage(
    candidate_id: str,
    stage: str,
    payload: MappingStageRequest,
    user: dict = Depends(require_page("mapping-candidates")),
) -> dict:
    """Answer, or skip, one step of a mapped candidate's pipeline.

    Refused with 409 when an earlier step is not done yet, when a later step
    has already been recorded, or when the mapping is closed; with 403 when a
    staff member tries to skip. Answers the refreshed row.
    """
    record = _recruitment_or_404(candidate_id, user)
    doc = record.model_dump()
    try:
        check_mapping_answerable(doc, stage, skip=payload.skip, role=user.get("role"))
        entry = (
            mapping_skip_entry(payload.notes)
            if payload.skip
            else build_mapping_entry(stage, payload.model_dump())
        )
    except MappingError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    now = utcnow()
    actor = _actor(user)
    updates, moves_lock = (
        ({}, False) if payload.skip else _mapping_stage_updates(record, stage, entry, now, user)
    )
    pipeline = updated_mapping_pipeline(doc, stage, entry, at=now, actor=actor)
    # Written last so it wins over the closure a selection or offer release
    # computes: this one carries the answer that caused it.
    updates["mapping_pipeline"] = pipeline
    event = {
        "type": "mapping",
        "stage": stage,
        "job_order_id": pipeline["job_order_id"],
        "status": "skipped" if payload.skip else entry.get("answer"),
        **{key: value for key, value in entry.items() if key not in ("answer", "skipped")},
        **actor,
    }
    updated = repo().record_recruitment_event(
        candidate_id, event, updates, may_change_placement_lock=moves_lock,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Candidate not found")
    row = repo().get_summary(candidate_id, _MAPPING_PROJECTION)
    if not row:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return _mapping_row(row, _job_order_summaries({row_job_order(row)}))


@app.post("/candidates/{candidate_id}/view")
def mark_candidate_viewed(candidate_id: str, user: dict = Depends(require_page("candidates"))) -> dict:
    _owned_or_404(candidate_id, user)
    stamped = repo().mark_viewed(candidate_id, staff_id=_staff_scope(user))
    return {"status": "ok", "candidate_id": candidate_id, "first_view": stamped}


@app.post("/candidates/{candidate_id}/evaluate")
def evaluate_candidate(
    candidate_id: str, payload: EvaluationRequest, user: dict = Depends(require_page("candidates"))
) -> dict:
    if payload.status not in EVALUATION_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown status '{payload.status}'. Expected one of {', '.join(EVALUATION_STATUSES)}.",
        )
    _owned_or_404(candidate_id, user)

    # Remarks are part of the review, not optional decoration. Enforcing this
    # here means a direct API call cannot record a verdict that the staff UI
    # would refuse. Whitespace alone is not a remark.
    remarks = (payload.notes or "").strip()
    if not remarks:
        raise HTTPException(
            status_code=422,
            detail="Staff remarks are required before reviewing a candidate.",
        )

    record = repo().save_evaluation(
        candidate_id,
        staff_id=_staff_scope(user),
        status=payload.status,
        score=payload.score,
        notes=remarks,
        actor=user,
        # A call back is its own section of the profile now; a verdict saved
        # beside it must not cancel it.
        keep_callback=True,
    )
    if not record:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return record.model_dump(mode="json")


# --------------------------------------------------------------------------- #
#  Callbacks
# --------------------------------------------------------------------------- #
CALLBACK_DELAY_HOURS = 24


@app.get("/callbacks/due")
def list_due_callbacks(user: dict = Depends(require_page("candidates"))) -> dict:
    """Callbacks that have come due, for this user.

    A "callback" verdict is due 24 hours after it was recorded; a call-back
    time picked on the recruiter's phone (`callback_at`) is due at that time,
    whatever the verdict. Staff see their own queue; admins see everyone's.
    Computed on read rather than by the beat scheduler so the reminder works
    wherever the API runs. Each callback raises one bell notification the first
    time it falls due; a fresh verdict (another unanswered call) re-arms it.
    """
    from datetime import timedelta

    from app.core.models import utcnow
    from app.db.notifications import CALLBACK_DUE

    now = utcnow()
    query: dict = {
        "$or": [
            {"callback_at": {"$lte": now}},
            {
                "evaluation_status": "callback",
                "callback_at": None,
                "evaluated_at": {"$lte": now - timedelta(hours=CALLBACK_DELAY_HOURS)},
            },
        ],
    }
    if user.get("role") == STAFF_ROLE:
        query["assigned_staff_id"] = user["id"]

    coll = repo()._coll
    rows = list(coll.find(query, {
        "profile.full_name": 1,
        "profile.email": 1,
        "profile.phone": 1,
        "evaluated_at": 1,
        "evaluation_notes": 1,
        "callback_at": 1,
        "assigned_staff_id": 1,
        "assigned_staff_name": 1,
        "callback_notified_at": 1,
    }).sort("evaluated_at", 1).limit(200))

    notifications = NotificationRepository()
    items = []
    for row in rows:
        profile = row.get("profile") or {}
        name = profile.get("full_name") or profile.get("email") or "Unnamed candidate"
        evaluated_at = _aware_utc(row.get("evaluated_at"))
        notified_at = _aware_utc(row.get("callback_notified_at"))
        callback_at = _aware_utc(row.get("callback_at"))
        due_at, _overdue_at = callback_due_window(evaluated_at, callback_at)

        owner = row.get("assigned_staff_id")
        if owner and (notified_at is None or (evaluated_at and notified_at < evaluated_at)):
            # Claim the reminder first, so two tabs polling at once raise one.
            claimed = coll.update_one(
                {"_id": row["_id"], "callback_notified_at": row.get("callback_notified_at")},
                {"$set": {"callback_notified_at": now}},
            ).modified_count
            if claimed:
                try:
                    notifications.record(
                        owner,
                        type=CALLBACK_DUE,
                        title="Call the candidate again",
                        message=(
                            f"Time to call {name} back, as planned after the last call."
                            if callback_at is not None
                            else f"{name} did not pick up 24 hours ago. Time to call again."
                        ),
                        candidate_id=str(row["_id"]),
                        candidate_name=name,
                    )
                except Exception as exc:  # noqa: BLE001 — the list still answers
                    log.warning("Could not record callback notification: %s", exc)

        items.append({
            "candidate_id": str(row["_id"]),
            "candidate_name": name,
            "phone": profile.get("phone"),
            "remarks": row.get("evaluation_notes"),
            "callback_marked_at": evaluated_at,
            "callback_at": callback_at,
            "due_at": due_at,
            "assigned_staff_name": row.get("assigned_staff_name"),
        })
    # Longest overdue first, as on the Tasks screen.
    items.sort(key=lambda item: (item["due_at"] is not None, item["due_at"] or now))
    return {"items": items, "count": len(items)}


# --------------------------------------------------------------------------- #
#  Tasks
# --------------------------------------------------------------------------- #
#: When an unanswered call stops being a reminder and starts being a miss.
#:
#: The first call is due again after `CALLBACK_DELAY_HOURS`; two days with no
#: contact is the point at which the candidate is going cold and a supervisor
#: wants to see it. Separate constants because they answer different questions —
#: "when should I ring?" and "who has been left?" — and collapsing them into one
#: would mean a task that is overdue the moment it is due.
CALLBACK_OVERDUE_HOURS = 48


def _aware_utc(value: datetime | None) -> datetime | None:
    """A stored timestamp as an aware UTC datetime; pymongo hands them back naive."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def callback_due_window(
    marked_at: datetime | None, callback_at: datetime | None,
) -> tuple[datetime | None, datetime | None]:
    """When a callback falls due, and when it goes overdue.

    A call-back time the recruiter picked on their phone (`callback_at`) wins.
    Otherwise the CRM's own rule: due 24 hours after the verdict. Either way a
    callback goes overdue a day after it fell due — the same 24 h / 48 h
    reading the Tasks screen has always had. No clock at all gives no window.
    """
    from datetime import timedelta

    if callback_at is not None:
        due_at = callback_at
    elif marked_at is not None:
        due_at = marked_at + timedelta(hours=CALLBACK_DELAY_HOURS)
    else:
        return None, None
    return due_at, due_at + timedelta(hours=CALLBACK_OVERDUE_HOURS - CALLBACK_DELAY_HOURS)


def _callback_state(due_at: datetime | None, overdue_at: datetime | None, now: datetime) -> str:
    """`scheduled` has not come round yet, `due` is ready to be called, `overdue`
    has been sitting a day past that. A task with no clock is treated as due
    rather than hidden: a verdict with no timestamp is still work somebody owes.
    """
    if due_at is None:
        return "due"
    if overdue_at is not None and now >= overdue_at:
        return "overdue"
    if now >= due_at:
        return "due"
    return "scheduled"


@app.get("/tasks")
def list_tasks(user: dict = Depends(require_page("tasks"))) -> dict:
    """Every outstanding callback, as the work it represents.

    Scoped the way the rest of the candidate API is scoped: a staff member sees
    the callbacks on the candidates allocated to them, and an admin or manager
    sees every staff member's, so one screen answers "what do I owe today?" for
    one seat and "who is sitting on what?" for the other.

    Read-only on purpose. A callback is cleared by recording the next verdict on
    the candidate, not by ticking it off here — a task that can be closed
    without the profile being touched is a task that stops describing the
    record it came from.
    """
    items = callback_task_items(user["id"] if user.get("role") == STAFF_ROLE else None)

    counts = {"total": len(items), "overdue": 0, "due": 0, "scheduled": 0}
    for item in items:
        counts[item["state"]] += 1

    return {
        "items": items,
        "counts": counts,
        # The thresholds the screen renders against, rather than two more
        # numbers hard-coded in the browser and left to drift from these.
        "due_after_hours": CALLBACK_DELAY_HOURS,
        "overdue_after_hours": CALLBACK_OVERDUE_HOURS,
        #: Whether this response covers the whole agency or one person's desk.
        "scope": "own" if user.get("role") == STAFF_ROLE else "all",
    }


# --------------------------------------------------------------------------- #
#  Call backs, scheduled and closed from the CRM
# --------------------------------------------------------------------------- #
#: A call-back time this far in the past is still taken: a browser clock a few
#: minutes slow should not refuse "call them now".
CALLBACK_PAST_GRACE = 10  # minutes
CALLBACK_MAX_AHEAD_DAYS = 365
#: How many of a candidate's calls the profile lists.
CANDIDATE_CALLS_LIMIT = 50


class CallbackScheduleRequest(BaseModel):
    callback_at: datetime
    note: str = Field(default="", max_length=500)


class CallbackDoneRequest(BaseModel):
    note: str = Field(default="", max_length=500)


def _callback_entry(action: str, user: dict, *, callback_at: datetime | None = None, note: str = "") -> dict:
    from app.core.models import utcnow

    return {
        "action": action,
        "at": utcnow(),
        "by": user.get("id"),
        "by_name": user.get("name") or user.get("email") or "",
        "callback_at": callback_at,
        "note": note,
    }


def _callback_view(candidate_id: str) -> dict:
    """The candidate's call back as the profile shows it: the open task or None, and what happened before."""
    from app.core.models import utcnow
    from app.db.repository import _id_filter, _scoped

    row = repo()._coll.find_one(
        _id_filter(candidate_id), {**CALLBACK_TASK_FIELDS, "callback_history": 1},
    ) or {}
    history = [
        {**entry, "at": _aware_utc(entry.get("at")), "callback_at": _aware_utc(entry.get("callback_at"))}
        for entry in reversed(row.get("callback_history") or [])
    ][:20]
    return {
        "callback": callback_task_item(row, utcnow()) if row and is_callback_task(row) else None,
        "history": history,
    }


@app.post("/candidates/{candidate_id}/callback")
def schedule_callback(
    candidate_id: str, payload: CallbackScheduleRequest, user: dict = Depends(require_page("candidates")),
) -> dict:
    """Set, or move, the time to ring this candidate again.

    Independent of the verdict: a shortlisted candidate can still need a call
    on Friday. Staff schedule call backs on their own candidates; admins and
    managers on anyone's. The reminder (`/callbacks/due`) and the Callbacks
    page (`/tasks`) read the same `callback_at`.
    """
    from datetime import timedelta

    from app.core.models import utcnow
    from app.db.repository import _id_filter, _scoped

    _owned_or_404(candidate_id, user)
    now = utcnow()
    when = payload.callback_at
    if when.tzinfo is None or when.utcoffset() is None:
        raise HTTPException(status_code=422, detail="callback_at must include a timezone")
    when = when.astimezone(timezone.utc)
    if when < now - timedelta(minutes=CALLBACK_PAST_GRACE):
        raise HTTPException(status_code=422, detail="Choose a call-back time that has not passed.")
    if when > now + timedelta(days=CALLBACK_MAX_AHEAD_DAYS):
        raise HTTPException(status_code=422, detail="Choose a call-back time within the next year.")
    note = payload.note.strip()
    name = user.get("name") or user.get("email") or ""
    repo()._coll.update_one(
        _scoped(_id_filter(candidate_id), _staff_scope(user)),
        {
            "$set": {
                "callback_at": when,
                "callback_note": note,
                "callback_set_by": user.get("id"),
                "callback_set_by_name": name,
                "callback_set_at": now,
                "updated_at": now,
            },
            "$push": {"callback_history": _callback_entry("scheduled", user, callback_at=when, note=note)},
        },
    )
    return _callback_view(candidate_id)


@app.post("/candidates/{candidate_id}/callback/done")
def complete_callback(
    candidate_id: str, payload: CallbackDoneRequest, user: dict = Depends(require_page("candidates")),
) -> dict:
    """The candidate was called back: close the call back.

    Clears the call-back time, and a "callback" verdict the phone recorded for
    an unanswered call goes back to "pending": the call it was waiting for has
    been made, and the profile now needs a real verdict. Every other verdict
    is left exactly as it was.
    """
    from app.core.models import utcnow
    from app.db.repository import _id_filter, _scoped

    record = _owned_or_404(candidate_id, user)
    now = utcnow()
    updates: dict = {"callback_at": None, "callback_note": None, "updated_at": now}
    if record.evaluation_status == "callback":
        updates["evaluation_status"] = "pending"
    repo()._coll.update_one(
        _scoped(_id_filter(candidate_id), _staff_scope(user)),
        {"$set": updates, "$push": {"callback_history": _callback_entry("done", user, note=payload.note.strip())}},
    )
    return _callback_view(candidate_id)


@app.get("/candidates/{candidate_id}/calls")
def candidate_calls(candidate_id: str, user: dict = Depends(require_page("candidates"))) -> dict:
    """This candidate's call back, and the calls the team's phones logged with their numbers.

    Calls follow the CRM's rule for reading calls (`mobile_calls._visible_user_ids`):
    an administrator sees everyone's, a manager their branch's, a recruiter
    their own. Recordings play only where that rule allows.
    """
    from app import mobile_calls
    from app.call_analytics import STATUS_LABELS, _outcome_label, mark_talked_later, status_of

    record = _readable_or_404(candidate_id, user)
    profile = record.profile
    numbers = sorted({
        key for key in (
            normalize_phone(value)
            for value in [profile.phone, profile.phone_e164, *(profile.phone_numbers or [])]
        ) if key
    })
    calls: list[dict] = []
    if numbers:
        query: dict = {"phone_normalized": {"$in": numbers}}
        visible = mobile_calls._visible_user_ids(user)
        if visible is not None:
            query["user_id"] = {"$in": sorted(visible)}
        rows = mobile_calls._calls().find(query, {"recording.key": 0}).sort("started_at", -1).limit(CANDIDATE_CALLS_LIMIT)
        for row in mark_talked_later(list(rows)):
            status = status_of(row)
            calls.append({
                "id": row["_id"],
                "started_at": _aware_utc(row.get("started_at")),
                "direction": row.get("direction") or "unknown",
                "status": status,
                "status_label": STATUS_LABELS[status],
                "duration_sec": max(0, int(row.get("duration_sec") or 0)),
                "user_id": row.get("user_id"),
                "user_name": row.get("user_name") or "",
                "outcome": row.get("disposition") or None,
                "outcome_label": _outcome_label(row["disposition"]) if row.get("disposition") else None,
                "notes": row.get("notes") or None,
                "has_recording": bool(row.get("recording")),
            })
    return {**_callback_view(candidate_id), "calls": calls, "numbers": len(numbers)}


#: The fields a task row is built from (`callback_task_item`).
CALLBACK_TASK_FIELDS = {
    "profile.full_name": 1,
    "profile.email": 1,
    "profile.phone": 1,
    "profile.destination_country": 1,
    "profile.job_title": 1,
    "candidate_code": 1,
    "evaluation_status": 1,
    "evaluated_at": 1,
    "evaluation_notes": 1,
    "evaluation_score": 1,
    "callback_at": 1,
    "callback_note": 1,
    "callback_set_by_name": 1,
    "callback_set_at": 1,
    "assigned_staff_id": 1,
    "assigned_staff_name": 1,
}


def is_callback_task(row: dict) -> bool:
    """Whether a candidate is outstanding work: a "callback" verdict, or a call-back time set."""
    return row.get("evaluation_status") == "callback" or row.get("callback_at") is not None


def callback_task_item(row: dict, now: datetime) -> dict:
    """One candidate as a task row: who, why, and when it falls due."""
    profile = row.get("profile") or {}
    marked_at = _aware_utc(row.get("evaluated_at"))
    callback_at = _aware_utc(row.get("callback_at"))
    due_at, overdue_at = callback_due_window(marked_at, callback_at)
    age_hours = (now - marked_at).total_seconds() / 3600 if marked_at is not None else None
    return {
        "candidate_id": str(row["_id"]),
        "candidate_code": row.get("candidate_code") or "",
        "candidate_name": profile.get("full_name")
        or profile.get("email")
        or "Unnamed candidate",
        "phone": profile.get("phone") or "",
        "email": profile.get("email") or "",
        "job_title": profile.get("job_title") or "",
        "destination_country": profile.get("destination_country") or "",
        "remarks": row.get("evaluation_notes") or "",
        "score": row.get("evaluation_score"),
        "marked_at": marked_at,
        # Set when the recruiter picked the time on their phone or in the CRM;
        # due_at follows it.
        "callback_at": callback_at,
        "callback_note": row.get("callback_note") or "",
        "callback_set_by_name": row.get("callback_set_by_name") or "",
        "callback_set_at": _aware_utc(row.get("callback_set_at")),
        # "callback" when the call back is a no-answer verdict rather than a time
        # somebody picked: closing it then sends the verdict back to pending.
        "evaluation_status": row.get("evaluation_status") or "pending",
        "due_at": due_at,
        "overdue_at": overdue_at,
        "state": _callback_state(due_at, overdue_at, now),
        "age_hours": round(age_hours, 2) if age_hours is not None else None,
        "staff_id": row.get("assigned_staff_id") or "",
        "staff_name": row.get("assigned_staff_name") or "",
    }


def callback_task_items(staff_id: str | None) -> list[dict]:
    """Outstanding callbacks, soonest due first: one staff member's, or everyone's for None.

    A task is a candidate with a "callback" verdict, or with a call-back time
    the recruiter set on their phone (`callback_at`) whatever the verdict.
    Also what a recruiter's phone lists as their tasks (`app.mobile_desk`).
    """
    from app.core.models import utcnow

    now = utcnow()
    query: dict = {"$or": [{"evaluation_status": "callback"}, {"callback_at": {"$ne": None}}]}
    if staff_id is not None:
        query["assigned_staff_id"] = staff_id

    rows = list(
        repo()._coll.find(query, CALLBACK_TASK_FIELDS)
        .sort("evaluated_at", 1)
        .limit(500)
    )
    items = [callback_task_item(row, now) for row in rows]
    # Soonest due first, so the longest-ignored call leads and is never on page
    # three. A task with no clock counts as due and goes to the very top.
    items.sort(key=lambda item: (item["due_at"] is not None, item["due_at"] or now))
    return items


# --------------------------------------------------------------------------- #
#  Notifications
# --------------------------------------------------------------------------- #
class MarkReadRequest(BaseModel):
    ids: list[str] = Field(default_factory=list)
    all: bool = False


@app.get("/notifications")
def list_notifications(
    limit: int = Query(30, ge=1, le=100),
    unread_only: bool = Query(False),
    user: dict = Depends(current_user),
) -> dict:
    notifications = NotificationRepository()
    return {
        "items": notifications.list_for(user["id"], limit=limit, unread_only=unread_only),
        "unread": notifications.unread_count(user["id"]),
    }


@app.post("/notifications/read")
def mark_notifications_read(
    payload: MarkReadRequest, user: dict = Depends(current_user)
) -> dict:
    notifications = NotificationRepository()
    if payload.all:
        updated = notifications.mark_all_read(user["id"])
    else:
        updated = notifications.mark_read(user["id"], payload.ids)
    return {"updated": updated, "unread": notifications.unread_count(user["id"])}


# --------------------------------------------------------------------------- #
#  SLA
# --------------------------------------------------------------------------- #
@app.get("/sla/alerts")
def list_sla_alerts(
    status: str = Query("active", pattern="^(active|resolved|all)$"),
    limit: int = Query(100, ge=1, le=500),
    _admin: dict = Depends(require_page("staff")),
) -> dict:
    items = sla_checker.list_alerts(status=None if status == "all" else status, limit=limit)
    return {"count": len(items), "items": items, "threshold_hours": settings.sla_threshold_hours}


@app.get("/sla/breaches")
def current_sla_breaches(_admin: dict = Depends(require_page("staff"))) -> dict:
    items = sla_checker.find_breaches()
    return {"count": len(items), "items": items, "threshold_hours": settings.sla_threshold_hours}


@app.get("/sla/mine")
def my_sla_breaches(user: dict = Depends(current_user)) -> dict:
    """The signed-in person's own overdue profiles.

    The same sweep the admin console runs, narrowed to one queue, so a staff
    member and their manager are looking at the same list rather than at two
    numbers computed by different code. Administrators and managers have no
    personal queue by default and simply see their own, which is usually empty
    — the roster-wide view is `/sla/breaches`.
    """
    items = sla_checker.find_breaches(staff_id=user["id"])
    return {"count": len(items), "items": items, "threshold_hours": settings.sla_threshold_hours}


@app.post("/sla/scan")
def run_sla_scan(_admin: dict = Depends(require_page("staff"))) -> dict:
    return sla_checker.scan()


# ---- Background ingestion ------------------------------------------------- #
@app.get("/ingest/workers")
def ingest_workers(_user: dict = Depends(require_admin)) -> dict:
    from app.tasks.health import workers_online
    return {"available": workers_online()}


@app.post("/ingest/poll/async")
def trigger_poll_async(query: str | None = None, _user: dict = Depends(require_admin)) -> dict:
    from app.tasks.health import reset_cache, workers_online

    if not workers_online():
        raise HTTPException(
            status_code=503,
            detail="No ingestion worker is running. Start one with: "
                   "celery -A app.tasks.celery_app worker --loglevel=INFO --concurrency=4",
        )

    from app.tasks.jobs import run_poll_cycle

    try:
        async_result = run_poll_cycle.delay(query)
    except Exception as exc:
        reset_cache()
        raise HTTPException(status_code=503, detail=f"Could not queue the poll: {exc}")

    return {"task_id": async_result.id, "state": "PENDING"}


@app.get("/ingest/tasks/{task_id}")
def poll_task_status(task_id: str, _user: dict = Depends(require_admin)) -> dict:
    from app.tasks.celery_app import celery_app

    result = celery_app.AsyncResult(task_id)
    payload = {"task_id": task_id, "state": result.state, "ready": result.ready()}
    if result.state == "SUCCESS":
        payload["result"] = result.result
    elif result.state == "FAILURE":
        payload["error"] = str(result.result)
    return payload


# --------------------------------------------------------------------------- #
#  WhatsApp bot integration
#
#  The recruitment bot's entire surface on this system: ask what the CV policy
#  says, submit a finished registration, hand over the résumé, and — when the
#  person on the other end is not a candidate at all — file the manpower
#  requirement they came to raise. Authenticated with a service key rather than
#  a staff session, and none of them reachable with a recruiter's token.
#
#  The bot talks to two kinds of people and this section reflects that. A
#  candidate answers questions about themselves and becomes a row in
#  `candidates`. An agent describes a vacancy and becomes a row in
#  `b2b_enquiries` — a different collection, because filing a company as a
#  candidate would put it in a recruiter's review queue and allocate it to a
#  staff member as if it were a person.
#
#  What is deliberately absent is as important as what is here. There is no
#  endpoint to assign a candidate, evaluate one, or change a hiring decision:
#  those belong to the CRM and the bot has no business in them. Nor can the bot
#  raise a job order — it files what an agent *said*, and turning that into a
#  commitment the agency has made is a decision a recruiter takes on the B2B
#  Enquiries screen. And there is no way for the bot to write to MongoDB
#  directly — every one of these goes through the same repository, balancer and
#  db modules the mailbox pipeline uses, so the business logic runs on the way
#  in rather than being re-implemented on the other side of the wire.
# --------------------------------------------------------------------------- #


def require_service_key(x_service_key: str | None = Header(default=None)) -> None:
    """Authenticate another *system*, not a person.

    Runs as a dependency so it resolves before the body is validated: a request
    with no credential is refused for having no credential, and never gets a
    422 describing the shape of an endpoint it is not allowed to call.

    An unset `WHATSAPP_SERVICE_KEY` refuses everything — see `verify_service_key`.
    A deployment that forgot to configure it serves nothing rather than serving
    an open write endpoint.
    """
    if not verify_service_key(x_service_key, settings.whatsapp_service_key):
        raise HTTPException(status_code=401, detail="Invalid or missing service key")


# --------------------------------------------------------------------------- #
#  Résumés sent by Sourcing Hub agents on WhatsApp (`app/agent_resumes.py`)
# --------------------------------------------------------------------------- #
AGENT_RESUME_MAX_BYTES = 20 * 1024 * 1024  # the résumé store's own limit


@app.post("/agent-resumes")
def agent_resume_intake(
    file: UploadFile = File(...),
    phone: str = Form(...),
    wamid: str = Form(default=""),
    line_id: str = Form(default=""),
    _service: None = Depends(require_service_key),
) -> dict:
    """One file an agent sent to the bot. Always 200 with a `status`.

    The outcome is in the body (`created`, `rejected`, `error`, `ignored`,
    `processing`) so the bot can tell the agent what happened. Only an
    unexpected failure is a 5xx, which the bot retries.
    """
    from app.agent_resumes import submit_agent_resume

    data = file.file.read(AGENT_RESUME_MAX_BYTES + 1)
    if len(data) > AGENT_RESUME_MAX_BYTES:
        return {"status": "rejected", "code": "file_too_large",
                "message": "The file is larger than 20 MB."}
    return submit_agent_resume(
        data=data,
        filename=file.filename or "resume",
        mime_type=file.content_type or "application/octet-stream",
        phone=phone,
        wamid=wamid.strip(),
        line_id=line_id.strip(),
        repository=repo(),
    )


# --------------------------------------------------------------------------- #
#  WhatsApp group intake
#
#  The receiving half of group timesheets and agent-posted candidate profiles.
#  See `app/whatsapp/groups.py` for what this is for and for the external
#  blocker: the Cloud API the bot runs on does not deliver group messages, so
#  the ingress stays disabled until the bot service can forward them.
# --------------------------------------------------------------------------- #
@app.post("/whatsapp/group-events", status_code=201)
def whatsapp_group_event(
    payload: GroupMessage, _service: None = Depends(require_service_key)
) -> dict:
    """One message the bot observed in a registered group."""
    try:
        result = route_group_message(payload)
    except GroupIntakeDisabled as exc:
        # 503, not 400: the request is well formed and the feature is simply
        # not available yet, which is a different thing for the bot to log.
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except GroupIntakeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"status": result.action, **result.to_public()}


@app.get("/whatsapp/groups")
def list_whatsapp_groups(_admin: dict = Depends(require_admin)) -> dict:
    """Groups registered for intake, and what each one is for."""
    items = GroupRegistry().list()
    return {
        "items": items,
        "count": len(items),
        "intake_enabled": settings.whatsapp_group_intake_enabled,
        # Surfaced so the console can say why an enabled-looking feature is
        # doing nothing, instead of leaving an administrator to guess.
        "blocker": (
            None
            if settings.whatsapp_group_intake_enabled
            else "The WhatsApp bot cannot forward group messages on the Cloud API."
        ),
    }


class WhatsAppGroupIn(BaseModel):
    group_id: str = Field(min_length=1, max_length=200)
    purpose: Literal["timesheet", "agent_profiles"]
    name: str = Field(default="", max_length=300)
    #: For an agent group: who the agency deals with.
    party_id: str = Field(default="", max_length=100)
    party_name: str = Field(default="", max_length=200)


@app.post("/whatsapp/groups", status_code=201)
def register_whatsapp_group(
    payload: WhatsAppGroupIn, admin: dict = Depends(require_admin)
) -> dict:
    """Trust one group for one purpose.

    Nothing arriving from an unregistered group is processed: being added to a
    group would otherwise be enough to punch somebody else's attendance or
    inject candidates.
    """
    return {
        "status": "registered",
        "group": GroupRegistry().register(
            group_id=payload.group_id,
            purpose=payload.purpose,
            name=payload.name,
            party_id=payload.party_id,
            party_name=payload.party_name,
            registered_by=admin.get("id", ""),
        ),
    }


@app.delete("/whatsapp/groups/{group_id}")
def deactivate_whatsapp_group(group_id: str, _admin: dict = Depends(require_admin)) -> dict:
    if not GroupRegistry().deactivate(group_id):
        raise HTTPException(status_code=404, detail="Group not found")
    return {"status": "deactivated", "group_id": group_id}


class WhatsAppReplyPolicyIn(BaseModel):
    """The sender identity Meta supplies with every inbound message."""

    phone: str = Field(min_length=1, max_length=40)


@app.post("/whatsapp/reply-policy")
def bot_reply_policy(
    payload: WhatsAppReplyPolicyIn,
    _service: None = Depends(require_service_key),
) -> dict:
    """Tell the bot whether it may respond to this sender.

    The bot calls this before creating or resuming conversation state. An
    ``ignore`` response means no text, template, menu or acknowledgement may be
    sent. Sourcing Hub contacts and internal user/staff numbers are suppressed;
    unknown external numbers may continue into the normal bot flow.
    """
    return whatsapp_reply_policy(payload.phone, user_repository=users)


class WhatsAppResumeIn(BaseModel):
    """A résumé travelling with the submission that needs it.

    Base64 rather than a path, because the bot's disk is not this machine's: a
    `storage_key` from over there names a file nothing here can open, and a
    recruiter clicking "download résumé" would get a 404 for a document that
    exists. The bytes cross the wire and are written through the CRM's own
    storage backend.

    Inline rather than a second call, for the one case that has no other exit: a
    candidate the policy requires a CV for cannot be created without one, and
    `POST /candidates/{id}/resume` needs an id that does not exist yet. A résumé
    that is merely offered can still arrive either way.
    """

    filename: str = "resume.pdf"
    mime_type: str = "application/pdf"
    content_base64: str


class JobAnswerIn(BaseModel):
    """One screening answer as the bot submits it.

    The question text travels with the answer instead of being resolved from
    `job_questions` at read time — an admin rewording a question must not
    rewrite what a candidate was asked six weeks ago.
    """

    model_config = ConfigDict(extra="ignore")

    question_id: str | None = None
    question: str | None = Field(default=None, max_length=300)
    answer: str | None = Field(default=None, max_length=1000)
    kind: str | None = None
    asked_at: str | None = None


class WhatsAppProfileIn(BaseModel):
    """What the bot may say about a candidate. An allow-list, not a passthrough.

    `extra="ignore"` is doing real work here: the bot's own record carries
    Aadhaar and PAN numbers, because a documentation officer needs them, and
    this system has no screen that shows them and no workflow that reads them.
    A model that accepted whatever arrived would store them the first time a
    mapping bug sent them, and nobody would notice until an audit. Fields not
    named below are dropped at the door.
    """

    model_config = ConfigDict(extra="ignore")

    #: The only thing required. A candidate who finished registering without a
    #: readable name is still a person a recruiter has to be able to open, so
    #: the bot falls back to their WhatsApp display name and then their number.
    full_name: str = Field(min_length=1)

    phone: str | None = None
    phone_e164: str | None = None
    email: str | None = None

    # Residence.
    location: str | None = None
    city: str | None = None
    country: str | None = None

    # Destination — one actual country, never a region or a pair.
    destination_country: str | None = None

    # What they want to do, twice: the controlled value the policy reads, and
    # their own words for a person to read.
    job_category: str | None = None
    job_preference: str | None = None

    # The job they picked, from `job_designations`. The id is the join key; the
    # title is stored beside it so a job retired later still reads as the job
    # this person applied for.
    job_id: str | None = None
    job_title: str | None = None
    #: The trade qualification behind the application — "ITI Electrician".
    course_or_trade: str | None = None
    #: A state, emirate or city inside the destination. Never a substitute for
    #: `destination_country`, which is what the CV policy reads.
    state_preference: str | None = None
    #: When they can start, in their own words. Free text — "immediately",
    #: "after 2 months" — because that is how the question gets answered.
    available_from: str | None = None
    #: Their answers to the screening questions attached to that job.
    job_answers: list[JobAnswerIn] = Field(default_factory=list)

    skills: list[str] = Field(default_factory=list)
    trade_skills: list[str] = Field(default_factory=list)
    languages: list[str] = Field(default_factory=list)
    certifications: list[str] = Field(default_factory=list)

    #: Kept as a band. Never coerced into `total_experience_years` — "3_5"
    #: becoming 4.0 is a figure the candidate never gave.
    total_experience_band: str | None = None
    total_experience_years: float | None = None

    #: Passport only. Overseas placement turns on whether it is in date.
    passport_number: str | None = None
    passport_expiry: str | None = None


class WhatsAppCvIn(BaseModel):
    """The candidate profile fields extracted from an optional CV."""

    model_config = ConfigDict(extra="ignore")

    filename: str | None = None
    mime_type: str | None = None
    sha256: str | None = None
    uploaded_at: str | None = None
    extracted_at: str | None = None
    confidence: float | None = None
    needs_review: bool | None = None
    full_name: str | None = None
    email: str | None = None
    phone: str | None = None
    phone_numbers: list[str] = Field(default_factory=list)
    location: str | None = None
    current_company: str | None = None
    current_designation: str | None = None
    industry: str | None = None
    resume_summary: str | None = None
    skills: list[str] = Field(default_factory=list)
    technical_skills: list[str] = Field(default_factory=list)
    trade_skills: list[str] = Field(default_factory=list)
    languages: list[str] = Field(default_factory=list)
    certifications: list[str] = Field(default_factory=list)
    achievements: list[str] = Field(default_factory=list)
    work_experience: list[dict] = Field(default_factory=list)
    education: list[dict] = Field(default_factory=list)
    licenses: list[dict] = Field(default_factory=list)
    projects: list[dict] = Field(default_factory=list)
    linkedin_url: str | None = None
    github_url: str | None = None
    portfolio_url: str | None = None
    total_experience_years: float | None = None
    total_experience_band: str | None = None
    additional_info: dict | None = None
    raw_ocr: dict | None = None


class WhatsAppIdentityDocumentIn(BaseModel):
    """One extractor result; malformed documents are skipped, not fatal."""

    model_config = ConfigDict(extra="ignore")

    record_id: str = Field(default="", max_length=128)
    slot: str | None = Field(default=None, max_length=64)
    filename: str | None = Field(default=None, max_length=255)
    mime_type: str | None = Field(default=None, max_length=128)
    sha256: str | None = Field(default=None, max_length=128)
    message_id: str | None = Field(default=None, max_length=255)
    uploaded_at: str | None = None
    extracted_at: str | None = None
    result: Any = None


class WhatsAppIdentitySectionIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    aadhaar: list[WhatsAppIdentityDocumentIn] = Field(default_factory=list)
    passport: list[WhatsAppIdentityDocumentIn] = Field(default_factory=list)


class WhatsAppIdentityFileIn(BaseModel):
    filename: str | None = Field(default=None, max_length=255)
    mime_type: str | None = Field(default=None, max_length=128)
    content_base64: str


class WhatsAppCandidateIn(BaseModel):
    source: str = "whatsapp"
    #: The business line the candidate wrote to: Meta's id for it, and its
    #: number. Never read from `idempotency_key`, whose line is the bot's main
    #: one for every candidate, whichever number they wrote to.
    source_bot_id: str | None = Field(default=None, max_length=64)
    source_bot_number: str | None = Field(
        default=None,
        max_length=40,
        validation_alias=AliasChoices("source_bot_number", "bot_number", "business_number", "display_phone_number"),
    )
    profile: WhatsAppProfileIn
    #: Stable per candidate: `whatsapp/{phone_number_id}/{wa_user_id}`. The
    #: unique index on it is what makes a retry idempotent — and, now that a
    #: registration is delivered while it is still being answered, what makes
    #: the tenth delivery fill the same record in rather than create a tenth.
    idempotency_key: str = Field(min_length=1)
    #: What the bot believes about the CV requirement. Recorded and compared,
    #: never trusted — the CRM derives its own answer from the policy table.
    cv_required_claim: bool | None = None
    resume: WhatsAppResumeIn | None = None
    #: The identity documents this candidate has sent so far, as their
    #: extractor read them. Sent on every submission, because a candidate who
    #: sends their passport on Friday has to reach the record that was created
    #: on Tuesday — and re-sending is free: each document overwrites its own
    #: row.
    #: How far through the conversation the candidate is. Absent means finished:
    #: every submission that predates mid-conversation delivery was one.
    registration: RegistrationState | None = None
    #: The CV as the extractor read it. Merged into the profile, so a WhatsApp
    #: candidate's résumé shows the way an emailed one does.
    cv: WhatsAppCvIn | None = None
    #: The Aadhaar and the passport, filed in their own collections and never on
    #: the candidate document — see `_store_identity_documents`.
    identity: WhatsAppIdentitySectionIn | None = None
    #: What the conversation established about the work.
    job: JobSection | None = None


def _passport_number_from_identity(section: WhatsAppIdentitySectionIn | None) -> str | None:
    """First readable passport number in an identity section."""
    if section is None:
        return None
    for document in section.passport:
        result = document.result
        if not isinstance(result, dict):
            continue
        mrz = result.get("mrz")
        if isinstance(mrz, dict) and mrz.get("passport_number"):
            return str(mrz["passport_number"])
    return None


def _intake_error_response(exc: IntakeError, cv_required: bool | None = None) -> JSONResponse:
    """One shape for every refusal, with the code at the top level.

    `detail` is a plain string as well, because that is where an HTTP client
    looks first and a caller should not have to understand this envelope to log
    something useful.
    """
    body: dict = {"code": exc.code, "detail": exc.message}
    if exc.code == "CV_REQUIRED":
        body["cv_required"] = True
        body["cv_policy_version"] = policy_version()
    elif cv_required is not None:
        body["cv_required"] = cv_required
    return JSONResponse(status_code=exc.status_code, content=body)


@app.get("/policy/cv-required")
def cv_policy_lookup(
    destination_country: str | None = Query(default=None),
    job_category: str | None = Query(default=None),
    _service: None = Depends(require_service_key),
) -> dict:
    """Whether a CV is needed for this destination and job.

    Asked by the bot mid-conversation, so the question it puts next matches the
    rule that will be applied when it submits. It is advisory in exactly one
    sense: `POST /candidates` re-derives the answer and does not consult what
    the bot was told here, so a stale cache on the bot's side costs a wrong
    question and never a wrong record.

    An unknown combination is not an error. It resolves to the policy's default,
    which is "required" — the safe direction, because an unnecessary CV costs a
    question and a missing one costs a placement.
    """
    return {
        "destination_country": destination_country,
        "job_category": job_category,
        "cv_required": is_cv_required(destination_country, job_category),
        "policy_version": policy_version(),
    }


@app.post("/candidates", status_code=201)
def create_whatsapp_candidate(
    payload: WhatsAppCandidateIn,
    response: Response,
    _service: None = Depends(require_service_key),
):
    """Create (or refresh) one candidate submitted by the WhatsApp bot.

    WhatsApp only. Email candidates are created by the mailbox pipeline and by
    nothing else: that path already resolves a thread, an attachment and a
    résumé hash into a record, and a second door into the same collection would
    be a second set of rules to keep in step with the first.

    The order of operations lives in `intake_whatsapp_candidate`. What this
    function does is what a route should: authenticate, validate the shape,
    store the file if one came with it, and translate the outcome into HTTP.
    """
    if (payload.source or "").strip().lower() != "whatsapp":
        return JSONResponse(
            status_code=422,
            content={
                "code": "unsupported_source",
                "detail": (
                    "this endpoint creates whatsapp candidates only; email candidates "
                    "are created by the mailbox pipeline"
                ),
            },
        )

    # A typo must not sail through to the policy table and land on the default,
    # which would look like a working rule and be nothing of the sort. Absent is
    # allowed — a candidate bound for the Gulf never answers this question, and
    # an unknown category resolves to "CV required" anyway.
    #
    # Checked against the table rather than the built-in tuple, which is what
    # `known_job_ids` was written for and was never wired to. The two disagree
    # the moment an admin adds a job: the bot offers it within five minutes, a
    # candidate picks it, and the submission is refused as an unknown category —
    # so Data Management could add a row that nobody could then apply for, and
    # the failure landed on the candidate rather than on the person who made it.
    #
    # The union is deliberate. `known_job_ids` reads the table, so a job retired
    # after somebody answered it — and "other", if a deployment's table has no
    # row for it — stay acceptable. This check exists to catch a typo; no
    # narrowing of it is worth refusing a real registration over.
    category = (payload.profile.job_category or "").strip()
    accepted = set(known_job_ids()) | set(JOB_CATEGORIES)
    if category and category not in accepted:
        return JSONResponse(
            status_code=422,
            content={
                "code": "unknown_job_category",
                "detail": (
                    f"job_category {category!r} is not one of: {', '.join(sorted(accepted))}"
                ),
            },
        )

    # The profile the candidate answered, and then the CV they sent, in that
    # order.
    #
    # The order is the point. Both describe the same person and they disagree
    # constantly — a CV two years old names an employer the candidate has since
    # left. What the candidate typed into the bot is what they say about
    # themselves *today*, and a résumé is a document about their past, so an
    # answer is never overwritten by an extraction. What the CV supplies is
    # everything the questions never asked for: the employment history, the
    # education, the certificates.
    #
    # The overlay drops empty values as well as absent ones, and that is not a
    # nicety. `skills`, `certifications`, `languages` and `trade_skills` all
    # default to `[]` on the profile model, so an unconditional overlay would
    # have every CV's certificate list wiped out by the empty list the profile
    # carries — the data would arrive, be parsed, and be overwritten with
    # nothing in the same request.
    fields: dict = {}
    if payload.cv is not None:
        fields.update(_cv_profile_fields(payload.cv))

    for key, value in payload.profile.model_dump(exclude_none=True).items():
        if value in (None, "", [], {}):
            continue
        fields[key] = value

    profile = CandidateProfile(
        # True only when a résumé was actually read. A profile assembled from
        # tapped answers is not a parsed résumé, and saying otherwise would put
        # a confidence score on a form somebody filled in by tapping.
        is_resume=payload.cv is not None,
        confidence=payload.cv.confidence or 0.0 if payload.cv is not None else 0.0,
        **fields,
    )

    repository = repo()
    legacy_conversation = (
        payload.registration is not None or payload.job is not None or payload.cv is not None
    )

    # The file, if one came with the submission. Written before the record so a
    # storage failure refuses the intake rather than leaving a candidate whose
    # résumé pointer leads nowhere.
    stored_resume = None
    raw_resume: bytes | None = None
    if payload.resume is not None:
        try:
            raw_resume = base64.b64decode(payload.resume.content_base64, validate=True)
        except (binascii.Error, ValueError):
            return JSONResponse(
                status_code=422,
                content={"code": "invalid_resume", "detail": "resume content is not valid base64"},
            )
        try:
            stored_resume = store_resume(
                # Keyed on the submission rather than the candidate id, which
                # does not exist yet. Stable per candidate, so a retry overwrites
                # its own file instead of leaving a trail of orphans.
                candidate_id=_resume_owner_hint(payload.idempotency_key),
                data=raw_resume,
                filename=payload.resume.filename,
                mime_type=payload.resume.mime_type,
            )
        except ResumeRejected as exc:
            return JSONResponse(status_code=422, content={"code": exc.code, "detail": exc.message})

    try:
        result = intake_whatsapp_candidate(
            profile=profile,
            idempotency_key=payload.idempotency_key,
            cv_required_claim=payload.cv_required_claim,
            resume=stored_resume,
            registration=payload.registration,
            job=payload.job,
            identity=(
                payload.identity.model_dump(mode="python")
                if payload.identity and legacy_conversation
                else None
            ),
            passport_number=_passport_number_from_identity(payload.identity),
            repo=repository,
        )
    except IntakeError as exc:
        return _intake_error_response(exc)
    except DuplicateKeyError:
        # The résumé hash collided: this exact file is already on file under
        # someone else. Reported rather than merged — two people who sent the
        # same document is a question for a human.
        return JSONResponse(
            status_code=409,
            content={
                "code": "duplicate_resume",
                "detail": "this resume is already on another candidate",
            },
        )

    update_nationality_check(repository, result.candidate_id)

    set_source_bot = getattr(repository, "set_source_bot", None)
    if callable(set_source_bot):
        set_source_bot(
            result.candidate_id,
            number=payload.source_bot_number or "",
            phone_number_id=payload.source_bot_id or "",
        )

    # The Aadhaar and the passport, filed against whichever candidate the
    # intake resolved. After the intake and never before it: these belong to a
    # candidate, and on a late upload — the common case, since documents are
    # the last thing a registration collects — that candidate is one who has
    # existed since Tuesday. Filing them first would mean choosing an owner
    # before the code whose job that is had run.
    #
    # Failures here are reported, not raised. The profile is written by the
    # time this runs and an unreadable passport must not undo a registration.
    identity_filed: list[dict] = []
    if payload.identity is not None and not legacy_conversation:
        identity_filed = [
            {
                "document_type": entry.document_type,
                "record_id": entry.record_id,
                "stored": entry.stored,
                **({"skipped": entry.skipped} if entry.skipped else {}),
            }
            for entry in file_identity_documents(
                candidate_id=result.candidate_id,
                section=payload.identity.model_dump(exclude_none=True),
                idempotency_key=payload.idempotency_key,
            )
        ]

    # A combined file can arrive in the bot's CV slot. Classify its pages and
    # send identity pages to their own VeriIS modes just as the email pipeline
    # does, while retaining the untouched bundle as the downloadable resume.
    embedded_identity: list[str] = []
    if raw_resume is not None and stored_resume is not None and payload.resume is not None:
        from app.services.candidate_upload_intake import (
            UploadedDocument,
            route_embedded_identity_documents,
        )

        key_parts = payload.idempotency_key.split("/")
        embedded_identity = route_embedded_identity_documents(
            UploadedDocument(
                data=raw_resume,
                filename=payload.resume.filename,
                mime_type=payload.resume.mime_type,
            ),
            candidate_id=result.candidate_id,
            storage_key=stored_resume.storage_key,
            provider="whatsapp",
            account_id=key_parts[1] if len(key_parts) > 1 else "bot",
            message_id=payload.idempotency_key,
            attachment_id=stored_resume.sha256,
        )

    # 201 only when something was actually created. A replay of the same key,
    # and a re-registration that refreshed someone already on file, are both
    # 200: nothing new exists because of them.
    if not result.created:
        response.status_code = 200

    return {
        "success": True,
        "candidate_id": result.candidate_id,
        "created": result.created,
        "cv_required": result.cv_required,
        "cv_policy_version": result.cv_policy_version,
        "policy_overrode_claim": result.policy_overrode_claim,
        # So the bot knows which documents landed and can stop offering the
        # ones that did. An empty list is a submission that carried none.
        "identity_documents": identity_filed,
        "embedded_identity_documents": embedded_identity,
    }


def _cv_profile_fields(cv: "WhatsAppCvIn") -> dict:
    """The parts of a read CV that belong on the profile.

    A rename layer and nothing more: the bot already sends these under this
    system's own names, so what this does is drop the fields that describe the
    *file* — its name, its digest, when it was read — from the fields that
    describe the *person*. Those belong in `additional_info`, where a recruiter
    can see which document a value came off without them cluttering the profile.

    Empty values are dropped rather than sent as blanks. A CV that named no
    employers must not overwrite an employer the candidate typed in, and on this
    path an empty list would do exactly that.
    """
    ABOUT_THE_FILE = {
        "filename",
        "mime_type",
        "sha256",
        "uploaded_at",
        "extracted_at",
        "confidence",
        "needs_review",
        "industry",
        "additional_info",
    }

    values = cv.model_dump(exclude_none=True)
    fields = {
        key: value
        for key, value in values.items()
        if key not in ABOUT_THE_FILE and value not in (None, "", [], {})
    }

    # Where the CV came from, kept with whatever else had no field of its own.
    # A recruiter looking at an employment history needs to be able to ask
    # "off which document?", and this is the answer.
    extra = dict(cv.additional_info or {})
    for key in ("filename", "sha256", "uploaded_at", "extracted_at", "industry"):
        value = values.get(key)
        if value:
            extra[f"cv_{key}" if key != "industry" else "industry"] = value
    if cv.needs_review is not None:
        extra["cv_needs_review"] = cv.needs_review
    if extra:
        fields["additional_info"] = extra

    return fields


def _resume_owner_hint(idempotency_key: str) -> str:
    """A short, stable, filesystem-safe stand-in for the candidate id.

    A résumé sent with a submission is stored before the candidate exists, so
    there is no id to key it on. The idempotency key is the next best thing:
    stable across retries of the same submission, unique per candidate, and
    already the identifier this whole flow turns on.
    """
    return "wa" + hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:20]


@app.post("/candidates/{candidate_id}/resume")
def upload_candidate_resume(
    candidate_id: str,
    file: UploadFile = File(...),
    _service: None = Depends(require_service_key),
):
    """Attach a résumé to a candidate who already exists.

    For the file that arrives after the person does: someone the policy exempted
    who sent a CV anyway, or who sends one later. A candidate the policy
    *requires* a CV for never reaches this endpoint, because they could not have
    been created without the file in the first place.

    WhatsApp candidates only. An email candidate's résumé is the thing they were
    created from, and replacing it here would leave the record disagreeing with
    the message it was ingested from.
    """
    repository = repo()
    record = repository.get(candidate_id)
    if not record:
        raise HTTPException(status_code=404, detail="Candidate not found")
    if record.source != "whatsapp":
        raise HTTPException(
            status_code=409,
            detail="this endpoint attaches resumes to whatsapp candidates only",
        )
    if record.resume is not None:
        # Attaching, not replacing. A recruiter may have read the résumé on file
        # and formed a view of this candidate, and swapping the document
        # underneath that view is a substitution rather than a refresh — one
        # that would happen silently. The bot treats this as an ordinary outcome
        # and keeps its own copy.
        return JSONResponse(
            status_code=409,
            content={
                "code": "resume_already_present",
                "detail": "this candidate already has a resume; it was not replaced",
            },
        )

    data = file.file.read()
    try:
        stored = store_resume(
            candidate_id=candidate_id,
            data=data,
            filename=file.filename,
            mime_type=file.content_type,
        )
    except ResumeRejected as exc:
        return JSONResponse(status_code=422, content={"code": exc.code, "detail": exc.message})

    # The same file on two people is ordinary: one agent, one family. Refusing it
    # left the second person with no CV to open.
    if not repository.attach_shared_resume(candidate_id, stored):
        raise HTTPException(status_code=404, detail="Candidate not found")

    return {
        "success": True,
        "candidate_id": candidate_id,
        "resume": stored.model_dump(mode="json"),
    }


@app.post("/candidates/{candidate_id}/identity/{document_type}/{record_id}/file")
def attach_identity_document_file(
    candidate_id: str,
    document_type: str,
    record_id: str,
    file: UploadFile = File(...),
    _service: None = Depends(require_service_key),
):
    """The scan itself, for a document the submission already described.

    Two requests rather than one, and the split is the same one the résumé
    already makes: the record travels with every submission because it is small
    and a partial sync runs on every answered question, and the bytes travel
    once because they are not. What makes "once" work is that the bot knows the
    digest it has handed over and stops offering the same file.

    The record has to exist first — this attaches a file to a document, it does
    not create one. A 404 here means the submission carrying that document has
    not landed yet, and the bot's next sync sends both in the right order.

    Multipart rather than base64, exactly as `POST /candidates/{id}/resume`: a
    passport photograph is a couple of megabytes and base64 would make it a
    third bigger for nothing.
    """
    from app.db.identity_records import DOCUMENT_TYPES, attach_file, find_one
    from app.services import identity_files

    if document_type not in DOCUMENT_TYPES:
        raise HTTPException(
            status_code=404,
            detail=f"'{document_type}' is not an identity document type",
        )

    record = repo().get(candidate_id)
    if not record:
        raise HTTPException(status_code=404, detail="Candidate not found")
    if record.source != "whatsapp":
        # An email candidate's identity documents are pages of the bundle they
        # were ingested from, and `identity_files.load` cuts them out of it on
        # demand. Writing a second copy over the top would leave the record
        # disagreeing with the file it names.
        raise HTTPException(
            status_code=409,
            detail="this endpoint attaches scans to whatsapp candidates only",
        )

    try:
        # Conversations filed through the legacy intake stored their records
        # as `whatsapp:<id>`, while the bot still names them by the bare id.
        doc = (
            find_one(candidate_id, document_type, record_id)
            or find_one(candidate_id, document_type, f"whatsapp:{record_id}")
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"Identity records unavailable: {exc}")
    if not doc:
        return JSONResponse(
            status_code=404,
            content={
                "code": "identity_record_not_found",
                "detail": (
                    f"no {document_type} record {record_id!r} for this candidate — "
                    "send the submission describing it first"
                ),
            },
        )

    try:
        stored = identity_files.store(
            candidate_id=candidate_id,
            document_type=document_type,
            record_id=doc["_id"],
            data=file.file.read(),
            filename=file.filename,
            mime_type=file.content_type,
            # So a file already on this record, or already stored as this
            # candidate's résumé, is pointed at rather than written again.
            existing=doc.get("file"),
            resume=record.resume,
        )
    except identity_files.IdentityRejected as exc:
        return JSONResponse(status_code=422, content={"code": exc.code, "detail": exc.message})

    if not attach_file(document_type, doc["_id"], candidate_id, stored):
        raise HTTPException(status_code=404, detail="Identity record not found")

    return {
        "success": True,
        "candidate_id": candidate_id,
        "document_type": document_type,
        "record_id": record_id,
        # Never the storage key. The name, type and size are what a caller can
        # do anything with.
        "file": {
            key: stored.get(key)
            for key in ("filename", "mime_type", "size", "sha256", "shared_with_resume")
            if stored.get(key) is not None
        },
    }


# --------------------------------------------------------------------------- #
#  B2B enquiries, as the bot files them
#
#  The other half of what the bot collects. Same credential as the candidate
#  intake, deliberately: it is the same system on the other end of the wire, and
#  a second key would be a second secret to rotate for no gain in what either
#  one protects.
# --------------------------------------------------------------------------- #


class B2BEnquiryIn(BaseModel):
    """What the bot may say about a manpower requirement. An allow-list.

    `extra="ignore"` for the same reason the candidate intake uses it: the bot's
    own conversation record carries far more than this system has a screen for,
    and a model that accepted whatever arrived would start storing it the first
    time a mapping bug sent it. Fields not named below are dropped at the door.

    Almost everything is optional, and that is not laxity. An agent messages
    "I need 40 welders for Qatar" and leaves; refusing that for want of a
    contact email loses the enquiry entirely, and an enquiry with three fields
    filled in is still an enquiry a recruiter can act on. What cannot be missing
    is the two things that make it *findable*: who to call back, and a key that
    stops a retry filing it twice.
    """

    model_config = ConfigDict(extra="ignore")

    #: Unique per *enquiry*, not per sender — an agent raises many, and each one
    #: is a real vacancy. A submission id, not a WhatsApp user id.
    idempotency_key: str = Field(min_length=1, max_length=200)

    party_type: str | None = None
    company_name: str | None = Field(default=None, max_length=200)
    #: The one field the screen cannot render a row without. The bot falls back
    #: to the sender's WhatsApp display name, and then to their number.
    contact_name: str = Field(min_length=1, max_length=200)
    phone: str | None = Field(default=None, max_length=40)
    phone_e164: str | None = Field(default=None, max_length=40)
    email: str | None = Field(default=None, max_length=200)
    country: str | None = Field(default=None, max_length=100)
    city: str | None = Field(default=None, max_length=100)

    #: What they asked for, in their own words. The field a recruiter reads
    #: first, and the only one that survives every conversation that went off
    #: the script.
    requirement: str | None = Field(default=None, max_length=4000)
    job_title: str | None = Field(default=None, max_length=200)
    #: The taxonomy id, when they picked from the list the bot offered.
    job_id: str | None = Field(default=None, max_length=80)
    headcount: int | None = None
    destination_country: str | None = Field(default=None, max_length=100)
    salary_budget: str | None = Field(default=None, max_length=120)
    experience_required: str | None = Field(default=None, max_length=120)
    skills: list[str] | str = Field(default_factory=list)
    #: When they need people, in their own words — "next month", "before Eid".
    #: Free text because that is how the question gets answered.
    needed_by: str | None = Field(default=None, max_length=120)
    notes: str | None = Field(default=None, max_length=4000)

    wa_user_id: str | None = Field(default=None, max_length=100)


def _enquiry_changed(enquiry_id: str) -> None:
    """Have open B2B Enquiries screens reload. The bot's enquiries have no owner."""
    from app.notifications import publish_work_changed

    publish_work_changed("b2b_enquiries_changed", enquiry_id, [], users=users)


@app.post("/b2b-enquiries", status_code=201)
def create_b2b_enquiry(
    payload: B2BEnquiryIn,
    response: Response,
    _service: None = Depends(require_service_key),
) -> dict:
    """File one manpower requirement raised over WhatsApp.

    Stores what was said and nothing more. It does not create a job order, does
    not allocate anyone, and does not create a Sourcing Hub record for a company
    nobody at the agency has agreed to work with — it only *matches* against the
    ones already on file, so a known agent's enquiry arrives with their name on
    it. Every one of those is a decision, and the screen is where they are taken.

    201 when the enquiry is new, 200 on a replay of the same key. Both return
    the enquiry, so a bot that timed out and retried can tell the operator which
    reference the agency will quote back without needing to know which of the
    two calls actually stored it.
    """
    from app.db.b2b_enquiries import record_enquiry

    doc, created = record_enquiry(payload.model_dump(exclude_none=True), source="whatsapp")
    if created:
        _enquiry_changed(doc["id"])
    else:
        response.status_code = 200

    log.info(
        "B2B enquiry %s from %s (%s) — %s",
        doc.get("id"),
        doc.get("company_name") or doc.get("contact_name"),
        doc.get("party_type"),
        "created" if created else "replayed",
    )

    return {
        "success": True,
        "created": created,
        "enquiry_id": doc.get("id"),
        "status": doc.get("status"),
        # Echoed back so the bot can confirm the requirement it just read out to
        # the agent is the one the CRM stored, rather than assuming it.
        "enquiry": _enquiry_json(doc),
    }


@app.post("/b2b-enquiries/{enquiry_id}/documents/{kind}")
def attach_b2b_document(
    enquiry_id: str,
    kind: str,
    file: UploadFile = File(...),
    _service: None = Depends(require_service_key),
):
    """One file for an enquiry already filed: a company certificate or an ID card.

    Safe to repeat. The same bytes again change nothing, and different bytes
    replace what was there.
    """
    from app.db.b2b_enquiries import get_enquiry
    from app.services import enquiry_documents, identity_files

    if kind not in enquiry_documents.KINDS:
        raise HTTPException(status_code=404, detail=f"'{kind}' is not a document of an enquiry")
    doc = get_enquiry(enquiry_id)
    if not doc:
        return JSONResponse(
            status_code=404,
            content={"code": "enquiry_not_found", "detail": "No enquiry with that id"},
        )
    # One byte past the limit is enough to know it is too large.
    data = file.file.read(identity_files.MAX_IDENTITY_BYTES + 1)
    try:
        updated = enquiry_documents.store(doc, kind, data, file.content_type)
    except identity_files.IdentityRejected as exc:
        return JSONResponse(status_code=422, content={"code": exc.code, "detail": exc.message})
    if not updated:
        return JSONResponse(
            status_code=404,
            content={"code": "enquiry_not_found", "detail": "No enquiry with that id"},
        )
    _enquiry_changed(enquiry_id)
    return {"success": True, "enquiry_id": enquiry_id, "kind": kind}


# --------------------------------------------------------------------------- #
#  Data Management
#
#  The jobs the agency recruits for, the countries it sends people to, and the
#  questions it asks about a job. Admin-owned, and the reason they are here
#  rather than in a constant somewhere is that the person who knows a new job
#  has opened is an admin and not a programmer.
#
#  Two consumers, and only one of them is this screen: the CV policy resolves
#  `destination_country + job_id` against these rows, and the WhatsApp bot draws
#  its job and country questions from them. Adding a job here is what puts it in
#  front of candidates.
# --------------------------------------------------------------------------- #


class JobDesignationIn(BaseModel):
    """A job as the admin form submits it."""

    model_config = ConfigDict(extra="ignore")

    #: Omitted when creating — the id is derived from the title once and then
    #: never changes, because it is what the CV rules and every candidate
    #: already on file point at.
    id: str | None = None
    title: str = Field(min_length=1, max_length=80)
    active: bool = True
    bot_visible: bool = True
    bot_order: int = 100
    #: The rule when no country says otherwise.
    cv_required_default: bool = True
    #: `{"Malaysia": false}` — the exceptions. Keys are country names as a
    #: person writes them; matching is case-insensitive.
    cv_overrides: dict[str, bool] = Field(default_factory=dict)


class CountryIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str | None = None
    name: str = Field(min_length=1, max_length=60)
    active: bool = True
    bot_visible: bool = True
    bot_order: int = 100


class JobQuestionIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str | None = None
    job_id: str = Field(min_length=1)
    text: str = Field(min_length=1, max_length=300)
    #: `text` for a typed answer, `choice` for a tap.
    kind: str = "text"
    choices: list[str] = Field(default_factory=list)
    required: bool = False
    order: int = 100
    active: bool = True


class BotSuppressionNumberIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    phone: str = Field(min_length=1, max_length=40)
    label: str = Field(default="", max_length=100)


@app.get("/bot-suppression-numbers")
def list_bot_suppression_numbers(
    _user: dict = Depends(require_page("data-management")),
) -> dict:
    from app.db.bot_suppression_numbers import list_numbers

    return {"items": list_numbers()}


@app.post("/bot-suppression-numbers", status_code=201)
def create_bot_suppression_number(
    payload: BotSuppressionNumberIn,
    user: dict = Depends(require_page("data-management")),
) -> dict:
    from app.db.bot_suppression_numbers import add_number

    try:
        item = add_number(payload.phone, payload.label, str(user.get("email") or ""))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"status": "ok", "item": item}


@app.delete("/bot-suppression-numbers/{number_id}")
def remove_bot_suppression_number(
    number_id: str,
    _user: dict = Depends(require_page("data-management")),
) -> dict:
    from app.db.bot_suppression_numbers import delete_number

    if not delete_number(number_id):
        raise HTTPException(status_code=404, detail="Suppressed number not found")
    return {"status": "deleted", "id": number_id}


class EmailSuppressionIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    sender: str = Field(min_length=1, max_length=254)
    label: str = Field(default="", max_length=100)


@app.get("/email-suppressions")
def list_email_suppressions(
    _user: dict = Depends(require_page("data-management")),
) -> dict:
    from app.db.email_suppressions import list_senders

    return {"items": list_senders()}


@app.post("/email-suppressions", status_code=201)
def create_email_suppression(
    payload: EmailSuppressionIn,
    user: dict = Depends(require_page("data-management")),
) -> dict:
    from app.db.email_suppressions import add_sender

    try:
        item = add_sender(payload.sender, payload.label, str(user.get("email") or ""))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"status": "ok", "item": item}


@app.delete("/email-suppressions/{entry_id}")
def remove_email_suppression(
    entry_id: str,
    _user: dict = Depends(require_page("data-management")),
) -> dict:
    from app.db.email_suppressions import delete_sender

    if not delete_sender(entry_id):
        raise HTTPException(status_code=404, detail="Suppressed sender not found")
    return {"status": "deleted", "id": entry_id}


@app.get("/job-designations")
def list_job_designations(
    _user: dict = Depends(require_page("data-management", "candidate-entry")),
) -> dict:
    from app.db.taxonomy import list_jobs

    return {"items": list_jobs()}


@app.post("/job-designations")
def save_job_designation(payload: JobDesignationIn, user: dict = Depends(require_page("data-management"))) -> dict:
    """Create a job, or edit one that exists.

    The id is generated from the title on creation and is immutable afterwards.
    That is the difference between a label and a key: a title is something a
    person rewords, and every CV rule, every candidate record and every message
    the bot has ever sent points at the id.
    """
    from app.db.taxonomy import get_job, job_doc, slugify, upsert_job

    if payload.id:
        existing = get_job(payload.id)
        if not existing:
            raise HTTPException(status_code=404, detail="Job designation not found")
        updated = dict(existing)
        updated.update(
            {
                "title": payload.title.strip(),
                "active": payload.active,
                "bot_visible": payload.bot_visible,
                "bot_order": payload.bot_order,
                "cv_required_default": payload.cv_required_default,
                "cv_overrides": {
                    (k or "").strip().casefold(): bool(v)
                    for k, v in payload.cv_overrides.items()
                    if (k or "").strip()
                },
            }
        )
        saved = upsert_job(updated)
        log.info("Job designation %s edited by %s", saved["id"], user.get("email"))
        return {"status": "ok", "item": saved}

    job_id = slugify(payload.title)
    if get_job(job_id):
        raise HTTPException(
            status_code=409,
            detail=f"A job with the id {job_id!r} already exists — edit that one instead",
        )

    saved = upsert_job(
        job_doc(
            job_id=job_id,
            title=payload.title,
            cv_required_default=payload.cv_required_default,
            cv_overrides=payload.cv_overrides,
            bot_visible=payload.bot_visible,
            bot_order=payload.bot_order,
            active=payload.active,
            created_by=user.get("email"),
        )
    )
    log.info("Job designation %s created by %s", saved["id"], user.get("email"))
    return {"status": "ok", "item": saved}


@app.delete("/job-designations/{job_id}")
def retire_job_designation(job_id: str, _user: dict = Depends(require_page("data-management"))) -> dict:
    """Retire a job. It is deactivated, never erased — candidates point at it."""
    from app.db.taxonomy import delete_job

    if not delete_job(job_id):
        raise HTTPException(status_code=404, detail="Job designation not found")
    return {"status": "retired", "id": job_id}


@app.get("/countries")
def list_country_rows(
    _user: dict = Depends(
        require_page("data-management", "candidate-entry", "sourcing", "job-orders")
    ),
) -> dict:
    from app.db.taxonomy import list_countries

    return {"items": list_countries()}


@app.post("/countries")
def save_country(payload: CountryIn, user: dict = Depends(require_page("data-management"))) -> dict:
    from app.db.taxonomy import country_doc, slugify, upsert_country

    doc = country_doc(
        name=payload.name,
        bot_visible=payload.bot_visible,
        bot_order=payload.bot_order,
        active=payload.active,
        created_by=user.get("email"),
    )
    if payload.id:
        doc["_id"] = doc["id"] = payload.id
    else:
        doc["_id"] = doc["id"] = slugify(payload.name)

    saved = upsert_country(doc)
    log.info("Country %s saved by %s", saved["id"], user.get("email"))
    return {"status": "ok", "item": saved}


@app.delete("/countries/{country_id}")
def retire_country(country_id: str, _user: dict = Depends(require_page("data-management"))) -> dict:
    from app.db.taxonomy import delete_country

    if not delete_country(country_id):
        raise HTTPException(status_code=404, detail="Country not found")
    return {"status": "retired", "id": country_id}


@app.get("/job-questions")
def list_all_job_questions(
    job_id: str | None = Query(default=None), _user: dict = Depends(require_page("data-management"))
) -> dict:
    from app.db.taxonomy import list_job_questions

    return {"items": list_job_questions(job_id)}


@app.post("/job-questions")
def save_job_question(payload: JobQuestionIn, user: dict = Depends(require_page("data-management"))) -> dict:
    """A question the bot asks candidates who choose this job."""
    from app.db.taxonomy import get_job, question_doc, upsert_job_question

    if not get_job(payload.job_id):
        raise HTTPException(status_code=404, detail=f"No job with id {payload.job_id!r}")

    doc = question_doc(
        job_id=payload.job_id,
        text=payload.text,
        kind=payload.kind,
        choices=payload.choices,
        required=payload.required,
        order=payload.order,
        active=payload.active,
        question_id=payload.id,
        created_by=user.get("email"),
    )
    saved = upsert_job_question(doc)
    return {"status": "ok", "item": saved}


@app.delete("/job-questions/{question_id}")
def remove_job_question(question_id: str, _user: dict = Depends(require_page("data-management"))) -> dict:
    from app.db.taxonomy import delete_job_question

    if not delete_job_question(question_id):
        raise HTTPException(status_code=404, detail="Question not found")
    return {"status": "deleted", "id": question_id}


@app.get("/job-designations/{job_id}/cv-matrix")
def job_cv_matrix(job_id: str, _user: dict = Depends(require_page("data-management"))) -> dict:
    """What this job's rules actually resolve to, country by country.

    The admin form takes a default and a handful of exceptions; what a recruiter
    wants to see is the answer for each destination they actually send people
    to. Computed through the same function the bot's request goes through, so
    the screen cannot drift from the decision.
    """
    from app.db.taxonomy import get_job, list_countries
    from app.policy.cv_policy import resolve_cv_requirement

    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job designation not found")

    rows = []
    for country in list_countries(active_only=True):
        required, reason = resolve_cv_requirement(country["name"], job_id)
        rows.append(
            {
                "country": country["name"],
                "cv_required": required,
                "reason": reason,
                "is_override": (country["name"] or "").strip().casefold()
                in (job.get("cv_overrides") or {}),
            }
        )
    return {"job": job, "matrix": rows}


# --------------------------------------------------------------------------- #
#  The taxonomy, as the bot reads it
#
#  Service key, not a staff session: this is the bot asking what to put in front
#  of a candidate, and it is the same credential it submits candidates with.
#
#  Only what a candidate can be offered comes back — active, bot-visible, in the
#  order an admin put them in — because the bot's job is to ask a question, not
#  to filter an admin's spreadsheet.
# --------------------------------------------------------------------------- #
@app.get("/bot-suppression-directory")
def bot_suppression_directory(
    _service: None = Depends(require_service_key),
) -> dict:
    """Return the global inbound deny-list to the WhatsApp bot."""
    from app.db.bot_suppression_numbers import directory_numbers

    numbers = directory_numbers()
    return {"numbers": numbers, "count": len(numbers)}


@app.get("/agent-job-orders")
def bot_agent_job_orders(
    _service: None = Depends(require_service_key),
) -> dict:
    """Open job orders as agents may be told about them, for the WhatsApp bot.

    The bot answers a Sourcing Hub agent's questions from these and from the
    orders it sent that agent. Built by the broadcast's own field list
    (`agent_job_order_facts`), so the client's name never leaves.
    """
    from app.agent_whatsapp import open_job_order_facts
    from app.db.mongo import get_db

    items = open_job_order_facts(get_db())
    return {"items": items, "count": len(items)}


@app.get("/taxonomy")
def bot_taxonomy(_service: None = Depends(require_service_key)) -> dict:
    from app.db.taxonomy import BOT_LIST_LIMIT, list_countries, list_jobs, taxonomy_version

    jobs = list_jobs(bot_only=True)
    countries = list_countries(bot_only=True)

    return {
        "version": taxonomy_version(),
        # WhatsApp allows ten rows in a list and rejects an eleventh, so the bot
        # is told the limit rather than left to discover it. It shows the first
        # nine and an "Other" row; anything past that is reached by typing.
        "bot_list_limit": BOT_LIST_LIMIT,
        "jobs": [
            {"id": j["id"], "title": j["title"], "order": j.get("bot_order", 100)} for j in jobs
        ],
        "countries": [
            {"id": c["id"], "name": c["name"], "order": c.get("bot_order", 100)}
            for c in countries
        ],
    }


@app.get("/jobs/{job_id}/questions")
def bot_job_questions(job_id: str, _service: None = Depends(require_service_key)) -> dict:
    """The extra questions to ask a candidate who chose this job.

    Written by an admin who knows what a client asks about a welder and the bot
    does not. Returned in the admin's order; the bot asks them after the job is
    chosen and stores the answers on the candidate.
    """
    from app.db.taxonomy import list_job_questions

    return {
        "job_id": job_id,
        "questions": [
            {
                "id": q["id"],
                "text": q["text"],
                "kind": q.get("kind", "text"),
                "choices": q.get("choices", []),
                "required": bool(q.get("required")),
            }
            for q in list_job_questions(job_id, active_only=True)
        ],
    }


# --------------------------------------------------------------------------- #
#  What the bot needs to announce an allocation
#
#  Two reads, both on the service key. When a candidate is allocated the CRM
#  asks the bot to message the staff member on WhatsApp (see
#  `app.staff_whatsapp`), and that request carries two ids and nothing else.
#  These are what the bot reads back to compose the message.
#
#  Narrow on purpose. The bot is not handed the roster or the candidate record;
#  it is handed one staff member's contact details and the handful of facts that
#  appear in the message. A notification path that ships everything is a second
#  copy of the database on the other side of the wire, kept in step by nobody.
# --------------------------------------------------------------------------- #
@app.get("/staff/{staff_id}/contact")
def bot_staff_contact(staff_id: str, _service: None = Depends(require_service_key)) -> dict:
    """Where to reach one staff member, and whether they should be reached.

    `active` travels rather than being enforced here. A deactivated account can
    still own work — deleting an account is what redistributes its queue,
    deactivating one is not — so the bot is told the state and decides, keeping
    that decision beside the rest of the sending rules instead of splitting it
    across two services.
    """
    member = users.get(staff_id)
    if not member:
        raise HTTPException(status_code=404, detail="Staff account not found")

    return {
        "id": member.id,
        "name": member.name,
        "phone": member.phone,
        "role": member.role,
        "active": member.active,
    }


@app.get("/staff/admin-contacts")
def bot_admin_contacts(_service: None = Depends(require_service_key)) -> dict:
    """Everyone who should hear that work has gone unattended.

    Every admin, because that is who the SLA feed already goes to — an alert
    that reached one of three would be a rota nobody agreed to keep. Accounts
    with no number on file come back all the same: the bot skips them, and it
    logs which, which is how an admin finds out their own account is the one
    that has been silently excluded.

    Deactivated accounts do not appear — `list_admins` already excludes them,
    and that is the right rule here too: unlike a staff member, an admin holds
    no queue that outlives their account, so there is nothing a deactivated one
    still needs to be told about.
    """
    return {
        "contacts": [
            {"id": member.id, "name": member.name, "phone": member.phone}
            for member in users.list_admins()
        ]
    }


@app.get("/candidates/{candidate_id}/assignment-summary")
def bot_assignment_summary(
    candidate_id: str, _service: None = Depends(require_service_key)
) -> dict:
    """The facts the assignment message is built from, and nothing else.

    Deliberately not `GET /candidates/{id}`: that one answers a recruiter's
    screen and carries the whole profile, the stored OCR and the evaluation. The
    bot is composing a few lines of a WhatsApp message and has no use for the
    rest — and the less of a candidate that crosses this hop, the less there is
    to leak on the other side of it.

    `documents` is what is actually **on file**, not what the conversation set
    out to collect: "Documents: Passport, CV" is a claim about this record, and
    a bot that reported its own intentions would be announcing documents nobody
    can open.
    """
    record = repo().get(candidate_id)
    if not record:
        raise HTTPException(status_code=404, detail="Candidate not found")

    profile = record.profile

    documents: list[str] = []
    if record.resume:
        documents.append("CV")

    try:
        from app.db.identity_records import find_for_candidate

        found = find_for_candidate(candidate_id)
    except Exception as exc:  # noqa: BLE001
        # The identity collections being unreachable is not a reason to send no
        # message at all: everything else is already in hand, and a message
        # listing one document fewer beats silence about a new allocation.
        log.warning("Identity documents unavailable for candidate %s: %s", candidate_id, exc)
        found = {}

    if found.get("passport"):
        documents.append("Passport")
    if found.get("aadhaar"):
        documents.append("Aadhaar")

    return {
        "candidate_id": record.id,
        "source": record.source,
        "full_name": profile.full_name,
        # Where they want to work, never where they live. The message is read by
        # a recruiter deciding what to do with this person, and "Country: Tamil
        # Nadu" answers a question nobody asked — `country` and
        # `destination_country` exist as two fields precisely so that this
        # cannot be got wrong by accident.
        "destination_country": profile.destination_country,
        # Through the three in this order on purpose: the title they applied for
        # is what a person reads, their own words are better than a controlled
        # value, and the controlled value is better than a blank line.
        "job": profile.job_title or profile.job_preference or profile.job_category,
        "phone": profile.phone_e164 or profile.phone,
        "documents": documents,
        # So the bot can check it is announcing the allocation that actually
        # stands. A relay that arrives after a rebalance has moved the candidate
        # on would otherwise tell the wrong person they own them.
        "assigned_staff_id": record.assigned_staff_id,
        # *When* that allocation happened, which is what tells one assignment
        # apart from a retry of the same one. The bot messages once per moment:
        # a duplicate relay reads this same timestamp and is refused, while a
        # candidate genuinely moved back to a previous owner carries a new one
        # and is announced. Without it the bot could only dedupe on the pair of
        # ids, and A -> B -> A would go unsaid.
        "assigned_at": record.assigned_at.isoformat() if record.assigned_at else None,
    }


# --------------------------------------------------------------------------- #
#  User Management
#
#  Accounts and what each of them may reach. Two things an admin does here:
#  create a user, and decide which pages that user sees.
#
#  A grant puts a page on someone's rail and unlocks that page's own API. It
#  does not weaken record-level isolation: Candidates remains scoped to the
#  staff member's allocated profiles.
# --------------------------------------------------------------------------- #


class UserIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    #: Both optional only for an employee without CRM access, who never signs in.
    email: str = ""
    password: str = ""
    name: str = ""
    role: str = STAFF_ROLE
    page_grants: list[str] = Field(default_factory=list)
    action_grants: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    phone: str = Field(default="", max_length=40)
    branch: str = Field(default="", max_length=100)
    crm_access: bool = True

    @model_validator(mode="after")
    def sign_in_details_for_crm_users(self):
        if self.crm_access and len(self.email.strip()) < 3:
            raise ValueError("Email address is required.")
        if self.crm_access and len(self.password) < 6:
            raise ValueError("Password must be at least 6 characters.")
        if self.password and len(self.password) < 6:
            raise ValueError("Password must be at least 6 characters.")
        return self


class UserPatch(BaseModel):
    model_config = ConfigDict(extra="ignore")

    email: str | None = Field(default=None, min_length=3)
    name: str | None = None
    role: str | None = None
    active: bool | None = None
    password: str | None = Field(default=None, min_length=6)
    page_grants: list[str] | None = None
    action_grants: list[str] | None = None
    keywords: list[str] | None = None
    phone: str | None = Field(default=None, max_length=40)
    branch: str | None = Field(default=None, max_length=100)
    crm_access: bool | None = None

    @field_validator("email")
    @classmethod
    def email_is_not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Email address is required.")
        return value


def _branch_db():
    """The database the user accounts live in; branches are kept beside them."""
    return getattr(getattr(users, "_coll", None), "database", None)


def _branch_names() -> list[str]:
    """Branches for a listing's filter; the two originals if the registry is unreadable."""
    try:
        return all_branches(_branch_db())
    except Exception as exc:  # noqa: BLE001 - a filter is not worth failing the page for
        log.warning("Branch registry unavailable: %s", exc)
        return list(BRANCHES)


class BranchIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)


@app.get("/branches")
def list_branches(_user: dict = Depends(current_user)) -> dict:
    """Every branch an employee can belong to, for the dropdowns."""
    return {"items": all_branches(_branch_db())}


@app.get("/whatsapp-lines")
def list_whatsapp_lines(_user: dict = Depends(current_user)) -> dict:
    """The number and name of each WhatsApp line, by the id Meta gives it.

    A candidate's record says which line they wrote to by that id only. For
    everyone who can open a candidate, not only those with the inbox, so this
    carries nothing else about the line.
    """
    from app.inbox import store

    rows = store.numbers().find({}, {"display_phone_number": 1, "label": 1, "verified_name": 1})
    return {"items": [
        {
            "id": str(row["_id"]),
            "phone": row.get("display_phone_number") or "",
            "name": row.get("label") or row.get("verified_name") or "",
        }
        for row in rows
    ]}


@app.post("/branches", status_code=201)
def create_branch(payload: BranchIn, admin: dict = Depends(require_admin)) -> dict:
    try:
        name = add_branch(payload.name, admin["id"], _branch_db())
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    log.info("Branch %s added by %s", name, admin.get("email"))
    return {"status": "created", "name": name, "items": all_branches(_branch_db())}


@app.delete("/branches/{name}")
def delete_branch(name: str, admin: dict = Depends(require_admin)) -> dict:
    """Remove an added branch, provided nobody is still assigned to it."""
    in_use = [
        user.name for user in users.list_all(include_inactive=False)
        if user.branch and user.branch.casefold() == " ".join(name.split()).casefold()
    ]
    if in_use:
        raise HTTPException(
            status_code=409,
            detail=f"Move {', '.join(in_use)} to another branch before removing {name}.",
        )
    try:
        removed = remove_branch(name, _branch_db())
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=404, detail="Branch not found")
    log.info("Branch %s removed by %s", name, admin.get("email"))
    return {"status": "deleted", "items": all_branches(_branch_db())}


class HolidayIn(BaseModel):
    date: date_type
    name: str = Field(min_length=1, max_length=120)


@app.get("/holidays")
def list_government_holidays(_user: dict = Depends(current_user)) -> dict:
    """Government holidays declared from Data Management."""
    from app.attendance.office_calendar import builtin_holidays
    from app.holidays import list_holidays

    return {"items": list_holidays(), "builtin": builtin_holidays()}


@app.post("/holidays", status_code=201)
def create_government_holiday(payload: HolidayIn, admin: dict = Depends(require_admin)) -> dict:
    """Declare a date a holiday for everyone: no attendance owed, no payroll change."""
    from app.holidays import add_holiday, list_holidays

    try:
        holiday = add_holiday(payload.date, payload.name, admin["id"])
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    log.info("Holiday %s (%s) declared by %s", holiday["date"], holiday["name"], admin.get("email"))
    return {"status": "created", "holiday": holiday, "items": list_holidays()}


@app.delete("/holidays/{holiday_id}")
def delete_government_holiday(holiday_id: str, admin: dict = Depends(require_admin)) -> dict:
    from app.holidays import list_holidays, remove_holiday

    if not remove_holiday(holiday_id):
        raise HTTPException(status_code=404, detail="Holiday not found")
    log.info("Holiday %s removed by %s", holiday_id, admin.get("email"))
    return {"status": "deleted", "items": list_holidays()}


@app.get("/users")
def list_users(_user: dict = Depends(require_page("users"))) -> dict:
    """Every account, and the pages each one reaches."""
    from app.db.users import ADMIN_ONLY_PAGES, PAGES

    return {
        "items": [with_branch(u, u.to_public()) for u in users.list_all()],
        "branches": _branch_names(),
        # The vocabulary the permission screen renders its checkboxes from, so a
        # page added to the system appears there without a frontend release.
        # Admin-only pages are left out: nobody else can be given them.
        "pages": [page for page in PAGES if page not in ADMIN_ONLY_PAGES],
        "actions": list(ACTION_PERMISSIONS),
    }


@app.post("/users", status_code=201)
def create_user(payload: UserIn, admin: dict = Depends(require_page("users"))) -> dict:
    role = payload.role if payload.role in ROLES else STAFF_ROLE
    try:
        user = users.create(
            email=payload.email,
            password=payload.password,
            name=payload.name,
            role=role,
            page_grants=payload.page_grants,
            action_grants=payload.action_grants,
            phone=payload.phone,
            branch=payload.branch,
            crm_access=payload.crm_access,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    if payload.keywords:
        users.update_user(user.id, keywords=payload.keywords)
        user = users.get(user.id)

    log.info("User %s (%s) created by %s", payload.email, role, admin.get("email"))
    return {"status": "ok", "user": user.to_public()}


@app.patch("/users/{user_id}")
def update_user(user_id: str, payload: UserPatch, admin: dict = Depends(require_page("users"))) -> dict:
    """Edit an account, including which pages it reaches.

    Two guards, and both exist to stop an admin locking everybody out with one
    click: the last active administrator cannot be demoted, and cannot be
    deactivated. There is no way back from either through the interface that
    would have to be used to undo it.
    """
    from app.db.users import ADMIN_ROLE as _ADMIN

    target = users.get(user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    losing_an_admin = target.role == _ADMIN and (
        (payload.role is not None and payload.role != _ADMIN)
        or payload.active is False
        or payload.crm_access is False
    )
    if losing_an_admin and users.count_active_admins() <= 1:
        raise HTTPException(
            status_code=409,
            detail="This is the last active administrator; promote someone else first.",
        )

    try:
        updated = users.update_user(
            user_id,
            email=payload.email,
            name=payload.name,
            role=payload.role,
            active=payload.active,
            password=payload.password,
            page_grants=payload.page_grants,
            action_grants=payload.action_grants,
            keywords=payload.keywords,
            phone=payload.phone,
            branch=payload.branch,
            crm_access=payload.crm_access,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="User not found")

    _hand_over_if_gone(updated)
    log.info("User %s updated by %s", updated.email, admin.get("email"))
    return {"status": "ok", "user": updated.to_public()}


@app.delete("/users/{user_id}")
def delete_user(user_id: str, admin: dict = Depends(require_page("users"))) -> dict:
    """Permanently remove an account from MongoDB.

    Existing bearer tokens stop working immediately because every authenticated
    request resolves its subject against the ``users`` collection. Staff-owned
    queues are redistributed using the same rules as the Staff screen.
    """
    target = users.get(user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if user_id == admin.get("id"):
        raise HTTPException(status_code=409, detail="You cannot delete your own signed-in account.")
    if target.role == ADMIN_ROLE and target.active and users.count_active_admins() <= 1:
        raise HTTPException(
            status_code=409,
            detail="This is the last active administrator; promote someone else first.",
        )
    if target.role == STAFF_ROLE and not _has_action(admin, "reallocate-candidates"):
        raise HTTPException(status_code=404, detail="Not found")

    deleted = users.delete_user(user_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="User not found")

    outcome = (
        redistribute_from_staff(user_id, repo=repo(), users=users, actor=admin)
        if target.role == STAFF_ROLE
        else {"reallocated": 0, "orphaned": 0}
    )
    _hand_over_work(user_id)
    log.info("User %s permanently deleted by %s", target.email, admin.get("email"))
    return {
        "status": "deleted",
        "id": user_id,
        "reallocated": outcome.get("reallocated", 0),
        "orphaned": outcome.get("orphaned", 0),
    }


# Attendance routes are registered after their auth dependencies above exist,
# and before the catch-all static mount below.
from app.attendance.api import router as attendance_router
from app.payroll import router as payroll_router
from app.reimbursements import router as reimbursements_router
from app.mobile_calls import router as mobile_calls_router
from app.mobile_desk import router as mobile_desk_router
from app.mobile_pairing import router as mobile_pairing_router
from app.mobile_app import router as mobile_app_router
from app.mobile_team import router as mobile_team_router
from app.call_analytics import router as call_analytics_router
from app.call_report import router as call_report_router
from app.general_queries import router as general_queries_router
from app.website.api import router as website_router
from app.inbox.api import hooks as inbox_hooks, relay as inbox_relay, router as inbox_router
from app.mailboxes_api import router as mailboxes_router

app.include_router(attendance_router)
# Candidate matching lives under /job-orders/{id}/matching/... and needs the
# auth dependencies above; no path here collides with the job-order routes.
from app.matching.api import router as matching_router

app.include_router(matching_router)
# Before payroll, whose `/{year}/{month}` would otherwise claim these paths.
app.include_router(reimbursements_router)
app.include_router(payroll_router)
# Calls uploaded by the Call CRM Android app, and the staff views of them.
app.include_router(mobile_calls_router)
app.include_router(mobile_pairing_router)
# The Android app itself, uploaded by an admin, downloaded from a QR.
app.include_router(mobile_app_router)
app.include_router(mobile_desk_router)
app.include_router(mobile_team_router)
# The administrator's Call Tracking page, read from the same uploads.
app.include_router(call_analytics_router)
app.include_router(call_report_router)
# Resumes, questions and employer requests, delivered by the website's server.
app.include_router(website_router)
# The questions among them, each assigned to one staff member.
app.include_router(general_queries_router)
# The shared WhatsApp inbox, and the webhook Meta delivers its messages to.
# The mailboxes CVs are sent to, connected on the Configuration page.
app.include_router(mailboxes_router)
app.include_router(inbox_hooks)
app.include_router(inbox_relay)
app.include_router(inbox_router)


# Serve the static files from the Next.js export, when the build produced any.
#
# Two frontend layouts are supported and which one is in play is decided here,
# by whether the directory exists:
#
#   output: "export"      -> frontend/out, served from this process, same-origin
#   output: "standalone"  -> a Node server the frontend container runs itself,
#                            and nothing for FastAPI to serve
#
# The mount must come after every other route, so it acts as a fallback rather
# than shadowing the API.
frontend_out_dir = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "frontend", "out")
)

if os.path.exists(frontend_out_dir):
    app.mount("/", StaticFiles(directory=frontend_out_dir, html=True), name="frontend")
else:
    @app.get("/", include_in_schema=False)
    def service_root() -> dict:
        """What this process is, answered without touching anything that can be down.

        `/` was a bare 404 whenever the UI was not built into the image — which,
        under `output: "standalone"`, is always. A 404 says nothing about whether
        the API is up, where the UI went, or why ingestion is running inline, so
        each of those had to be dug out of container logs instead.

        Deliberately dependency-free: no database call, no auth, no request body.
        This is the endpoint that has to answer when the database is the thing
        that is down — `/health` counts candidates and so fails with it.
        """
        from app.tasks.health import workers_online

        try:
            # Memoised for 10s (60s when the answer is "no"), so this stays
            # cheap even if something polls it.
            queued = workers_online()
        except Exception:  # noqa: BLE001 — a broker that will not answer *is* the answer
            queued = False

        return {
            "service": app.title,
            "version": app.version,
            "status": "ok",
            "ui": "not served here — the frontend runs as its own service",
            "ingestion": (
                "queued on a Celery worker" if queued
                else "inline, in this process — no Celery worker is reachable"
            ),
            "health": "/health",
            "docs": "/docs",
        }


