"""Telling the Sourcing Hub's agents about a new job order on WhatsApp.

When a job order is created, every active agent in the Sourcing Hub who
recruits for its destination country gets one WhatsApp message about it, from
Rafi's line. The CRM decides who and when; the
bot (`POST /api/agent-job-order`) owns the template, the line and the send
budget, the same split as `app/staff_whatsapp.py`.

* **Once per job order.** The order id is claimed in
  `agent_job_order_broadcasts` before anything is sent, so a double-clicked
  save or a second create with the same id does not message agents twice.
* **Agents only.** Sourcing Hub rows with `type == "agent"` and
  `status == "ACTIVE"`, one message per agent, to the primary contact. Clients
  and associations are never messaged.
* **Unless staff said not to.** An order created with "Don't send to agents"
  ticked (`skipAgents`) is never sent to them, nor given to the bot to answer
  them from.
* **By country.** An agent lists the destinations they recruit for
  (`destinationCountries` on their Sourcing Hub record) and hears only about
  orders for one of them. The Sourcing Hub offers five groups (Singapore,
  Malaysia, Mauritius, GCC countries, Europe; see `app.destination_groups`), and a group
  covers every country in it: an agent who chose "Europe" hears about an order
  for Germany, Poland or Russia. Agents saved before the groups existed may
  still list single countries, which match exactly as before. An agent with
  none listed hears about nothing. "Any country" is a wildcard on either side:
  an agent who lists it hears about every order, and an order for "Any
  country" goes to every agent who lists at least one country.
* **No client name.** Agents get the same facts the public Current Jobs page
  shows: title, country, vacancies, salary and experience, with the order's
  poster as the picture (required on a new order) — plus the order's agent
  terms (`terms`: gender, process time and B2B rate) and its Remarks
  (`description`), which are for agents and never go on the website. Which of
  them the WhatsApp message shows is the bot's Meta template's business
  (`agentJobOrderParameters` in the bot).
* **The agent's own staff member.** Every agent is handled by one member of
  staff (`handlingStaff` on their Sourcing Hub record), and the message gives
  each agent that person's name and number to contact. Job orders no longer
  carry a staff member of their own.
* **Off the request path.** The save returns at once; sending runs in a
  background thread. Nothing here raises.
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from app.config import settings
from app.db.dedup import normalize_phone
from app.db.users import USERS_COLLECTION, User, UserRepository
from app.destination_groups import country_key, expand
from app.logging_config import get_logger
from app.staff_whatsapp import _post, relay_enabled
from app.website_jobs import poster_url

log = get_logger(__name__)

AGENT_JOB_ORDER_PATH = "/api/agent-job-order"
BROADCAST_COLLECTION = "agent_job_order_broadcasts"


def broadcast_enabled() -> bool:
    """Both the switch and a bot to talk to."""
    return bool(settings.agent_job_order_whatsapp) and relay_enabled()


def _primary_contact(record: Dict[str, Any]) -> tuple[str, str]:
    """(name, phone) of the agent's primary contact.

    `contacts` lists the primary contact first; the top-level `contact` and
    `phone` mirror it for records written before `contacts` existed.
    """
    for contact in record.get("contacts") or []:
        if isinstance(contact, dict) and str(contact.get("phone") or "").strip():
            return str(contact.get("name") or "").strip(), str(contact["phone"]).strip()
    return str(record.get("contact") or "").strip(), str(record.get("phone") or "").strip()


#: The countries register's catch-all entry, matched as a wildcard.
ANY_COUNTRY = "any country"


def agent_countries(record: Dict[str, Any]) -> set[str]:
    """The destination countries an agent recruits for, as match keys.

    A group ("Europe", "GCC countries") is expanded to every country it covers,
    so the set can be compared with a single order country directly.
    """
    raw = record.get("destinationCountries")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return set()
    return {key for item in raw for key in expand(item)}


def serves_country(countries: set[str], order_country: Any) -> bool:
    """Whether an agent with these countries should hear about an order for that one.

    An order whose country is itself a group ("Europe") reaches every agent who
    covers any country in it, including one still listing a single country.
    """
    if not countries:
        return False
    if ANY_COUNTRY in countries:
        return True
    wanted = country_key(order_country)
    if not wanted:
        return False
    return wanted == ANY_COUNTRY or bool(expand(order_country) & countries)


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


#: Looks a staff account up by id; `UserRepository.get` in production.
UserLookup = Callable[[str], Optional[User]]


def handling_staff(record: Dict[str, Any], get_user: Optional[UserLookup] = None) -> Dict[str, str]:
    """The staff member who handles this agent, as agents would contact them.

    `handlingStaff` on the Sourcing Hub record keeps the id, name and phone as
    they were when the agent was assigned. With `get_user`, the staff account's
    current name and number win, so a staff member whose number changed is not
    contacted on the old one; the saved copy covers an account that is gone or
    cannot be read. Blank when the agent has no staff member yet.
    """
    staff = record.get("handlingStaff") if isinstance(record.get("handlingStaff"), dict) else {}
    name, phone = _text(staff.get("name")), _text(staff.get("phone"))
    staff_id = _text(staff.get("id"))
    if staff_id and get_user is not None:
        try:
            user = get_user(staff_id)
        except Exception as exc:  # noqa: BLE001 - the saved copy is good enough
            log.warning("Could not read staff account %s for an agent: %s", staff_id, exc)
            user = None
        if user is not None:
            name = _text(user.name) or name
            phone = _text(user.phone) or phone
    return {"staff_name": name, "staff_phone": phone}


def agent_recipients(database, destination_country: Any) -> List[Dict[str, str]]:
    """Active Sourcing Hub agents with a phone who recruit for this country, one entry per number.

    Each entry carries the agent's own staff member (`handling_staff`), blank
    when none is assigned, so every agent is told whom to contact.
    """
    projection = {"_id": 0, "id": 1, "name": 1, "type": 1, "status": 1,
                  "contact": 1, "phone": 1, "contacts": 1, "destinationCountries": 1,
                  "handlingStaff": 1}
    get_user = UserRepository(database[USERS_COLLECTION]).get
    recipients: List[Dict[str, str]] = []
    seen: set[str] = set()
    for record in database["sourcing_clients"].find({}, projection):
        if str(record.get("type") or "").strip().lower() != "agent":
            continue
        # The Sourcing Hub shows anything but ACTIVE as Pending or Inactive.
        if str(record.get("status") or "").strip().upper() != "ACTIVE":
            continue
        if not serves_country(agent_countries(record), destination_country):
            continue
        contact_name, phone = _primary_contact(record)
        key = normalize_phone(phone)
        if not key or key in seen:
            continue
        seen.add(key)
        recipients.append({
            "agent_id": str(record.get("id") or ""),
            "agent_name": contact_name or str(record.get("name") or "").strip(),
            "phone": phone,
            **handling_staff(record, get_user),
        })
    return recipients


def _claim(database, order_id: str) -> bool:
    """True exactly once per job order id. `_id` is the order id, so it is unique."""
    from pymongo.errors import DuplicateKeyError

    try:
        database[BROADCAST_COLLECTION].insert_one({
            "_id": order_id,
            "claimed_at": datetime.now(timezone.utc),
        })
        return True
    except DuplicateKeyError:
        return False


def terms_facts(order: Dict[str, Any]) -> Dict[str, Any]:
    """The order's agent terms (`terms` on the job order) for the bot, every key always present."""
    terms = order.get("terms") if isinstance(order.get("terms"), dict) else {}
    return {
        "industry": _text(order.get("industry")),
        "gender": _text(terms.get("gender")),
        "process_time": _text(terms.get("processTime")),
        "b2b_rate": _text(terms.get("b2bRate")),
    }


