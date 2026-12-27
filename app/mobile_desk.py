"""What the phone shows from the CRM: candidates and their callbacks, and what it writes back.

Scoped exactly as the CRM's own lists are (`app.api.routes._staff_scope`): a
staff member's phone gets the candidates allocated to them and the callbacks
among them; a manager's or administrator's gets the whole desk, each row naming
its recruiter, as their Candidates and Tasks pages do in the CRM. Callbacks are
the same work the Tasks page lists (`app.api.routes.callback_task_items`).

The one write is `POST /outcomes`: what the recruiter said about a call on the
phone's outcome sheet. It tags the uploaded call and records the verdict on the
candidate through the CRM's own `save_evaluation`, the same history entry a
verdict typed in the CRM writes, which clears or reschedules the callback.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app import mobile_calls as mobile
from app import mobile_demo
from app.api.routes import (
    CALLBACK_DELAY_HOURS,
    CALLBACK_OVERDUE_HOURS,
    CALLBACK_TASK_FIELDS,
    callback_task_item,
    callback_task_items,
    is_callback_task,
)
from app.db.users import STAFF_ROLE
from app.db.dedup import normalize_phone
from app.db.mongo import get_candidates_collection
from app.db.repository import _id_filter

router = APIRouter(prefix="/api/mobile", tags=["mobile"])

_CANDIDATE_FIELDS = {
    "candidate_code": 1,
    "profile.full_name": 1,
    "profile.email": 1,
    "profile.phone": 1,
    "profile.phone_e164": 1,
    "profile.job_title": 1,
    "profile.destination_country": 1,
    "phone_key": 1,
    "evaluation_status": 1,
    "evaluated_at": 1,
    "callback_at": 1,
    "recruitment_status": 1,
    "interview_at": 1,
    "interview_status": 1,
    "created_at": 1,
    "updated_at": 1,
    "assigned_staff_id": 1,
    "assigned_staff_name": 1,
    "assigned_at": 1,
    "reassigned_at": 1,
    # Profiles the WhatsApp bot wrote keep the number at the top level.
    "phone": 1,
    "mobileNumber": 1,
    "waId": 1,
}
#: Where a number can sit on a candidate, best first (`_candidate_row`).
_NUMBER_FIELDS = ("profile.phone_e164", "profile.phone", "phone", "mobileNumber", "waId")

#: What the phone's outcome sheet can say about a call.
OUTCOMES = ("interested", "not_interested", "callback", "not_reachable", "wrong_number")
#: Outcomes that schedule another call, and so carry a call-back time.
_CALLING_AGAIN = ("callback", "not_reachable")
#: Verdicts a phone call never moves a candidate back from.
ADVANCED_STATUSES = ("shortlisted", "interviewing", "hired")
#: What each outcome records, for a candidate not already advanced.
_OUTCOME_STATUS = {
    "interested": "shortlisted",
    "not_interested": "rejected",
    "callback": "callback",
    "not_reachable": "callback",
    "wrong_number": "on_hold",
}
#: An unanswered call is tried again this long after, unless the recruiter picked a time.
RETRY_AFTER_NO_ANSWER = timedelta(hours=2)
#: How far in the past a call-back time may be and still be taken: phone clocks
#: drift, and the outcome sheet may have sat open for a minute.
CALLBACK_PAST_GRACE = timedelta(minutes=5)
NOTE_MAX = 1000


def _candidates():
    return get_candidates_collection()


def _repo():
    """The CRM's candidate repository, looked up on each call so tests can swap it."""
    from app.api import routes

    return routes.repo()


def _staff_scope(user) -> str | None:
    """The staff ID to filter on, or None for the whole desk: the CRM's own rule."""
    return user.id if user.role == STAFF_ROLE else None


def _stored_utc(value) -> Optional[datetime]:
    """A stored timestamp as aware UTC; pymongo hands them back naive, already in UTC."""
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _allocated_at(doc: dict) -> Optional[datetime]:
    """When the candidate reached their current recruiter: the latest allocation, else when created.

    `assigned_at` is a fresh allocation; `reassigned_at` a move that kept the
    verdict (re-homing, leave cover). Either way it is new on that desk.
    """
    moves = [moment for moment in map(_stored_utc, (doc.get("assigned_at"), doc.get("reassigned_at"))) if moment]
    return max(moves) if moves else _stored_utc(doc.get("created_at"))


