"""What each WhatsApp number does for the bot, as chosen on the Configuration page.

    candidates   the bot's conversation with candidates: on or off for each number.
    attendance   the number staff check in and out on.
    agents       the number job orders are sent to agents from.
    alerts       the number staff and administrators get the CRM's alerts from.

The bot has all of this in its own settings already, and goes on using them for
everything nobody has chosen here: saving one choice changes that one and no
other. The bot says what its settings are each time it asks
(`GET /whatsapp/bot-lines`, about once a minute), so the page can show them.

Where a number's messages go at Meta. The Meta app's callback is the bot, which
passes a copy on to the inbox. A phone linked from the CRM is pointed at this
server instead, so the bot never hears it. Giving such a number a job hands it
back to the bot (`give_to_bot`); taking a job away moves nothing, because a bot
told not to answer a number is silent on it and the inbox keeps its copy.
"""
from __future__ import annotations

import re
from datetime import timedelta
from typing import Optional

from app.inbox import graph, store
from app.logging_config import get_logger

log = get_logger(__name__)

COLLECTION = "wa_line_roles"
_DOC_ID = "roles"

CANDIDATES = "candidates"
ATTENDANCE = "attendance"
AGENTS = "agents"
ALERTS = "alerts"
#: The jobs one number holds at a time. Candidates are answered on many.
SINGLE = (ATTENDANCE, AGENTS, ALERTS)
#: The jobs that start a chat, which WhatsApp allows only with an approved
#: template, and a template belongs to one WhatsApp account.
NEEDS_TEMPLATES = (AGENTS, ALERTS)

#: A number that could not be handed to the bot is not tried again for this long.
RETRY = timedelta(minutes=10)
_ID_RE = re.compile(r"^\d{5,30}$")
_TEMPLATE_RE = re.compile(r"^[A-Za-z0-9_]{1,512}:[A-Za-z_]{2,15}$")


class ChoiceError(ValueError):
    """A number was given a job it cannot do; the message says why."""


def _coll():
    return store.get_db()[COLLECTION]


# --------------------------------------------------------------------------- #
#  What was chosen, and what the bot does on its own
# --------------------------------------------------------------------------- #
def chosen() -> dict:
    """{"candidates": {number id: bool}, "attendance": id or None, "agents": ..., "alerts": ...}"""
    row = _coll().find_one({"_id": _DOC_ID}) or {}
    return {
        CANDIDATES: {str(k): bool(v) for k, v in (row.get(CANDIDATES) or {}).items()},
        **{role: (str(row[role]) if row.get(role) else None) for role in SINGLE},
    }


def _ids(value: str) -> list[str]:
    return [part for part in dict.fromkeys((value or "").split(",")) if _ID_RE.match(part)][:100]


def note_bot(*, candidates: str, attendance: str, agents: str, alerts: str, redirect: str,
             agent_templates: str, alert_templates: str) -> None:
    """Keep what the bot says its own settings are."""
    def templates(value: str) -> list[str]:
        return [part for part in dict.fromkeys((value or "").split(",")) if _TEMPLATE_RE.match(part)][:20]

    store.relay().update_one({"_id": "bot"}, {"$set": {"lines": {
        CANDIDATES: _ids(candidates),
        ATTENDANCE: next(iter(_ids(attendance)), None),
        AGENTS: next(iter(_ids(agents)), None),
        ALERTS: next(iter(_ids(alerts)), None),
        "redirect": _ids(redirect),
        "templates": {AGENTS: templates(agent_templates), ALERTS: templates(alert_templates)},
    }, "lines_at": store.now()}}, upsert=True)


def bot_says() -> Optional[dict]:
    """The bot's own settings as it last gave them; None when it never has."""
    return (store.relay().find_one({"_id": "bot"}) or {}).get("lines")


def _redirects(number: dict, bot: dict) -> bool:
    """Whether the bot only tells people on this number to write to another one.

    The bot's setting names a number by its Meta id or by the phone number, with
    or without the country code.
    """
    phone = store.digits(number.get("display_phone_number")) or ""
    return any(entry == number["_id"] or entry == phone or (len(entry) == 10 and phone.endswith(entry))
               for entry in bot.get("redirect") or [])


