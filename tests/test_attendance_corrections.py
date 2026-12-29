"""The finance manager's attendance edit: status, check-in/out and remarks.

A correction has to change pay, not only the label. Before it existed, a
status override to Present still left the whole day in `unpaid_minutes`, and
payroll — which sums those minutes — deducted the day anyway.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from unittest.mock import patch

import mongomock
import pytest
from pydantic import ValidationError

# The attendance routes import their auth dependencies from the main API, which
# registers the attendance router at the end of its own import.
from app.api.routes import app as _app  # noqa: F401
from fastapi import HTTPException

from app.attendance.api import attendance_change_log, correct_attendance, require_attendance_editor
from app.attendance.engine import calculate_month
from app.attendance.models import AttendanceCorrectionRequest, PunchRequest
from app.attendance.repository import AttendanceRepository
from app.attendance.service import AttendanceError, AttendanceService
from app.db.users import ADMIN_ROLE, FINANCE_MANAGER_ROLE, MANAGER_ROLE, STAFF_ROLE, User

FINANCE = {"id": "finance-1", "role": FINANCE_MANAGER_ROLE}
ADMIN = {"id": "admin-1", "role": ADMIN_ROLE}
MANAGER = {"id": "manager-2", "role": MANAGER_ROLE}
STAFF = {"id": "staff-1", "role": STAFF_ROLE}

#: A past Tuesday, before the late-only flexible window (see LATE_ONLY_FLEX_FROM).
DAY = date(2026, 11, 10)


class FakeUsers:
    """Royapettah: the finance manager and staff-1. Mount Road: manager-2 and staff-2."""

    def __init__(self):
        self.members = {
            "staff-1": User(id="staff-1", email="one@example.com", name="One Person",
                            role=STAFF_ROLE, branch="Royapettah"),
            "staff-2": User(id="staff-2", email="two@example.com", name="Two Person",
                            role=STAFF_ROLE, branch="Mount Road"),
            "finance-1": User(id="finance-1", email="finance@example.com", name="Noorul",
                              role=FINANCE_MANAGER_ROLE, branch="Royapettah"),
            "manager-2": User(id="manager-2", email="mgr@example.com", name="Rafi",
                              role=MANAGER_ROLE, branch="Mount Road"),
            "admin-1": User(id="admin-1", email="admin@example.com", name="Super Admin", role=ADMIN_ROLE),
        }

    def get(self, user_id):
        return self.members.get(user_id)

    def list_managers(self, include_inactive=False):
        return [self.members["finance-1"], self.members["manager-2"]]

    def list_finance_managers(self, include_inactive=False):
        return [self.members["finance-1"]]

    def list_employees(self, include_inactive=False):
        return [m for m in self.members.values() if m.role != ADMIN_ROLE]

    def list_staff(self, include_inactive=False):
        return [self.members["staff-1"], self.members["staff-2"]]

    def list_assignable_staff(self):
        return self.list_staff()


class Notifications:
    sent: list = []

    def record(self, user_id, **values):
        type(self).sent.append((user_id, values))


@pytest.fixture()
def env():
    repository = AttendanceRepository(mongomock.MongoClient()["attendance-corrections"])
    service = AttendanceService(repository)
    Notifications.sent = []
    with patch("app.attendance.api.users", FakeUsers()), \
         patch("app.attendance.api.service", return_value=service), \
         patch("app.attendance.api.AttendanceRepository", return_value=repository), \
         patch("app.attendance.api.NotificationRepository", Notifications):
        yield service


def edit(employee_id="staff-1", day=DAY, status="P", check_in=None, check_out=None,
         remarks="Forgot to punch; confirmed by the branch"):
    return AttendanceCorrectionRequest(
        employee_id=employee_id, attendance_date=day, status=status,
        check_in=check_in, check_out=check_out, remarks=remarks,
    )


def ist(day: date, hour: int, minute: int = 0) -> datetime:
    """An office (IST) wall-clock time as UTC."""
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone.utc) - timedelta(hours=5, minutes=30)


def punch(service, action, moment, key):
    service.punch("staff-1", PunchRequest(action=action, idempotency_key=key, occurred_at=moment),
                  allow_recorded_time=True)


# --------------------------------------------------------------------------- #
#  What a correction does to the day, and to pay
# --------------------------------------------------------------------------- #
def test_marking_an_absent_day_present_clears_the_deduction(env):
    assert env.day("staff-1", DAY)["status"] == "A"
    assert env.day("staff-1", DAY)["unpaid_minutes"] == 480

    result = correct_attendance(edit(), editor=FINANCE)

    day = result["attendance"]
    assert day["status"] == "P"
    assert day["unpaid_minutes"] == 0
    assert day["actual_covered_minutes"] == day["required_shift_minutes"] == 480
    assert day["status_overridden"] is True
    assert day["correction"]["remarks"] == "Forgot to punch; confirmed by the branch"
    assert day["correction"]["corrected_by"] == "finance-1"
    # And payroll, which sums the month's unpaid minutes, agrees.
    assert calculate_month([env.day("staff-1", DAY)])[0]["unpaid_minutes"] == 0


def test_present_with_check_in_and_check_out_shows_the_times(env):
    result = correct_attendance(edit(check_in=time(9, 55), check_out=time(19, 5)), editor=FINANCE)

    day = result["attendance"]
    assert day["status"] == "P"
    assert day["check_in"] == ist(DAY, 9, 55)
    assert day["check_out"] == ist(DAY, 19, 5)
    assert day["unpaid_minutes"] == 0


def test_present_pays_the_full_day_even_with_late_times(env):
    """Present is the finance manager deciding the day is paid in full."""
    result = correct_attendance(edit(check_in=time(10, 45), check_out=time(19, 0)), editor=FINANCE)

    assert result["attendance"]["status"] == "P"
    assert result["attendance"]["unpaid_minutes"] == 0


def test_calculated_works_the_day_out_from_the_corrected_times(env):
    """A wrong 11:40 check-in is replaced, not kept beside the corrected one."""
    punch(env, "check_in", ist(DAY, 11, 40), "in-1")
    punch(env, "check_out", ist(DAY, 19, 0), "out-1")

    result = correct_attendance(edit(status="calculated", check_in=time(10, 30)), editor=FINANCE)

    day = result["attendance"]
    assert day["check_in"] == ist(DAY, 10, 30)
    assert day["check_out"] == ist(DAY, 19, 0)  # the recorded check-out is kept
    assert day["status"] == "LT"
    assert day["uncovered_minutes"] == 30  # 10:30 -> 19:00 less the hour's break
    # The employee's own punch stays on file.
    assert [row["action"] for row in env.repository.events_for_day("staff-1", DAY)] == ["check_in", "check_out"]


def test_calculated_needs_both_times(env):
    with pytest.raises(HTTPException) as refused:
        correct_attendance(edit(status="calculated", check_in=time(10, 0)), editor=FINANCE)
    assert refused.value.status_code == 409
    assert "check-out" in refused.value.detail


def test_marking_a_worked_day_absent_deducts_it(env):
    punch(env, "check_in", ist(DAY, 10, 0), "in-1")
    punch(env, "check_out", ist(DAY, 19, 0), "out-1")
    assert env.day("staff-1", DAY)["status"] == "P"

    day = correct_attendance(edit(status="A", remarks="Punched by a colleague"), editor=FINANCE)["attendance"]

    assert day["status"] == "A"
    assert day["unpaid_minutes"] == 480


def test_the_latest_correction_decides_the_day(env):
    correct_attendance(edit(status="A", remarks="First look"), editor=FINANCE)
    day = correct_attendance(edit(status="WFH", remarks="Was working from home"), editor=FINANCE)["attendance"]

    assert day["status"] == "WFH"
    assert day["unpaid_minutes"] == 0


def test_a_weekly_off_marked_present_is_a_paid_working_day(env):
    sunday = date(2026, 11, 15)
    assert env.day("staff-1", sunday)["status"] == "WO"

    day = correct_attendance(edit(day=sunday, remarks="Worked the Sunday drive"), editor=FINANCE)["attendance"]

    assert day["status"] == "P"
    assert day["unpaid_minutes"] == 0


def test_marking_a_day_weekly_off_deducts_nothing_and_leaves_the_sunday_alone(env):
    assert env.day("staff-1", DAY)["unpaid_minutes"] == 480

    day = correct_attendance(edit(status="WO", remarks="Took the off this day"), editor=FINANCE)["attendance"]

    assert day["status"] == "WO"
    assert day["unpaid_minutes"] == day["required_shift_minutes"] == day["actual_covered_minutes"] == 0
    assert calculate_month([day])[0]["unpaid_minutes"] == 0
    assert "Weekly off" in Notifications.sent[-1][1]["message"]
    sunday = DAY + timedelta(days=6 - DAY.weekday())
    assert env.day("staff-1", sunday)["status"] == "WO"


def test_a_weekly_off_takes_no_times():
    with pytest.raises(ValidationError):
        edit(status="WO", check_in=time(10, 0))


def test_a_corrected_day_counts_as_the_start_of_attendance(env):
    """Somebody with no punches at all who is marked present must show in the month."""
    assert env.repository.attendance_start_date("staff-1") is None
    correct_attendance(edit(), editor=FINANCE)
    assert env.repository.attendance_start_date("staff-1") == DAY


# --------------------------------------------------------------------------- #
#  What is refused
# --------------------------------------------------------------------------- #
def test_remarks_are_required():
    with pytest.raises(ValidationError):
        edit(remarks="   ")


def test_an_absent_day_takes_no_times():
    with pytest.raises(ValidationError):
        edit(status="A", check_in=time(10, 0))


def test_check_out_must_follow_check_in():
    with pytest.raises(ValidationError):
        edit(check_in=time(19, 0), check_out=time(10, 0))


def test_a_future_day_cannot_be_edited(env):
    with pytest.raises(HTTPException) as refused:
        correct_attendance(edit(day=date.today() + timedelta(days=3)), editor=FINANCE)
    assert refused.value.status_code == 409


def test_a_time_that_has_not_happened_yet_is_refused(env):
    now = datetime(2026, 11, 10, 6, 0, tzinfo=timezone.utc)  # 11:30 IST
    with pytest.raises(AttendanceError):
        env.correct(edit(check_in=time(10, 0), check_out=time(19, 0)), "finance-1", now=now)


@pytest.mark.parametrize("user", [MANAGER, STAFF])
def test_only_the_finance_manager_and_super_admin_may_edit(user):
    with pytest.raises(HTTPException) as refused:
        require_attendance_editor(user)
    assert refused.value.status_code == 403


@pytest.mark.parametrize("user", [FINANCE, ADMIN])
def test_the_finance_manager_and_super_admin_are_editors(user):
    assert require_attendance_editor(user) is user


def test_the_finance_manager_cannot_edit_their_own_day(env):
    with pytest.raises(HTTPException) as refused:
        correct_attendance(edit(employee_id="finance-1"), editor=FINANCE)
    assert refused.value.status_code == 403


def test_the_finance_manager_edits_only_staff_they_can_see(env):
    with pytest.raises(HTTPException) as refused:
        correct_attendance(edit(employee_id="staff-2"), editor=FINANCE)
    assert refused.value.status_code == 404


def test_the_super_admin_edits_any_branch(env):
    day = correct_attendance(edit(employee_id="staff-2"), editor=ADMIN)["attendance"]
    assert day["status"] == "P"


# --------------------------------------------------------------------------- #
#  Who hears about it, and the log
# --------------------------------------------------------------------------- #
def test_the_employee_is_told_who_changed_their_day_and_why(env):
    correct_attendance(edit(check_in=time(9, 55), check_out=time(19, 5)), editor=FINANCE)

    [(recipient, note)] = Notifications.sent
    assert recipient == "staff-1"
    assert "Noorul" in note["message"]
    assert "Present" in note["message"]
    assert "09:55 – 19:05" in note["message"]
    assert "Forgot to punch" in note["message"]


def test_the_change_log_keeps_what_the_day_was_and_who_changed_it(env):
    correct_attendance(edit(check_in=time(9, 55), check_out=time(19, 5)), editor=FINANCE)
    correct_attendance(edit(employee_id="staff-2", remarks="Mount Road fix"), editor=ADMIN)

    everyone = attendance_change_log(editor=ADMIN)["items"]
    assert [row["employee_name"] for row in everyone] == ["Two Person", "One Person"]

    [mine] = attendance_change_log(editor=FINANCE)["items"]  # own branch only
    assert mine["kind"] == "correction"
    assert mine["previous_status"] == "A"
    assert mine["status"] == "P"
    assert mine["check_in"] == ist(DAY, 9, 55)
    assert mine["remarks"] == "Forgot to punch; confirmed by the branch"
    assert mine["changed_by"] == "Noorul"