def _candidate_row(doc: dict) -> dict:
    profile = doc.get("profile") or {}
    phone = str(
        profile.get("phone_e164") or profile.get("phone") or doc.get("phone") or doc.get("mobileNumber") or doc.get("waId") or ""
    ).strip()
    return {
        "id": str(doc["_id"]),
        "code": doc.get("candidate_code") or "",
        "name": profile.get("full_name") or profile.get("email") or "Unnamed candidate",
        "phone": phone,
        # Last 10 digits, the key calls and candidates are matched on.
        "phone_key": doc.get("phone_key") or normalize_phone(phone) or "",
        "job_title": profile.get("job_title") or "",
        "destination_country": profile.get("destination_country") or "",
        "evaluation_status": doc.get("evaluation_status") or "pending",
        "recruitment_status": doc.get("recruitment_status") or "available",
        "interview_status": doc.get("interview_status") or "",
        "interview_at": mobile._iso(doc.get("interview_at")),
        "updated_at": mobile._iso(doc.get("updated_at")),
        "assigned_staff_name": doc.get("assigned_staff_name") or "",
        "assigned_staff_id": doc.get("assigned_staff_id") or "",
        "assigned_at": mobile._iso(_allocated_at(doc)),
        # Null until somebody records a verdict: a candidate nobody has worked yet.
        "evaluated_at": mobile._iso(doc.get("evaluated_at")),
        "callback_at": mobile._iso(doc.get("callback_at")),
    }


def _task_row(item: dict) -> dict:
    """A Tasks-page row (`callback_task_item`) as the phone reads it."""
    return {
        "candidate_id": item["candidate_id"],
        "candidate_code": item["candidate_code"],
        "candidate_name": item["candidate_name"],
        "phone": item["phone"],
        "phone_key": normalize_phone(item["phone"]) or "",
        "job_title": item["job_title"],
        "remarks": item["remarks"],
        "state": item["state"],
        "marked_at": mobile._iso(item["marked_at"]),
        "due_at": mobile._iso(item["due_at"]),
        "overdue_at": mobile._iso(item["overdue_at"]),
        "staff_id": item.get("staff_id") or "",
        "staff_name": item.get("staff_name") or "",
    }


#: The kinds of `_id` a candidate can have, in the order MongoDB sorts them: a string on
#: records the CRM created, an ObjectId on those the WhatsApp bot wrote.
_ID_KINDS = ("s", "o")
_FIRST_OBJECT_ID = ObjectId("0" * 24)


def _id_range(kind: str, last: Optional[str]) -> dict:
    """The `_id`s of one kind after `last` (all of that kind: None). A range only matches ids of its own type."""
    if kind == "s":
        return {"$gte": ""} if last is None else {"$gt": last}
    return {"$gte": _FIRST_OBJECT_ID} if last is None else {"$gt": ObjectId(last)}


def _candidate_page(scope: dict, after: str, limit: int) -> tuple[list[dict], Optional[str]]:
    """One page of the walk through every candidate in `scope`, and where the next page starts.

    The second value is None when this page is the last. The walk is in `_id`
    order, which never changes for a candidate: one edited while a phone is
    part-way through is neither missed nor sent twice (by `updated_at` it would
    jump to the front, behind the pages already fetched). The strings come
    first and then the ObjectIds, as MongoDB itself orders them.
    """
    kind, last = "s", None
    if after:
        kind, _, last = after.partition(":")
        try:
            if kind not in _ID_KINDS or not last:
                raise InvalidId(after)
            _id_range(kind, last)
        except (InvalidId, TypeError):
            raise HTTPException(status_code=422, detail="Unknown `after`: send the `next` of the page before.")
    rows: list[dict] = []
    for this in _ID_KINDS[_ID_KINDS.index(kind):]:
        match = {**scope, "_id": _id_range(this, last if this == kind else None)}
        # One more than asked for says whether anything follows this page.
        rows += _candidates().find(match, _CANDIDATE_FIELDS).sort("_id", 1).limit(limit + 1 - len(rows))
        if len(rows) > limit:
            break
    if len(rows) <= limit:
        return rows, None
    rows = rows[:limit]
    last_id = rows[-1]["_id"]
    return rows, f"o:{last_id}" if isinstance(last_id, ObjectId) else f"s:{last_id}"