def _answers(number: dict, choice: dict, bot: dict) -> bool:
    """Whether the bot holds candidate conversations on this number."""
    if number["_id"] in choice[CANDIDATES]:
        return choice[CANDIDATES][number["_id"]]
    # Nobody chose: the bot answers whatever reaches it.
    return not number.get("webhook_override") and not _redirects(number, bot)


def _connected() -> list[dict]:
    return list(store.numbers().find({"status": {"$ne": store.STATUS_REMOVED}}))


def overview() -> dict:
    """Everything the page shows: each number's jobs, and where each job's number came from."""
    choice, bot = chosen(), bot_says() or {}
    numbers = _connected()
    return {
        # False while the bot is older than this page: what is chosen waits for it.
        "bot_follows": bool(bot),
        # Numbers the bot works on that were never connected to the CRM.
        "bot_only": len({*(bot.get(CANDIDATES) or []), *(bot[role] for role in SINGLE if bot.get(role))}
                        - {number["_id"] for number in numbers}),
        "numbers": [{
            "id": number["_id"],
            "candidates": _answers(number, choice, bot),
            "candidates_chosen": number["_id"] in choice[CANDIDATES],
            "redirects": number["_id"] not in choice[CANDIDATES] and _redirects(number, bot),
        } for number in numbers],
        "jobs": {role: {
            "chosen": choice[role],
            "bot": bot.get(role),
        } for role in SINGLE},
    }


# --------------------------------------------------------------------------- #
#  Choosing
# --------------------------------------------------------------------------- #
def _name(number: dict) -> str:
    return number.get("label") or number.get("display_phone_number") or "This number"


def _usable(number_id: str) -> dict:
    number = store.numbers().find_one({"_id": number_id})
    if not number or number.get("status") == store.STATUS_REMOVED:
        raise ChoiceError("That number is not connected.")
    if number.get("status") != store.STATUS_CONNECTED or not store.token_for(number):
        raise ChoiceError(f"{_name(number)} is disconnected. Connect it again first.")
    if store.api_linked(number) is False:
        raise ChoiceError(f"{_name(number)} is not linked to WhatsApp's API yet, so the bot can't use it.")
    return number


def _need_templates(number: dict, role: str, bot: dict) -> None:
    """Refuse a number whose WhatsApp account does not have the messages this job sends.

    A template approved on one WhatsApp account does not exist on another, and
    Meta refuses each message sent without it. Moving the job there would end
    the messages with nothing on any screen to say so.
    """
    what = "job orders to agents" if role == AGENTS else "alerts to staff"
    wanted = ((bot.get("templates") or {}).get(role)) or []
    if not wanted:
        raise ChoiceError(f"The bot has not said yet which approved messages it sends for {what}. "
                          "Try again in a few minutes.")
    missing = []
    for entry in wanted:
        name, language = entry.split(":", 1)
        try:
            rows = graph.message_templates(number.get("waba_id") or "", store.token_for(number) or "", name)
        except graph.GraphError as err:
            raise ChoiceError(f"WhatsApp would not say which approved messages {_name(number)} has "
                              f"({err.message}), so it was not changed.") from err
        if not any(row.get("name") == name and row.get("language") == language
                   and str(row.get("status") or "").upper() == "APPROVED" for row in rows):
            missing.append(name)
    if missing:
        raise ChoiceError(f"{_name(number)} can't send {what} yet: its WhatsApp account has no approved "
                          f"message template called {', '.join(missing)}. Get it approved there first.")


def give_to_bot(number: dict) -> None:
    """Have Meta send this number's messages to the bot, when they come here instead."""
    token = store.token_for(number)
    if not number.get("webhook_override") or not token:
        return
    graph.clear_number_webhook(number["_id"], token)
    store.numbers().update_one({"_id": number["_id"]}, {"$set": {"webhook_override": False}})
    log.info("Number %s now sends its messages to the bot", number["_id"])


