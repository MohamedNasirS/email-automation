"""The one-page staff call report (`app.call_report`): what is on it, who gets it, and when.

The clock is fixed at Thursday 10 December 2026, 3 pm in Chennai, with the same
calls as the Call Tracking page's own tests. The WhatsApp bot is never called:
its HTTP endpoint is a stand-in that keeps what it was asked to send.
"""
from __future__ import annotations

import base64
import io
import json
import unicodedata
import urllib.error
from datetime import date, datetime, timedelta, timezone

import pymupdf
import pytest

import app.api.routes  # noqa: F401 - before the mobile modules: they import from routes
import app.mobile_calls as mobile
from app import call_report, staff_whatsapp
from app.config import settings
from tests.test_call_analytics import IST, as_user, env, seed  # noqa: F401 - env is a fixture


class Bot:
    """`POST /api/staff-call-report`: keeps each request, and answers with `outcome`."""

    def __init__(self):
        self.asked = []
        self.keys = []
        self.outcome: dict | Exception = {"sent": True, "wamid": "wamid.X", "shadowed": False}

    def __call__(self, request, timeout):
        assert request.full_url == "https://bot.test/api/staff-call-report"
        self.keys.append(request.get_header("X-api-key"))
        if isinstance(self.outcome, Exception):
            raise self.outcome
        self.asked.append(json.loads(request.data))
        return io.BytesIO(json.dumps(self.outcome).encode())


@pytest.fixture
def bot(monkeypatch):
    stand_in = Bot()
    monkeypatch.setattr(staff_whatsapp.urllib.request, "urlopen", stand_in)
    monkeypatch.setattr(settings, "wa_bot_url", "https://bot.test/")
    monkeypatch.setattr(settings, "wa_bot_api_key", "bot-key")
    monkeypatch.setattr(settings, "sla_super_admin_name", "Yoosuf")
    return stand_in


@pytest.fixture
def yoosuf(env):  # noqa: F811
    return mobile.users.create("yoosuf@placedesk.test", "pw", name="Yoosuf", role="admin", phone="+91 90000 12345")


def text_of(pdf: bytes) -> tuple[int, str]:
    """The page count and the words. The font draws "ff" as one joined letter, undone here."""
    with pymupdf.open(stream=pdf, filetype="pdf") as document:
        words = " ".join(page.get_text() for page in document).split()
        return document.page_count, unicodedata.normalize("NFKC", " ".join(words))


def at(monkeypatch, moment: datetime) -> None:
    monkeypatch.setattr(mobile, "_now", lambda: moment.astimezone(timezone.utc))


# --------------------------------------------------------------------------- #
#  What is on it
# --------------------------------------------------------------------------- #
def test_every_person_is_a_row_and_the_rows_add_up(env):  # noqa: F811
    seed(env)
    report = call_report.build(date(2026, 12, 4), date(2026, 12, 10))
    assert [(row["name"], row["calls"]) for row in report["rows"]] == [("Ravi", 6), ("Asha", 3), ("Kumar", 0)]
    ravi = report["rows"][0]
    assert (ravi["outgoing"], ravi["picked"], ravi["missed"], ravi["talked_later"]) == (3, 2, 1, 1)
    for key in ("calls", "picked", "not_answered", "missed", "talked_later", "declined", "talk_sec"):
        assert sum(row[key] for row in report["rows"]) == report["totals"][key], key


def test_calls_of_a_deleted_account_still_add_up(env):  # noqa: F811
    seed(env)
    mobile.users.delete_user(env["people"]["asha"].id)
    report = call_report.build(date(2026, 12, 4), date(2026, 12, 10))
    assert report["rows"][-1]["name"] == "Deleted accounts"
    assert sum(row["calls"] for row in report["rows"]) == report["totals"]["calls"] == 9


def test_the_pdf_is_one_page_with_everyone_on_it(env):  # noqa: F811
    seed(env)
    names = [f"Recruiter {number:02d}" for number in range(70)]
    for number, name in enumerate(names):
        mobile.users.create(f"r{number}@placedesk.test", "pw", name=name, role="staff")
    response = as_user(env, "admin").get("/api/calls/report.pdf", params={"date_from": "2026-12-04", "date_to": "2026-12-10"})
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/pdf"
    assert "staff-call-report-2026-12-04-to-2026-12-10.pdf" in response.headers["content-disposition"]
    pages, text = text_of(response.content)
    assert pages == 1
    assert "4 Dec 2026 to 10 Dec 2026" in text
    for name in ["Ravi", "Asha", "Kumar", *names, "All staff", "Talked later"]:
        assert name in text, name


def test_a_name_is_printed_as_text_not_as_markup(env):  # noqa: F811
    mobile.users.create("odd@placedesk.test", "pw", name="Anbu <b>& Co", role="staff")
    _, text = text_of(call_report.render_pdf(call_report.build(date(2026, 12, 10), date(2026, 12, 10))))
    assert "Anbu <b>& Co" in text


@pytest.mark.parametrize("who", ["ravi", "kumar"])
def test_only_a_super_admin_may_open_or_send_it(env, bot, yoosuf, who):  # noqa: F811
    client = as_user(env, who)
    assert client.get("/api/calls/report.pdf").status_code == 403
    assert client.get("/api/calls/report/recipient").status_code == 403
    assert client.post("/api/calls/report/send", json={}).status_code == 403
    assert bot.asked == []


