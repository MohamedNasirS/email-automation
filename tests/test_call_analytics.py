"""The administrator's Call Tracking page (`app.call_analytics`) and a candidate's own call list.

The clock is fixed at Thursday 10 December 2026, 3 pm in Chennai. The default
range is the last seven days, 4 to 10 December.
"""
from __future__ import annotations

import csv
import io
import json
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import mongomock
import pytest
from fastapi.testclient import TestClient

from app.api.routes import app, current_user  # before the mobile modules: they import from routes
import app.mobile_calls as mobile
from app.core import security
from app.db.repository import CandidateRepository
from app.db.users import UserRepository, pages_for

IST = mobile.LOCAL_ZONE
NOW = datetime(2026, 12, 10, 15, 0, tzinfo=IST).astimezone(timezone.utc)


def ist(day: int, hour: int, minute: int = 0, month: int = 12) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=IST).astimezone(timezone.utc)


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(security, "_ITERATIONS", 1_000)
    monkeypatch.setattr(mobile, "_now", lambda: NOW)
    client = mongomock.MongoClient(tz_aware=True)
    db = client["calls"]
    users = UserRepository(collection=client["users"]["users"])
    people = {
        "admin": users.create("admin@placedesk.test", "pw", name="Admin", role="admin"),
        "ravi": users.create("ravi@placedesk.test", "pw", name="Ravi", role="staff"),
        "asha": users.create("asha@placedesk.test", "pw", name="Asha", role="staff"),
        "kumar": users.create("kumar@placedesk.test", "pw", name="Kumar", role="manager"),
    }
    candidates = CandidateRepository(db["candidates"])
    with patch("app.mobile_calls.users", users), \
         patch("app.mobile_calls.get_db", return_value=db), \
         patch("app.mobile_desk._candidates", return_value=db["candidates"]), \
         patch("app.api.routes.repo", return_value=candidates):
        yield {"client": TestClient(app), "db": db, "people": people}
    app.dependency_overrides.clear()


def as_user(env, who: str) -> TestClient:
    app.dependency_overrides[current_user] = lambda: env["people"][who].to_public()
    return env["client"]


def call(env, who, direction, number, started_at, duration=0, **extra):
    digits = "".join(ch for ch in number if ch.isdigit())
    _id = f"{who}-{started_at.isoformat()}"
    env["db"][mobile.CALLS].insert_one({
        "_id": _id,
        "client_call_id": _id,
        "user_id": env["people"][who].id,
        "user_name": env["people"][who].name,
        "direction": direction,
        "phone_number": number,
        "phone_normalized": digits[-10:] if len(digits) >= 7 else None,
        "started_at": started_at,
        "duration_sec": duration,
        "disposition": extra.get("disposition"),
        "notes": extra.get("notes"),
        "recording": extra.get("recording"),
    })


def seed(env):
    env["db"]["candidates"].insert_one({
        "_id": "c1",
        "source": "manual",
        "candidate_code": "CAN-ARJUN",
        "assigned_staff_id": env["people"]["ravi"].id,
        "assigned_staff_name": "Ravi",
        "profile": {"full_name": "Arjun Kumar", "phone": "+91 90000 11111"},
        "phone_key": "9000011111",
        "evaluation_status": "pending",
        "created_at": NOW - timedelta(days=20),
        "updated_at": NOW - timedelta(days=1),
    })
    call(env, "ravi", "outgoing", "+919000011111", ist(10, 10), 95, disposition="interested",
         notes="Wants Saudi", recording={"key": "rec/1.m4a", "content_type": "audio/mp4", "size": 1})  # 1 picked
    call(env, "ravi", "outgoing", "+919000022222", ist(10, 10, 30))                          # 2 not answered
    call(env, "ravi", "missed", "+919000033333", ist(10, 11))                                # 3 missed ...
    call(env, "asha", "outgoing", "+919000033333", ist(10, 12), 30)                          # 4 ... returned
    call(env, "ravi", "missed", "+919000044444", ist(9, 18))                                 # 5 missed, open
    call(env, "ravi", "rejected", "+919000055555", ist(10, 12, 30))                          # 6 declined
    call(env, "asha", "incoming", "+919000066666", ist(10, 13), 60)                          # 7 picked
    call(env, "asha", "missed", "+919000077777", ist(8, 9))                                  # 8 missed ...
    call(env, "ravi", "outgoing", "+919000077777", ist(9, 9, 30), 45)                        # 9 ... returned next day
    call(env, "asha", "outgoing", "+919000011111", ist(30, 16, month=11), 20)                # 10 the week before


