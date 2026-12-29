"""New job orders go to the Sourcing Hub's active agents for that country on WhatsApp, once.

The CRM half: who is messaged, what travels to the bot, and that a job order is
announced exactly once. The bot half (template, line, phone format) is tested
in the bot repo's `src/agent-broadcast-test.ts`.
"""
from __future__ import annotations

from unittest.mock import patch

import mongomock
import pytest
from fastapi.testclient import TestClient

# Module scope, deliberately: see the note in `tests/test_b2b_enquiries.py`.
from app.api.routes import app as fastapi_app
from app import agent_whatsapp
from app.agent_whatsapp import (
    AGENT_JOB_ORDER_PATH,
    BROADCAST_COLLECTION,
    agent_recipients,
    broadcast_job_order,
    serves_country,
)
from app.config import settings

ORDER = {
    "id": "ORD-123-4567",
    "title": "Pipe Fitter",
    "client": "Secret Client LLC",
    "destinationCountry": "Saudi Arabia",
    "headcount": 12,
    "salary": "SAR 1800",
    "minExperience": "3 years",
    "description": "Interviews in Chennai on 10 Nov. Bring originals.",
    "status": "OPEN",
    "website": {"show": True, "posterUrl": "/public/job-posters/0123456789abcdef0123456789abcdef.jpg"},
}

AGENTS = [
    {"id": "AGT-1", "name": "Gulf Manpower", "type": "agent", "status": "ACTIVE",
     "contact": "Imran", "phone": "98765 43210", "destinationCountries": ["Saudi Arabia", "Qatar"],
     "contacts": [{"name": "Imran", "phone": "98765 43210", "email": ""},
                  {"name": "Second", "phone": "91234 56789", "email": ""}]},
    # Older record: no `contacts`, only the top-level mirror.
    {"id": "AGT-2", "name": "Chennai Agency", "type": "agent", "status": "ACTIVE",
     "contact": "", "phone": "+971 50 123 4567", "destinationCountries": ["  saudi ARABIA "]},
    # Same number as AGT-1, written differently: one message, not two.
    {"id": "AGT-3", "name": "Duplicate", "type": "agent", "status": "ACTIVE",
     "contact": "Imran", "phone": "+91-98765-43210", "destinationCountries": ["Saudi Arabia"]},
    {"id": "AGT-4", "name": "Pending", "type": "agent", "status": "PENDING", "phone": "9000000001",
     "destinationCountries": ["Saudi Arabia"]},
    {"id": "AGT-5", "name": "Inactive", "type": "agent", "status": "INACTIVE", "phone": "9000000002",
     "destinationCountries": ["Saudi Arabia"]},
    {"id": "AGT-6", "name": "No phone", "type": "agent", "status": "ACTIVE", "phone": "",
     "destinationCountries": ["Saudi Arabia"]},
    # Recruits for other countries only.
    {"id": "AGT-7", "name": "Europe Desk", "type": "agent", "status": "ACTIVE", "contact": "Elena",
     "phone": "9000000005", "destinationCountries": ["Germany", "Europe"]},
    # Has not chosen any countries yet: hears about nothing.
    {"id": "AGT-8", "name": "Not set up", "type": "agent", "status": "ACTIVE", "contact": "New",
     "phone": "9000000006"},
    # Takes everything.
    {"id": "AGT-9", "name": "Anywhere", "type": "agent", "status": "ACTIVE", "contact": "Any",
     "phone": "9000000007", "destinationCountries": ["Any country"]},
    {"id": "CLI-1", "name": "A client", "type": "client", "status": "ACTIVE", "phone": "9000000003",
     "destinationCountries": ["Saudi Arabia"]},
    {"id": "ASC-1", "name": "An association", "type": "association", "status": "ACTIVE",
     "phone": "9000000004", "destinationCountries": ["Saudi Arabia"]},
]


@pytest.fixture
def db():
    database = mongomock.MongoClient(tz_aware=True)["agent_whatsapp_test"]
    database["sourcing_clients"].insert_many([dict(a) for a in AGENTS])
    return database


def _enabled():
    return patch.multiple(
        settings,
        agent_job_order_whatsapp=True,
        wa_bot_url="https://bot.example.com/",
        wa_bot_api_key="secret",
    )


