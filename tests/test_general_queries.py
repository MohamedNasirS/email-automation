"""General Queries: website questions, each with one owner."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest
# At module scope: importing the routes opens a Mongo client, which conftest
# refuses once its fixture is active.
from app.api import routes  # noqa: F401
from app.assignment.turns import take_turn
from app.db.general_queries import list_queries, record_query
from app.db.users import pages_for
from tests.website_world import SINGAPORE_DESK_EMAIL, World


@pytest.fixture
def world(monkeypatch):
    world = World(monkeypatch)
    world.account("anitha")
    world.account("divya", email=SINGAPORE_DESK_EMAIL)
    world.account("kumar")
    world.account("boss", role="admin")
    world.account("mani", role="manager")
    return world


def ask(world, key="app-1", **changes):
    fields = {
        "idempotency_key": f"website/{key}", "type": "visa", "name": "Priya S", "email": "priya@example.com",
        "phone": "+91 98765 43210", "city": "Chennai", "message": "How long does a Dubai visa take?", **changes,
    }
    return record_query(fields, database=world.database, users=world.users)


def owners(world):
    return [doc["assigned_staff_id"] for doc in world.database["general_queries"].find().sort("_id", 1)]


# ---- storing and assigning ------------------------------------------------ #
def test_a_query_is_stored_with_an_owner_who_is_told(world):
    query, created = ask(world)
    assert created and re.fullmatch(r"QRY-[0-9A-F]{8}", query["id"])
    stored = world.database["general_queries"].find_one({"id": query["id"]})
    assert (stored["status"], stored["type"], stored["source"]) == ("new", "visa", "website")
    assert (stored["name"], stored["message"]) == ("Priya S", "How long does a Dubai visa take?")
    assert (stored["assigned_staff_id"], stored["assigned_staff_name"]) == ("anitha", "Anitha")
    assert stored["assigned_at"] and stored["received_at"]
    assert world.alerts("anitha") == [("general_query_assigned", "New Visa query from Priya S.")]
    assert world.alerts("boss") == []


def test_queries_go_round_the_staff_of_both_desks(world):
    for n in range(4):
        ask(world, f"app-{n}")
    assert owners(world) == ["anitha", "divya", "kumar", "anitha"]


def test_deleting_a_query_does_not_change_whose_turn_it_is(world):
    first, _ = ask(world, "app-1")
    world.database["general_queries"].delete_one({"id": first["id"]})
    assert ask(world, "app-2")[0]["assigned_staff_id"] == "divya"


def test_queries_and_candidates_keep_separate_turns(world):
    ask(world)
    staff = world.users.list_assignable_staff()
    assert take_turn("something_else", staff, world.database).id == "anitha"


def test_accounts_that_cannot_work_are_skipped(world):
    world.database["users"].update_one({"_id": "anitha"}, {"$set": {"active": False}})
    world.database["users"].update_one({"_id": "divya"}, {"$set": {"crm_access": False}})
    ask(world, "app-1"), ask(world, "app-2")
    assert owners(world) == ["kumar", "kumar"]


def test_with_no_staff_the_query_waits_and_admins_are_told(world):
    world.database["users"].update_many({"role": "staff"}, {"$set": {"active": False}})
    query, created = ask(world)
    assert created and query["assigned_staff_id"] is None
    assert world.alerts("boss") == [
        ("general_query_assigned", "New Visa query from Priya S. No staff account could take it, so it has no owner.")]


# ---- sent long before they arrive ------------------------------------------ #
def test_an_older_query_keeps_the_day_it_was_sent(world):
    sent = datetime(2026, 3, 18, 20, 0, tzinfo=timezone.utc)
    query, _ = ask(world, submitted_at=sent)
    stored = world.database["general_queries"].find_one({"id": query["id"]})
    assert stored["received_at"] == sent
    assert stored["assigned_staff_id"] == "anitha" and stored["assigned_at"] > sent
    # The day in India, where it was already the 19th.
    assert world.alerts("anitha") == [("general_query_assigned", "Visa query from Priya S, sent on 19 Mar 2026.")]


def test_an_older_query_goes_below_the_newer_ones(world):
    ask(world, "app-new", name="New")
    ask(world, "app-old", name="Old", submitted_at=datetime(2026, 3, 18, tzinfo=timezone.utc))
    assert [query["name"] for query in list_queries()] == ["New", "Old"]


@pytest.mark.parametrize("late", [timedelta(minutes=2), timedelta(hours=20)])
def test_one_that_was_only_delayed_is_still_called_new(world, late):
    sent = datetime.now(timezone.utc) - late
    query, _ = ask(world, submitted_at=sent)
    assert query["received_at"] == sent
    assert world.alerts("anitha") == [("general_query_assigned", "New Visa query from Priya S.")]


def test_a_visitors_clock_cannot_put_a_query_in_the_future(world):
    before = datetime.now(timezone.utc)
    query, _ = ask(world, submitted_at=before + timedelta(days=400))
    assert before <= query["received_at"] <= datetime.now(timezone.utc)


def test_one_already_answered_is_filed_closed_with_an_owner_and_no_alert(world):
    query, _ = ask(world, answered=True, submitted_at=datetime(2026, 3, 18, tzinfo=timezone.utc))
    assert (query["status"], query["assigned_staff_id"]) == ("closed", "anitha")
    assert world.alerts("anitha") == []
    assert [event["type"] for event in world.events] == ["general_queries_changed"]


def test_a_repeat_returns_the_same_query_and_alerts_nobody_again(world):
    first, _ = ask(world)
    again, created = ask(world)
    assert not created and again["id"] == first["id"]
    assert world.database["general_queries"].count_documents({}) == 1
    assert len(world.alerts("anitha")) == 1
    assert ask(world, "app-2")[0]["assigned_staff_id"] == "divya"


def test_a_query_with_no_name_or_email_still_reads_well(world):
    query, _ = ask(world, type="job_seeker", name=None, email=None, message="வேலை வேண்டும்", looking_for="Electrician")
    assert world.alerts("anitha") == [("general_query_assigned", "New Job seeker query from a visitor.")]
    assert (query["name"], query["email"], query["message"], query["looking_for"]) == (
        "", "", "வேலை வேண்டும்", "Electrician")


def test_a_failing_alert_does_not_lose_the_query(world, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("no bell")
    monkeypatch.setattr("app.db.notifications.NotificationRepository.record", broken)
    monkeypatch.setattr("app.api.websocket.publish_event", broken)
    assert ask(world)[1]


def test_open_screens_hear_about_it_without_its_contents(world):
    query, _ = ask(world)
    [event] = [e for e in world.events if e["type"] == "general_queries_changed"]
    assert event["id"] == query["id"]
    assert set(event["target_user_ids"]) == {"anitha", "mani"} and event["target_role"] == "admin"
    assert "Priya" not in str(event) and "Dubai" not in str(event)


# ---- who may see and do what ---------------------------------------------- #
@pytest.mark.parametrize("role", ["admin", "manager", "finance_manager", "staff"])
def test_every_role_has_the_page(role):
    assert "general-queries" in pages_for(role)


@pytest.fixture
def three(world):
    """One query each for anitha, divya and kumar."""
    return [ask(world, "app-1")[0], ask(world, "app-2", type="general")[0], ask(world, "app-3")[0]]


def test_staff_see_only_their_own(world, three):
    body = world.client("anitha").get("/general-queries").json()
    assert [item["id"] for item in body["items"]] == [three[0]["id"]]
    assert body["scope"] == "mine"
    assert body["counts"] == {"new": 1, "in_progress": 0, "closed": 0}
    assert body["statuses"] == ["new", "in_progress", "closed"]
    assert body["types"] == ["general", "employer_partnerships", "job_seeker", "visa"]
    # Asking for somebody else's gets their own, not the other person's.
    asked = world.client("anitha").get("/general-queries?staff_id=divya").json()
    assert [item["id"] for item in asked["items"]] == [three[0]["id"]]


def test_somebody_elses_query_does_not_exist(world, three):
    client, other = world.client("anitha"), three[1]["id"]
    assert client.get(f"/general-queries/{other}").status_code == 404
    assert client.patch(f"/general-queries/{other}", json={"status": "closed"}).status_code == 404
    assert client.post(f"/general-queries/{other}/remarks", json={"text": "hello"}).status_code == 404
    stored = world.database["general_queries"].find_one({"id": other})
    assert (stored["status"], stored["remarks"]) == ("new", [])


def test_staff_cannot_reassign_or_delete(world, three):
    client, own = world.client("anitha"), three[0]["id"]
    assert client.post(f"/general-queries/{own}/assign", json={"staff_id": "kumar"}).status_code == 403
    assert client.get("/general-queries/assignees").status_code == 403
    assert client.delete(f"/general-queries/{own}").status_code == 403
    assert world.database["general_queries"].count_documents({}) == 3


def test_the_owner_moves_it_along_and_adds_remarks(world, three):
    client, own = world.client("anitha"), three[0]["id"]
    assert client.patch(f"/general-queries/{own}", json={"status": "in_progress"}).json()["status"] == "in_progress"
    assert client.post(f"/general-queries/{own}/remarks", json={"text": "  Called, no answer "}).status_code == 201
    [remark] = client.get(f"/general-queries/{own}").json()["remarks"]
    assert (remark["text"], remark["author_name"], remark["author_id"]) == ("Called, no answer", "Anitha", "anitha")
    assert remark["created_at"]
    assert client.get("/general-queries").json()["counts"] == {"new": 0, "in_progress": 1, "closed": 0}


def test_bad_changes_are_refused(world, three):
    client, own = world.client("anitha"), three[0]["id"]
    assert client.patch(f"/general-queries/{own}", json={"status": "converted"}).status_code == 422
    assert client.post(f"/general-queries/{own}/remarks", json={"text": "   "}).status_code == 422


def test_a_manager_sees_and_filters_everything(world, three):
    client = world.client("mani")
    body = client.get("/general-queries").json()
    assert (body["scope"], len(body["items"]), body["counts"]["new"]) == ("all", 3, 3)
    assert [i["id"] for i in client.get("/general-queries?staff_id=divya").json()["items"]] == [three[1]["id"]]
    assert [i["id"] for i in client.get("/general-queries?type=general").json()["items"]] == [three[1]["id"]]
    client.patch(f"/general-queries/{three[2]['id']}", json={"status": "closed"})
    assert [i["id"] for i in client.get("/general-queries?status=closed").json()["items"]] == [three[2]["id"]]
    assert client.get("/general-queries?staff_id=unassigned").json()["items"] == []


def test_a_manager_reassigns_but_cannot_delete(world, three):
    client, moved = world.client("mani"), three[0]["id"]
    people = client.get("/general-queries/assignees").json()["items"]
    assert [p["id"] for p in people] == ["anitha", "divya", "kumar"] and people[0]["name"] == "Anitha"
    body = client.post(f"/general-queries/{moved}/assign", json={"staff_id": "kumar"}).json()
    assert (body["assigned_staff_id"], body["assigned_staff_name"]) == ("kumar", "Kumar")
    assert world.alerts("kumar")[-1] == (
        "general_query_assigned", "Visa query from Priya S was given to you by Mani.")
    assert client.delete(f"/general-queries/{moved}").status_code == 403
    # Both the old and the new owner's open screens refresh.
    assert {"anitha", "kumar"} <= set(world.events[-1]["target_user_ids"])


def test_reassigning_does_not_use_up_a_turn(world, three):
    world.client("mani").post(f"/general-queries/{three[1]['id']}/assign", json={"staff_id": "anitha"})
    assert ask(world, "app-4")[0]["assigned_staff_id"] == "anitha"


def test_a_query_is_only_given_to_somebody_who_can_work_it(world, three):
    world.account("gone", active=False)
    client = world.client("boss")
    for staff_id in ("gone", "nobody", "boss"):
        assert client.post(f"/general-queries/{three[0]['id']}/assign", json={"staff_id": staff_id}).status_code == 422
    assert client.post("/general-queries/QRY-NOPE/assign", json={"staff_id": "kumar"}).status_code == 404


def test_an_admin_deletes(world, three):
    client = world.client("boss")
    assert client.delete(f"/general-queries/{three[0]['id']}").json() == {"status": "deleted", "id": three[0]["id"]}
    assert client.delete(f"/general-queries/{three[0]['id']}").status_code == 404
    assert world.database["general_queries"].count_documents({}) == 2