def ways(figures: dict) -> dict:
    """Each way's calls, picked, talked later and not picked."""
    return {
        way: tuple(figures[key] for key in (way, f"{way}_picked", f"{way}_talked_later", f"{way}_not_picked"))
        for way in ("outgoing", "incoming")
    }


def analytics(env, **params):
    response = as_user(env, "admin").get("/api/calls/analytics", params=params)
    assert response.status_code == 200, response.text
    return response.json()


# --------------------------------------------------------------------------- #
#  Who may see it
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("who", ["ravi", "kumar"])
def test_only_a_super_admin_reads_call_tracking(env, who):
    client = as_user(env, who)
    assert client.get("/api/calls/analytics").status_code == 403
    assert client.get("/api/calls/log").status_code == 403
    assert client.get("/api/calls/log/people").status_code == 403
    assert client.get("/api/calls/log.csv").status_code == 403


def test_the_page_cannot_be_granted_to_anyone_but_an_admin():
    assert "call-tracking" in pages_for("admin")
    assert "call-tracking" not in pages_for("manager")
    assert "call-tracking" not in pages_for("manager", ["call-tracking"])
    assert "call-tracking" not in pages_for("staff", ["call-tracking"])


# --------------------------------------------------------------------------- #
#  The figures
# --------------------------------------------------------------------------- #
def test_the_week_in_figures(env):
    seed(env)
    body = analytics(env)
    assert body["range"] == {
        "from": "2026-12-04", "to": "2026-12-10", "days": 7, "granularity": "day",
        "previous_from": "2026-11-27", "previous_to": "2026-12-03",
    }
    totals = body["totals"]
    assert totals["calls"] == 9
    assert totals["picked"] == 4
    # Two missed calls were talked to later (one by a colleague, one the next day), one is still missed.
    assert (totals["talked_later"], totals["not_picked"]) == (2, 3)
    assert (totals["not_answered"], totals["missed"], totals["declined"]) == (1, 1, 1)
    assert ways(totals) == {"outgoing": (4, 3, 0, 1), "incoming": (5, 1, 2, 2)}
    assert totals["pickup_rate"] == round(4 / 9, 4)
    assert totals["talk_sec"] == 95 + 30 + 60 + 45
    assert totals["avg_talk_sec"] == 58
    assert totals["recordings"] == 1
    assert totals["avg_return_min"] == round((60 + 24 * 60 + 30) / 2)
    assert body["previous"]["calls"] == 1


def test_a_missed_call_is_missed_even_when_the_phone_says_how_long_it_rang(env):
    """Some phones upload a missed call's ring time as its duration; nobody picked it up."""
    ravi = env["people"]["ravi"]
    signed_in = env["client"].post("/api/mobile/login", json={
        "email": ravi.email, "password": "pw", "device_id": "redmi-1", "device_name": "Redmi", "app_version": "0.3.0",
    })
    assert signed_in.status_code == 200, signed_in.text
    for call_id, direction, duration in [("rang-out", "missed", 14), ("turned-down", "rejected", 6)]:
        sent = env["client"].post(
            "/api/mobile/calls",
            data={"metadata": json.dumps({
                "client_call_id": call_id, "direction": direction, "phone_number": "+919000088888",
                "started_at": ist(10, 14).isoformat(), "duration_sec": duration,
            })},
            headers={"X-Api-Key": signed_in.json()["token"]},
        )
        assert sent.status_code == 201, sent.text

    totals = analytics(env)["totals"]
    assert (totals["calls"], totals["picked"], totals["missed"], totals["declined"]) == (2, 0, 1, 1)
    assert (totals["talk_sec"], totals["longest_sec"], totals["pickup_rate"]) == (0, 0, 0.0)
    assert log(env, status="picked")["total"] == 0
    assert {(row["status"], row["duration_sec"]) for row in log(env)["items"]} == {("missed", 0), ("declined", 0)}
    # Ringing is not an answer: nobody has talked to them.
    assert totals["talked_later"] == 0


