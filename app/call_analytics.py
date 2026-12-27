"""Call tracking for administrators: every call the team's phones logged, as a dashboard.

    GET /api/calls/analytics   figures, charts and one row per person for a date range
    GET /api/calls/log         the calls themselves, newest first, filtered and paged
    GET /api/calls/log/people  the same calls, one entry per phone number
    GET /api/calls/log.csv     the same calls as a spreadsheet

Super Admin only (`require_admin`). The phones upload every call to
`mobile_calls` (`app.mobile_calls`); nothing here writes.

What the words mean:

* **picked**: the call connected, `duration_sec > 0`, whichever way it went.
  A missed or declined call is stored with no talk time even when the phone
  sent how long it rang (`mobile_calls.talk_and_ring`), so it is never picked.
* **talked later** ("Called back later" on the page): the call did not connect,
  whichever way it went, and after it anyone on the team talked to that number:
  a later call that was answered, or the person rang again and somebody picked
  up, even on a later day than the range shows. It stops counting as not picked
  from then on. Ringing again without an answer changes nothing, because nobody
  has talked to them yet.
* **not picked**: every other call, nobody having talked to that number since,
  split by why:
    - `not_answered`, dialled by the recruiter and nobody answered;
    - `missed`, rang on the recruiter's phone and nobody answered;
    - `declined`, rang and the recruiter turned it down.
* calls = picked + talked later + not picked, for all calls and for the outgoing
  and the incoming ones alone. The **pick-up rate** is picked / calls.

The phone app's Team screen (`app.mobile_team`) keeps its own, looser rule: it
lists every missed call and counts one as returned as soon as it is rung back.

Days are Indian days (`mobile_calls.LOCAL_ZONE`), like the rest of the CRM.
"""
from __future__ import annotations

import csv
import io
import re
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response

from app import mobile_calls as mobile
from app import mobile_desk
from app import mobile_team as team
from app.api.routes import require_admin
from app.logging_config import get_logger

log = get_logger(__name__)

router = APIRouter(prefix="/api/calls", tags=["call-tracking"])

ZONE = mobile.LOCAL_ZONE
#: The longest range one request may cover.
MAX_RANGE_DAYS = 366
#: Past this many days the time chart counts by week rather than by day.
DAILY_UP_TO_DAYS = 62
#: How many missed calls still waiting the dashboard lists.
WAITING_LIST = 12
#: A spreadsheet export stops here rather than build a file nobody can open.
CSV_ROW_LIMIT = 20_000
#: The most calls sent for one person in the grouped log; its counts cover all of them.
PERSON_CALLS = 100

#: Rang on the recruiter's phone. With no talk time, each of these is a missed call.
MISSED_DIRECTIONS = ("missed", "incoming")
#: Every call that came in, however it ended.
_INCOMING = ["incoming", "missed", "rejected"]
STATUSES = ("picked", "talked_later", "not_answered", "missed", "declined")
STATUS_LABELS = {
    "picked": "Picked",
    "talked_later": "Called back later",
    "not_answered": "Not answered",
    "missed": "Missed",
    "declined": "Declined",
}
DIRECTION_LABELS = {
    "outgoing": "Outgoing",
    "incoming": "Incoming",
    "missed": "Incoming",
    "rejected": "Incoming",
    "unknown": "Unknown",
}
OUTCOME_LABELS = {
    "interested": "Interested",
    "callback": "Call back",
    "not_interested": "Not interested",
    "not_reachable": "Not reachable",
    "wrong_number": "Wrong number",
    "dnd": "Do not disturb",
}
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


# --------------------------------------------------------------------------- #
#  Reading one call
# --------------------------------------------------------------------------- #
def status_of(call: dict) -> str:
    """Picked, or why not: the one word every count and filter below rests on.

    A call that did not connect reads as not picked until `mark_talked_later`
    has looked for a later conversation, so mark the calls before asking.
    """
    if team._duration(call) > 0:
        return "picked"
    if call.get("talked_later_at"):
        return "talked_later"
    direction = call.get("direction")
    if direction == "rejected":
        return "declined"
    if direction in MISSED_DIRECTIONS:
        return "missed"
    return "not_answered"