# --------------------------------------------------------------------------- #
#  Who is messaged
# --------------------------------------------------------------------------- #
def test_only_active_agents_for_the_country_with_a_phone_are_picked_once_per_number(db):
    no_staff = {"staff_name": "", "staff_phone": ""}
    assert agent_recipients(db, "Saudi Arabia") == [
        {"agent_id": "AGT-1", "agent_name": "Imran", "phone": "98765 43210", **no_staff},
        {"agent_id": "AGT-2", "agent_name": "Chennai Agency", "phone": "+971 50 123 4567", **no_staff},
        {"agent_id": "AGT-9", "agent_name": "Any", "phone": "9000000007", **no_staff},
    ]


def test_an_order_reaches_only_the_agents_who_list_its_country(db):
    ids = lambda country: [r["agent_id"] for r in agent_recipients(db, country)]  # noqa: E731
    assert ids("Qatar") == ["AGT-1", "AGT-9"]
    assert ids("germany") == ["AGT-7", "AGT-9"]
    assert ids("Kuwait") == ["AGT-9"]
    # No country on the order: only an "Any country" agent.
    assert ids("") == ["AGT-9"]
    # An order for "Any country" goes to every agent who has chosen countries,
    # never to one who has chosen none.
    assert ids("Any country") == ["AGT-1", "AGT-2", "AGT-7", "AGT-9"]


@pytest.mark.parametrize("countries, order_country, expected", [
    (set(), "Saudi Arabia", False),
    (set(), "Any country", False),
    ({"saudi arabia"}, "Saudi  Arabia", True),
    ({"saudi arabia"}, "Qatar", False),
    ({"any country"}, "", True),
])
def test_serves_country(countries, order_country, expected):
    assert serves_country(countries, order_country) is expected


def test_a_single_country_stored_as_text_still_matches(db):
    db["sourcing_clients"].update_one({"id": "AGT-8"}, {"$set": {"destinationCountries": "Oman"}})
    assert [r["agent_id"] for r in agent_recipients(db, "Oman")] == ["AGT-8", "AGT-9"]


# --------------------------------------------------------------------------- #
#  Destination groups: Singapore, Malaysia, Mauritius, GCC countries, Europe
# --------------------------------------------------------------------------- #
_GROUPED_PHONES = {
    "AGT-EU": "8000000001", "AGT-GCC": "8000000002", "AGT-SG": "8000000003", "AGT-MU": "8000000004",
}


def _grouped_agent(db, agent_id, groups):
    db["sourcing_clients"].insert_one({
        "id": agent_id, "name": agent_id, "type": "agent", "status": "ACTIVE",
        "contact": agent_id, "phone": _GROUPED_PHONES[agent_id],
        "destinationCountries": groups,
    })


@pytest.mark.parametrize("country", [
    "Germany", "Poland", "Romania", "Russia", "Armenia", "Bulgaria", "united kingdom", "Europe",
])
def test_an_agent_who_chose_europe_hears_about_every_european_country(db, country):
    _grouped_agent(db, "AGT-EU", ["Europe"])
    assert "AGT-EU" in [r["agent_id"] for r in agent_recipients(db, country)]


@pytest.mark.parametrize("country", [
    "Saudi Arabia", "United Arab Emirates", "UAE", "Qatar", "Kuwait", "Oman", "Bahrain",
])
def test_an_agent_who_chose_gcc_hears_about_all_six_gulf_states(db, country):
    _grouped_agent(db, "AGT-GCC", ["GCC countries"])
    assert "AGT-GCC" in [r["agent_id"] for r in agent_recipients(db, country)]


def test_a_group_does_not_reach_outside_itself(db):
    _grouped_agent(db, "AGT-EU", ["Europe"])
    _grouped_agent(db, "AGT-GCC", ["GCC countries"])
    _grouped_agent(db, "AGT-SG", ["Singapore"])
    ids = lambda country: [r["agent_id"] for r in agent_recipients(db, country)]  # noqa: E731
    assert "AGT-EU" not in ids("Saudi Arabia")
    assert "AGT-EU" not in ids("Singapore")
    assert "AGT-GCC" not in ids("Germany")
    assert "AGT-GCC" not in ids("Malaysia")
    assert "AGT-SG" in ids("Singapore")
    assert "AGT-SG" not in ids("Malaysia")


def test_an_agent_who_chose_mauritius_hears_only_about_mauritius(db):
    _grouped_agent(db, "AGT-MU", ["Mauritius"])
    ids = lambda country: [r["agent_id"] for r in agent_recipients(db, country)]  # noqa: E731
    assert "AGT-MU" in ids("Mauritius")
    assert "AGT-MU" in ids("mauritius")
    assert "AGT-MU" not in ids("Malaysia")
    assert "AGT-MU" not in ids("Singapore")
    assert "AGT-MU" not in ids("Germany")