def test_every_person_who_can_carry_a_phone_is_listed_quiet_ones_included(env):
    seed(env)
    staff = {row["name"]: row for row in analytics(env)["staff"]}
    assert set(staff) == {"Ravi", "Asha", "Kumar"}
    assert staff["Kumar"]["calls"] == 0 and staff["Kumar"]["pickup_rate"] is None
    ravi = staff["Ravi"]
    assert (ravi["calls"], ravi["picked"], ravi["not_picked"]) == (6, 2, 3)
    assert (ravi["missed"], ravi["talked_later"]) == (1, 1)  # Asha talked to his 11 am miss
    assert (staff["Asha"]["missed"], staff["Asha"]["talked_later"]) == (0, 1)
    assert ravi["device_status"] == "unlinked"
    assert len(ravi["trend"]) == 7 and sum(ravi["trend"]) == 6


def test_a_missed_call_talked_to_after_the_range_is_no_longer_missed(env):
    seed(env)
    body = analytics(env, date_from="2026-12-08", date_to="2026-12-08")
    totals = body["totals"]
    assert totals["calls"] == 1
    assert (totals["talked_later"], totals["missed"], totals["not_picked"]) == (1, 0, 0)
    nine = next(slot for slot in body["series"] if slot["key"] == "2026-12-08T09")
    assert (nine["calls"], nine["picked"], nine["talked_later"], nine["not_picked"]) == (1, 0, 1, 0)
    assert body["waiting"] == []


def test_a_missed_call_stays_missed_until_somebody_talks_to_them(env):
    """An unanswered call back is not a conversation; the same person ringing again and being answered is."""
    call(env, "ravi", "outgoing", "+919000088888", ist(10, 8), 40)   # talked before the miss: settles nothing
    call(env, "ravi", "missed", "+919000088888", ist(10, 9))
    call(env, "ravi", "outgoing", "+919000088888", ist(10, 9, 30))   # rang back, no answer
    totals = analytics(env)["totals"]
    assert (totals["missed"], totals["talked_later"], totals["not_answered"]) == (1, 0, 1)
    assert [row["phone_number"] for row in analytics(env)["waiting"]] == ["+919000088888"]

    call(env, "asha", "incoming", "+919000088888", ist(10, 11), 75)  # they rang again and Asha picked up
    body = analytics(env)
    # The call back nobody answered is settled by the same conversation as the missed call.
    assert (body["totals"]["missed"], body["totals"]["talked_later"], body["totals"]["not_answered"]) == (0, 2, 0)
    assert body["totals"]["avg_return_min"] == 105
    assert body["waiting"] == []
    assert (body["totals"]["picked"], body["totals"]["not_picked"], body["totals"]["calls"]) == (2, 0, 4)


def test_an_unanswered_call_leaves_not_picked_once_they_are_talked_to(env):
    """Outgoing and declined calls follow the rule missed ones do, in the cards and in the log."""
    call(env, "ravi", "outgoing", "+919000088888", ist(10, 9))      # dialled, no answer
    call(env, "ravi", "rejected", "+919000099999", ist(10, 9, 5))   # rang, declined
    call(env, "ravi", "outgoing", "+919000012345", ist(10, 9, 10))  # dialled, no answer, never talked to
    before = analytics(env)["totals"]
    assert ways(before) == {"outgoing": (2, 0, 0, 2), "incoming": (1, 0, 0, 1)}
    assert (before["not_answered"], before["declined"], before["not_picked"]) == (2, 1, 3)

    call(env, "asha", "outgoing", "+919000088888", ist(10, 10), 40)  # a colleague gets through
    call(env, "ravi", "outgoing", "+919000099999", ist(10, 11), 40)
    after = analytics(env)["totals"]
    assert ways(after) == {"outgoing": (4, 2, 1, 1), "incoming": (1, 0, 1, 0)}
    assert (after["not_answered"], after["declined"], after["talked_later"], after["not_picked"]) == (1, 0, 2, 1)
    for status in ("picked", "talked_later", "not_picked", "not_answered", "missed", "declined"):
        assert log(env, status=status)["total"] == after[status], status
    assert log(env, status="talked_later", direction="outgoing")["total"] == 1


def test_a_missed_call_from_a_hidden_number_stays_missed(env):
    call(env, "ravi", "missed", "", ist(10, 9))
    call(env, "ravi", "incoming", "", ist(10, 10), 30)
    totals = analytics(env)["totals"]
    assert (totals["missed"], totals["talked_later"]) == (1, 0)