def mark_talked_later(calls: list[dict]) -> list[dict]:
    """Put `talked_later_at` on each call that did not connect and whose number the team has talked to since.

    Worked out on every read and never stored: phones upload late and out of
    order, so the conversation that settles a call may reach the CRM before the
    call does. A withheld number can never be matched, and stays not picked.
    """
    silent = [call for call in calls if call.get("phone_normalized") and team._duration(call) == 0]
    if not silent:
        return calls
    talks: dict[str, list[datetime]] = defaultdict(list)
    for talk in mobile._calls().find(
        {
            "phone_normalized": {"$in": sorted({call["phone_normalized"] for call in silent})},
            "started_at": {"$gt": min(team._started(call) for call in silent)},
            "duration_sec": {"$gt": 0},
        },
        {"phone_normalized": 1, "started_at": 1},
    ):
        talks[talk["phone_normalized"]].append(team._started(talk))
    for times in talks.values():
        times.sort()
    for call in silent:
        times = talks.get(call["phone_normalized"], [])
        after = bisect_right(times, team._started(call))
        call["talked_later_at"] = times[after] if after < len(times) else None
    return calls


def _outcome_label(key: str) -> str:
    return OUTCOME_LABELS.get(key) or key.replace("_", " ").capitalize()


def _local(call: dict) -> datetime:
    return team._started(call).astimezone(ZONE)


# --------------------------------------------------------------------------- #
#  The range
# --------------------------------------------------------------------------- #
def _today() -> date:
    return mobile._now().astimezone(ZONE).date()


def _day_start(day: date) -> datetime:
    return datetime.combine(day, time.min, ZONE).astimezone(timezone.utc)


def resolve_range(date_from: Optional[date], date_to: Optional[date]) -> tuple[date, date]:
    """The days asked for, the last seven (today included) when none are."""
    last = date_to or _today()
    first = date_from or (last - timedelta(days=6))
    if first > last:
        raise HTTPException(status_code=422, detail="The start date is after the end date.")
    if (last - first).days + 1 > MAX_RANGE_DAYS:
        raise HTTPException(status_code=422, detail=f"Choose a range of {MAX_RANGE_DAYS} days or less.")
    return first, last


def _calls_in(first: date, last: date, user_id: Optional[str] = None) -> list[dict]:
    query: dict = {"started_at": {"$gte": _day_start(first), "$lt": _day_start(last + timedelta(days=1))}}
    if user_id:
        query["user_id"] = user_id
    return mark_talked_later(list(mobile._calls().find(query, {"notes": 0})))


# --------------------------------------------------------------------------- #
#  The figures
# --------------------------------------------------------------------------- #
def figures(calls: list[dict]) -> dict:
    """Counts for one set of calls: the stat tiles, and every row of the staff table."""
    statuses = Counter(status_of(call) for call in calls)
    picked = statuses["picked"]
    talked_later = statuses["talked_later"]
    talk = sum(team._duration(call) for call in calls)
    total = len(calls)
    ways = {}
    for way, directions in (("outgoing", ["outgoing"]), ("incoming", _INCOMING)):
        results = Counter(status_of(call) for call in calls if call.get("direction") in directions)
        ways[way] = results.total()
        ways[f"{way}_picked"] = results["picked"]
        ways[f"{way}_talked_later"] = results["talked_later"]
        ways[f"{way}_not_picked"] = results.total() - results["picked"] - results["talked_later"]
    return {
        "calls": total,
        "picked": picked,
        "talked_later": talked_later,
        "not_picked": total - picked - talked_later,
        "not_answered": statuses["not_answered"],
        "missed": statuses["missed"],
        "declined": statuses["declined"],
        **ways,
        "pickup_rate": round(picked / total, 4) if total else None,
        "talk_sec": talk,
        "avg_talk_sec": round(talk / picked) if picked else None,
        "longest_sec": max((team._duration(call) for call in calls), default=0),
        "recordings": sum(1 for call in calls if call.get("recording")),
        "with_outcome": sum(1 for call in calls if call.get("disposition")),
    }