def kept_from_agents(order: Dict[str, Any]) -> bool:
    """Whether staff ticked "Don't send to agents" on this order."""
    return order.get("skipAgents") is True


def agent_job_order_facts(order: Dict[str, Any]) -> Dict[str, Any]:
    """Everything about one job order an agent may be told, and nothing else.

    The one place that decides it, for the broadcast and for the bot's answers
    to agents' questions (`open_job_order_facts`). Never the client's name.
    Whom to contact is not here: that is the agent's own staff member
    (`handling_staff`), added per agent.
    """
    return {
        "job_order_id": _text(order.get("id")),
        "title": _text(order.get("title") or order.get("designation")),
        "destination_country": _text(order.get("destinationCountry")),
        "headcount": order.get("headcount"),
        "salary": _text(order.get("salary")),
        "min_experience": _text(order.get("minExperience")),
        **terms_facts(order),
        # The Remarks box on the job order dialogs, written for agents.
        "remarks": _text(order.get("description")),
    }


#: Enough for an agent's "what do you have?" without an unbounded prompt.
OPEN_ORDERS_FOR_AGENTS = 25


def open_job_order_facts(database, limit: int = OPEN_ORDERS_FOR_AGENTS) -> List[Dict[str, Any]]:
    """The open job orders, newest first, as agents may be told about them.

    Every open order (status OPEN) not kept from them, whatever its country: the broadcast only
    chooses whom to message first, and the same facts are on the public
    Current Jobs page, so answering an agent from them shares nothing new.
    """
    rows: List[Dict[str, Any]] = []
    for order in database["job_orders"].find({}).sort("_id", -1):
        if _text(order.get("status")).upper() != "OPEN" or not _text(order.get("id")) or kept_from_agents(order):
            continue
        rows.append(agent_job_order_facts(order))
        if len(rows) >= limit:
            break
    return rows


