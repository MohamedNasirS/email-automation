"""Application service enforcing attendance workflow invariants."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
import calendar

from app.attendance.engine import AttendancePolicy, as_utc, calculate_day, local_day, settled_day
from app.attendance.models import AttendanceStatus, AdjustmentRequest, AttendanceCorrectionRequest, CalendarDayRequest, DutyPlanRequest, ExtraOTDecision, ExtraOTRequest, PermissionDecision, PermissionRequest, PunchRequest, Shift, ShiftAssignmentRequest
from app.attendance.office_calendar import festival_holiday, standard_shift
from app.attendance.repository import AttendanceRepository
from app.holidays import government_holiday

#: Permission kinds that take the whole day off, and so may name a cover.
LEAVE_KINDS = frozenset({"paid_leave", "unpaid_leave"})

#: `date.weekday()` order. A week's stored weekly-off day is one of these.
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


class AttendanceError(ValueError):
    pass


#: Calendar entries a duty plan may override. Rostering somebody for a date
#: overrides a non-working marker on it, because that is what rostering means.
#: Approved leave is not in this set: leave the employee was granted outranks a
#: roster, and silently working through it would be a decision nobody made.
_OVERRIDABLE_BY_DUTY_PLAN = frozenset({AttendanceStatus.WEEKLY_OFF, AttendanceStatus.HOLIDAY})

#: Approved permissions that mean the person worked the whole day away from the
#: office. Like a duty plan, one turns a weekly off or holiday into a working
#: day, so a Sunday worked from home reads WFH instead of WO.
_DUTY_PERMISSION_KINDS = frozenset({"official_duty", "work_from_home"})


def _non_working_status(
    calendar_day: dict | None, *, planned_duty: bool, weekly_off: bool
) -> AttendanceStatus | None:
    """Whether the day carries no duty, and if so under which status."""
    if calendar_day:
        declared = AttendanceStatus(calendar_day["status"])
        if planned_duty and declared in _OVERRIDABLE_BY_DUTY_PLAN:
            return None
        return declared
    return AttendanceStatus.WEEKLY_OFF if weekly_off else None


def _created_at(row: dict) -> datetime:
    """When a stored adjustment was made, for putting a day's changes in order."""
    value = row.get("created_at") or row.get("approved_at")
    return as_utc(value) if isinstance(value, datetime) else datetime.min.replace(tzinfo=timezone.utc)


def _corrected_punches(punches: list[dict], correction: dict) -> list[dict]:
    """The day's punches with a correction's check-in and check-out in place.

    A corrected time replaces every punch of its kind, so a wrong 11:40 check-in
    is replaced by the corrected 09:55 rather than sitting beside it. A time the
    correction leaves blank keeps whatever was recorded.
    """
    corrected = list(punches)
    for action in ("check_in", "check_out"):
        moment = correction.get(action)
        if moment:
            corrected = [row for row in corrected if row.get("action") != action]
            corrected.append({"action": action, "occurred_at": moment, "correction_id": correction.get("id")})
    return sorted(corrected, key=lambda row: as_utc(row["occurred_at"]))


def _office_moment(day: date, clock: time | None, timezone_name: str) -> datetime | None:
    """An office wall-clock time on ``day``, as UTC."""
    if clock is None:
        return None
    return datetime.combine(day, clock.replace(second=0, microsecond=0), tzinfo=ZoneInfo(timezone_name)).astimezone(timezone.utc)


def _stage_fields(approvals: dict | None) -> dict:
    """Approval-stage records as dotted Mongo fields; see `app.attendance.approvals`."""
    return {f"approvals.{stage}": record for stage, record in (approvals or {}).items()}


