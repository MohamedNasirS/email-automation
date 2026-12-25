"""Employer requests from the website, on the B2B Enquiries screen."""
from __future__ import annotations

import pytest
from app.api import routes  # noqa: F401  (opens a Mongo client; see test_general_queries)
from app.db.b2b_enquiries import record_enquiry, record_website_enquiry
from tests.website_world import SINGAPORE_DESK_EMAIL, World


@pytest.fixture
def world(monkeypatch):
    world = World(monkeypatch)
    world.account("anitha")
    world.account("divya", email=SINGAPORE_DESK_EMAIL)
    world.account("granted", grants=["b2b-enquiries"], active=True)
    world.account("boss", role="admin")
    world.account("mani", role="manager")
    return world


def request(world, key="app-1", **changes):
    fields = {
        "idempotency_key": f"website/{key}", "contact_name": "Khalid A", "email": "khalid@gulf.example",
        "phone": "", "company_name": "Gulf Steel", "destination_country": "Qatar",
        "job_title": "Welders and fitters", "needed_by": "Within 1 month",
        "requirement": "We need a team for a refinery shutdown.", **changes,
    }
    return record_website_enquiry(fields, database=world.database, users=world.users)


def stored(world, enquiry):
    return world.database["b2b_enquiries"].find_one({"id": enquiry["id"]})


# ---- storing and assigning ------------------------------------------------ #
def test_it_is_filed_as_a_website_enquiry_with_an_owner(world):
    enquiry, created = request(world)
    doc = stored(world, enquiry)
    assert created and doc["source"] == "website" and doc["status"] == "new"
    assert (doc["contact_name"], doc["email"], doc["company_name"]) == ("Khalid A", "khalid@gulf.example", "Gulf Steel")
    assert (doc["destination_country"], doc["job_title"], doc["needed_by"]) == (
        "Qatar", "Welders and fitters", "Within 1 month")
    assert doc["requirement"] == "We need a team for a refinery shutdown."
    assert doc["party_type"] == "client" and doc["headcount"] is None
    assert (doc["assigned_staff_id"], doc["assigned_staff_name"]) == ("anitha", "Anitha") and doc["assigned_at"]
    assert world.alerts("anitha") == [
        ("employer_request_assigned", "New employer request from Khalid A, Gulf Steel.")]
    [event] = [e for e in world.events if e["type"] == "b2b_enquiries_changed"]
    assert event["id"] == enquiry["id"] and "anitha" in event["target_user_ids"] and "Khalid" not in str(event)


def test_they_have_their_own_turn_order(world):
    assert [request(world, f"app-{n}")[0]["assigned_staff_id"] for n in range(4)] == [
        "anitha", "divya", "granted", "anitha"]
    from app.db.general_queries import record_query
    query, _ = record_query({"idempotency_key": "website/q"}, database=world.database, users=world.users)
    assert query["assigned_staff_id"] == "anitha"


def test_a_repeat_is_the_same_request(world):
    first, _ = request(world)
    again, created = request(world)
    assert not created and again["id"] == first["id"] and len(world.alerts("anitha")) == 1
    assert request(world, "app-2")[0]["assigned_staff_id"] == "divya"


def test_with_no_staff_it_waits_and_admins_are_told(world):
    world.database["users"].update_many({"role": "staff"}, {"$set": {"active": False}})
    enquiry, _ = request(world, contact_name=None, company_name=None)
    assert stored(world, enquiry)["assigned_staff_id"] is None
    assert world.alerts("boss") == [("employer_request_assigned",
        "New employer request from a visitor. No staff account could take it, so it has no owner.")]


@pytest.mark.parametrize("source", ["whatsapp", "manual"])
def test_other_enquiries_have_no_owner_as_before(world, source):
    enquiry, _ = record_enquiry({"idempotency_key": "wa/1", "contact_name": "Ravi"}, source=source)
    assert enquiry["source"] == source and enquiry["assigned_staff_id"] is None
    assert world.database["notifications"].count_documents({}) == 0
    assert world.database["assignment_turns"].count_documents({}) == 0


# ---- who may see and do what ---------------------------------------------- #
@pytest.fixture
def mixed(world):
    """anitha's request, divya's request, and one from WhatsApp."""
    whatsapp, _ = record_enquiry({"idempotency_key": "wa/1", "contact_name": "Ravi"})
    return request(world, "app-1")[0]["id"], request(world, "app-2")[0]["id"], whatsapp["id"]