@router.get("/candidates")
def my_candidates(
    limit: int = Query(default=500, ge=1, le=2000),
    after: Optional[str] = Query(default=None, max_length=200),
    ctx: dict = Depends(mobile.phone_session),
) -> dict:
    """The candidates the device user sees in the CRM.

    With `after`, all of them, a page at a time: `after=` (empty) asks for the
    first page, and each answer's `next` is the `after` of the page that
    follows, until `next` is null. The pages are in no order the phone shows;
    it sorts its own copy.

    Without `after`, only the `limit` most recently updated, newest first:
    what phones older than 0.3.0 ask for.
    """
    if ctx.get("demo"):
        return {"items": [_candidate_row(row) for row in mobile_demo.candidates(ctx)], "scope": "own", "next": None}
    staff_id = _staff_scope(ctx["user"])
    scope = {} if staff_id is None else {"assigned_staff_id": staff_id}
    answer: dict = {"scope": "own" if staff_id else "all"}
    if after is None:
        rows = _candidates().find(scope, _CANDIDATE_FIELDS).sort("updated_at", -1).limit(limit)
    else:
        rows, answer["next"] = _candidate_page(scope, after, limit)
    return {"items": [_candidate_row(row) for row in rows], **answer}


@router.get("/tasks")
def my_tasks(ctx: dict = Depends(mobile.phone_session)) -> dict:
    """The callbacks the device user sees in the CRM, soonest due first, with when each falls due and goes overdue."""
    staff_id = _staff_scope(ctx["user"])
    if ctx.get("demo"):
        now = mobile._now()
        tasks = [callback_task_item(row, now) for row in mobile_demo.candidates(ctx) if is_callback_task(row)]
        items = sorted(tasks, key=lambda item: item["due_at"])
    else:
        items = callback_task_items(staff_id)
    return {
        "items": [_task_row(item) for item in items],
        "scope": "own" if staff_id else "all",
        "due_after_hours": CALLBACK_DELAY_HOURS,
        "overdue_after_hours": CALLBACK_OVERDUE_HOURS,
    }


# --------------------------------------------------------------------------- #
#  Call outcomes
# --------------------------------------------------------------------------- #
class OutcomeIn(BaseModel):
    client_call_id: Optional[str] = None
    candidate_id: Optional[str] = Field(default=None, max_length=64)
    phone_number: Optional[str] = Field(default=None, max_length=64)
    outcome: str = Field(default="", max_length=40)
    #: When to call again. Offset-less times are Indian time, like every phone time.
    callback_at: Optional[datetime] = None
    note: Optional[str] = None


def _verdict(outcome: str, current: str) -> str:
    """The verdict an outcome records, never moving an advanced candidate backwards."""
    if outcome == "not_interested":
        # A refusal still ends a shortlist or an interview; only a hire stands.
        return current if current == "hired" else "rejected"
    if current in ADVANCED_STATUSES:
        return current
    return _OUTCOME_STATUS[outcome]


def _local_when(at: datetime, now: datetime, *, with_date: bool) -> str:
    """`3:30 PM`, or `5 Dec, 3:30 PM` when asked for or not today, in Indian time."""
    local = at.astimezone(mobile.LOCAL_ZONE)
    clock = local.strftime("%I:%M %p").lstrip("0")
    if with_date or local.date() != now.astimezone(mobile.LOCAL_ZONE).date():
        return f"{local.day} {local.strftime('%b')}, {clock}"
    return clock


def _remarks(outcome: str, callback_at: Optional[datetime], note: Optional[str], now: datetime) -> str:
    """The remark the CRM requires with every verdict, saying it came from a phone call."""
    if outcome == "callback":
        label = f"Call back {_local_when(callback_at, now, with_date=True)}"
    elif outcome == "not_reachable":
        label = f"No answer, retry {_local_when(callback_at, now, with_date=False)}"
    else:
        label = {"interested": "Interested", "not_interested": "Not interested", "wrong_number": "Wrong number"}[outcome]
    return f"Phone call: {label}" + (f" · {note}" if note else "")


def _number_as_written(key: str) -> dict:
    """Records with no stored `phone_key`, matched on the number however it was typed.

    Bot-written and older profiles carry only the raw number ("+91 90000
    11111"), so each digit of the key may be followed by spaces or dashes; the
    match is anchored at the end, like `normalize_phone`'s last ten digits.
    """
    pattern = r"\D*".join(key) + r"\D*$"
    return {"phone_key": None, "$or": [{field: {"$regex": pattern}} for field in _NUMBER_FIELDS]}


