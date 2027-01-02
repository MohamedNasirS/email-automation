"""Mongo persistence for append-only attendance records."""
from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from typing import Sequence

from pymongo import ASCENDING, DESCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.db.mongo import ensure_index, get_db

EVENTS = "attendance_events"
ADJUSTMENTS = "attendance_adjustments"
PERMISSIONS = "attendance_permissions"
SHIFTS = "attendance_shift_assignments"
CALENDAR = "attendance_calendar"
USERS = "users"
POLICIES = "attendance_employee_policies"
EXTRA_OT = "attendance_extra_ot"
WEEKLY_OFF = "attendance_weekly_off_choices"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _public(doc: dict | None) -> dict | None:
    if not doc:
        return None
    value = dict(doc)
    value["id"] = str(value.pop("_id"))
    # PyMongo can be configured to return aware UTC datetimes, while compatible
    # drivers and older deployments may return naive values for the same BSON
    # date. Attendance calculations must never lose the UTC meaning on read.
    for key, item in value.items():
        if isinstance(item, datetime):
            value[key] = item.replace(tzinfo=timezone.utc) if item.tzinfo is None else item.astimezone(timezone.utc)
    return value


class AttendanceRepository:
    def __init__(self, db=None):
        db = db if db is not None else get_db()
        self.events = db[EVENTS]
        self.adjustments = db[ADJUSTMENTS]
        self.permissions = db[PERMISSIONS]
        self.shifts = db[SHIFTS]
        self.calendar = db[CALENDAR]
        self.policies = db[POLICIES]
        self.extra_ot_collection = db[EXTRA_OT]
        self.weekly_off = db[WEEKLY_OFF]
        self.users = db[USERS]

    def append_event(self, event: dict) -> tuple[dict, bool]:
        """Insert once. A repeated webhook returns the original event."""
        doc = dict(event)
        doc.setdefault("_id", uuid.uuid4().hex)
        doc.setdefault("recorded_at", _utcnow())
        try:
            self.events.insert_one(doc)
            return _public(doc), True
        except DuplicateKeyError:
            existing = self.events.find_one({"idempotency_key": doc["idempotency_key"]})
            if existing:
                return _public(existing), False
            raise

    def event_by_idempotency_key(self, key: str) -> dict | None:
        return _public(self.events.find_one({"idempotency_key": key}))

    def events_for_day(self, employee_id: str, day: date) -> list[dict]:
        rows = self.events.find({"employee_id": employee_id, "local_date": day.isoformat()}).sort("occurred_at", ASCENDING)
        return [_public(row) for row in rows]

    def attendance_start_date(self, employee_id: str) -> date | None:
        """First date with real attendance data; never invent earlier absences."""
        candidates: list[str] = []
        policy = self.policies.find_one({"employee_id": employee_id}) or {}
        if policy.get("attendance_start_date"):
            candidates.append(str(policy["attendance_start_date"]))
        for collection, field in (
            (self.events, "local_date"),
            (self.calendar, "attendance_date"),
            (self.permissions, "attendance_date"),
        ):
            row = collection.find_one({"employee_id": employee_id}, sort=[(field, ASCENDING)])
            if row and row.get(field):
                candidates.append(str(row[field]))
        # A day a finance manager corrected is attendance on record too, even
        # for somebody who never punched: marking them present must show.
        row = self.adjustments.find_one(
            {"employee_id": employee_id, "kind": "correction"}, sort=[("attendance_date", ASCENDING)],
        )
        if row and row.get("attendance_date"):
            candidates.append(str(row["attendance_date"]))
        return date.fromisoformat(min(candidates)) if candidates else None

    def effective_punches_for_day(self, employee_id: str, day: date) -> list[dict]:
        punches = self.events_for_day(employee_id, day)
        additions = self.adjustments.find({
            "employee_id": employee_id,
            "attendance_date": day.isoformat(),
            "kind": "add_punch",
            "approved": True,
        }).sort("created_at", ASCENDING)
        punches.extend({"action": row["action"], "occurred_at": row["occurred_at"], "adjustment_id": str(row["_id"])} for row in additions)
        return sorted(punches, key=lambda row: row["occurred_at"])

    def append_adjustment(self, adjustment: dict) -> dict:
        doc = dict(adjustment)
        doc.setdefault("_id", uuid.uuid4().hex)
        doc.setdefault("created_at", _utcnow())
        doc["approved"] = True
        self.adjustments.insert_one(doc)
        return _public(doc)

    def adjustments_for_day(self, employee_id: str, day: date) -> list[dict]:
        rows = self.adjustments.find({"employee_id": employee_id, "attendance_date": day.isoformat(), "approved": True})
        return [_public(row) for row in rows]

    def status_overrides(self, employee_id: str | None = None, limit: int = 200) -> list[dict]:
        query: dict = {"kind": "status_override", "approved": True}
        if employee_id:
            query["employee_id"] = employee_id
        rows = self.adjustments.find(query).sort("created_at", DESCENDING).limit(limit)
        return [_public(row) for row in rows]

    def manual_changes(self, employee_ids: Sequence[str] | None = None, limit: int = 200) -> list[dict]:
        """Corrections and status overrides, newest first: the attendance change log.

        ``None`` means everybody; otherwise only these employees.
        """
        query: dict = {"kind": {"$in": ["correction", "status_override"]}, "approved": True}
        if employee_ids is not None:
            query["employee_id"] = {"$in": list(employee_ids)}
        rows = self.adjustments.find(query).sort("created_at", DESCENDING).limit(limit)
        return [_public(row) for row in rows]

    def create_permission(self, request: dict) -> dict:
        doc = dict(request)
        doc.setdefault("_id", uuid.uuid4().hex)
        # A leave naming a cover starts at "awaiting_cover" and reaches the
        # approver only once the cover accepts; everything else starts pending.
        doc.update(status=doc.get("status") or "pending", created_at=_utcnow(), updated_at=_utcnow())
        self.permissions.insert_one(doc)
        return _public(doc)

    def permission(self, permission_id: str) -> dict | None:
        return _public(self.permissions.find_one({"_id": permission_id}))

    def decide_permission(self, permission_id: str, decision: dict) -> dict | None:
        updates = dict(decision)
        updates["status"] = "approved" if updates.pop("approved") else "rejected"
        # Keep the employee's request reason intact; the administrator's
        # explanation is a separate fact shown beside the decision.
        updates["decision_reason"] = updates.pop("reason")
        updates["updated_at"] = _utcnow()
        result = self.permissions.find_one_and_update(
            {"_id": permission_id, "status": "pending"},
            {"$set": updates},
            return_document=ReturnDocument.AFTER,
        )
        return _public(result)

    def record_permission_approvals(self, permission_id: str, stages: dict) -> dict | None:
        """Save stage approvals on a still-pending request; see `app.attendance.approvals`."""
        return self._record_approvals(self.permissions, permission_id, stages)

    def record_extra_ot_approvals(self, request_id: str, stages: dict) -> dict | None:
        return self._record_approvals(self.extra_ot_collection, request_id, stages)

    @staticmethod
    def _record_approvals(collection, request_id: str, stages: dict) -> dict | None:
        updates = {f"approvals.{stage}": record for stage, record in stages.items()}
        updates["updated_at"] = _utcnow()
        return _public(collection.find_one_and_update(
            {"_id": request_id, "status": "pending"},
            {"$set": updates},
            return_document=ReturnDocument.AFTER,
        ))

    # ---- leave cover ------------------------------------------------------ #
    def nominate_cover(self, permission_id: str, employee_id: str, cover: dict) -> dict | None:
        """Ask a colleague to cover. Only while the leave still awaits a cover."""
        result = self.permissions.find_one_and_update(
            {"_id": permission_id, "employee_id": employee_id,
             "status": "awaiting_cover",
             "cover_status": {"$ne": "accepted"}},
            {"$set": {**cover, "cover_status": "requested", "cover_note": "",
                      "cover_responded_at": None, "updated_at": _utcnow()}},
            return_document=ReturnDocument.AFTER,
        )
        return _public(result)

    def respond_to_cover(self, permission_id: str, cover_employee_id: str, accepted: bool, note: str) -> dict | None:
        """Record the cover's answer. Acceptance moves the leave on to the approver."""
        updates = {"cover_status": "accepted" if accepted else "declined",
                   "cover_note": note, "cover_responded_at": _utcnow(), "updated_at": _utcnow()}
        if accepted:
            updates["status"] = "pending"
        result = self.permissions.find_one_and_update(
            {"_id": permission_id, "cover_employee_id": cover_employee_id,
             "cover_status": "requested", "status": "awaiting_cover"},
            {"$set": updates},
            return_document=ReturnDocument.AFTER,
        )
        return _public(result)

    def cover_requests_for(self, cover_employee_id: str, since: date) -> list[dict]:
        rows = self.permissions.find(
            {"cover_employee_id": cover_employee_id, "attendance_date": {"$gte": since.isoformat()}}
        ).sort("attendance_date", ASCENDING)
        return [_public(row) for row in rows]

    def covers_due(self, today: date) -> list[dict]:
        """Approved, accepted covers for today whose handover has not happened."""
        rows = self.permissions.find({
            "status": "approved", "cover_status": "accepted",
            "attendance_date": today.isoformat(), "cover_handover": None,
        })
        return [_public(row) for row in rows]

    def covers_to_settle(self, today: date) -> list[dict]:
        """Handovers whose leave day is over."""
        rows = self.permissions.find({
            "cover_handover.status": "active", "attendance_date": {"$lt": today.isoformat()},
        })
        return [_public(row) for row in rows]

    def claim_cover_handover(self, permission_id: str, handover: dict) -> bool:
        """Mark a handover started, once. False when another sweep got there first."""
        res = self.permissions.update_one(
            {"_id": permission_id, "cover_handover": None},
            {"$set": {"cover_handover": handover, "updated_at": _utcnow()}},
        )
        return res.modified_count == 1

    def update_cover_handover(self, permission_id: str, fields: dict) -> None:
        self.permissions.update_one(
            {"_id": permission_id},
            {"$set": {**{f"cover_handover.{key}": value for key, value in fields.items()},
                      "updated_at": _utcnow()}},
        )

    def approved_permission(self, employee_id: str, day: date) -> dict | None:
        row = self.permissions.find_one(
            {"employee_id": employee_id, "attendance_date": day.isoformat(), "status": "approved"},
            sort=[("updated_at", DESCENDING)],
        )
        return _public(row)

    def approved_permissions(self, employee_id: str, day: date) -> list[dict]:
        rows = self.permissions.find(
            {"employee_id": employee_id, "attendance_date": day.isoformat(), "status": "approved"}
        ).sort("updated_at", ASCENDING)
        return [_public(row) for row in rows]

    def create_extra_ot(self, request: dict) -> dict:
        doc = dict(request)
        doc.setdefault("_id", uuid.uuid4().hex)
        doc.update(status="pending", created_at=_utcnow(), updated_at=_utcnow())
        self.extra_ot_collection.insert_one(doc)
        return _public(doc)

    def extra_ot(self, request_id: str) -> dict | None:
        return _public(self.extra_ot_collection.find_one({"_id": request_id}))

    def decide_extra_ot(self, request_id: str, decision: dict, extra: dict | None = None) -> dict | None:
        updates = {"status": "approved" if decision["approved"] else "rejected",
                   "decision_reason": decision["reason"], "decided_by": decision["decided_by"],
                   "decided_at": decision["decided_at"], "updated_at": _utcnow(), **(extra or {})}
        return _public(self.extra_ot_collection.find_one_and_update(
            {"_id": request_id, "status": "pending"}, {"$set": updates},
            return_document=ReturnDocument.AFTER,
        ))

    def approved_extra_ot_minutes(self, employee_id: str, start: date, end: date) -> int:
        rows = self.extra_ot_collection.find({"employee_id": employee_id, "status": "approved",
                                   "attendance_date": {"$gte": start.isoformat(), "$lte": end.isoformat()}})
        return sum(int(row.get("requested_minutes", 0)) for row in rows)

    def extra_ot_for_period(
        self,
        employee_ids: str | Sequence[str],
        start: date,
        end: date,
    ) -> list[dict]:
        """Extra OT requests for one employee or an approver-visible roster."""
        employee_query: object = (
            employee_ids if isinstance(employee_ids, str) else {"$in": list(employee_ids)}
        )
        rows = self.extra_ot_collection.find({
            "employee_id": employee_query,
            "attendance_date": {"$gte": start.isoformat(), "$lte": end.isoformat()},
        }).sort([("attendance_date", DESCENDING), ("created_at", DESCENDING)])
        return [_public(row) for row in rows]

    def permissions_for_period(
        self,
        employee_ids: str | Sequence[str],
        start: date,
        end: date,
    ) -> list[dict]:
        """Permission requests for one employee or an admin-visible roster."""
        if isinstance(employee_ids, str):
            employee_query: object = employee_ids
        else:
            employee_query = {"$in": list(employee_ids)}
        rows = self.permissions.find({
            "employee_id": employee_query,
            "attendance_date": {
                "$gte": start.isoformat(),
                "$lte": end.isoformat(),
            },
        }).sort([("attendance_date", DESCENDING), ("created_at", DESCENDING)])
        return [_public(row) for row in rows]

    def assign_shift(self, assignment: dict) -> dict:
        doc = dict(assignment)
        shift = dict(doc.get("shift") or {})
        for key in ("start", "end"):
            if hasattr(shift.get(key), "isoformat"):
                shift[key] = shift[key].isoformat()
        doc["shift"] = shift
        doc.setdefault("_id", uuid.uuid4().hex)
        doc.setdefault("created_at", _utcnow())
        self.shifts.insert_one(doc)
        return _public(doc)

    def duty_plan_for_day(self, employee_id: str, day: date) -> dict | None:
        """A single rostered day, if one was planned for exactly this date."""
        return _public(self.shifts.find_one(
            {"employee_id": employee_id, "effective_from": day.isoformat(), "kind": "planned_duty"},
            sort=[("created_at", DESCENDING)],
        ))

    def duty_plans_for_period(
        self,
        employee_ids: str | Sequence[str],
        start: date,
        end: date,
    ) -> list[dict]:
        employee_query: object = (
            employee_ids if isinstance(employee_ids, str) else {"$in": list(employee_ids)}
        )
        rows = self.shifts.find({
            "employee_id": employee_query,
            "kind": "planned_duty",
            "effective_from": {"$gte": start.isoformat(), "$lte": end.isoformat()},
        }).sort([("effective_from", ASCENDING), ("created_at", DESCENDING)])
        return [_public(row) for row in rows]

    def delete_duty_plan(self, plan_id: str) -> dict | None:
        """Remove one rostered day. Recurring shift history is never deleted."""
        return _public(self.shifts.find_one_and_delete({"_id": plan_id, "kind": "planned_duty"}))

    def recurring_shifts(self, employee_id: str, limit: int = 20) -> list[dict]:
        """An employee's work-timing changes, newest effective date first."""
        rows = self.shifts.find(
            {"employee_id": employee_id, "kind": {"$ne": "planned_duty"}},
            sort=[("effective_from", DESCENDING), ("created_at", DESCENDING)],
        ).limit(limit)
        return [_public(row) for row in rows]

    def shift_for_day(self, employee_id: str, day: date) -> dict | None:
        """The hours this day is worked to, and whether it was explicitly rostered.

        A duty plan is for one date and wins outright. Otherwise the answer is
        the latest rolling assignment on or before the day — which supplies the
        hours but says nothing about whether the day is a working day, because
        "these are your hours from March" is not "you are working this Sunday".

        Rows written before `kind` existed carry no such field and are read as
        recurring, which is what they were.
        """
        planned = self.duty_plan_for_day(employee_id, day)
        if planned:
            return planned
        return self.recurring_shift_for_day(employee_id, day)

    def recurring_shift_for_day(self, employee_id: str, day: date) -> dict | None:
        """The rolling assignment in force on this day, whatever was rostered for it."""
        return _public(self.shifts.find_one(
            {
                "employee_id": employee_id,
                "effective_from": {"$lte": day.isoformat()},
                "kind": {"$ne": "planned_duty"},
            },
            sort=[("effective_from", DESCENDING), ("created_at", DESCENDING)],
        ))

    def employee_email(self, employee_id: str) -> str | None:
        row = self.users.find_one({"_id": employee_id}, {"email": 1})
        return (row or {}).get("email")

    def set_calendar_day(self, value: dict) -> dict:
        doc = dict(value)
        doc.setdefault("_id", uuid.uuid4().hex)
        doc.setdefault("created_at", _utcnow())
        self.calendar.insert_one(doc)
        return _public(doc)

    def calendar_day(self, employee_id: str, day: date) -> dict | None:
        return _public(self.calendar.find_one(
            {"employee_id": employee_id, "attendance_date": day.isoformat()},
            sort=[("created_at", DESCENDING)],
        ))

    def calendar_days_for_period(self, employee_id: str, start: date, end: date) -> list[dict]:
        rows = self.calendar.find({
            "employee_id": employee_id,
            "attendance_date": {"$gte": start.isoformat(), "$lte": end.isoformat()},
        }).sort("created_at", DESCENDING)
        latest: dict[str, dict] = {}
        for row in rows:
            latest.setdefault(row["attendance_date"], _public(row))
        return list(latest.values())

    # ---- weekly off: one day per week, Sunday unless another was chosen ---- #
    def weekly_off_choice(self, employee_id: str, week_start: date) -> str | None:
        row = self.weekly_off.find_one({"employee_id": employee_id, "week_start": week_start.isoformat()})
        return row.get("day") if row else None

    def weekly_off_choices(self, employee_id: str, weeks: Sequence[date]) -> dict[str, str]:
        return {week: row["day"] for week, row in self.weekly_off_rows(employee_id, weeks).items()}

    def weekly_off_rows(self, employee_id: str, weeks: Sequence[date]) -> dict[str, dict]:
        """The stored choice per week, with where it came from."""
        rows = self.weekly_off.find({
            "employee_id": employee_id,
            "week_start": {"$in": [week.isoformat() for week in weeks]},
        })
        return {row["week_start"]: _public(row) for row in rows}

    def set_weekly_off_choice(
        self, employee_id: str, week_start: date, day: str, *, permission_id: str | None = None,
    ) -> dict:
        """Record a week's off day.

        `permission_id` marks a rotational weekly off the manager approved. The
        self-service picker refuses to change such a week, so an approval cannot
        be undone by a click on Sunday.
        """
        source = "request" if permission_id else "self"
        self.weekly_off.update_one(
            {"employee_id": employee_id, "week_start": week_start.isoformat()},
            {"$set": {"day": day, "source": source, "permission_id": permission_id, "updated_at": _utcnow()},
             "$setOnInsert": {"_id": uuid.uuid4().hex, "created_at": _utcnow()}},
            upsert=True,
        )
        return {"employee_id": employee_id, "week_start": week_start.isoformat(), "day": day, "source": source}

    def employee_policy(self, employee_id: str) -> dict:
        return _public(self.policies.find_one({"employee_id": employee_id})) or {
            "employee_id": employee_id,
            "monthly_salary": 0,
            "weekly_off_pattern": "sunday",
            "alternate_friday_parity": 0,
        }

    def set_employee_policy(self, employee_id: str, values: dict) -> dict:
        updates = dict(values)
        updates["employee_id"] = employee_id
        updates["updated_at"] = _utcnow()
        self.policies.update_one(
            {"employee_id": employee_id},
            {"$set": updates, "$setOnInsert": {"_id": uuid.uuid4().hex, "created_at": _utcnow()}},
            upsert=True,
        )
        return self.employee_policy(employee_id)


