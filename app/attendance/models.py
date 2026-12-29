"""Typed contracts for the attendance API and rules engine."""
from __future__ import annotations

from datetime import date, datetime, time
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class AttendanceStatus(StrEnum):
    PRESENT = "P"
    LATE = "LT"
    EARLY_EXIT = "EE"
    PAID_PERMISSION = "PP"
    OFFICIAL_DUTY = "OD"
    WORK_FROM_HOME = "WFH"
    PAID_LEAVE = "PL"
    UNPAID_LEAVE = "UL"
    ABSENT = "A"
    MISSING_PUNCH = "MP"
    WEEKLY_OFF = "WO"
    HOLIDAY = "H"


class Shift(BaseModel):
    start: time = time(10, 0)
    end: time = time(19, 0)
    break_minutes: int = Field(default=60, ge=0, le=480)

    @field_validator("end")
    @classmethod
    def end_must_differ(cls, value: time, info):
        if info.data.get("start") == value:
            raise ValueError("shift start and end cannot be equal")
        return value


class Evidence(BaseModel):
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    media_id: str | None = None
    note: str | None = Field(default=None, max_length=1000)
    metadata: dict[str, Any] = Field(default_factory=dict)


class PunchRequest(BaseModel):
    action: Literal["check_in", "check_out"]
    idempotency_key: str = Field(min_length=1, max_length=200)
    employee_id: str | None = None
    occurred_at: datetime | None = None
    source: Literal["web", "whatsapp", "admin", "device"] = "web"
    evidence: Evidence = Field(default_factory=Evidence)


class PermissionRequest(BaseModel):
    employee_id: str | None = None
    attendance_date: date
    #: `weekly_off` is a rotational weekly off: any day of the week taken in
    #: place of Sunday once the manager approves. It needs no cover.
    kind: Literal["late", "early_exit", "early_check_in", "official_duty", "work_from_home", "paid_leave", "unpaid_leave", "weekly_off"]
    requested_minutes: int = Field(default=0, ge=0, le=1440)
    reason: str = Field(min_length=1, max_length=1000)
    #: A colleague asked to take over the requester's work for a leave day.
    #: Only meaningful for paid and unpaid leave; ignored for other kinds.
    cover_employee_id: str | None = None

    @field_validator("requested_minutes")
    @classmethod
    def minutes_only_apply_to_hour_permissions(cls, value: int, info):
        return value if info.data.get("kind") in {"late", "early_exit", "early_check_in"} else 0


class CoverResponse(BaseModel):
    """The colleague's answer to "will you do my work on my leave day?"."""
    accepted: bool
    note: str = Field(default="", max_length=500)


class CoverNomination(BaseModel):
    """Ask a (different) colleague to cover, e.g. after the first declined."""
    cover_employee_id: str = Field(min_length=1)


class PermissionDecision(BaseModel):
    approved: bool
    reason: str = Field(min_length=1, max_length=1000)
    emergency_override: bool = False


class ExtraOTRequest(BaseModel):
    employee_id: str | None = None
    attendance_date: date
    requested_minutes: int = Field(ge=1, le=1440)
    reason: str = Field(min_length=1, max_length=1000)


class ExtraOTDecision(BaseModel):
    approved: bool
    reason: str = Field(min_length=1, max_length=1000)


class AdjustmentRequest(BaseModel):
    employee_id: str
    attendance_date: date
    kind: Literal["add_punch", "time_recovery", "status_override"]
    reason: str = Field(min_length=1, max_length=1000)
    approved_by: str | None = None
    action: Literal["check_in", "check_out"] | None = None
    occurred_at: datetime | None = None
    recovered_minutes: int = Field(default=0, ge=0, le=1440)
    status: AttendanceStatus | None = None


class AttendanceCorrectionRequest(BaseModel):
    """A finance manager's (or Super Admin's) edit of one employee's day.

    `status` decides the day's pay outright — Present, Work from home and
    Official duty pay the full day, Weekly off owes nothing, Absent deducts it
    — except `calculated`, which keeps the normal rules and works the day out
    from the check-in and check-out, so late or early time is still charged.
    See `AttendanceService.day`.

    `check_in` and `check_out` are office wall-clock times on
    `attendance_date`. Each one given replaces that day's recorded punches of
    the same kind in the calculation; the raw punches are kept for the record.
    `remarks` are compulsory and show in the change log.
    """

    employee_id: str = Field(min_length=1)
    attendance_date: date
    status: Literal["P", "WFH", "OD", "WO", "A", "calculated"]
    check_in: time | None = None
    check_out: time | None = None
    remarks: str = Field(min_length=1, max_length=1000)

    @field_validator("remarks")
    @classmethod
    def remarks_must_say_something(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("remarks are required")
        return value

    @model_validator(mode="after")
    def times_must_make_sense(self):
        if self.status == "A" and (self.check_in or self.check_out):
            raise ValueError("an absent day has no check-in or check-out time")
        if self.status == "WO" and (self.check_in or self.check_out):
            raise ValueError("a weekly off has no check-in or check-out time")
        if self.check_in and self.check_out and self.check_out <= self.check_in:
            raise ValueError("check-out must be after check-in")
        return self


class ShiftAssignmentRequest(BaseModel):
    """A rolling shift change: these hours from this date until the next change.

    `kind` separates the two things this collection holds. A *recurring* row is
    the employee's normal working pattern and applies to every later day. A
    *planned_duty* row applies to exactly one date and additionally declares
    that date a working day, overriding the weekly-off pattern.

    The distinction is not cosmetic. Without it, rostering somebody for a single
    Sunday made every later Sunday a scheduled working day too, and each one was
    then marked absent and deducted from their salary.
    """

    employee_id: str
    effective_from: date
    shift: Shift = Field(default_factory=Shift)
    reason: str = Field(min_length=1, max_length=1000)
    kind: Literal["recurring", "planned_duty"] = "recurring"


class DutyPlanRequest(BaseModel):
    """One rostered working day, typically a weekly off being worked."""

    employee_id: str
    attendance_date: date
    shift: Shift = Field(default_factory=Shift)
    reason: str = Field(min_length=1, max_length=1000)


class CalendarDayRequest(BaseModel):
    employee_id: str
    attendance_date: date
    status: Literal["WO", "H", "PL", "UL"]
    reason: str = Field(min_length=1, max_length=1000)


class WeeklyOffRequest(BaseModel):
    """This week's weekly off: Sunday (the default) or Friday.

    `week_start` is the Monday of the week. Friday may be chosen, or changed
    back to Sunday, until Thursday 11:59 PM (office time) of that week.
    """
    week_start: date
    day: Literal["sunday", "friday"]
