"""The reusable demo sign-in (`app.mobile_demo`): always works while switched on, and never touches real data."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import mongomock
import pytest
from fastapi.testclient import TestClient

from app.api.routes import app  # before the mobile modules: they import from routes
from app.config import settings
from app.core import security
from app.db.users import UserRepository

CODE = "demo-code-for-the-tests-0123456789"
REAL = {"mobile_devices", "mobile_calls", "mobile_pairings", "candidates"}


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(security, "_ITERATIONS", 1_000)
    monkeypatch.setattr(settings, "mobile_demo_code", CODE)
    client = mongomock.MongoClient(tz_aware=True)
    db = client["mobile"]
    repo = UserRepository(collection=client["users"]["users"])
    db["candidates"].insert_one({"_id": "real-1", "profile": {"full_name": "A Real Person", "phone": "+919840011111"},
                                 "phone_key": "9840011111", "updated_at": datetime.now(timezone.utc)})
    with patch("app.mobile_calls.users", repo), patch("app.mobile_calls.get_db", return_value=db), \
         patch("app.mobile_desk._candidates", return_value=db["candidates"]):
        yield {"client": TestClient(app), "db": db, "repo": repo}


def scan(env, device="phone-1", code=CODE):
    return env["client"].post("/api/mobile/pairing/claim", json={"code": "placedesk-pair:" + code, "device_id": device})


def key(env, device="phone-1"):
    response = scan(env, device)
    assert response.status_code == 200, response.text
    return {"X-Api-Key": response.json()["token"]}


def real_data(env):
    return {name: list(env["db"][name].find()) for name in REAL}


def test_the_same_qr_works_again_and_again(env):
    first, second = key(env, "phone-1"), key(env, "phone-2")
    for headers in (first, second):
        user = env["client"].get("/api/mobile/me", headers=headers).json()["user"]
        assert user["demo"] is True and user["role"] == "staff" and not user["phone"]


@pytest.mark.parametrize("code", ["", "short"])
def test_off_without_a_long_enough_code(env, monkeypatch, code):
    monkeypatch.setattr(settings, "mobile_demo_code", code)
    assert scan(env, code=code or "x").status_code == 410


def test_switching_it_off_signs_demo_phones_out(env, monkeypatch):
    headers = key(env)
    monkeypatch.setattr(settings, "mobile_demo_code", "")
    assert scan(env).status_code == 410
    assert env["client"].get("/api/mobile/candidates", headers=headers).status_code == 401


def test_it_shows_only_made_up_people_and_leaves_real_data_alone(env):
    before, headers, http = real_data(env), key(env), env["client"]
    page = http.get("/api/mobile/candidates?after=", headers=headers).json()
    assert page["next"] is None and len(page["items"]) == 6
    assert all(row["name"].startswith("Demo ") and row["phone"].startswith("+9190000") for row in page["items"])
    tasks = http.get("/api/mobile/tasks", headers=headers).json()["items"]
    assert [task["candidate_id"] for task in tasks] == ["demo-4", "demo-5"]

    now = datetime.now(timezone.utc)
    call = {"client_call_id": "c-1", "direction": "outgoing", "phone_number": "+919840011111",
            "started_at": now.isoformat(), "ended_at": now.isoformat(), "duration_sec": 5}
    assert http.post("/api/mobile/calls", headers=headers, data={"metadata": json.dumps(call)}).status_code == 201
    real = {"phone_number": "+919840011111", "outcome": "interested"}
    assert http.post("/api/mobile/outcomes", headers=headers, json=real).json() == {"candidate": None, "task": None}
    named = {"candidate_id": "real-1", "outcome": "interested"}
    assert http.post("/api/mobile/outcomes", headers=headers, json=named).status_code == 404
    assert real_data(env) == before
    assert env["repo"].count() == 0


def test_an_answer_stays_on_that_phone(env):
    mine, other, http = key(env, "phone-1"), key(env, "phone-2"), env["client"]
    when = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    reply = http.post("/api/mobile/outcomes", headers=mine,
                      json={"candidate_id": "demo-1", "outcome": "callback", "callback_at": when}).json()
    assert reply["candidate"]["evaluation_status"] == "callback" and reply["task"]["candidate_id"] == "demo-1"

    def tasks(headers):
        return {task["candidate_id"] for task in http.get("/api/mobile/tasks", headers=headers).json()["items"]}

    assert tasks(mine) == {"demo-1", "demo-4", "demo-5"}
    assert tasks(other) == {"demo-4", "demo-5"}


def test_other_endpoints_refuse_a_demo_phone(env):
    headers, http = key(env), env["client"]
    assert http.get("/api/mobile/team", headers=headers).status_code == 401
    assert http.get("/api/mobile/config", headers=headers).status_code == 401
    assert http.patch("/api/mobile/calls/c-1", headers=headers, json={"notes": "x"}).status_code == 401


def test_signing_out_ends_the_session(env):
    headers = key(env)
    assert env["client"].post("/api/mobile/logout", headers=headers).status_code == 200
    assert env["client"].get("/api/mobile/me", headers=headers).status_code == 401
    assert env["db"]["mobile_demo_devices"].count_documents({}) == 0