def test_older_agents_with_single_countries_match_exactly_as_before(db):
    # AGT-1 was saved with Saudi Arabia and Qatar before the groups existed: it
    # is not widened to the rest of the Gulf until someone saves it as a group.
    ids = lambda country: [r["agent_id"] for r in agent_recipients(db, country)]  # noqa: E731
    assert "AGT-1" in ids("Qatar")
    assert "AGT-1" not in ids("Kuwait")
    # "Any country" keeps taking everything, and an order for it still reaches
    # every agent with a destination, grouped or not.
    _grouped_agent(db, "AGT-EU", ["Europe"])
    assert "AGT-9" in ids("Bahrain")
    assert set(ids("Any country")) >= {"AGT-1", "AGT-2", "AGT-7", "AGT-9", "AGT-EU"}


def test_an_order_for_a_whole_group_reaches_agents_with_one_of_its_countries(db):
    # The countries register has a "Europe" row, so an order can name the region.
    assert [r["agent_id"] for r in agent_recipients(db, "Europe")] == ["AGT-7", "AGT-9"]


@pytest.mark.parametrize("countries, order_country, expected", [
    (agent_whatsapp.agent_countries({"destinationCountries": ["Europe"]}), "Slovakia", True),
    (agent_whatsapp.agent_countries({"destinationCountries": ["gcc  COUNTRIES"]}), "Oman", True),
    (agent_whatsapp.agent_countries({"destinationCountries": ["Malaysia"]}), "Singapore", False),
    (agent_whatsapp.agent_countries({"destinationCountries": ["Europe"]}), "", False),
])
def test_serves_country_with_groups(countries, order_country, expected):
    assert serves_country(countries, order_country) is expected


def test_the_groups_are_the_five_choices_in_order():
    from app.destination_groups import EUROPEAN_COUNTRIES, GCC_COUNTRIES, public_groups

    groups = public_groups()
    assert [group["name"] for group in groups] == [
        "Singapore", "Malaysia", "Mauritius", "GCC countries", "Europe",
    ]
    assert set(GCC_COUNTRIES) == {
        "Saudi Arabia", "United Arab Emirates", "Qatar", "Kuwait", "Oman", "Bahrain",
    }
    # Every European country the countries register seeds is in Europe, so no
    # existing job order destination falls outside every group.
    from app.db.taxonomy import SEED_COUNTRIES

    seeded = {name for name, _order in SEED_COUNTRIES}
    grouped = {"Singapore", "Malaysia", "Mauritius", "Europe", *GCC_COUNTRIES, *EUROPEAN_COUNTRIES}
    assert seeded <= grouped


# --------------------------------------------------------------------------- #
#  Sending
# --------------------------------------------------------------------------- #
def test_switched_off_sends_nothing_and_claims_nothing(db):
    with patch.object(agent_whatsapp, "_post") as post:
        assert broadcast_job_order(ORDER, database=db)["reason"] == "disabled"
    post.assert_not_called()
    assert db[BROADCAST_COLLECTION].count_documents({}) == 0


def test_switch_on_without_a_bot_sends_nothing(db):
    with patch.multiple(settings, agent_job_order_whatsapp=True, wa_bot_url="", wa_bot_api_key=""), \
         patch.object(agent_whatsapp, "_post") as post:
        assert broadcast_job_order(ORDER, database=db)["reason"] == "disabled"
    post.assert_not_called()


def test_an_order_kept_from_agents_messages_nobody_and_is_not_given_to_the_bot(db):
    from app.agent_whatsapp import open_job_order_facts

    kept = {**ORDER, "skipAgents": True}
    with _enabled(), patch.object(agent_whatsapp, "_post") as post:
        assert broadcast_job_order(kept, database=db) == {"sent": 0, "reason": "kept_from_agents"}
        post.assert_not_called()
        post.return_value = True
        assert broadcast_job_order({**ORDER, "skipAgents": False}, database=db)["sent"] == 3
    db["job_orders"].insert_one({**kept, "id": "ORD-KEPT"})
    assert open_job_order_facts(db) == []


