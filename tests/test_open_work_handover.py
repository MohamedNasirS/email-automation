"""When an account can no longer work, its open website work goes to the next person."""
from __future__ import annotations

import pytest
from app.api import routes  # noqa: F401  (opens a Mongo client; see test_general_queries)
from app.assignment.handover import hand_over_open_work
from app.db.b2b_enquiries import record_website_enquiry
from app.db.general_queries import record_query
from tests.website_world import World


@pytest.fixture
def world(monkeypatch):
    """anitha has two open queries, a closed one, an open request and a converted one."""
    world = World(monkeypatch)
    world.account("anitha")
    for key in ("q-1", "q-2", "q-closed"):
        record_query({"idempotency_key": key, "name": "Priya S", "type": "visa"},
                     database=world.database, users=world.users)
    for key in ("e-1", "e-converted"):
        record_website_enquiry({"idempotency_key": key, "contact_name": "Khalid"},
                               database=world.database, users=world.users)
    world.database["general_queries"].update_one({"idempotency_key": "q-closed"}, {"$set": {"status": "closed"}})
    world.database["b2b_enquiries"].update_one({"idempotency_key": "e-converted"}, {"$set": {"status": "converted"}})
    world.account("divya")
    world.account("kumar")
    world.account("boss", role="admin")
    monkeypatch.setattr("app.api.routes.repo", lambda: world.repository)
    return world


def owners(world):
    rows = [*world.database["general_queries"].find(), *world.database["b2b_enquiries"].find()]
    return {row["idempotency_key"]: row["assigned_staff_id"] for row in rows}


MOVED = {"q-1": "divya", "q-2": "kumar", "q-closed": "anitha", "e-1": "divya", "e-converted": "anitha"}
STILL = dict.fromkeys(MOVED, "anitha")


def leave(world):
    world.database["users"].update_one({"_id": "anitha"}, {"$set": {"active": False}})


def test_open_work_goes_to_the_next_in_turn_and_they_are_told(world):
    leave(world)
    assert hand_over_open_work("anitha", users=world.users, database=world.database) == {
        "queries": 2, "employer_requests": 1}
    assert owners(world) == MOVED
    assert world.alerts("divya") == [
        ("general_query_assigned", "Visa query from Priya S is now yours. Anitha can no longer take it."),
        ("employer_request_assigned", "Employer request from Khalid is now yours. Anitha can no longer take it."),
    ]
    assert len(world.alerts("kumar")) == 1


def test_a_deleted_account_is_called_the_previous_owner_by_the_name_on_the_record(world):
    world.database["users"].delete_one({"_id": "anitha"})
    hand_over_open_work("anitha", users=world.users, database=world.database)
    assert owners(world) == MOVED and "Anitha can no longer" in world.alerts("kumar")[0][1]


def test_with_nobody_left_it_has_no_owner_and_admins_are_told(world):
    world.database["users"].update_many({"role": "staff"}, {"$set": {"active": False}})
    hand_over_open_work("anitha", users=world.users, database=world.database)
    assert owners(world) == {**STILL, "q-1": None, "q-2": None, "e-1": None}
    assert len(world.alerts("boss")) == 3
    assert world.alerts("boss")[0][1] == (
        "Visa query from Priya S lost its owner: Anitha can no longer take it. "
        "No staff account could take it, so it has no owner.")


def test_it_never_goes_back_to_the_person_leaving(world):
    """Even when they are still on the roster at the moment it runs."""
    hand_over_open_work("anitha", users=world.users, database=world.database)
    assert "anitha" not in (owners(world)["q-1"], owners(world)["q-2"], owners(world)["e-1"])


def test_work_somebody_moved_a_moment_ago_is_left_alone(world, monkeypatch):
    from app.db import general_queries

    real = general_queries.assign_query

    def beaten(query_id, member, **kwargs):
        world.database["general_queries"].update_one({"id": query_id}, {"$set": {"assigned_staff_id": "kumar"}})
        return real(query_id, member, **kwargs)
    monkeypatch.setattr(general_queries, "assign_query", beaten)
    leave(world)
    assert hand_over_open_work("anitha", users=world.users, database=world.database)["queries"] == 0
    assert owners(world)["q-1"] == "kumar" and world.alerts("kumar") == []


def test_a_failure_does_not_reach_the_caller(world):
    class Broken:
        def __getitem__(self, _name):
            raise RuntimeError("database gone")
    assert hand_over_open_work("anitha", users=world.users, database=Broken()) == {
        "queries": 0, "employer_requests": 0}


# ---- the four places an account goes ------------------------------------- #
@pytest.mark.parametrize("method, path, body", [
    ("PATCH", "/staff/anitha", {"active": False}),
    ("PATCH", "/users/anitha", {"active": False}),
    ("PATCH", "/users/anitha", {"crm_access": False}),
    ("DELETE", "/staff/anitha", None),
    ("DELETE", "/staff/anitha?rebalance=false", None),
    ("DELETE", "/users/anitha", None),
])
def test_every_way_of_removing_an_account_hands_its_work_over(world, method, path, body):
    assert world.client("boss").request(method, path, json=body).status_code == 200
    assert owners(world) == MOVED


@pytest.mark.parametrize("path", ["/staff/anitha", "/users/anitha"])
def test_other_edits_move_nothing(world, path):
    assert world.client("boss").patch(path, json={"name": "Anitha R"}).status_code == 200
    assert owners(world) == STILL


def test_deactivating_still_leaves_candidates_where_they_are(world):
    world.known("c-1", owner="anitha")
    world.client("boss").patch("/users/anitha", json={"active": False})
    assert world.repository.get("c-1").assigned_staff_id == "anitha"
