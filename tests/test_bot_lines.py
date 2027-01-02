"""What each WhatsApp number does for the bot (`app/inbox/lines.py`)."""
from __future__ import annotations

import pytest

from app.config import settings
from app.inbox import graph, lines, store
from tests.test_inbox import NUMBER, as_user, connect, env  # noqa: F401 - `env` is the fixture

KEY = "the-key-the-bot-and-the-crm-share"
ALERT = {"name": "staff_alert", "language": "en", "status": "APPROVED"}


@pytest.fixture
def setup(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "whatsapp_service_key", KEY)
    connect(env)
    return env


def ask(env, **says) -> dict:
    """The bot asking, saying what its own settings are."""
    params = {"candidates": "11111", "attendance": "11111", "agents": "22222", "alerts": "11111",
              "agent_templates": "job_order:en", "alert_templates": "staff_alert:en", **says}
    answer = env["client"].get("/whatsapp/bot-lines", params=params, headers={"x-service-key": KEY})
    assert answer.status_code == 200, answer.text
    return answer.json()


def put(env, **choices):
    return as_user(env, "admin").put("/api/inbox/lines", json=choices)


def get(env) -> dict:
    return as_user(env, "admin").get("/api/inbox/lines").json()


def test_until_something_is_chosen_the_bot_is_told_nothing(setup):
    assert ask(setup) == {"candidates": {}, "attendance": None, "agents": None, "alerts": None, "tokens": {}}


def test_the_page_shows_what_the_bot_does_on_its_own(setup):
    assert get(setup)["bot_follows"] is False
    ask(setup, attendance=NUMBER)
    shown = get(setup)
    assert shown["bot_follows"] is True
    assert shown["jobs"]["attendance"] == {"chosen": None, "bot": NUMBER}
    assert shown["numbers"] == [
        {"id": NUMBER, "candidates": True, "candidates_chosen": False, "redirects": False}]


def test_a_number_that_only_points_elsewhere_is_shown_as_that(setup):
    ask(setup, redirect="9000000001")
    [row] = get(setup)["numbers"]
    assert row["redirects"] is True and row["candidates"] is False
    assert put(setup, candidates={NUMBER: True}).status_code == 200
    [row] = get(setup)["numbers"]
    assert row["redirects"] is False and row["candidates"] is True


def test_a_choice_reaches_the_bot_with_that_numbers_access(setup):
    assert put(setup, candidates={NUMBER: True}).status_code == 200
    told = ask(setup)
    assert told["candidates"] == {NUMBER: True}
    assert list(told["tokens"]) == [NUMBER]
    assert put(setup, candidates={NUMBER: False}).status_code == 200
    told = ask(setup)
    assert told["candidates"] == {NUMBER: False} and told["tokens"] == {}


def test_saving_one_choice_leaves_the_rest_alone(setup):
    put(setup, jobs={"attendance": NUMBER})
    put(setup, candidates={NUMBER: False})
    assert ask(setup)["attendance"] == NUMBER
    put(setup, jobs={"attendance": None})
    assert ask(setup)["attendance"] is None


def test_alerts_move_only_to_a_number_with_the_approved_messages(setup):
    ask(setup)
    setup["meta"].templates = [{**ALERT, "status": "PENDING"}]
    answer = put(setup, jobs={"alerts": NUMBER})
    assert answer.status_code == 409 and "staff_alert" in answer.json()["detail"]
    assert ask(setup)["alerts"] is None

    setup["meta"].templates = None  # Meta will not say
    assert put(setup, jobs={"alerts": NUMBER}).status_code == 409

    setup["meta"].templates = [ALERT]
    assert put(setup, jobs={"alerts": NUMBER}).status_code == 200
    assert ask(setup)["alerts"] == NUMBER


def test_the_number_the_bot_already_uses_needs_no_check(setup):
    ask(setup, alerts=NUMBER)
    assert put(setup, jobs={"alerts": NUMBER}).status_code == 200


def point_here(env) -> None:
    store.numbers().update_one({"_id": NUMBER}, {"$set": {"webhook_override": True}})


def test_a_phone_given_attendance_reaches_the_bot_without_it_answering_candidates(setup):
    point_here(setup)
    assert get(setup)["numbers"][0]["candidates"] is False
    assert put(setup, jobs={"attendance": NUMBER}).status_code == 200
    assert setup["meta"].overrides()[-1] == ""
    assert store.numbers().find_one({"_id": NUMBER})["webhook_override"] is False
    assert ask(setup)["candidates"] == {NUMBER: False}


def test_a_hand_over_meta_refused_is_tried_again(setup, monkeypatch):
    point_here(setup)
    monkeypatch.setattr(graph, "clear_number_webhook",
                        lambda *_a: (_ for _ in ()).throw(graph.GraphError("busy", code=2, status=500)))
    assert put(setup, candidates={NUMBER: True}).status_code == 200
    calls = []
    monkeypatch.setattr(graph, "clear_number_webhook", lambda *a: calls.append(a))
    ask(setup)
    assert calls == []  # not straight away
    store.numbers().update_one({"_id": NUMBER}, {"$set": {"webhook_tried_at": store.now() - 2 * lines.RETRY}})
    ask(setup)
    assert len(calls) == 1


def test_a_removed_number_gives_up_its_jobs_and_the_bot_stays_quiet_on_it(setup):
    put(setup, candidates={NUMBER: True}, jobs={"attendance": NUMBER})
    assert as_user(setup, "admin").delete(f"/api/inbox/numbers/{NUMBER}").status_code == 200
    told = ask(setup)
    assert told["attendance"] is None and told["candidates"] == {NUMBER: False} and told["tokens"] == {}


def test_removing_a_number_nobody_chose_for_changes_nothing_for_the_bot(setup):
    as_user(setup, "admin").delete(f"/api/inbox/numbers/{NUMBER}")
    assert ask(setup)["candidates"] == {}


def test_a_number_that_cannot_be_used_is_refused(setup):
    assert put(setup, candidates={"99999": True}).status_code == 409
    assert put(setup, jobs={"cooking": NUMBER}).status_code == 409
    store.numbers().update_one({"_id": NUMBER}, {"$set": {"status": store.STATUS_DISCONNECTED}})
    assert put(setup, jobs={"attendance": NUMBER}).status_code == 409


def test_only_administrators_and_only_the_bot(setup):
    assert as_user(setup, "ravi").get("/api/inbox/lines").status_code == 403
    assert as_user(setup, "ravi").put("/api/inbox/lines", json={}).status_code == 403
    assert setup["client"].get("/whatsapp/bot-lines").status_code in (401, 403)