def test_staff_without_the_page_see_only_their_own(world, mixed):
    body = world.client("anitha").get("/b2b-enquiries").json()
    assert [item["id"] for item in body["items"]] == [mixed[0]] and body["scope"] == "mine"
    assert body["counts"] == {"new": 1, "reviewing": 0, "converted": 0, "closed": 0}


def test_they_may_change_its_status_and_notes_only(world, mixed):
    client = world.client("anitha")
    answer = client.patch(f"/b2b-enquiries/{mixed[0]}", json={
        "status": "reviewing", "notes": "Called them", "company_name": "Changed", "headcount": 9})
    assert answer.status_code == 200
    doc = stored(world, {"id": mixed[0]})
    assert (doc["status"], doc["notes"], doc["company_name"], doc["headcount"]) == (
        "reviewing", "Called them", "Gulf Steel", None)
    assert doc["handled_by"] == "anitha@example.com"
    assert client.get(f"/b2b-enquiries/{mixed[0]}").json()["assigned_at"]


@pytest.mark.parametrize("other", [1, 2])
def test_anything_else_does_not_exist_for_them(world, mixed, other):
    client, enquiry = world.client("anitha"), mixed[other]
    assert client.get(f"/b2b-enquiries/{enquiry}").status_code == 404
    assert client.patch(f"/b2b-enquiries/{enquiry}", json={"status": "closed"}).status_code == 404
    assert stored(world, {"id": enquiry})["status"] == "new"


def test_they_cannot_convert_delete_log_or_reassign(world, mixed):
    client, own = world.client("anitha"), mixed[0]
    order = {"title": "Welder", "client": "Gulf Steel", "headcount": 2}
    assert client.post(f"/b2b-enquiries/{own}/convert", json=order).status_code == 404
    assert client.delete(f"/b2b-enquiries/{own}").status_code == 404
    assert client.post("/b2b-enquiries/manual", json={"contact_name": "Jane"}).status_code == 404
    assert client.post(f"/b2b-enquiries/{own}/assign", json={"staff_id": "divya"}).status_code == 404
    assert world.database["b2b_enquiries"].count_documents({}) == 3
    assert world.database["job_orders"].count_documents({}) == 0


def test_staff_with_the_page_keep_everything_they_have(world, mixed, monkeypatch):
    monkeypatch.setattr("app.agent_whatsapp.start_job_order_broadcast", lambda _order: None)
    client = world.client("granted")
    body = client.get("/b2b-enquiries").json()
    assert body["scope"] == "all" and {i["id"] for i in body["items"]} == set(mixed)
    order = {"title": "Welder", "client": "Gulf Steel", "headcount": 2}
    assert client.post(f"/b2b-enquiries/{mixed[0]}/convert", json=order).status_code == 201
    assert client.patch(f"/b2b-enquiries/{mixed[1]}", json={"company_name": "Renamed"}).status_code == 200
    assert client.delete(f"/b2b-enquiries/{mixed[2]}").status_code == 200
    # Giving somebody else's work away is still for admins and managers.
    assert client.post(f"/b2b-enquiries/{mixed[1]}/assign", json={"staff_id": "anitha"}).status_code == 403


@pytest.mark.parametrize("who", ["mani", "boss"])
def test_a_manager_or_admin_reassigns_a_website_request(world, mixed, who):
    client = world.client(who)
    people = client.get("/b2b-enquiries/assignees").json()["items"]
    assert [p["id"] for p in people] == ["anitha", "divya", "granted"]
    body = client.post(f"/b2b-enquiries/{mixed[0]}/assign", json={"staff_id": "divya"}).json()
    assert body["enquiry"]["assigned_staff_name"] == "Divya"
    assert world.alerts("divya")[-1] == (
        "employer_request_assigned", f"Employer request from Khalid A, Gulf Steel was given to you by {who.title()}.")
    assert world.client("anitha").get("/b2b-enquiries").json()["items"] == []


def test_only_website_requests_and_working_accounts(world, mixed):
    world.account("gone", active=False)
    client = world.client("boss")
    assert client.post(f"/b2b-enquiries/{mixed[2]}/assign", json={"staff_id": "divya"}).status_code == 409
    assert client.post(f"/b2b-enquiries/{mixed[0]}/assign", json={"staff_id": "gone"}).status_code == 422
    assert client.post("/b2b-enquiries/ENQ-NOPE/assign", json={"staff_id": "divya"}).status_code == 404