def test_one_day_is_charted_by_the_hour(env):
    seed(env)
    body = analytics(env, date_from="2026-12-10", date_to="2026-12-10")
    assert body["range"]["granularity"] == "hour"
    assert len(body["series"]) == 24
    ten = next(slot for slot in body["series"] if slot["key"] == "2026-12-10T10")
    assert (ten["label"], ten["calls"], ten["picked"], ten["not_picked"]) == ("10 am", 2, 1, 1)


def test_the_week_by_day_the_heatmap_and_the_outcomes(env):
    seed(env)
    body = analytics(env)
    by_day = {slot["key"]: slot for slot in body["series"]}
    assert [slot["key"] for slot in body["series"]][0] == "2026-12-04"
    assert by_day["2026-12-10"]["calls"] == 6
    assert by_day["2026-12-05"]["calls"] == 0
    thursday_ten = next(cell for cell in body["heatmap"] if cell["weekday"] == 3 and cell["hour"] == 10)
    assert (thursday_ten["calls"], thursday_ten["picked"]) == (2, 1)
    outcomes = {row["key"]: row["count"] for row in body["outcomes"]}
    assert outcomes == {"interested": 1, "none": 3}


def test_one_person_scopes_everything(env):
    seed(env)
    body = analytics(env, user_id=env["people"]["asha"].id)
    assert body["totals"]["calls"] == 3
    assert [row["name"] for row in body["staff"]] == ["Asha"]


def test_the_waiting_list_names_the_candidate_and_the_person_who_missed_it(env):
    seed(env)
    waiting = analytics(env)["waiting"]
    assert [row["phone_number"] for row in waiting] == ["+919000044444"]
    assert waiting[0]["user_name"] == "Ravi"


def test_a_range_backwards_or_over_a_year_is_refused(env):
    client = as_user(env, "admin")
    assert client.get("/api/calls/analytics", params={"date_from": "2026-12-10", "date_to": "2026-12-01"}).status_code == 422
    assert client.get("/api/calls/analytics", params={"date_from": "2025-01-01", "date_to": "2026-12-10"}).status_code == 422