def broadcast_job_order(order: Dict[str, Any], *, database=None) -> Dict[str, Any]:
    """Message the active agents for its country about one newly created job order. Never raises."""
    order_id = _text(order.get("id"))
    try:
        if not broadcast_enabled():
            return {"sent": 0, "reason": "disabled"}
        if not order_id:
            return {"sent": 0, "reason": "no_order_id"}
        if _text(order.get("status")).upper() != "OPEN":
            return {"sent": 0, "reason": "not_open"}
        if kept_from_agents(order):
            log.info("Job order %s not sent to agents: staff asked for none", order_id)
            return {"sent": 0, "reason": "kept_from_agents"}

        if database is None:
            from app.db.mongo import get_db
            database = get_db()

        if not _claim(database, order_id):
            return {"sent": 0, "reason": "already_sent"}

        country = _text(order.get("destinationCountry"))
        recipients = agent_recipients(database, country)
        facts = {
            **agent_job_order_facts(order),
            # The message's picture. The bot uses it if it is a JPG or PNG and
            # falls back to a default image otherwise.
            "poster_url": poster_url(order),
        }
        sent = 0
        failed: List[str] = []
        for recipient in recipients:
            if _post(
                AGENT_JOB_ORDER_PATH,
                {**facts, **recipient},
                f"job order {order_id} to agent {recipient['agent_id']}",
                require_sent=True,
            ):
                sent += 1
            else:
                failed.append(recipient["agent_id"])

        database[BROADCAST_COLLECTION].update_one(
            {"_id": order_id},
            {"$set": {
                "finished_at": datetime.now(timezone.utc),
                "destination_country": country,
                "recipients": len(recipients),
                "sent": sent,
                "failed_agent_ids": failed,
            }},
        )
        log.info("Job order %s (%s) sent to %d of %d matching agents on WhatsApp",
                 order_id, country or "no country", sent, len(recipients))
        return {"sent": sent, "recipients": len(recipients), "failed_agent_ids": failed}
    except Exception as exc:  # noqa: BLE001 - the order is saved; this is a side effect
        log.warning("Could not send job order %s to agents: %s", order_id, exc)
        return {"sent": 0, "reason": "error"}


def start_job_order_broadcast(order: Dict[str, Any]) -> None:
    """Run `broadcast_job_order` in the background so the save returns at once."""
    if not broadcast_enabled():
        return
    snapshot = {key: value for key, value in order.items() if key != "_id"}
    threading.Thread(
        target=broadcast_job_order,
        args=(snapshot,),
        name=f"agent-job-order-{_text(order.get('id'))[-12:]}",
        daemon=True,
    ).start()
