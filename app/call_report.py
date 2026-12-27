"""The staff call report: everyone's calls on one page, as a PDF, sent to Yoosuf.

    GET  /api/calls/report.pdf        the report for a date range, to open or save
    GET  /api/calls/report/recipient  who "send" would send it to
    POST /api/calls/report/send       send it to their WhatsApp now

Super Admin only, like the Call Tracking page it summarises. The figures are
that page's own (`app.call_analytics`): a call that did not connect, to or from
someone the team has since talked to, counts as talked later and not as missed,
not answered or declined.

It also goes out by itself once a day (`run_forever`): the day before, complete
from midnight to midnight, at `settings.call_report_hour` Indian time. A day
with no calls at all sends nothing. Each day is claimed in `call_reports` before
it is sent, so several API processes, or a restart, still send it once.

The recipient is the active administrator named `settings.sla_super_admin_name`,
as for SLA escalations. When there is nobody by that name nothing is sent:
everyone's figures do not go to somebody else instead.

It reaches him on WhatsApp, through the bot (`app.staff_whatsapp`), at the phone
number on his CRM account. He never writes to that line, so WhatsApp takes it
only as a template Meta has approved; until the bot has one, sending says so.
"""
from __future__ import annotations

import asyncio
import html
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel
from pymongo.errors import DuplicateKeyError

from app import call_analytics as analytics
from app import mobile_calls as mobile
from app import mobile_team as team
from app.api.routes import require_admin
from app.config import settings
from app.db.notifications import CALL_REPORT, NotificationRepository
from app.logging_config import get_logger
from app.staff_whatsapp import relay_call_report, relay_enabled

log = get_logger(__name__)

router = APIRouter(prefix="/api/calls", tags=["call-tracking"])

REPORTS = "call_reports"
#: How often the API process looks at the clock.
CHECK_EVERY_SECONDS = 300.0
#: A day that failed to send is tried again after this, this many times in all.
RETRY_AFTER = timedelta(minutes=15)
MAX_ATTEMPTS = 8


class ReportNotSent(RuntimeError):
    """Why the report could not be sent, in words the administrator can act on."""

    def __init__(self, reason: str, status_code: int):
        super().__init__(reason)
        self.status_code = status_code


# --------------------------------------------------------------------------- #
#  The figures
# --------------------------------------------------------------------------- #
def build(first: date, last: date) -> dict:
    """One row per person, the busiest first, and the team's totals."""
    calls = analytics._calls_in(first, last)
    people = analytics._people(calls, None)
    by_user: dict[str, list[dict]] = defaultdict(list)
    for call in calls:
        by_user[call.get("user_id")].append(call)
    ids = [person.id for person in people]
    devices = list(mobile._devices().find({"user_id": {"$in": ids}}, {"token_hash": 0})) if ids else []
    rows = [
        {
            "name": person.name or person.email or "",
            "phone_linked": team._device_state(person.id, devices)[0] == "approved",
            **analytics.figures(by_user.pop(person.id, [])),
        }
        for person in people
    ]
    rows.sort(key=lambda row: (-row["calls"], row["name"].lower()))
    # Calls of accounts since deleted: in the totals, so in the rows as well.
    gone = [call for left in by_user.values() for call in left]
    if gone:
        rows.append({"name": "Deleted accounts", "phone_linked": True, **analytics.figures(gone)})
    return {"first": first, "last": last, "rows": rows, "totals": analytics.figures(calls)}


# --------------------------------------------------------------------------- #
#  The page
# --------------------------------------------------------------------------- #
def _day(day: date) -> str:
    return f"{day.day} {analytics._MONTHS[day.month - 1]} {day.year}"


def period_label(first: date, last: date) -> str:
    return _day(first) if first == last else f"{_day(first)} to {_day(last)}"


def _talk(seconds: int) -> str:
    if 0 < seconds < 60:
        return f"{seconds}s"
    hours, minutes = divmod(round(seconds / 60), 60)
    return f"{hours}h {minutes:02d}m" if hours else f"{minutes}m"


def _rate(value: Optional[float]) -> str:
    return "-" if value is None else f"{round(value * 100)}%"


#: The table's columns after the name: heading, width in %, and what each row shows.
_COLUMNS = (
    ("Calls", 6, lambda row: row["calls"]),
    ("Dialled", 7, lambda row: row["outgoing"]),
    ("Received", 9, lambda row: row["incoming"]),
    ("Picked", 7, lambda row: row["picked"]),
    ("No answer", 7, lambda row: row["not_answered"]),
    ("Missed", 7, lambda row: row["missed"]),
    ("Talked later", 7, lambda row: row["talked_later"]),
    ("Declined", 9, lambda row: row["declined"]),
    ("Pick-up", 7, lambda row: _rate(row["pickup_rate"])),
    ("Talk time", 9, lambda row: _talk(row["talk_sec"])),
)