def test_each_agent_gets_the_order_and_its_remarks_but_not_the_client(db):
    with _enabled(), patch.object(agent_whatsapp, "_post", return_value=True) as post:
        result = broadcast_job_order(ORDER, database=db)

    assert result == {"sent": 3, "recipients": 3, "failed_agent_ids": []}
    paths = {call.args[0] for call in post.call_args_list}
    assert paths == {AGENT_JOB_ORDER_PATH}
    payloads = [call.args[1] for call in post.call_args_list]
    assert payloads[0] == {
        "job_order_id": "ORD-123-4567",
        "title": "Pipe Fitter",
        "destination_country": "Saudi Arabia",
        "headcount": 12,
        "salary": "SAR 1800",
        "min_experience": "3 years",
        "poster_url": "/public/job-posters/0123456789abcdef0123456789abcdef.jpg",
        # No terms on this order: every key still travels, blank.
        "industry": "",
        "gender": "",
        "process_time": "",
        "b2b_rate": "",
        "staff_name": "",
        "staff_phone": "",
        "remarks": "Interviews in Chennai on 10 Nov. Bring originals.",
        "agent_id": "AGT-1",
        "agent_name": "Imran",
        "phone": "98765 43210",
    }
    for payload in payloads:
        assert "Secret Client" not in str(payload)
    assert all(call.kwargs.get("require_sent") is True for call in post.call_args_list)


def test_the_orders_agent_terms_travel_with_it(db):
    order = {
        **ORDER,
        "industry": "Automotive",
        "terms": {
            "gender": "Male & Female",
            "processTime": "6-8 months",
            "b2bRate": "4.9 with Ticket",
            # Asked for once, then dropped from the form: no longer sent.
            "advancePayment": "€946",
            "documents": ["CV"],
        },
    }
    with _enabled(), patch.object(agent_whatsapp, "_post", return_value=True) as post:
        broadcast_job_order(order, database=db)
    payload = post.call_args_list[0].args[1]
    assert {key: payload[key] for key in (
        "industry", "gender", "process_time", "b2b_rate",
    )} == {
        "industry": "Automotive",
        "gender": "Male & Female",
        "process_time": "6-8 months",
        "b2b_rate": "4.9 with Ticket",
    }
    assert not {"advance_payment", "documents"} & set(payload)


def test_each_agent_is_given_their_own_staff_member_to_contact(db):
    db["sourcing_clients"].update_one(
        {"id": "AGT-1"}, {"$set": {"handlingStaff": {"id": "u-7", "name": "Zara", "phone": "+91 98849 49735"}}},
    )
    db["sourcing_clients"].update_one(
        {"id": "AGT-2"}, {"$set": {"handlingStaff": {"id": "u-8", "name": "Rafi", "phone": "+91 98844 47455"}}},
    )
    # An order saved before staff moved to agents still names someone: ignored.
    order = {**ORDER, "assignedStaff": {"id": "u-1", "name": "Old Order Staff", "phone": "+91 90000 00000"}}
    with _enabled(), patch.object(agent_whatsapp, "_post", return_value=True) as post:
        broadcast_job_order(order, database=db)
    contacts = {
        call.args[1]["agent_id"]: (call.args[1]["staff_name"], call.args[1]["staff_phone"])
        for call in post.call_args_list
    }
    assert contacts == {
        "AGT-1": ("Zara", "+91 98849 49735"),
        "AGT-2": ("Rafi", "+91 98844 47455"),
        # No staff member assigned: blank, and the bot says "Adira Enterprises".
        "AGT-9": ("", ""),
    }
    assert "u-7" not in str(post.call_args_list[0].args[1])
    assert "Old Order Staff" not in str(post.call_args_list)


def test_the_staff_members_current_number_wins_over_the_one_saved_on_the_agent(db):
    db["users"].insert_one({"_id": "u-7", "email": "zara@agency.test", "name": "Zara K",
                            "role": "staff", "phone": "+91 77777 00000"})
    db["sourcing_clients"].update_one(
        {"id": "AGT-1"}, {"$set": {"handlingStaff": {"id": "u-7", "name": "Zara", "phone": "+91 98849 49735"}}},
    )
    # The account is gone: the copy saved on the agent is used.
    db["sourcing_clients"].update_one(
        {"id": "AGT-2"}, {"$set": {"handlingStaff": {"id": "u-gone", "name": "Ex", "phone": "+91 90000 22222"}}},
    )
    recipients = {r["agent_id"]: r for r in agent_recipients(db, "Saudi Arabia")}
    assert (recipients["AGT-1"]["staff_name"], recipients["AGT-1"]["staff_phone"]) == ("Zara K", "+91 77777 00000")
    assert (recipients["AGT-2"]["staff_name"], recipients["AGT-2"]["staff_phone"]) == ("Ex", "+91 90000 22222")