def _find_candidate(candidate_id: Optional[str], phone_number: Optional[str], staff_id: Optional[str]) -> Optional[dict]:
    """The candidate the outcome is about, inside the user's scope.

    A named candidate the user may not see is a 404, as on every CRM endpoint:
    no way to tell "not yours" from "not there". A number matching nobody is
    not an error; the call is still tagged.
    """
    scope = {} if staff_id is None else {"assigned_staff_id": staff_id}
    fields = {**_CANDIDATE_FIELDS, "evaluation_score": 1}
    if candidate_id:
        doc = _candidates().find_one({**_id_filter(candidate_id), **scope}, fields)
        if doc is None:
            raise HTTPException(status_code=404, detail="Candidate not found")
        return doc
    key = normalize_phone(phone_number)
    if not key:
        return None
    for match in ({"phone_key": key}, _number_as_written(key)):
        rows = list(_candidates().find({**match, **scope}, fields).sort("updated_at", -1).limit(1))
        if rows:
            return rows[0]
    return None


def _demo_outcome(ctx: dict, payload: OutcomeIn, outcome: str, callback_at, note: Optional[str], now: datetime) -> dict:
    """The same answer as `record_outcome`, on the demo desk and for this phone only."""
    doc = mobile_demo.find(ctx, payload.candidate_id, payload.phone_number)
    if doc is None:
        return {"candidate": None, "task": None}
    fields = {
        "evaluation_status": _verdict(outcome, doc["evaluation_status"]),
        "evaluation_notes": _remarks(outcome, callback_at, note, now),
        "evaluated_at": now,
        "updated_at": now,
        "callback_at": callback_at,
    }
    mobile_demo.answer(ctx, doc["_id"], fields)
    fresh = {**doc, **fields}
    task = _task_row(callback_task_item(fresh, now)) if is_callback_task(fresh) else None
    return {"candidate": _candidate_row(fresh), "task": task}


@router.post("/outcomes")
def record_outcome(payload: OutcomeIn, ctx: dict = Depends(mobile.phone_session)) -> dict:
    """What the recruiter said about a call: tag the call, record the verdict, reschedule or clear the callback.

    Answers with the candidate and their task as `/candidates` and `/tasks`
    would now list them, so the phone can update its lists without a sync. Both
    are null when the number belongs to no candidate the user can see.
    """
    user = ctx["user"]
    now = mobile._now()
    outcome = payload.outcome.strip().lower()
    if outcome not in OUTCOMES:
        raise HTTPException(status_code=422, detail=f"Unknown outcome. Use one of: {', '.join(OUTCOMES)}.")
    callback_at = mobile._as_utc(payload.callback_at) if outcome in _CALLING_AGAIN else None
    if outcome == "callback" and callback_at is None:
        raise HTTPException(status_code=422, detail="A call back needs a time (callback_at).")
    if callback_at is not None and callback_at < now - CALLBACK_PAST_GRACE:
        raise HTTPException(status_code=422, detail="That call-back time has already passed.")
    if outcome == "not_reachable" and callback_at is None:
        callback_at = now + RETRY_AFTER_NO_ANSWER
    # Longer notes are cut rather than refused: losing the outcome would be worse.
    note = (payload.note or "").strip()[:NOTE_MAX] or None

    if ctx.get("demo"):
        return _demo_outcome(ctx, payload, outcome, callback_at, note, now)

    # 1. The call, when it is already uploaded; otherwise the upload carries the same values.
    if payload.client_call_id:
        tagged: dict = {"disposition": outcome, "follow_up_at": callback_at, "updated_at": now}
        if note:
            tagged["notes"] = note
        mobile._calls().update_one(
            {"client_call_id": payload.client_call_id[:64], "user_id": user.id}, {"$set": tagged},
        )

    # 2. The candidate.
    staff_id = _staff_scope(user)
    doc = _find_candidate(payload.candidate_id, payload.phone_number, staff_id)
    if doc is None:
        return {"candidate": None, "task": None}

    # 3. The verdict, through the CRM's own path, so the history reads as if typed in the CRM.
    candidate_id = str(doc["_id"])
    saved = _repo().save_evaluation(
        candidate_id,
        staff_id=staff_id,
        status=_verdict(outcome, doc.get("evaluation_status") or "pending"),
        # A phone call has no score of its own; keep the one on file.
        score=doc.get("evaluation_score"),
        notes=_remarks(outcome, callback_at, note, now),
        actor=user.to_public(),
        callback_at=callback_at,
    )
    if saved is None:
        # Reallocated away from this recruiter between the lookup and the write.
        raise HTTPException(status_code=404, detail="Candidate not found")

    fresh = _candidates().find_one(_id_filter(candidate_id), {**_CANDIDATE_FIELDS, **CALLBACK_TASK_FIELDS})
    if fresh is None:
        return {"candidate": None, "task": None}
    task = _task_row(callback_task_item(fresh, mobile._now())) if is_callback_task(fresh) else None
    return {"candidate": _candidate_row(fresh), "task": task}