def _cells(row: dict) -> str:
    cells = []
    for heading, _width, show in _COLUMNS:
        value = show(row)
        flag = " flag" if heading == "Missed" and value else ""
        quiet = " quiet" if value in (0, "-", "0m") else ""
        cells.append(f"<td class='r{flag}{quiet}'>{value}</td>")
    return "".join(cells)


def _html(report: dict, made_at: datetime) -> str:
    esc = html.escape
    totals = report["totals"]
    name_width = 100 - sum(width for _, width, _ in _COLUMNS)
    headings = "".join(f"<th class='r' style='width:{width}%'>{heading}</th>" for heading, width, _ in _COLUMNS)
    body = "".join(
        f"<tr><td>{esc(row['name'])}{'' if row['phone_linked'] else ' <span class=quiet>(no&nbsp;phone)</span>'}</td>"
        f"{_cells(row)}</tr>"
        for row in report["rows"]
    )
    tiles = "".join(
        f"<td><span class='label'>{label}</span><br><span class='value'>{value}</span></td>"
        for label, value in (
            ("Total calls", f"{totals['calls']:,}"),
            ("Picked", f"{totals['picked']:,}"),
            ("Missed", f"{totals['missed']:,}"),
            ("Talked later", f"{totals['talked_later']:,}"),
            ("Talk time", _talk(totals["talk_sec"])),
        )
    )
    return f"""
<style>
  body {{ font-family: sans-serif; font-size: 8.5pt; color: #0f172a; }}
  h1 {{ font-size: 16pt; margin: 0; }}
  .sub {{ font-size: 9pt; color: #475569; margin: 3pt 0 10pt; }}
  table {{ width: 100%; border-collapse: collapse; }}
  .tiles {{ margin-bottom: 10pt; }}
  .tiles td {{ width: 20%; padding: 6pt 8pt; border: 1px solid #e2e8f0; }}
  .label {{ font-size: 8pt; color: #475569; }}
  .value {{ font-size: 14pt; font-weight: bold; }}
  .staff th {{ text-align: left; vertical-align: bottom; font-size: 8pt; color: #475569; padding: 4pt 3pt; border-bottom: 1px solid #94a3b8; }}
  .staff td {{ padding: 4pt 3pt; border-bottom: 1px solid #e2e8f0; }}
  .staff .r {{ text-align: right; }}
  .staff .total td {{ font-weight: bold; border-top: 1px solid #94a3b8; border-bottom: 0; }}
  .flag {{ color: #b91c1c; font-weight: bold; }}
  .quiet {{ color: #94a3b8; }}
  .notes {{ font-size: 7.5pt; color: #475569; margin-top: 10pt; }}
</style>
<h1>Staff call report</h1>
<p class='sub'>{esc(settings.payslip_company_name)} · {esc(period_label(report['first'], report['last']))} · all staff · made {esc(_day(made_at.date()))}, {made_at.strftime('%I:%M %p').lstrip('0').lower()}</p>
<table class='tiles'><tr>{tiles}</tr></table>
<table class='staff'>
  <tr><th style='width:{name_width}%'>Staff</th>{headings}</tr>
  {body}
  <tr class='total'><td>All staff</td>{_cells(totals)}</tr>
</table>
<p class='notes'><b>Missed</b>: the person rang, nobody answered, and nobody has talked to them since.
<b>Talked later</b>: the call did not connect, then someone on the team talked to them, so it no longer counts as missed, no answer or declined.
<b>No answer</b>: staff dialled, the person did not pick up, and nobody has talked to them since. <b>Pick-up</b>: picked calls out of all calls.</p>
"""


def render_pdf(report: dict, made_at: Optional[datetime] = None) -> bytes:
    """One A4 page, however many staff there are: the text shrinks before a second page starts."""
    import fitz  # PyMuPDF

    made_at = made_at or mobile._now().astimezone(mobile.LOCAL_ZONE)
    document = fitz.open()
    width, height = 595, 842  # A4 in points
    page = document.new_page(width=width, height=height)
    page.insert_htmlbox(fitz.Rect(32, 34, width - 32, height - 30), _html(report, made_at))
    data = document.tobytes(garbage=3, deflate=True)
    document.close()
    return data


def filename(first: date, last: date) -> str:
    span = first.isoformat() if first == last else f"{first.isoformat()}-to-{last.isoformat()}"
    return f"staff-call-report-{span}.pdf"


# --------------------------------------------------------------------------- #
#  Sending it
# --------------------------------------------------------------------------- #
def recipient():
    """The administrator the report is for, or None when no active one has the name."""
    wanted = settings.sla_super_admin_name.strip().casefold()
    return next((admin for admin in mobile.users.list_admins() if admin.name.strip().casefold() == wanted), None)


def _not_sent(reason: str, name: str) -> ReportNotSent:
    """The bot's reason (`relay_call_report`) as something the administrator can act on."""
    if reason == "relay_off":
        return ReportNotSent("This CRM is not connected to the WhatsApp bot.", 503)
    if reason in ("route_missing", "call_report_template_not_configured"):
        return ReportNotSent(
            "The WhatsApp bot is not set up for this report yet. It needs a message template approved by Meta.", 503,
        )
    if reason == "staff_has_no_usable_phone":
        return ReportNotSent(
            f"{name}'s account has no WhatsApp number that can be used. Add it in User Management.", 409,
        )
    if reason == "test_mode":
        return ReportNotSent("The WhatsApp bot is in test mode, so nothing was sent.", 503)
    return ReportNotSent("WhatsApp did not take the report. Try again in a few minutes.", 502)