def ensure_attendance_indexes() -> None:
    db = get_db()
    ensure_index(db[EVENTS], [("idempotency_key", ASCENDING)], "attendance_event_idempotency_unique", unique=True)
    ensure_index(db[EVENTS], [("employee_id", ASCENDING), ("local_date", ASCENDING), ("occurred_at", ASCENDING)], "attendance_employee_day")
    ensure_index(db[ADJUSTMENTS], [("employee_id", ASCENDING), ("attendance_date", ASCENDING)], "attendance_adjustment_day")
    ensure_index(db[PERMISSIONS], [("employee_id", ASCENDING), ("attendance_date", ASCENDING), ("status", ASCENDING)], "attendance_permission_day")
    ensure_index(db[SHIFTS], [("employee_id", ASCENDING), ("effective_from", DESCENDING)], "attendance_shift_effective")
    ensure_index(db[SHIFTS], [("employee_id", ASCENDING), ("kind", ASCENDING), ("effective_from", ASCENDING)], "attendance_shift_kind_date")
    ensure_index(db[CALENDAR], [("employee_id", ASCENDING), ("attendance_date", ASCENDING), ("created_at", DESCENDING)], "attendance_calendar_day")
    ensure_index(db[POLICIES], [("employee_id", ASCENDING)], "attendance_policy_employee", unique=True)
    ensure_index(db[EXTRA_OT], [("employee_id", ASCENDING), ("attendance_date", ASCENDING), ("status", ASCENDING)], "attendance_extra_ot_period")