@pytest.mark.parametrize("staff", [None, "Zara", {"id": "", "name": "  ", "phone": None}])
def test_a_missing_or_malformed_staff_member_is_blank(staff):
    from app.agent_whatsapp import handling_staff

    assert handling_staff({"handlingStaff": staff}) == {"staff_name": "", "staff_phone": ""}


def test_the_poster_on_the_order_is_the_messages_picture(db):
    order = {**ORDER, "posterUrl": "/public/job-posters/" + "f" * 32 + ".png"}
    with _enabled(), patch.object(agent_whatsapp, "_post", return_value=True) as post:
        broadcast_job_order(order, database=db)
    # The order's own poster wins over the old `website.posterUrl`.
    assert post.call_args_list[0].args[1]["poster_url"] == "/public/job-posters/" + "f" * 32 + ".png"


@pytest.mark.parametrize("terms", ["not a dict", None, {"gender": None, "processTime": "  ", "b2bRate": None}])
def test_malformed_terms_are_sent_as_blanks_not_errors(db, terms):
    order = {**ORDER, "terms": terms}
    with _enabled(), patch.object(agent_whatsapp, "_post", return_value=True) as post:
        result = broadcast_job_order(order, database=db)
    assert result["sent"] == 3
    payload = post.call_args_list[0].args[1]
    assert (payload["gender"], payload["process_time"], payload["b2b_rate"]) == ("", "", "")


def test_an_order_without_a_poster_sends_a_blank_poster_for_the_bot_to_default(db):
    order = {key: value for key, value in ORDER.items() if key != "website"}
    with _enabled(), patch.object(agent_whatsapp, "_post", return_value=True) as post:
        broadcast_job_order(order, database=db)
    assert post.call_args_list[0].args[1]["poster_url"] == ""


def test_a_job_order_is_announced_only_once(db):
    with _enabled(), patch.object(agent_whatsapp, "_post", return_value=True) as post:
        broadcast_job_order(ORDER, database=db)
        second = broadcast_job_order(ORDER, database=db)
    assert second == {"sent": 0, "reason": "already_sent"}
    assert post.call_count == 3  # all from the first run


def test_an_order_that_is_not_open_is_not_announced(db):
    with _enabled(), patch.object(agent_whatsapp, "_post") as post:
        result = broadcast_job_order({**ORDER, "status": "FILLED"}, database=db)
    assert result["reason"] == "not_open"
    post.assert_not_called()


def test_failed_sends_are_recorded_and_do_not_stop_the_rest(db):
    with _enabled(), patch.object(agent_whatsapp, "_post", side_effect=[False, True, True]):
        result = broadcast_job_order(ORDER, database=db)
    assert result["sent"] == 2
    assert result["failed_agent_ids"] == ["AGT-1"]
    record = db[BROADCAST_COLLECTION].find_one({"_id": "ORD-123-4567"})
    assert record["sent"] == 2 and record["recipients"] == 3
    assert record["failed_agent_ids"] == ["AGT-1"]
    assert record["destination_country"] == "Saudi Arabia"


def test_an_order_for_a_country_nobody_covers_messages_no_one(db):
    with _enabled(), patch.object(agent_whatsapp, "_post", return_value=True) as post:
        db["sourcing_clients"].delete_one({"id": "AGT-9"})
        result = broadcast_job_order({**ORDER, "id": "ORD-KW", "destinationCountry": "Kuwait"}, database=db)
    assert result == {"sent": 0, "recipients": 0, "failed_agent_ids": []}
    post.assert_not_called()


def test_a_database_error_is_not_an_exception(db):
    with _enabled(), patch.object(agent_whatsapp, "agent_recipients", side_effect=RuntimeError("boom")):
        assert broadcast_job_order(ORDER, database=db) == {"sent": 0, "reason": "error"}