def send(report: dict):
    """Send the report to the recipient's WhatsApp and return them. Raises `ReportNotSent` when it did not go."""
    person = recipient()
    if person is None:
        raise ReportNotSent(f"No active administrator is named {settings.sla_super_admin_name}.", 409)
    first, last, totals = report["first"], report["last"], report["totals"]
    period = period_label(first, last)
    figures = {key: f"{totals[key]:,}" for key in ("calls", "picked", "missed", "talked_later")}
    reason = relay_call_report(
        person.id, period, {**figures, "talk_time": _talk(totals["talk_sec"])}, filename(first, last), render_pdf(report),
    )
    if reason:
        raise _not_sent(reason, person.name)
    log.info("Staff call report for %s sent to %s on WhatsApp", period, person.name)
    return person


# --------------------------------------------------------------------------- #
#  Once a day, by itself
# --------------------------------------------------------------------------- #
def _claim(key: str, now: datetime) -> bool:
    """Take one day's report, so exactly one process sends it. A failed day can be taken again later."""
    reports = mobile.get_db()[REPORTS]
    try:
        reports.insert_one({"_id": key, "status": "sending", "attempts": 1, "claimed_at": now})
        return True
    except DuplicateKeyError:
        pass
    # "sending" for this long means the process that took it died part-way.
    retaken = reports.update_one(
        {"_id": key, "status": {"$in": ["failed", "sending"]}, "attempts": {"$lt": MAX_ATTEMPTS},
         "claimed_at": {"$lt": now - RETRY_AFTER}},
        {"$set": {"status": "sending", "claimed_at": now}, "$inc": {"attempts": 1}},
    )
    return retaken.modified_count == 1


def run_daily() -> str:
    """Send yesterday's report if it is time and nobody has. Returns what happened."""
    now = mobile._now()
    local = now.astimezone(mobile.LOCAL_ZONE)
    if not settings.call_report_enabled or local.hour < settings.call_report_hour:
        return "not due"
    if recipient() is None or not relay_enabled():
        return "not set up"
    day = local.date() - timedelta(days=1)
    key = f"daily:{day.isoformat()}"
    if not _claim(key, now):
        return "already handled"

    def finish(status: str, **details) -> str:
        mobile.get_db()[REPORTS].update_one(
            {"_id": key}, {"$set": {"status": status, "finished_at": mobile._now(), **details}},
        )
        return status

    try:
        report = build(day, day)
        if not report["totals"]["calls"]:
            return finish("no calls")
        person = send(report)
    except Exception as exc:  # noqa: BLE001 - tried again later, and the reason is kept
        log.warning("Daily staff call report for %s was not sent: %s", day, exc)
        return finish("failed", error=str(exc)[:500])
    status = finish("sent", sent_to=person.id)
    totals = report["totals"]
    try:
        NotificationRepository(mobile.get_db()["notifications"]).record(
            person.id,
            type=CALL_REPORT,
            title="Staff call report",
            message=(
                f"{period_label(day, day)}: {totals['calls']} calls, {totals['picked']} picked, "
                f"{totals['missed']} missed. The page is on your WhatsApp."
            ),
        )
    except Exception as exc:  # noqa: BLE001 - the report itself has gone
        log.warning("Could not note the staff call report in the bell: %s", exc)
    return status


async def run_forever() -> None:
    while True:
        await asyncio.sleep(CHECK_EVERY_SECONDS)
        try:
            await asyncio.to_thread(run_daily)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the next tick tries again
            log.warning("Daily staff call report check failed: %s", exc)


# --------------------------------------------------------------------------- #
#  Endpoints
# --------------------------------------------------------------------------- #
@router.get("/report.pdf")
def report_pdf(
    date_from: Optional[date] = Query(default=None),
    date_to: Optional[date] = Query(default=None),
    _admin: dict = Depends(require_admin),
) -> Response:
    first, last = analytics.resolve_range(date_from, date_to)
    return Response(
        content=render_pdf(build(first, last)),
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename(first, last)}"'},
    )


@router.get("/report/recipient")
def report_recipient(_admin: dict = Depends(require_admin)) -> dict:
    person = recipient()
    return {"recipient": {"name": person.name, "phone": person.phone} if person else None}


class ReportRange(BaseModel):
    date_from: Optional[date] = None
    date_to: Optional[date] = None


@router.post("/report/send")
def send_report(payload: ReportRange, _admin: dict = Depends(require_admin)) -> dict:
    first, last = analytics.resolve_range(payload.date_from, payload.date_to)
    try:
        person = send(build(first, last))
    except ReportNotSent as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return {"status": "sent", "to": {"name": person.name, "phone": person.phone}}