def save(candidates: dict[str, bool], jobs: dict[str, Optional[str]], by: str = "") -> None:
    """Store the choices given; whatever is not named keeps what it had.

    `candidates` is {number id: on or off}. `jobs` is {job: number id}, where
    None goes back to the bot's own setting.
    """
    before, bot = chosen(), bot_says() or {}
    after = {CANDIDATES: dict(before[CANDIDATES]), **{role: before[role] for role in SINGLE}}
    to_bot: dict[str, dict] = {}
    for number_id, on in candidates.items():
        if on:
            to_bot[number_id] = _usable(number_id)
        elif not store.numbers().find_one({"_id": number_id}, {"_id": 1}):
            raise ChoiceError("That number is not connected.")
        after[CANDIDATES][number_id] = bool(on)
    for role, number_id in jobs.items():
        if role not in SINGLE:
            raise ChoiceError(f"Unknown job: {role}")
        after[role] = number_id or None
        if not number_id or number_id == before[role]:
            continue
        number = _usable(number_id)
        if role in NEEDS_TEMPLATES and number_id != bot.get(role):
            _need_templates(number, role, bot)
        to_bot[number_id] = number

    # A phone the bot has never heard is about to reach it. Unless somebody
    # asked for it to answer candidates there, it must not start to.
    for number_id, number in to_bot.items():
        if number.get("webhook_override"):
            after[CANDIDATES].setdefault(number_id, False)

    # Stored before anything moves at Meta: the bot must know to keep quiet on
    # a number by the time it hears it.
    _coll().update_one({"_id": _DOC_ID}, {"$set": {**after, "updated_at": store.now(), "updated_by": by}}, upsert=True)
    for number in to_bot.values():
        try:
            give_to_bot(number)
        except graph.GraphError as err:
            # `give_back_waiting` goes on trying; the choice itself stands.
            log.warning("Could not hand number %s to the bot yet: %s", number["_id"], err.message)
            store.numbers().update_one({"_id": number["_id"]}, {"$set": {"webhook_tried_at": store.now()}})


def forget_number(number_id: str) -> None:
    """A removed number gives up its jobs, and the bot stays silent on it from then on.

    Silent rather than forgotten only where a choice was made here: its messages
    may still reach the bot, which would answer them on its own settings.
    """
    choice = chosen()
    changes: dict = {role: None for role in SINGLE if choice[role] == number_id}
    if number_id in choice[CANDIDATES]:
        changes[CANDIDATES] = {**choice[CANDIDATES], number_id: False}
    if changes:
        _coll().update_one({"_id": _DOC_ID}, {"$set": {**changes, "updated_at": store.now()}})


# --------------------------------------------------------------------------- #
#  The bot
# --------------------------------------------------------------------------- #
def _working(choice: dict) -> set[str]:
    return {number_id for number_id, on in choice[CANDIDATES].items() if on} | {
        choice[role] for role in SINGLE if choice[role]}


def give_back_waiting() -> None:
    """Hand the bot the numbers with a job whose messages still come here.

    One Meta would not move when it was chosen, or one connected again since,
    which points it here afresh. Two small reads when there is nothing to do.
    """
    working = sorted(_working(chosen()))
    if not working:
        return
    waiting = {
        "_id": {"$in": working}, "status": store.STATUS_CONNECTED, "webhook_override": True,
        "$or": [{"webhook_tried_at": {"$exists": False}}, {"webhook_tried_at": {"$lt": store.now() - RETRY}}],
    }
    for number in list(store.numbers().find(waiting)):
        store.numbers().update_one({"_id": number["_id"]}, {"$set": {"webhook_tried_at": store.now()}})
        try:
            give_to_bot(number)
        except graph.GraphError as err:
            log.warning("Could not hand number %s to the bot yet: %s", number["_id"], err.message)


def for_bot() -> dict:
    """What the bot is to follow: only what was chosen here, and the access for the numbers with a job."""
    choice = chosen()
    tokens = {}
    for number in store.numbers().find({"_id": {"$in": sorted(_working(choice))}}):
        token = store.token_for(number) if number.get("status") != store.STATUS_REMOVED else None
        if token:
            tokens[number["_id"]] = token
    return {**choice, "tokens": tokens}