# --------------------------------------------------------------------------- #
#  The call log
# --------------------------------------------------------------------------- #
def log(env, **params):
    response = as_user(env, "admin").get("/api/calls/log", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_the_log_is_newest_first_and_paged(env):
    seed(env)
    body = log(env, limit=2)
    assert body["total"] == 9
    assert [row["started_at"] for row in body["items"]] == ["2026-12-10T07:30:00Z", "2026-12-10T07:00:00Z"]


def test_the_log_filters_by_status_and_direction(env):
    seed(env)
    assert log(env, status="picked")["total"] == 4
    assert log(env, status="not_picked")["total"] == 3
    assert log(env, status="missed")["total"] == 1
    assert log(env, status="talked_later")["total"] == 2
    assert log(env, status="declined")["total"] == 1
    assert log(env, status="not_answered")["total"] == 1
    assert log(env, direction="incoming")["total"] == 5
    assert log(env, outcome="interested")["total"] == 1


def test_the_log_says_when_a_missed_call_was_talked_to(env):
    seed(env)
    asha = env["people"]["asha"].id
    row = log(env, status="talked_later", user_id=asha)["items"][0]
    assert (row["status"], row["phone_number"]) == ("talked_later", "+919000077777")
    assert row["talked_later_at"] == "2026-12-09T04:00:00Z"
    still_missed = log(env, status="missed")["items"][0]
    assert (still_missed["status"], still_missed["talked_later_at"]) == ("missed", None)


def test_the_log_finds_a_call_by_number_or_by_candidate_name(env):
    seed(env)
    by_number = log(env, q="90000 33333")
    assert by_number["total"] == 2
    by_name = log(env, q="arjun")
    assert by_name["total"] == 1
    row = by_name["items"][0]
    assert row["candidate"] == {"id": "c1", "name": "Arjun Kumar", "code": "CAN-ARJUN"}
    assert (row["status"], row["outcome_label"], row["has_recording"]) == ("picked", "Interested", True)


def people(env, **params):
    response = as_user(env, "admin").get("/api/calls/log/people", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_calls_with_one_person_are_one_row_whoever_on_the_team_made_them(env):
    seed(env)
    call(env, "asha", "outgoing", "09000011111", ist(10, 14))                   # the same person, not answered
    call(env, "ravi", "outgoing", "+919000011111", ist(7, 9), 5, notes="Old")   # and days before

    body = people(env)
    assert (body["total"], body["calls"]) == (7, 11)
    assert [row["calls"][0]["phone_number"][-5:] for row in body["items"]] == [
        "11111", "66666", "55555", "33333", "22222", "44444", "77777",
    ]
    arjun = body["items"][0]
    assert (arjun["count"], arjun["outgoing"], arjun["incoming"], arjun["talk_sec"]) == (3, 3, 0, 100)
    assert arjun["statuses"] == {"picked": 2, "not_answered": 1}
    assert [person["name"] for person in arjun["staff"]] == ["Asha", "Ravi"]
    assert (arjun["outcome_label"], arjun["notes"], arjun["recordings"]) == ("Interested", "Wants Saudi", 1)
    assert [row["duration_sec"] for row in arjun["calls"]] == [0, 95, 5]
    assert arjun["calls"][0]["candidate"]["name"] == "Arjun Kumar"

    called_back = body["items"][3]
    assert called_back["statuses"] == {"picked": 1, "talked_later": 1}
    assert (called_back["outgoing"], called_back["incoming"]) == (1, 1)


def test_the_people_are_paged_and_their_calls_never_split_over_two_pages(env):
    seed(env)
    call(env, "ravi", "outgoing", "+919000011111", ist(5, 9), 5)  # the oldest call, the latest person but two

    everyone = people(env)
    pages = [people(env, limit=2, skip=skip) for skip in (0, 2, 4, 6)]
    assert [row["key"] for page in pages for row in page["items"]] == [row["key"] for row in everyone["items"]]
    assert sum(row["count"] for page in pages for row in page["items"]) == everyone["calls"] == 10
    assert people(env, limit=2, skip=50)["items"] == []


def test_the_grouped_log_filters_calls_before_it_groups_them(env):
    seed(env)
    assert [row["key"] for row in people(env, status="missed")["items"]] == ["9000044444"]
    later = people(env, status="talked_later")["items"]
    assert [(row["key"], row["count"]) for row in later] == [("9000033333", 1), ("9000077777", 1)]
    assert people(env, q="Arjun")["total"] == 1
    assert people(env, q="nobody at all") == {"total": 0, "calls": 0, "items": []}


def test_hidden_numbers_are_never_taken_for_one_person(env):
    call(env, "ravi", "missed", "", ist(10, 9))
    call(env, "ravi", "missed", "", ist(10, 10))
    body = people(env)
    assert body["total"] == 2
    assert [row["count"] for row in body["items"]] == [1, 1]


def test_a_person_called_very_often_is_counted_whole_and_listed_in_part(env, monkeypatch):
    monkeypatch.setattr("app.call_analytics.PERSON_CALLS", 2)
    for hour in (9, 10, 11):
        call(env, "ravi", "outgoing", "+919000011111", ist(10, hour), 10)
    row = people(env)["items"][0]
    assert (row["count"], row["talk_sec"], len(row["calls"])) == (3, 30, 2)


def test_the_log_downloads_as_a_spreadsheet(env):
    seed(env)
    response = as_user(env, "admin").get("/api/calls/log.csv", params={"status": "picked"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    rows = list(csv.reader(io.StringIO(response.text.lstrip("﻿"))))
    assert rows[0][:3] == ["Date", "Time", "Staff"]
    assert len(rows) == 5
    arjun = next(row for row in rows if row[5] == "Arjun Kumar")
    assert arjun[7:10] == ["Picked", "1:35", "Interested"]


# --------------------------------------------------------------------------- #
#  A candidate's own calls, on their profile
# --------------------------------------------------------------------------- #
def test_a_candidate_lists_the_calls_each_reader_may_see(env):
    seed(env)
    assert len(as_user(env, "admin").get("/candidates/c1/calls").json()["calls"]) == 2
    mine = as_user(env, "ravi").get("/candidates/c1/calls").json()["calls"]
    assert [row["user_name"] for row in mine] == ["Ravi"]
    assert mine[0]["status"] == "picked" and mine[0]["outcome_label"] == "Interested"
    assert [row["user_name"] for row in as_user(env, "asha").get("/candidates/c1/calls").json()["calls"]] == ["Asha"]


def test_a_candidates_missed_call_changes_once_they_are_talked_to(env):
    seed(env)
    call(env, "ravi", "missed", "+919000011111", ist(9, 10))
    rows = as_user(env, "ravi").get("/candidates/c1/calls").json()["calls"]
    assert [(row["status"], row["status_label"]) for row in rows] == [
        ("picked", "Picked"), ("talked_later", "Called back later"),
    ]