# --------------------------------------------------------------------------- #
#  Who gets it
# --------------------------------------------------------------------------- #
def test_it_goes_to_yoosufs_whatsapp_and_nobody_elses(env, bot, yoosuf):  # noqa: F811
    seed(env)
    client = as_user(env, "admin")
    him = {"name": "Yoosuf", "phone": "+91 90000 12345"}
    assert client.get("/api/calls/report/recipient").json() == {"recipient": him}
    response = client.post("/api/calls/report/send", json={"date_from": "2026-12-10", "date_to": "2026-12-10"})
    assert response.status_code == 200, response.text
    assert response.json()["to"] == him
    [asked] = bot.asked
    assert bot.keys == ["bot-key"]
    pages, text = text_of(base64.b64decode(asked.pop("pdf_base64")))
    assert pages == 1 and "10 Dec 2026" in text
    totals = call_report.build(date(2026, 12, 10), date(2026, 12, 10))["totals"]
    assert asked == {
        "recipient_id": yoosuf.id,
        "period": "10 Dec 2026",
        "calls": "6",
        "picked": str(totals["picked"]),
        "missed": str(totals["missed"]),
        "talked_later": str(totals["talked_later"]),
        "talk_time": call_report._talk(totals["talk_sec"]),
        "filename": "staff-call-report-2026-12-10.pdf",
    }


def test_with_no_yoosuf_it_goes_to_nobody(env, bot):  # noqa: F811
    client = as_user(env, "admin")
    assert client.get("/api/calls/report/recipient").json() == {"recipient": None}
    assert client.post("/api/calls/report/send", json={}).status_code == 409
    assert bot.asked == []


@pytest.mark.parametrize("outcome, status, says", [
    ({"sent": False, "reason": "call_report_template_not_configured"}, 503, "approved by Meta"),
    ({"sent": False, "reason": "staff_has_no_usable_phone"}, 409, "User Management"),
    ({"sent": False, "reason": "send_failed"}, 502, "Try again"),
    ({"sent": True, "shadowed": True}, 503, "test mode"),
    (urllib.error.HTTPError("https://bot.test", 404, "Not Found", {}, None), 503, "not set up"),
    (urllib.error.HTTPError("https://bot.test", 401, "Unauthorized", {}, None), 502, "Try again"),
    (TimeoutError("timed out"), 502, "Try again"),
])
def test_a_report_that_did_not_go_says_why(env, bot, yoosuf, outcome, status, says):  # noqa: F811
    bot.outcome = outcome
    response = as_user(env, "admin").post("/api/calls/report/send", json={})
    assert response.status_code == status
    assert says in response.json()["detail"]


def test_without_a_bot_it_is_not_sent(env, bot, yoosuf, monkeypatch):  # noqa: F811
    seed(env)
    monkeypatch.setattr(settings, "wa_bot_url", "")
    assert as_user(env, "admin").post("/api/calls/report/send", json={}).status_code == 503
    assert call_report.run_daily() == "not set up"
    assert bot.asked == [] and env["db"][call_report.REPORTS].count_documents({}) == 0


# --------------------------------------------------------------------------- #
#  Once a day
# --------------------------------------------------------------------------- #
def test_yesterday_goes_out_once_in_the_morning(env, bot, yoosuf, monkeypatch):  # noqa: F811
    seed(env)
    at(monkeypatch, datetime(2026, 12, 10, 8, 55, tzinfo=IST))
    assert call_report.run_daily() == "not due"
    at(monkeypatch, datetime(2026, 12, 10, 9, 2, tzinfo=IST))
    assert call_report.run_daily() == "sent"
    assert call_report.run_daily() == "already handled"
    [asked] = bot.asked
    assert (asked["recipient_id"], asked["period"]) == (yoosuf.id, "9 Dec 2026")
    [note] = env["db"]["notifications"].find()
    assert (note["user_id"], note["type"]) == (yoosuf.id, "call_report")
    assert note["message"] == "9 Dec 2026: 2 calls, 1 picked, 1 missed. The page is on your WhatsApp."


def test_a_day_without_calls_sends_nothing(env, bot, yoosuf):  # noqa: F811
    assert call_report.run_daily() == "no calls"
    assert call_report.run_daily() == "already handled"
    assert bot.asked == []


def test_a_failed_morning_is_tried_again_and_then_given_up(env, bot, yoosuf, monkeypatch):  # noqa: F811
    seed(env)
    start = datetime(2026, 12, 10, 9, 0, tzinfo=IST)
    at(monkeypatch, start)
    bot.outcome = OSError("connection refused")
    assert call_report.run_daily() == "failed"
    at(monkeypatch, start + timedelta(minutes=5))
    assert call_report.run_daily() == "already handled"
    at(monkeypatch, start + timedelta(minutes=16))
    bot.outcome = {"sent": True, "shadowed": False}
    assert call_report.run_daily() == "sent"
    assert len(bot.asked) == 1

    env["db"][call_report.REPORTS].update_one({}, {"$set": {"status": "failed", "attempts": call_report.MAX_ATTEMPTS}})
    at(monkeypatch, start + timedelta(hours=3))
    assert call_report.run_daily() == "already handled"


def test_it_can_be_switched_off(env, bot, yoosuf, monkeypatch):  # noqa: F811
    seed(env)
    monkeypatch.setattr(settings, "call_report_enabled", False)
    assert call_report.run_daily() == "not due"
    assert bot.asked == []