class AttendanceService:
    def __init__(self, repository: AttendanceRepository, policy: AttendancePolicy | None = None):
        self.repository = repository
        self.policy = policy or AttendancePolicy()

    def _shift(self, employee_id: str, day: date, assignment: dict | None = None) -> Shift:
        """An assigned shift, else the employee's standard office hours."""
        assignment = assignment or self.repository.shift_for_day(employee_id, day)
        if assignment:
            return Shift.model_validate(assignment["shift"])
        email = getattr(self.repository, "employee_email", lambda *_args: None)(employee_id)
        return standard_shift(email, day)

    def work_timing(self, employee_id: str, day: date) -> Shift:
        """The employee's normal hours on this day, leaving out a one-day duty plan.

        A plan for a single Sunday is not their work timing: showing its hours
        in the account form made a saved timing look changed for that day.
        """
        assignment = self.repository.recurring_shift_for_day(employee_id, day)
        if assignment:
            return Shift.model_validate(assignment["shift"])
        return standard_shift(self.repository.employee_email(employee_id), day)

    def punch(self, employee_id: str, request: PunchRequest, *, allow_recorded_time: bool = False) -> tuple[dict, bool]:
        delivered = self.repository.event_by_idempotency_key(request.idempotency_key)
        if delivered:
            if delivered.get("employee_id") != employee_id or delivered.get("action") != request.action:
                raise AttendanceError("idempotency key belongs to a different attendance event")
            return delivered, False
        occurred = request.occurred_at if allow_recorded_time and request.occurred_at else datetime.now(timezone.utc)
        if occurred.tzinfo is None or occurred.utcoffset() is None:
            raise AttendanceError("occurred_at must include a timezone")
        occurred = occurred.astimezone(timezone.utc)
        day = local_day(occurred, self.policy.timezone_name)
        # Hours are flexible, so a punch is never refused for its time of day.
        # The day calculation decides what the time is worth.
        existing = self.repository.events_for_day(employee_id, day)
        if request.action == "check_in" and any(row["action"] == "check_in" for row in existing):
            # A genuinely duplicated delivery is resolved by append_event below;
            # a different key is a conflicting second business event.
            duplicate = next((row for row in existing if row.get("idempotency_key") == request.idempotency_key), None)
            if duplicate:
                return duplicate, False
            raise AttendanceError("check-in already recorded for this attendance date")
        if request.action == "check_out" and not any(row["action"] == "check_in" for row in existing):
            raise AttendanceError("check-in is required before check-out")
        if request.action == "check_out" and any(row["action"] == "check_out" for row in existing):
            duplicate = next((row for row in existing if row.get("idempotency_key") == request.idempotency_key), None)
            if duplicate:
                return duplicate, False
            raise AttendanceError("check-out already recorded for this attendance date")
        event, created = self.repository.append_event({
            "employee_id": employee_id,
            "action": request.action,
            "occurred_at": occurred,
            "local_date": day.isoformat(),
            "source": request.source,
            "idempotency_key": request.idempotency_key,
            "evidence": request.evidence.model_dump(),
        })
        if event.get("employee_id") != employee_id or event.get("action") != request.action:
            raise AttendanceError("idempotency key belongs to a different attendance event")
        return event, created

    def day(self, employee_id: str, day: date, *, shift: Shift | None = None, now: datetime | None = None) -> dict:
        assignment = self.repository.shift_for_day(employee_id, day)
        if shift is None:
            shift = self._shift(employee_id, day, assignment)
        calendar_day = self.repository.calendar_day(employee_id, day)
        # Government holidays declared in Data Management come first, then the
        # built-in festival list. Either way the day is "H": no attendance is
        # owed and payroll deducts nothing for it.
        holiday = government_holiday(day) or festival_holiday(day)
        if calendar_day is None and holiday:
            calendar_day = {"status": AttendanceStatus.HOLIDAY, "reason": holiday}
        # One weekly off per Monday-to-Sunday week: Sunday, unless another day
        # was taken for that week — Friday from the self-service picker, or any
        # day through an approved rotational weekly-off request. Either way that
        # day is off and the week's Sunday is a normal working day.
        week_start = day - timedelta(days=day.weekday())
        weekly_off_day = getattr(
            self.repository, "weekly_off_choice", lambda *_args: None,
        )(employee_id, week_start) or "sunday"
        weekly_off_index = WEEKDAYS.index(weekly_off_day) if weekly_off_day in WEEKDAYS else 6
        #
        # A *duty plan* — one date, explicitly rostered — is what turns a weekly
        # off into a working day. A rolling shift assignment is not: it says
        # which hours apply from a date onwards and nothing about which days are
        # worked, so treating it as a plan made every Sunday after the first
        # rostered one a scheduled day the employee was then marked absent for.
        permissions = self.repository.approved_permissions(employee_id, day)
        planned_duty = bool(assignment and assignment.get("kind") == "planned_duty") or any(
            row.get("kind") in _DUTY_PERMISSION_KINDS for row in permissions
        )
        is_weekly_off = day.weekday() == weekly_off_index and not planned_duty
        punches = self.repository.effective_punches_for_day(employee_id, day)
        adjustments = sorted(self.repository.adjustments_for_day(employee_id, day), key=_created_at)
        recovered = sum(int(row.get("recovered_minutes", 0)) for row in adjustments if row.get("kind") == "time_recovery")
        # The latest correction decides the day; earlier ones stay as history.
        correction = next((row for row in reversed(adjustments) if row.get("kind") == "correction"), None)
        if correction:
            punches = _corrected_punches(punches, correction)
        if correction and correction.get("status") != "calculated":
            result = settled_day(
                day, punches, AttendanceStatus(correction["status"]), shift=shift, policy=self.policy,
            )
        else:
            result = calculate_day(
                day, punches, shift=shift, now=now, policy=self.policy,
                approved_permissions=permissions,
                recovered_minutes=recovered,
                # A day corrected to "work it out from the times" was worked,
                # whatever the calendar said about it.
                non_working_status=None if correction else _non_working_status(
                    calendar_day, planned_duty=planned_duty,
                    weekly_off=is_weekly_off,
                ),
            )
        if correction:
            result["status_overridden"] = True
            result["correction"] = {
                "id": correction.get("id"),
                "status": correction.get("status"),
                "remarks": correction.get("reason", ""),
                "corrected_by": correction.get("approved_by"),
                "corrected_at": correction.get("approved_at"),
            }
        # An older label-only status override still applies when it is the
        # most recent manual change of the day.
        latest_manual = next(
            (row for row in reversed(adjustments) if row.get("kind") in {"status_override", "correction"}), None,
        )
        if latest_manual and latest_manual.get("kind") == "status_override" and latest_manual.get("status"):
            result["status"] = str(latest_manual["status"])
            result["status_overridden"] = True
        result["employee_id"] = employee_id
        result["raw_event_ids"] = [row.get("id") for row in punches if row.get("id")]
        result["shift_assignment_id"] = assignment.get("id") if assignment else None
        return result

    def request_permission(self, employee_id: str, request: PermissionRequest) -> dict:
        # No deadline on asking, for any kind: a permission can be requested
        # for any day, before, during or after it (decided 2026-12-10). The
        # approvers decide whether it stands, and as every day is recalculated
        # on each read, an approval for a past day changes that day's attendance
        # and the payroll built from it.
        if request.kind == "weekly_off":
            self._check_weekly_off_request(employee_id, request.attendance_date)
        record = {
            **request.model_dump(exclude={"employee_id", "cover_employee_id"}),
            "attendance_date": request.attendance_date.isoformat(),
            "employee_id": employee_id,
        }
        if request.cover_employee_id and request.kind in LEAVE_KINDS:
            record.update(cover_employee_id=request.cover_employee_id, cover_status="requested",
                          status="awaiting_cover")
        return self.repository.create_permission(record)

    def _check_weekly_off_request(self, employee_id: str, day: date) -> None:
        """One rotational weekly off per week, and never on the Sunday it replaces."""
        if day.weekday() == 6:
            raise AttendanceError("Sunday is already the weekly off; choose the day you want instead of Sunday")
        week_start = day - timedelta(days=day.weekday())
        existing = self.repository.permissions_for_period(employee_id, week_start, week_start + timedelta(days=6))
        if any(row.get("kind") == "weekly_off" and row.get("status") in {"pending", "approved"} for row in existing):
            raise AttendanceError("a weekly off has already been requested for this week")

    def decide_permission(self, permission_id: str, decision: PermissionDecision, approver_id: str, *, approvals: dict | None = None) -> dict:
        """Settle a pending request. ``approvals`` are stage records stored with it."""
        pending = self.repository.permission(permission_id)
        if not pending or pending.get("status") != "pending":
            raise AttendanceError("pending permission not found")
        # No deadline on deciding: a request asked for in time may be approved
        # after its date has passed, and the day is recalculated on every read,
        # so the approval shows in attendance and payroll straight away.
        result = self.repository.decide_permission(permission_id, {
            **decision.model_dump(), "decided_by": approver_id, "decided_at": datetime.now(timezone.utc),
            **_stage_fields(approvals),
        })
        if not result:
            raise AttendanceError("pending permission not found")
        if decision.approved and pending.get("kind") == "weekly_off":
            # The approved day becomes this week's weekly off, which is what
            # turns the week's Sunday back into a working day.
            day = date.fromisoformat(pending["attendance_date"])
            self.repository.set_weekly_off_choice(
                pending["employee_id"], day - timedelta(days=day.weekday()), WEEKDAYS[day.weekday()],
                permission_id=permission_id,
            )
            result["weekly_off_day"] = WEEKDAYS[day.weekday()]
        if decision.approved and pending.get("kind") in {"paid_leave", "unpaid_leave"}:
            calendar_day = self.set_calendar_day(
                CalendarDayRequest(
                    employee_id=pending["employee_id"],
                    attendance_date=date.fromisoformat(pending["attendance_date"]),
                    status="PL" if pending["kind"] == "paid_leave" else "UL",
                    reason=pending.get("reason") or decision.reason,
                ),
                approver_id,
            )
            result["calendar_status"] = calendar_day["status"]
            result["converted_from_paid_leave"] = calendar_day.get("converted_from_paid_leave", False)
        return result

    def request_extra_ot(self, employee_id: str, request: ExtraOTRequest) -> dict:
        return self.repository.create_extra_ot({**request.model_dump(exclude={"employee_id"}),
                                                "attendance_date": request.attendance_date.isoformat(),
                                                "employee_id": employee_id})

    def decide_extra_ot(self, request_id: str, decision: ExtraOTDecision, approver_id: str, *, approvals: dict | None = None) -> dict:
        result = self.repository.decide_extra_ot(request_id, {**decision.model_dump(),
                                                               "decided_by": approver_id,
                                                               "decided_at": datetime.now(timezone.utc)},
                                                 extra=_stage_fields(approvals))
        if not result:
            raise AttendanceError("pending Extra OT request not found")
        return result

    def adjust(self, request: AdjustmentRequest, approver_id: str) -> dict:
        if request.kind == "add_punch" and (not request.action or not request.occurred_at):
            raise AttendanceError("add_punch requires action and occurred_at")
        if request.kind == "time_recovery" and request.recovered_minutes <= 0:
            raise AttendanceError("time_recovery requires recovered_minutes")
        if request.kind == "status_override" and not request.status:
            raise AttendanceError("status_override requires status")
        values = request.model_dump(exclude={"approved_by"})
        values["attendance_date"] = request.attendance_date.isoformat()
        if request.kind == "status_override":
            # The history shows what the day read before it was changed.
            values["previous_status"] = self.day(request.employee_id, request.attendance_date).get("status")
        if values.get("occurred_at"):
            timestamp = values["occurred_at"]
            if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                raise AttendanceError("occurred_at must include a timezone")
            values["occurred_at"] = timestamp.astimezone(timezone.utc)
        values.update(approved_by=approver_id, approved_at=datetime.now(timezone.utc))
        return self.repository.append_adjustment(values)

    def correct(self, request: AttendanceCorrectionRequest, approver_id: str, *, now: datetime | None = None) -> dict:
        """Record a finance manager's or Super Admin's edit of one day.

        Every edit is a new row, so the change log keeps what the day read
        before it, who changed it and why. The latest row decides the day (see
        `day`). Nothing is overwritten: the employee's own punches stay on file.
        """
        timezone_name = self.policy.timezone_name
        now = as_utc(now or datetime.now(timezone.utc))
        if request.attendance_date > local_day(now, timezone_name):
            raise AttendanceError("attendance can only be edited for today or an earlier date")
        check_in = _office_moment(request.attendance_date, request.check_in, timezone_name)
        check_out = _office_moment(request.attendance_date, request.check_out, timezone_name)
        for label, moment in (("check-in", check_in), ("check-out", check_out)):
            if moment and moment > now:
                raise AttendanceError(f"the {label} time has not happened yet")
        if request.status == "calculated":
            # Working the day out needs both ends of it, from this edit or from
            # what was already recorded.
            punches = _corrected_punches(
                self.repository.effective_punches_for_day(request.employee_id, request.attendance_date),
                {"check_in": check_in, "check_out": check_out},
            )
            ins = [as_utc(row["occurred_at"]) for row in punches if row["action"] == "check_in"]
            outs = [as_utc(row["occurred_at"]) for row in punches if row["action"] == "check_out"]
            if not ins or not outs:
                raise AttendanceError("enter both the check-in and the check-out time to work the day out from them")
            if max(outs) <= min(ins):
                raise AttendanceError("check-out must be after check-in")
        before = self.day(request.employee_id, request.attendance_date, now=now)
        return self.repository.append_adjustment({
            "employee_id": request.employee_id,
            "attendance_date": request.attendance_date.isoformat(),
            "kind": "correction",
            "status": request.status,
            "check_in": check_in,
            "check_out": check_out,
            "reason": request.remarks,
            "previous_status": before.get("status"),
            "previous_check_in": before.get("check_in"),
            "previous_check_out": before.get("check_out"),
            "approved_by": approver_id,
            "approved_at": now,
        })

    def assign_shift(self, request: ShiftAssignmentRequest, approver_id: str) -> dict:
        return self.repository.assign_shift({
            **request.model_dump(exclude={"effective_from"}),
            "effective_from": request.effective_from.isoformat(),
            "assigned_by": approver_id,
        })

    def plan_duty(self, request: DutyPlanRequest, approver_id: str) -> dict:
        """Roster one date as a working day, replacing any existing plan for it.

        Stored as a shift assignment so a rostered day carries its own hours,
        and so the day calculation has one place to look for "which shift does
        this date run to". Re-planning the same date supersedes the previous
        plan rather than stacking a second row behind it.
        """
        existing = self.repository.duty_plan_for_day(request.employee_id, request.attendance_date)
        if existing:
            self.repository.delete_duty_plan(existing["id"])
        return self.repository.assign_shift({
            "employee_id": request.employee_id,
            "effective_from": request.attendance_date.isoformat(),
            "shift": request.shift.model_dump(),
            "reason": request.reason,
            "kind": "planned_duty",
            "assigned_by": approver_id,
        })

    def remove_duty_plan(self, plan_id: str) -> bool:
        """Hand a rostered date back to the normal weekly-off pattern."""
        return self.repository.delete_duty_plan(plan_id) is not None

    def duty_plans(self, employee_ids, start: date, end: date) -> list[dict]:
        return self.repository.duty_plans_for_period(employee_ids, start, end)

    def set_calendar_day(self, request: CalendarDayRequest, approver_id: str) -> dict:
        status = request.status
        converted_from_paid_leave = False
        if request.status == "PL":
            start = request.attendance_date.replace(day=1)
            end = request.attendance_date.replace(
                day=calendar.monthrange(request.attendance_date.year, request.attendance_date.month)[1]
            )
            existing = getattr(self.repository, "calendar_days_for_period", lambda *_args: [])(
                request.employee_id, start, end
            )
            if any(row.get("status") == "PL" and row.get("attendance_date") != request.attendance_date.isoformat() for row in existing):
                status = AttendanceStatus.UNPAID_LEAVE
                converted_from_paid_leave = True
        return self.repository.set_calendar_day({
            **request.model_dump(exclude={"attendance_date"}),
            "attendance_date": request.attendance_date.isoformat(),
            "status": str(status),
            "converted_from_paid_leave": converted_from_paid_leave,
            "recorded_by": approver_id,
        })