def _waits(calls: list[dict]) -> Optional[int]:
    """Minutes from a call that did not connect to the conversation that settled it, on average."""
    waits = [
        (call["talked_later_at"] - team._started(call)).total_seconds() / 60
        for call in calls if call.get("talked_later_at")
    ]
    return round(sum(waits) / len(waits)) if waits else None


def _granularity(first: date, last: date) -> str:
    days = (last - first).days + 1
    if days == 1:
        return "hour"
    return "day" if days <= DAILY_UP_TO_DAYS else "week"


def _slots(first: date, last: date, granularity: str) -> list[dict]:
    """Every slot in the range, empty ones included, so a quiet day still shows as one."""
    if granularity == "hour":
        return [
            {"key": f"{first.isoformat()}T{hour:02d}", "label": _hour_label(hour), "start": first.isoformat()}
            for hour in range(24)
        ]
    if granularity == "day":
        days = [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
        return [
            {"key": day.isoformat(), "label": f"{day.day} {_MONTHS[day.month - 1]}",
             "weekday": _WEEKDAYS[day.weekday()], "start": day.isoformat()}
            for day in days
        ]
    monday = first - timedelta(days=first.weekday())
    slots = []
    while monday <= last:
        start = max(monday, first)
        slots.append({"key": monday.isoformat(), "label": f"{start.day} {_MONTHS[start.month - 1]}",
                      "start": start.isoformat()})
        monday += timedelta(days=7)
    return slots


def _slot_key(call: dict, granularity: str) -> str:
    when = _local(call)
    if granularity == "hour":
        return f"{when.date().isoformat()}T{when.hour:02d}"
    if granularity == "day":
        return when.date().isoformat()
    return (when.date() - timedelta(days=when.weekday())).isoformat()


def _hour_label(hour: int) -> str:
    suffix = "am" if hour < 12 else "pm"
    return f"{(hour % 12) or 12} {suffix}"


def _series(calls: list[dict], slots: list[dict], granularity: str) -> list[dict]:
    counts: dict[str, Counter] = defaultdict(Counter)
    for call in calls:
        counts[_slot_key(call, granularity)][status_of(call)] += 1
    series = []
    for slot in slots:
        statuses = counts[slot["key"]]
        total, picked, talked_later = statuses.total(), statuses["picked"], statuses["talked_later"]
        series.append({**slot, "calls": total, "picked": picked, "talked_later": talked_later,
                       "not_picked": total - picked - talked_later})
    return series


def _heatmap(calls: list[dict]) -> list[dict]:
    """Calls by weekday and hour: when the team rings, and when people pick up."""
    cells: dict[tuple[int, int], list[int]] = defaultdict(lambda: [0, 0])
    for call in calls:
        when = _local(call)
        cell = cells[(when.weekday(), when.hour)]
        cell[0] += 1
        if status_of(call) == "picked":
            cell[1] += 1
    return [
        {"weekday": weekday, "hour": hour, "calls": counts[0], "picked": counts[1]}
        for (weekday, hour), counts in sorted(cells.items())
    ]


def _outcomes(calls: list[dict]) -> list[dict]:
    counts = Counter(call["disposition"] for call in calls if call.get("disposition"))
    rows = [{"key": key, "label": _outcome_label(key), "count": count} for key, count in counts.most_common()]
    unlogged = sum(1 for call in calls if status_of(call) == "picked" and not call.get("disposition"))
    if unlogged:
        rows.append({"key": "none", "label": "No outcome logged", "count": unlogged})
    return rows


def _people(calls: list[dict], user_id: Optional[str]) -> list:
    """Who the staff table lists: everyone who can carry a phone, and anyone who called.

    Quiet people are listed with zeroes on purpose: "who is not calling" is the
    question a team table exists to answer.
    """
    users = mobile.users
    if user_id:
        person = users.get(user_id)
        if not person:
            raise HTTPException(status_code=404, detail="No such user")
        return [person]
    found = {person.id: person for person in users.list_employees(include_inactive=False) if person.crm_access}
    for caller in {call.get("user_id") for call in calls} - set(found):
        person = users.get(caller) if caller else None
        if person:
            found[person.id] = person
    return sorted(found.values(), key=lambda person: (person.name or person.email or "").lower())


def _candidates_for(numbers: Iterable[Optional[str]]) -> dict[str, dict]:
    """The candidate behind each number, by `phone_key`: the most recently updated record wins."""
    wanted = sorted({number for number in numbers if number})
    if not wanted:
        return {}
    rows = (
        mobile_desk._candidates()
        .find({"phone_key": {"$in": wanted}},
              {"phone_key": 1, "profile.full_name": 1, "profile.email": 1, "candidate_code": 1, "updated_at": 1})
        .sort("updated_at", -1)
    )
    found: dict[str, dict] = {}
    for row in rows:
        key = row.get("phone_key")
        if not key or key in found:
            continue
        profile = row.get("profile") or {}
        found[key] = {
            "id": str(row["_id"]),
            "name": profile.get("full_name") or profile.get("email") or "Unnamed candidate",
            "code": row.get("candidate_code") or "",
        }
    return found


def _overdue_callbacks() -> Counter:
    try:
        return team._overdue_callbacks()
    except Exception as exc:  # noqa: BLE001 - one missing figure is no reason to fail the page
        log.warning("Call tracking could not count overdue callbacks: %s", exc)
        return Counter()


def _staff_rows(people: list, calls: list[dict], slots, granularity) -> list[dict]:
    by_user: dict[str, list[dict]] = defaultdict(list)
    for call in calls:
        by_user[call.get("user_id")].append(call)
    ids = [person.id for person in people]
    devices = list(mobile._devices().find({"user_id": {"$in": ids}}, {"token_hash": 0})) if ids else []
    overdue = _overdue_callbacks()
    numbers = team.CandidateNumbers(calls)
    rows = []
    for person in people:
        mine = by_user[person.id]
        device_status, last_seen = team._device_state(person.id, devices)
        asked = team._asked_calls(person, mine, numbers)
        trend = _series(mine, slots, granularity)
        rows.append({
            "user_id": person.id,
            "name": person.name or person.email or "",
            "email": person.email or "",
            "role": person.role,
            "branch": person.branch or "",
            "active": bool(person.active),
            "device_status": device_status,
            "device_last_seen_at": last_seen,
            "last_call_at": team._instant(max((team._started(call) for call in mine), default=None)),
            "callbacks_overdue": overdue.get(person.id, 0),
            "outcomes_logged": sum(1 for call in asked if call.get("disposition")),
            "outcomes_expected": len(asked),
            "trend": [slot["calls"] for slot in trend],
            **figures(mine),
            "avg_return_min": _waits(mine),
        })
    return rows


def _waiting(calls: list[dict], people_by_id: dict, limit: int = WAITING_LIST) -> list[dict]:
    """Missed calls from people nobody has talked to since, the longest waiting first."""
    still_open = sorted(
        (call for call in calls if status_of(call) == "missed" and call.get("phone_normalized")),
        key=team._started,
    )
    candidates = _candidates_for(missed.get("phone_normalized") for missed in still_open[:limit])
    rows = []
    for missed in still_open[:limit]:
        person = people_by_id.get(missed.get("user_id"))
        rows.append({
            "id": missed["_id"],
            "missed_at": team._instant(team._started(missed)),
            "phone_number": missed.get("phone_number") or "",
            "contact_name": missed.get("contact_name"),
            "candidate": candidates.get(missed.get("phone_normalized")),
            "user_id": missed.get("user_id"),
            "user_name": (person.name if person else None) or missed.get("user_name") or "",
        })
    return rows


@router.get("/analytics")
def call_analytics(
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    user_id: Optional[str] = Query(default=None, max_length=64),
    _admin: dict = Depends(require_admin),
) -> dict:
    """Everything the Call Tracking page draws, for one range and optionally one person."""
    first, last = resolve_range(date_from, date_to)
    calls = _calls_in(first, last, user_id)
    days = (last - first).days + 1
    previous = _calls_in(first - timedelta(days=days), first - timedelta(days=1), user_id)

    granularity = _granularity(first, last)
    slots = _slots(first, last, granularity)
    people = _people(calls, user_id)
    staff = _staff_rows(people, calls, slots, granularity)
    return {
        "range": {
            "from": first.isoformat(),
            "to": last.isoformat(),
            "days": days,
            "granularity": granularity,
            "previous_from": (first - timedelta(days=days)).isoformat(),
            "previous_to": (first - timedelta(days=1)).isoformat(),
        },
        "user_id": user_id,
        "totals": {**figures(calls), "avg_return_min": _waits(calls)},
        "previous": figures(previous),
        "series": _series(calls, slots, granularity),
        "heatmap": _heatmap(calls),
        "outcomes": _outcomes(calls),
        "staff": staff,
        "waiting": _waiting(calls, {person.id: person for person in people}),
        "phones": {
            "linked": sum(1 for row in staff if row["device_status"] == "approved"),
            "people": len(staff),
        },
    }


# --------------------------------------------------------------------------- #
#  The call log
# --------------------------------------------------------------------------- #
_SILENT = {"$or": [{"duration_sec": {"$lte": 0}}, {"duration_sec": None}]}


def _talked_later_ids(scope: list[dict]) -> list[str]:
    """Which calls that did not connect, among those matching `scope`, were talked to later."""
    silent = list(mobile._calls().find(
        {"$and": [*scope, _SILENT]},
        {"phone_normalized": 1, "direction": 1, "duration_sec": 1, "started_at": 1},
    ))
    return [call["_id"] for call in mark_talked_later(silent) if call.get("talked_later_at")]


def _status_filter(status: str, scope: list[dict]) -> dict:
    """The filter for one result. `scope` is the range and person it is asked within."""
    if status == "picked":
        return {"duration_sec": {"$gt": 0}}
    settled = _talked_later_ids(scope)
    if status == "talked_later":
        return {"_id": {"$in": settled}}
    open_calls = {**_SILENT, "_id": {"$nin": settled}}
    if status == "declined":
        return {**open_calls, "direction": "rejected"}
    if status == "not_answered":
        return {**open_calls, "direction": {"$nin": ["rejected", *MISSED_DIRECTIONS]}}
    if status == "missed":
        return {**open_calls, "direction": {"$in": list(MISSED_DIRECTIONS)}}
    return open_calls  # not_picked


def _log_query(
    first: date, last: date, user_id: Optional[str], status: Optional[str],
    direction: Optional[str], outcome: Optional[str], search: Optional[str],
) -> Optional[dict]:
    """The Mongo filter for the log, or None when the search can match nothing."""
    clauses: list[dict] = [
        {"started_at": {"$gte": _day_start(first), "$lt": _day_start(last + timedelta(days=1))}},
    ]
    if user_id:
        clauses.append({"user_id": user_id})
    if status:
        clauses.append(_status_filter(status, list(clauses)))
    if direction == "outgoing":
        clauses.append({"direction": "outgoing"})
    elif direction == "incoming":
        clauses.append({"direction": {"$in": _INCOMING}})
    if outcome == "none":
        clauses.append({"$or": [{"disposition": None}, {"disposition": ""}]})
    elif outcome:
        clauses.append({"disposition": outcome})
    text = (search or "").strip()
    if text:
        digits = re.sub(r"\D", "", text)
        if len(digits) >= 3 and len(digits) >= len(text.replace(" ", "").replace("+", "")) - 1:
            clauses.append({"phone_normalized": {"$regex": re.escape(digits[-10:])}})
        else:
            pattern = {"$regex": re.escape(text), "$options": "i"}
            keys = [
                row["phone_key"] for row in mobile_desk._candidates().find(
                    {"profile.full_name": pattern, "phone_key": {"$ne": None}}, {"phone_key": 1},
                ).limit(500) if row.get("phone_key")
            ]
            options: list[dict] = [{"contact_name": pattern}, {"user_name": pattern}]
            if keys:
                options.append({"phone_normalized": {"$in": keys}})
            clauses.append({"$or": options})
    return {"$and": clauses}


def _log_rows(rows: list[dict]) -> list[dict]:
    mark_talked_later(rows)
    candidates = _candidates_for(row.get("phone_normalized") for row in rows)
    names: dict[str, str] = {}
    items = []
    for row in rows:
        user_id = row.get("user_id") or ""
        if user_id not in names:
            person = mobile.users.get(user_id) if user_id else None
            names[user_id] = (person.name if person else None) or row.get("user_name") or ""
        status = status_of(row)
        items.append({
            "id": row["_id"],
            "started_at": team._instant(team._started(row)),
            "user_id": user_id,
            "user_name": names[user_id],
            "direction": row.get("direction") or "unknown",
            "phone_number": row.get("phone_number") or "",
            "contact_name": row.get("contact_name"),
            "candidate": candidates.get(row.get("phone_normalized")),
            "duration_sec": team._duration(row),
            "status": status,
            "talked_later_at": team._instant(row.get("talked_later_at")),
            "outcome": row.get("disposition") or None,
            "outcome_label": _outcome_label(row["disposition"]) if row.get("disposition") else None,
            "notes": row.get("notes") or None,
            "has_recording": bool(row.get("recording")),
        })
    return items


LOG_STATUS_PATTERN = "^(picked|talked_later|not_picked|not_answered|missed|declined)$"


@router.get("/log")
def call_log(
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    user_id: Optional[str] = Query(default=None, max_length=64),
    status: Optional[str] = Query(default=None, pattern=LOG_STATUS_PATTERN),
    direction: Optional[str] = Query(default=None, pattern="^(outgoing|incoming)$"),
    outcome: Optional[str] = Query(default=None, max_length=50),
    q: Optional[str] = Query(default=None, max_length=100),
    limit: int = Query(default=25, ge=1, le=100),
    skip: int = Query(default=0, ge=0),
    _admin: dict = Depends(require_admin),
) -> dict:
    """The calls in the range, newest first, with the candidate each one reached."""
    first, last = resolve_range(date_from, date_to)
    query = _log_query(first, last, user_id, status, direction, outcome, q)
    total = mobile._calls().count_documents(query)
    rows = list(mobile._calls().find(query).sort("started_at", -1).skip(skip).limit(limit))
    return {"total": total, "items": _log_rows(rows)}


#: What the grouped log counts as one person: a phone number. A withheld number
#: names nobody, so each of its calls stands alone under the call's own ID.
_PERSON_KEY = {"$cond": [{"$eq": [{"$ifNull": ["$phone_normalized", ""]}, ""]}, "$_id", "$phone_normalized"]}


def _person_row(key: str, calls: list[dict]) -> dict:
    """One person's calls, newest first, as the single row the log shows for them."""
    statuses = Counter(call["status"] for call in calls)
    staff = {call["user_id"]: call["user_name"] for call in calls}
    with_outcome = next((call for call in calls if call["outcome"]), {})
    return {
        "key": key,
        "count": len(calls),
        "outgoing": sum(1 for call in calls if call["direction"] == "outgoing"),
        "incoming": sum(1 for call in calls if call["direction"] in _INCOMING),
        "statuses": {status: statuses[status] for status in STATUSES if statuses[status]},
        "talk_sec": sum(call["duration_sec"] for call in calls),
        "recordings": sum(1 for call in calls if call["has_recording"]),
        "staff": [{"user_id": user_id, "name": name} for user_id, name in staff.items()],
        "contact_name": next((call["contact_name"] for call in calls if call["contact_name"]), None),
        "outcome": with_outcome.get("outcome"),
        "outcome_label": with_outcome.get("outcome_label"),
        "notes": next((call["notes"] for call in calls if call["notes"]), None),
        "calls": calls[:PERSON_CALLS],
    }


@router.get("/log/people")
def call_log_people(
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    user_id: Optional[str] = Query(default=None, max_length=64),
    status: Optional[str] = Query(default=None, pattern=LOG_STATUS_PATTERN),
    direction: Optional[str] = Query(default=None, pattern="^(outgoing|incoming)$"),
    outcome: Optional[str] = Query(default=None, max_length=50),
    q: Optional[str] = Query(default=None, max_length=100),
    limit: int = Query(default=25, ge=1, le=100),
    skip: int = Query(default=0, ge=0),
    _admin: dict = Depends(require_admin),
) -> dict:
    """The log with every call to or from one number together, the latest called first.

    `total` counts people and `calls` counts calls. Only calls that match the
    filters are grouped, so "Missed" lists each person's missed calls alone.
    """
    first, last = resolve_range(date_from, date_to)
    query = _log_query(first, last, user_id, status, direction, outcome, q)
    grouped = [
        {"$match": query},
        {"$group": {"_id": _PERSON_KEY, "count": {"$sum": 1}, "last": {"$max": "$started_at"}}},
    ]
    totals = next(iter(mobile._calls().aggregate(
        [*grouped, {"$group": {"_id": None, "people": {"$sum": 1}, "calls": {"$sum": "$count"}}}],
    )), {})
    keys = [group["_id"] for group in mobile._calls().aggregate(
        [*grouped, {"$sort": {"last": -1, "_id": 1}}, {"$skip": skip}, {"$limit": limit}],
    )]
    by_person: dict[str, list[dict]] = {key: [] for key in keys}
    if keys:
        calls = list(mobile._calls().find(
            {"$and": [query, {"$or": [{"phone_normalized": {"$in": keys}}, {"_id": {"$in": keys}}]}]},
        ).sort("started_at", -1))
        for call, row in zip(calls, _log_rows(calls)):
            by_person[call.get("phone_normalized") or call["_id"]].append(row)
    return {
        "total": totals.get("people", 0),
        "calls": totals.get("calls", 0),
        "items": [_person_row(key, rows) for key, rows in by_person.items() if rows],
    }


def _csv_duration(seconds: int) -> str:
    minutes, secs = divmod(int(seconds), 60)
    return f"{minutes}:{secs:02d}"


@router.get("/log.csv")
def call_log_csv(
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    user_id: Optional[str] = Query(default=None, max_length=64),
    status: Optional[str] = Query(default=None, pattern=LOG_STATUS_PATTERN),
    direction: Optional[str] = Query(default=None, pattern="^(outgoing|incoming)$"),
    outcome: Optional[str] = Query(default=None, max_length=50),
    q: Optional[str] = Query(default=None, max_length=100),
    _admin: dict = Depends(require_admin),
) -> Response:
    """The filtered call log as a CSV file, the newest call first."""
    first, last = resolve_range(date_from, date_to)
    query = _log_query(first, last, user_id, status, direction, outcome, q)
    rows = _log_rows(list(mobile._calls().find(query).sort("started_at", -1).limit(CSV_ROW_LIMIT)))
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Date", "Time", "Staff", "Direction", "Number", "Candidate", "Candidate ID",
                     "Status", "Duration", "Outcome", "Notes", "Recording"])
    for row in rows:
        when = datetime.fromisoformat(row["started_at"].replace("Z", "+00:00")).astimezone(ZONE)
        candidate = row["candidate"] or {}
        writer.writerow([
            when.strftime("%Y-%m-%d"), when.strftime("%H:%M"), row["user_name"],
            DIRECTION_LABELS.get(row["direction"], row["direction"]), row["phone_number"],
            candidate.get("name") or row["contact_name"] or "", candidate.get("code") or "",
            STATUS_LABELS[row["status"]], _csv_duration(row["duration_sec"]),
            row["outcome_label"] or "", (row["notes"] or "").replace("\n", " "),
            "Yes" if row["has_recording"] else "No",
        ])
    filename = f"calls-{first.isoformat()}-to-{last.isoformat()}.csv"
    return Response(
        # A byte-order mark, so Excel opens Tamil and Hindi names as text.
        content="﻿" + out.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