# --------------------------------------------------------------------------- #
#  When it runs: only for a new job order
# --------------------------------------------------------------------------- #
@pytest.fixture
def client(db):
    user = {"id": "u1", "sub": "u1", "email": "rafi@agency.test", "name": "Rafi",
            "role": "admin", "pages": ["job-orders", "b2b-enquiries"]}
    with patch("app.api.routes.ensure_indexes"), \
         patch("app.db.mongo.get_db", return_value=db), \
         patch("app.db.b2b_enquiries.get_db", return_value=db):
        from app.api.routes import current_user

        fastapi_app.dependency_overrides[current_user] = lambda: user
        yield TestClient(fastapi_app)
        fastapi_app.dependency_overrides.clear()


def test_the_sourcing_list_carries_the_destination_groups_for_the_agent_form(client):
    body = client.get("/sourcing-clients").json()
    assert len(body["items"]) == len(AGENTS)
    groups = {group["name"]: group["countries"] for group in body["destination_groups"]}
    assert list(groups) == ["Singapore", "Malaysia", "Mauritius", "GCC countries", "Europe"]
    assert "Germany" in groups["Europe"]
    assert "Kuwait" in groups["GCC countries"]


def test_creating_a_job_order_starts_the_broadcast_and_resaving_does_not(client):
    with patch.object(agent_whatsapp, "start_job_order_broadcast") as start:
        assert client.post("/job-orders", json=ORDER).status_code == 200
        assert client.post("/job-orders", json={**ORDER, "headcount": 15}).status_code == 200
        assert client.put(f"/job-orders/{ORDER['id']}", json=ORDER).status_code == 200
    start.assert_called_once()
    assert start.call_args.args[0]["id"] == ORDER["id"]


def test_converting_a_b2b_enquiry_starts_the_broadcast(client, db):
    from app.db import b2b_enquiries

    db[b2b_enquiries.COLLECTION].insert_one({
        "id": "ENQ-1", "status": "reviewing", "party_type": "client",
        "contact_name": "Ravi", "phone": "9876500000",
    })
    with patch.object(agent_whatsapp, "start_job_order_broadcast") as start:
        response = client.post("/b2b-enquiries/ENQ-1/convert", json={
            "title": "Structural Welder", "client": "Ravi Manpower Services",
            "headcount": 40, "due_date": "2026-03-01", "destination_country": "Qatar",
        })
    assert response.status_code == 201, response.text
    start.assert_called_once()
    assert start.call_args.args[0]["status"] == "OPEN"


# --------------------------------------------------------------------------- #
#  Open job orders, for the bot's answers to agents' questions
# --------------------------------------------------------------------------- #
def test_open_job_orders_for_agents_are_open_only_newest_first_and_never_name_the_client(db):
    from app.agent_whatsapp import open_job_order_facts

    db["job_orders"].insert_many([
        {**ORDER, "id": "ORD-OLD", "title": "Mason"},
        {**ORDER, "id": "ORD-FILLED", "status": "FILLED"},
        {**ORDER, "id": "", "title": "No id"},
        {**ORDER, "id": "ORD-NEW", "terms": {"gender": "Male", "processTime": "45 days", "b2bRate": "500 USD"},
         "assignedStaff": {"name": "Rafi", "phone": "+91 98844 47455"}},
    ])

    items = open_job_order_facts(db)

    assert [item["job_order_id"] for item in items] == ["ORD-NEW", "ORD-OLD"]
    assert items[0] == {
        "job_order_id": "ORD-NEW",
        "title": "Pipe Fitter",
        "destination_country": "Saudi Arabia",
        "headcount": 12,
        "salary": "SAR 1800",
        "min_experience": "3 years",
        "industry": "",
        "gender": "Male",
        "process_time": "45 days",
        "b2b_rate": "500 USD",
        "remarks": "Interviews in Chennai on 10 Nov. Bring originals.",
    }
    # Whom to contact comes from the agent now, not the order.
    assert "Rafi" not in repr(items)
    assert "Secret Client" not in repr(items)
    assert len(open_job_order_facts(db, limit=1)) == 1


def test_the_bot_reads_open_job_orders_with_its_service_key(db):
    db["job_orders"].insert_one(dict(ORDER))
    with patch("app.api.routes.ensure_indexes"), \
         patch("app.db.mongo.get_db", return_value=db), \
         patch("app.config.settings.whatsapp_service_key", "bot-key"):
        test_client = TestClient(fastapi_app)
        assert test_client.get("/agent-job-orders").status_code == 401
        response = test_client.get("/agent-job-orders", headers={"X-Service-Key": "bot-key"})

    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 1
    assert body["items"][0]["job_order_id"] == ORDER["id"]
    assert "Secret Client" not in response.text
