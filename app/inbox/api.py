"""The inbox's routes: Meta's webhook, and what the Inbox screen reads and does.

    GET/POST /webhooks/whatsapp              Meta's callback (no session; signed by Meta)

    GET    /whatsapp/inbox-lines             the numbers the bot passes on      (service key)
    POST   /whatsapp/inbox-events            the bot's copy of their webhooks   (service key)
    GET    /whatsapp/bot-lines               what each number does for the bot  (service key)

    GET    /api/inbox/config                 what this deployment can do
    GET    /api/inbox/unread                 how many chats are waiting on this account
    GET    /api/inbox/numbers                the numbers this account may read
    POST   /api/inbox/numbers                connect a number by its ids and a token   (admin)
    POST   /api/inbox/numbers/signup         finish Meta's Embedded Signup             (admin)
    PATCH  /api/inbox/numbers/{id}           label, owner, who else may use it         (admin)
    DELETE /api/inbox/numbers/{id}           stop using a number; `purge` its chats    (admin)
    POST   /api/inbox/numbers/{id}/sync      ask a phone for its contacts and chats    (admin)
    GET    /api/inbox/lines                  what each number does for the bot         (admin)
    PUT    /api/inbox/lines                  change it                                 (admin)

    GET    /api/inbox/chats                  chat list, newest first
    GET    /api/inbox/chats/{id}             one chat
    PATCH  /api/inbox/chats/{id}             assign, close, reopen
    POST   /api/inbox/chats/{id}/read        mark read
    POST   /api/inbox/chats/{id}/candidate   link or unlink a CRM candidate
    GET    /api/inbox/chats/{id}/messages    a page of the conversation
    POST   /api/inbox/chats/{id}/messages    reply
    POST   /api/inbox/messages/{id}/retry    send a failed reply again
    GET    /api/inbox/messages/{id}/media    the photo, document or voice note

Reading is by number: an administrator reads every number, everyone else the
numbers they own or were given. A chat on a number you cannot read does not
exist as far as these routes are concerned (404, never 403).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from datetime import datetime
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import PlainTextResponse, Response
from pydantic import BaseModel, Field

from app.api.routes import require_admin, require_page, require_service_key, users
from app.config import settings
from app.inbox import events, graph, lines, outbound, people, store
from app.logging_config import get_logger

log = get_logger(__name__)

hooks = APIRouter(tags=["inbox"])
relay = APIRouter(tags=["inbox"])
router = APIRouter(prefix="/api/inbox", tags=["inbox"])

inbox_user = require_page("inbox")

#: Meta's own payloads top out at a few megabytes; nothing larger is one.
MAX_WEBHOOK_BYTES = 8 * 1024 * 1024

#: Types a browser may show in place. Anything else is handed over as a
#: download, so a file somebody sent can never run as a page on this origin.
_INLINE_TYPES = re.compile(r"^(image/(jpeg|png|webp|gif)|audio/.+|video/.+|application/pdf)$")


# --------------------------------------------------------------------------- #
#  Meta's webhook
# --------------------------------------------------------------------------- #
def _signed(raw: bytes, header: Optional[str], secret: str) -> bool:
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[7:].strip().lower())


@hooks.get("/webhooks/whatsapp", include_in_schema=False)
def verify_webhook(
    mode: str = Query(default="", alias="hub.mode"),
    token: str = Query(default="", alias="hub.verify_token"),
    challenge: str = Query(default="", alias="hub.challenge"),
) -> PlainTextResponse:
    """Meta's one-time check that this URL is ours: echo the challenge back."""
    expected = settings.whatsapp_webhook_verify_token
    if not expected or mode != "subscribe" or not hmac.compare_digest(token.encode(), expected.encode()):
        raise HTTPException(status_code=403, detail="Verification failed")
    return PlainTextResponse(challenge)


@hooks.post("/webhooks/whatsapp", include_in_schema=False)
async def receive_webhook(request: Request, background: BackgroundTasks) -> dict:
    """Write down what Meta sent, answer, and only then work on it.

    Meta waits a few seconds for the answer and resends when it does not get
    one, so nothing slow happens before the return: no Graph call, no file
    download, no lookups. The stored copy is what makes that safe.
    """
    secret = settings.whatsapp_app_secret
    if not secret:
        raise HTTPException(status_code=503, detail="The WhatsApp inbox is not configured")
    raw = await request.body()
    if len(raw) > MAX_WEBHOOK_BYTES:
        raise HTTPException(status_code=413, detail="Payload too large")
    if not _signed(raw, request.headers.get("x-hub-signature-256"), secret):
        raise HTTPException(status_code=401, detail="Bad signature")
    try:
        body = raw.decode("utf-8")
    except UnicodeDecodeError as err:
        raise HTTPException(status_code=400, detail="Not UTF-8") from err
    event_id = await run_in_threadpool(events.store_event, body)
    background.add_task(dispatch, event_id)
    return {"received": True}


def _queued(event_id: str) -> bool:
    """Hand the event to a Celery worker, when there is one."""
    try:
        from app.tasks.health import workers_online

        if not workers_online():
            return False
        from app.inbox.tasks import process_inbox_event

        process_inbox_event.delay(event_id)
        return True
    except Exception as err:  # noqa: BLE001 - no broker is a supported deployment
        log.debug("Could not queue inbox event %s (%s); processing it here", event_id, err)
        return False


def dispatch(event_id: str) -> None:
    """Work on a stored webhook. Runs after Meta has its answer, so it never raises.

    Anything that goes wrong here is already recoverable: the event is stored,
    `process_event` records its own failures, and the sweep comes back for
    both the event and any file that could not be fetched.
    """
    try:
        if _queued(event_id):
            return
        events.process_event(event_id)
        events.fetch_pending_media()
    except Exception as err:  # noqa: BLE001
        log.warning("Inbox event %s was left for the sweep: %s", event_id, err)


# --------------------------------------------------------------------------- #
#  The bot's copy
# --------------------------------------------------------------------------- #
#  A Meta app has one callback address. Where the app is the WhatsApp bot's,
#  that address is the bot, and a number the bot works on (the line agents send
#  CVs to, say) cannot be pointed here instead without the bot going deaf on
#  it. So for those numbers nothing is moved at Meta: the bot goes on receiving
#  every webhook and hands this inbox a copy of the ones for its numbers, over
#  the service key the two already share. Both then see the same line.
@relay.get("/whatsapp/inbox-lines")
def inbox_lines(_service: None = Depends(require_service_key)) -> dict:
    """The numbers whose webhooks the bot should pass on.

    The bot asks about once a minute, which is also how the inbox knows the bot
    is there (`store.relay_alive`).
    """
    store.note_relay_seen()
    rows = list(store.numbers().find({"status": {"$ne": store.STATUS_REMOVED}}, {"waba_id": 1}))
    return {
        "phone_number_ids": sorted(str(row["_id"]) for row in rows),
        "waba_ids": sorted({str(row["waba_id"]) for row in rows if row.get("waba_id")}),
    }


@relay.get("/whatsapp/bot-lines")
def bot_lines(
    candidates: str = Query(default="", max_length=4000),
    attendance: str = Query(default="", max_length=40),
    agents: str = Query(default="", max_length=40),
    alerts: str = Query(default="", max_length=40),
    redirect: str = Query(default="", max_length=1000),
    agent_templates: str = Query(default="", max_length=2000),
    alert_templates: str = Query(default="", max_length=4000),
    _service: None = Depends(require_service_key),
) -> dict:
    """What an administrator chose for each number; the bot says what its own settings are as it asks."""
    lines.note_bot(
        candidates=candidates, attendance=attendance, agents=agents, alerts=alerts, redirect=redirect,
        agent_templates=agent_templates, alert_templates=alert_templates,
    )
    lines.give_back_waiting()
    return lines.for_bot()


@relay.post("/whatsapp/inbox-events")
async def receive_bot_copy(
    request: Request,
    background: BackgroundTasks,
    _service: None = Depends(require_service_key),
) -> dict:
    """Take a delivery the bot passed on: keep our numbers' part, answer, then work on it.

    The same as Meta's own webhook from the stored copy onwards, so a message
    that reaches the inbox both ways is still filed once.
    """
    raw = await request.body()
    if len(raw) > MAX_WEBHOOK_BYTES:
        raise HTTPException(status_code=413, detail="Payload too large")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as err:
        raise HTTPException(status_code=400, detail="Not JSON") from err
    ours = await run_in_threadpool(events.only_ours, payload)
    if ours is None:
        return {"received": True, "kept": False}
    event_id = await run_in_threadpool(events.store_event, json.dumps(ours, separators=(",", ":")))
    background.add_task(dispatch, event_id)
    return {"received": True, "kept": True}


def _direct_ready() -> bool:
    """Whether Meta itself can deliver here: its signature can be checked and its handshake answered."""
    return bool(settings.whatsapp_app_secret and settings.whatsapp_webhook_verify_token)


# --------------------------------------------------------------------------- #
#  Shared lookups
# --------------------------------------------------------------------------- #
def _number_or_404(number_id: str, user: dict) -> dict:
    number = store.numbers().find_one({"_id": number_id})
    if not number or not store.can_use(number, user):
        raise HTTPException(status_code=404, detail="Number not found")
    if number.get("status") == store.STATUS_REMOVED and not store.is_admin(user):
        raise HTTPException(status_code=404, detail="Number not found")
    return number


def _chat_or_404(chat_id: str, user: dict) -> tuple[dict, dict]:
    chat = store.chats().find_one({"_id": chat_id})
    if not chat:
        raise HTTPException(status_code=404, detail="Chat not found")
    try:
        number = _number_or_404(chat["phone_number_id"], user)
    except HTTPException as err:
        raise HTTPException(status_code=404, detail="Chat not found") from err
    return chat, number


def _people(number: dict, user: dict) -> list[dict]:
    """Who a chat on this number can be given to."""
    ids = list(dict.fromkeys([*store.audience(number), user["id"]]))
    found = []
    for user_id in ids:
        person = users.get(user_id)
        if person and person.active:
            found.append({"id": person.id, "name": person.name or person.email})
    return sorted(found, key=lambda row: row["name"].lower())


def _public_chats(rows: list[dict], numbers_by_id: dict[str, dict]) -> list[dict]:
    summaries = store.candidate_summaries(row.get("candidate_id") for row in rows)
    who = people.directory()
    return [
        store.public_chat(row, numbers_by_id[row["phone_number_id"]], summaries.get(row.get("candidate_id") or ""), who)
        for row in rows
    ]


def _refused(err: outbound.SendRefused) -> HTTPException:
    return HTTPException(status_code=409, detail={"code": err.code, "message": err.message, **err.extra})


def _graph_failed(err: graph.GraphError, doing: str) -> HTTPException:
    return HTTPException(status_code=502, detail=f"Meta refused to {doing}: {err.message}")


#: A number Meta knows about is not necessarily one its API can use. A phone on
#: the WhatsApp Business app shows up in the business's Meta account with an id
#: of its own long before anybody links the app to the API, and until that is
#: done Meta delivers none of its chats and refuses to hand over its history.
NOT_LINKED_PHONE = (
    "This number is on the WhatsApp Business app, but the app has not been linked to WhatsApp's API yet, "
    "so none of its chats can reach the CRM. Link it with Connect with WhatsApp: enter this number there, "
    "then on the phone tap Connect in the message from Facebook and confirm."
)
NOT_LINKED_LINE = (
    "This number is not registered on WhatsApp's Cloud API yet, so it cannot send or receive there. "
    "Register it in WhatsApp Manager, then connect it again."
)


#: Saving a number while nothing can reach this server would put it in the list
#: looking connected, with its chats arriving nowhere and nothing to say why.
CANNOT_RECEIVE = (
    "This server cannot receive WhatsApp messages yet, so a number connected now would stay empty. "
    "Either the WhatsApp bot has to be passing messages on to the CRM, which it is not doing at the moment, "
    "or the server needs the Meta app's secret and a webhook verify word "
    "(WHATSAPP_APP_SECRET, WHATSAPP_WEBHOOK_VERIFY_TOKEN) with Meta's webhook pointed at /webhooks/whatsapp."
)
BOT_WOULD_ANSWER = (
    "This number's WhatsApp account is not connected to the Meta app yet. Connecting it from here would put "
    "its chats in front of the WhatsApp bot, which answers whatever reaches it. Set "
    "WHATSAPP_WEBHOOK_OVERRIDE_URL on the server first, so that this number's chats come to the CRM alone."
)
UNKNOWN_APP = (
    "Meta would not say which app this token belongs to, so the CRM cannot tell whether the WhatsApp bot "
    "is already listening to this account. Set WHATSAPP_APP_ID on the server and try again."
)
#: Meta hands a phone's earlier chats over once, and only in the first 24 hours
#: after the phone is linked to its API. A phone that was linked before it was
#: added here (to the bot, say) is past that, whatever else is true of it.
HISTORY_REFUSED = (
    "WhatsApp would not hand over this phone's earlier chats. It does that once only, in the first 24 hours "
    "after a phone is linked to its API, and this phone was linked before that or has been asked already. "
    "New messages are not affected. To get the earlier chats, the owner disconnects the phone in the WhatsApp "
    "Business app (Settings, Account, Business Platform), the phone is linked again, and this is asked again "
    "within a day."
)
#: Meta's codes for "ask again later": rate limits and its own outages. A
#: refusal with any other code is an answer, and asking again gets the same one.
_ASK_AGAIN = frozenset({1, 2, 4, 17, 32, 613, 80007, 130429, 131000, 131016, 131048, 131056, 133004, 133016})
#: What Meta said of the agent line on 2026-12-11, weeks after it was linked:
#: "This API is only available to WhatsApp Business App phone numbers onboarded
#: on to WhatsApp Business Platform". Its documentation does not list that
#: sentence or a code for it, so it is known by its words as well.
_NOT_FOR_THIS_PHONE = "only available to whatsapp business app phone numbers"


def _refused_for_good(err: graph.GraphError) -> bool:
    """Whether Meta turned a request down on its merits, rather than failing to take it."""
    if _NOT_FOR_THIS_PHONE in (err.message or "").lower():
        return True
    return err.status is not None and 400 <= err.status < 500 and err.code not in _ASK_AGAIN and err.code != 190


def _platform(info: dict) -> str:
    return str(info.get("platform_type") or "")


def _not_linked(info: dict) -> Optional[str]:
    """Why Meta's API cannot use this number, or None when it can or Meta does not say."""
    platform = _platform(info)
    if not platform or platform == store.PLATFORM_CLOUD:
        return None
    return NOT_LINKED_PHONE if info.get("is_on_biz_app") else NOT_LINKED_LINE


# --------------------------------------------------------------------------- #
#  Configuration and numbers
# --------------------------------------------------------------------------- #
def _signup_missing() -> list[str]:
    """The server settings Connect with WhatsApp still needs, by name.

    The Meta app's id, secret and sign-up configuration, always. Where the app
    is the WhatsApp bot's, also an address of this server's own to route a newly
    linked phone to: without one its chats would go to the bot, which answers
    whatever reaches it. This is asked before the button is offered, because by
    the time the server hears of a sign-up the phone has already been linked.
    """
    needed = [
        ("WHATSAPP_APP_ID", settings.whatsapp_app_id),
        ("WHATSAPP_APP_SECRET", settings.whatsapp_app_secret),
        ("WHATSAPP_EMBEDDED_SIGNUP_CONFIG_ID", settings.whatsapp_embedded_signup_config_id),
    ]
    if store.relay_known():
        needed += [
            ("WHATSAPP_WEBHOOK_VERIFY_TOKEN", settings.whatsapp_webhook_verify_token),
            ("WHATSAPP_WEBHOOK_OVERRIDE_URL", settings.whatsapp_webhook_override_url.strip()),
        ]
    return [name for name, value in needed if not value]


@router.get("/config")
def inbox_config(user: dict = Depends(inbox_user)) -> dict:
    manage = store.is_admin(user)
    missing = _signup_missing() if manage else []
    signup = None
    if manage and not missing:
        signup = {
            "app_id": settings.whatsapp_app_id,
            "config_id": settings.whatsapp_embedded_signup_config_id,
            "graph_version": settings.whatsapp_graph_version,
        }
    relayed = store.relay_alive()
    return {
        "can_manage": manage,
        # Whether a message can reach this server at all: from Meta itself, or
        # as the bot's copy. False means every number stays empty, whatever its
        # own status says.
        "webhook_ready": _direct_ready() or relayed,
        # True while the WhatsApp bot is passing the inbox's numbers on, and
        # whether it ever has: a bot that went quiet is a different thing to
        # tell an administrator than a server nobody set up.
        "relay": relayed if manage else None,
        "relay_known": store.relay_known() if manage else None,
        "webhook_path": "/webhooks/whatsapp" if manage else None,
        # True when the Meta app is shared with the bot and each number is
        # routed here by its own callback override.
        "shared_app": bool(settings.whatsapp_webhook_override_url.strip()) if manage else None,
        "signup": signup,
        # The server settings Connect with WhatsApp still needs, when it is not offered.
        "signup_missing": missing if manage else None,
    }


@router.get("/unread")
def unread_summary(user: dict = Depends(inbox_user)) -> dict:
    """How many chats are waiting on this account, for the badge on the rail.

    Waiting on *them*: unread, still open, and either theirs or nobody's. An
    administrator can read every number, and a count of every unread chat in
    the agency would be a number that never goes down.
    """
    wanted = [row["_id"] for row in store.numbers_for(user)]
    if not wanted:
        return {"chats": 0}
    return {"chats": store.chats().count_documents({
        "phone_number_id": {"$in": wanted},
        "unread_count": {"$gt": 0},
        "status": {"$ne": "closed"},
        "assigned_to": {"$in": [user["id"], None]},
    })}


@router.get("/numbers")
def list_numbers(user: dict = Depends(inbox_user)) -> dict:
    manage = store.is_admin(user)
    # Whose phone a number is, from the phone on each person's staff record,
    # so a number nobody was named the owner of is still called after the
    # person carrying it (`people.staff_name_for`).
    phones = people.staff_phones()
    items = []
    for number in store.numbers_for(user):
        row = store.public_number(number, manage=manage)
        row["staff_name"] = people.staff_name_for(number.get("display_phone_number"), phones)
        row["unread"] = sum(
            int(chat.get("unread_count") or 0)
            for chat in store.chats().find(
                {"phone_number_id": number["_id"], "unread_count": {"$gt": 0}}, {"unread_count": 1}
            )
        )
        row["people"] = _people(number, user)
        items.append(row)
    return {"items": items}


class NumberAccess(BaseModel):
    label: str = Field(default="", max_length=60)
    #: The staff member whose phone this is. Their chats start out assigned to them.
    owner_user_id: Optional[str] = None
    #: Everyone else who may read and reply on this number.
    staff_ids: list[str] = Field(default_factory=list, max_length=200)


class ManualNumber(NumberAccess):
    phone_number_id: str = Field(pattern=r"^\d{5,30}$")
    waba_id: str = Field(pattern=r"^\d{5,30}$")
    access_token: str = Field(min_length=20, max_length=1024)


class SignupNumber(NumberAccess):
    code: str = Field(min_length=10, max_length=4096)
    waba_id: str = Field(pattern=r"^\d{5,30}$")
    phone_number_id: Optional[str] = Field(default=None, pattern=r"^\d{5,30}$")


def _checked_people(owner_user_id: Optional[str], staff_ids: list[str]) -> tuple[Optional[str], str, list[str]]:
    owner_name = ""
    if owner_user_id:
        owner = users.get(owner_user_id)
        if not owner:
            raise HTTPException(status_code=422, detail="The owner is not a CRM account")
        owner_name = owner.name or owner.email
    checked = []
    for staff_id in dict.fromkeys(staff_ids):
        if staff_id == owner_user_id:
            continue
        if not users.get(staff_id):
            raise HTTPException(status_code=422, detail="One of the people given access is not a CRM account")
        checked.append(staff_id)
    return owner_user_id, owner_name, checked


def _request_phone_data(number_id: str, token: str) -> dict:
    """Ask a Business-app number for its address book and its chats.

    Meta allows each request once per connection, inside the first 24 hours.
    A refusal is recorded on the number rather than raised: the number is
    connected either way, and new messages arrive regardless. `refused` is
    Meta's answer and will not change by asking again; `failed` is a request
    that did not get through, which can be tried again.
    """
    history: dict = {"requested_at": store.now()}
    try:
        history["contacts_request_id"] = graph.request_sync(number_id, token, "smb_app_state_sync")
    except graph.GraphError as err:
        history["contacts_error"] = err.message
    try:
        history["request_id"] = graph.request_sync(number_id, token, "history")
        history["status"] = "requested"
    except graph.GraphError as err:
        history["status"] = "refused" if _refused_for_good(err) else "failed"
        history["error"] = err.message
        history["error_code"] = err.code
    store.numbers().update_one({"_id": number_id}, {"$set": {"history": history}})
    return history


def _app_of(token: str) -> str:
    """The Meta app a token speaks for, which is the app a subscription is made for.

    Asked of Meta, with the server's own setting as the fallback: a server that
    was never told its app id still has to know whose subscription it is
    looking at before it touches one.
    """
    try:
        found = graph.token_app_id(token)
    except graph.GraphError:
        found = ""
    return found or settings.whatsapp_app_id


def _subscribe(waba_id: str, token: str, *, shared_app: bool, with_bot: bool) -> bool:
    """Have Meta send this account's webhooks to our app. True when this call did it.

    Asked before it is done, because subscribing twice is not harmless: a plain
    subscribe clears any callback override on the account, and on a Meta app
    shared with the bot that override may be what the bot runs on. So an app
    that is already subscribed is left exactly as it is.

    True only where the app was seen not to be subscribed first. That answer is
    what later lets the subscription be undone when the number is removed, and
    undoing one the bot relies on would cut the bot off from the whole account.
    Where Meta would not say, the subscription is never claimed.
    """
    app_id = _app_of(token)
    already: Optional[bool] = None
    if app_id:
        try:
            already = app_id in graph.subscribed_app_ids(waba_id, token)
        except graph.GraphError as err:
            if shared_app:
                raise _graph_failed(err, "say which apps this WhatsApp account is connected to") from err
    elif shared_app:
        raise HTTPException(status_code=503, detail=UNKNOWN_APP)
    if already:
        return False
    if with_bot and not shared_app:
        # The app is the WhatsApp bot's, and the bot answers whatever reaches
        # it. With no address to route this number to instead, subscribing
        # would hand the bot a number it has never worked on.
        if already is False:
            raise HTTPException(status_code=409, detail=BOT_WOULD_ANSWER)
        return False
    try:
        graph.subscribe_app(waba_id, token)
    except graph.GraphError as err:
        raise _graph_failed(err, "send this number's messages to the CRM") from err
    return already is False


def _connect(
    *,
    waba_id: str,
    phone_number_id: str,
    token: str,
    access: NumberAccess,
    by: dict,
    signup: bool = False,
) -> dict:
    override_url = settings.whatsapp_webhook_override_url.strip()
    if override_url and not settings.whatsapp_webhook_verify_token:
        raise HTTPException(
            status_code=503,
            detail="WHATSAPP_WEBHOOK_OVERRIDE_URL is set but WHATSAPP_WEBHOOK_VERIFY_TOKEN is not",
        )
    # Whether the Meta app is the WhatsApp bot's. Not whether the bot is up
    # right now: where a number's messages go at Meta must not depend on that.
    with_bot = store.relay_known()
    # Nothing has been spent on a number typed in by hand, so it is not saved
    # where it could never fill. A sign-up has already linked the phone and
    # used its one-time code, so that number is kept and the screen says why
    # it is empty.
    if not signup and not store.relay_alive() and not _direct_ready():
        raise HTTPException(status_code=503, detail=CANNOT_RECEIVE)
    owner_user_id, owner_name, staff_ids = _checked_people(access.owner_user_id, access.staff_ids)
    try:
        info = graph.phone_info(phone_number_id, token)
    except graph.GraphError as err:
        raise _graph_failed(err, "read that number") from err
    # Ids and a token typed in by hand cannot link a phone to the API: only the
    # sign-up on the phone does that. Saving such a number would show it as
    # connected while nothing ever arrived, so it is turned away before
    # anything is subscribed. After a sign-up the answer is taken again below,
    # because finishing the sign-up is what puts the phone on the API.
    if not signup and (reason := _not_linked(info)):
        raise HTTPException(status_code=409, detail=reason)
    subscribed_here = _subscribe(waba_id, token, shared_app=bool(override_url), with_bot=with_bot)
    # A number the bot was already hearing, and passes on, stays where it is:
    # pointing it here would take it away from the bot. Only a number that is
    # new to the app, or an app with no bot behind it, is routed here.
    route_here = bool(override_url) and (subscribed_here or not with_bot)
    if route_here:
        try:
            graph.set_number_webhook(phone_number_id, token, override_url, settings.whatsapp_webhook_verify_token)
        except graph.GraphError as err:
            # Subscribed but not routed here would send this number's chats to
            # the app's own callback, which on a shared app is the bot.
            if subscribed_here:
                try:
                    graph.unsubscribe_app(waba_id, token)
                except graph.GraphError as undo:
                    log.warning("Could not undo the subscription to WABA %s: %s", waba_id, undo.message)
            raise _graph_failed(err, "route this number's messages to the CRM") from err

    if signup and _not_linked(info):
        try:
            info = {**info, **graph.phone_info(phone_number_id, token)}
        except graph.GraphError as err:
            log.warning("Could not re-read number %s after its sign-up: %s", phone_number_id, err.message)

    kind = store.KIND_BUSINESS_APP if info.get("is_on_biz_app") else store.KIND_CLOUD_API
    existing = store.numbers().find_one({"_id": phone_number_id})
    current = store.now()
    doc = {
        "agency_id": (existing or {}).get("agency_id") or store.AGENCY_ID,
        "waba_id": waba_id,
        "display_phone_number": store.digits(info.get("display_phone_number")) or "",
        "verified_name": info.get("verified_name") or "",
        "label": access.label.strip() or (existing or {}).get("label") or info.get("verified_name") or "",
        "kind": kind,
        "platform_type": _platform(info),
        "owner_user_id": owner_user_id,
        "owner_name": owner_name,
        "staff_ids": staff_ids,
        "token_enc": store.encrypt_token(token),
        "status": store.STATUS_CONNECTED,
        "disconnect_reason": "",
        "connected_at": current,
        "connected_by": by["id"],
        "checked_at": current,
        "webhook_override": route_here or bool((existing or {}).get("webhook_override")),
        # Not `subscribed_by_inbox`, which an earlier version also set when it
        # could not tell whose subscription it was. Nothing reads that one now.
        "subscription_ours": subscribed_here or bool((existing or {}).get("subscription_ours")),
    }
    store.numbers().update_one(
        {"_id": phone_number_id},
        {"$set": doc, "$setOnInsert": {"created_at": current}},
        upsert=True,
    )
    if kind == store.KIND_BUSINESS_APP:
        _request_phone_data(phone_number_id, token)
    number = store.numbers().find_one({"_id": phone_number_id})
    return store.public_number(number, manage=True)


@router.post("/numbers", status_code=201)
def connect_number(payload: ManualNumber, user: dict = Depends(require_admin)) -> dict:
    """Connect a number whose ids and token the administrator already holds."""
    return _connect(
        waba_id=payload.waba_id,
        phone_number_id=payload.phone_number_id,
        token=payload.access_token.strip(),
        access=payload,
        by=user,
    )


@router.post("/numbers/signup", status_code=201)
def connect_number_by_signup(payload: SignupNumber, user: dict = Depends(require_admin)) -> dict:
    """Finish Embedded Signup: the browser has the code, only the server may spend it."""
    if not settings.whatsapp_app_id or not settings.whatsapp_app_secret:
        raise HTTPException(status_code=503, detail="The Meta app is not configured on this server")
    try:
        token = graph.exchange_code(payload.code)
    except graph.GraphError as err:
        raise _graph_failed(err, "complete the sign-up") from err

    phone_number_id = payload.phone_number_id
    if not phone_number_id:
        # Connecting a Business-app number names the account, not the number.
        try:
            rows = graph.waba_phone_numbers(payload.waba_id, token)
        except graph.GraphError as err:
            raise _graph_failed(err, "list that account's numbers") from err
        if len(rows) != 1:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "choose_number",
                    "message": "That WhatsApp account has more than one number. Choose which to connect."
                    if rows else "That WhatsApp account has no phone number yet.",
                    "numbers": [
                        {"id": str(row.get("id")), "phone": row.get("display_phone_number") or ""} for row in rows
                    ],
                },
            )
        phone_number_id = str(rows[0]["id"])
    return _connect(
        waba_id=payload.waba_id, phone_number_id=phone_number_id, token=token, access=payload, by=user, signup=True,
    )


@router.patch("/numbers/{number_id}")
def update_number(number_id: str, payload: NumberAccess, user: dict = Depends(require_admin)) -> dict:
    number = _number_or_404(number_id, user)
    owner_user_id, owner_name, staff_ids = _checked_people(payload.owner_user_id, payload.staff_ids)
    changes = {"owner_user_id": owner_user_id, "owner_name": owner_name, "staff_ids": staff_ids}
    if payload.label.strip():
        changes["label"] = payload.label.strip()
    store.numbers().update_one({"_id": number["_id"]}, {"$set": changes})
    fresh = store.numbers().find_one({"_id": number["_id"]})
    events._emit(fresh, {"type": "inbox_number", "number": store.public_number(fresh)})
    return store.public_number(fresh, manage=True)


class LineChoices(BaseModel):
    """Only what is sent is changed."""

    #: Whether the bot answers candidates, by number.
    candidates: dict[str, bool] = Field(default_factory=dict, max_length=100)
    #: The number for "attendance", "agents" or "alerts"; null for the bot's own setting.
    jobs: dict[str, Optional[str]] = Field(default_factory=dict, max_length=3)


@router.get("/lines")
def get_lines(_user: dict = Depends(require_admin)) -> dict:
    return lines.overview()


@router.put("/lines")
def set_lines(payload: LineChoices, user: dict = Depends(require_admin)) -> dict:
    try:
        lines.save(payload.candidates, payload.jobs, by=user["id"])
    except lines.ChoiceError as err:
        raise HTTPException(status_code=409, detail=str(err)) from err
    return lines.overview()


@router.delete("/numbers/{number_id}")
def remove_number(
    number_id: str,
    purge: bool = Query(default=False),
    user: dict = Depends(require_admin),
) -> dict:
    """Stop receiving and sending on a number. `purge` also deletes what it holds."""
    number = _number_or_404(number_id, user)
    lines.forget_number(number["_id"])
    _stop_webhooks(number)
    removed = {"chats": 0, "messages": 0}
    if purge:
        removed = events.purge_chats({"phone_number_id": number["_id"]})
        store.contacts().delete_many({"phone_number_id": number["_id"]})
        store.numbers().delete_one({"_id": number["_id"]})
    else:
        store.numbers().update_one(
            {"_id": number["_id"]},
            {"$set": {"status": store.STATUS_REMOVED, "disconnect_reason": "Removed in the CRM",
                      "disconnected_at": store.now()},
             "$unset": {"token_enc": ""}},
        )
    return {"status": "removed", "purged": purge, **removed}


def _stop_webhooks(number: dict) -> None:
    """Stop Meta sending us a number's messages, without sending them anywhere else.

    Only a subscription this inbox is known to have made is undone, and only
    when no other connected number needs it. Where the app was already
    subscribed (a Meta app shared with the bot), the number keeps its callback
    override on purpose: clearing it would hand the number's chats to the app's
    own callback, and the bot answers whatever reaches it. Left in place they
    keep arriving here, where a removed number's events are dropped.

    "Known" matters. Unsubscribing an account the bot listens to silences the
    bot on every number in it, so a subscription is undone only where the app
    was seen not to be subscribed before this inbox subscribed it
    (`subscription_ours`). An older record's `subscribed_by_inbox` is not
    proof of that and is ignored: the worst that leaves behind is a
    subscription nobody uses.
    """
    token = store.token_for(number)
    waba_id = number.get("waba_id")
    if not token or not waba_id or not number.get("subscription_ours"):
        return
    others = store.numbers().count_documents({
        "waba_id": waba_id, "_id": {"$ne": number["_id"]}, "status": store.STATUS_CONNECTED,
    })
    if others:
        return
    try:
        graph.unsubscribe_app(waba_id, token)
    except graph.GraphError as err:
        log.info("Could not unsubscribe from WABA %s: %s", waba_id, err.message)
        return
    if number.get("webhook_override"):
        try:
            graph.clear_number_webhook(number["_id"], token)
        except graph.GraphError as err:
            log.info("Could not clear the webhook override on %s: %s", number["_id"], err.message)


def _fresh_info(number: dict, token: str) -> dict:
    """What Meta says of a saved number right now, with what that changes recorded."""
    try:
        info = graph.phone_info(number["_id"], token)
    except graph.GraphError as err:
        events.note_access_error(number, err, lookup=True)
        raise _graph_failed(err, "read that number") from err
    events.note_platform(number, info)
    return info


@router.post("/numbers/{number_id}/check")
def check_number(number_id: str, user: dict = Depends(require_admin)) -> dict:
    """Ask Meta again whether its API can use a number that it could not use before."""
    number = _number_or_404(number_id, user)
    token = store.token_for(number)
    if not token:
        raise HTTPException(status_code=409, detail="Reconnect this number first")
    if reason := _not_linked(_fresh_info(number, token)):
        raise HTTPException(status_code=409, detail=reason)
    return store.public_number(store.numbers().find_one({"_id": number["_id"]}), manage=True)


@router.post("/numbers/{number_id}/sync")
def sync_number(number_id: str, user: dict = Depends(require_admin)) -> dict:
    number = _number_or_404(number_id, user)
    token = store.token_for(number)
    if not token:
        raise HTTPException(status_code=409, detail="Reconnect this number first")
    if number.get("kind") != store.KIND_BUSINESS_APP:
        raise HTTPException(status_code=409, detail="Only a number on the WhatsApp Business app has chats to bring in")
    # Asked afresh each time: this is also how a number that was not linked a
    # moment ago is found to be linked now.
    if reason := _not_linked(_fresh_info(number, token)):
        raise HTTPException(status_code=409, detail=reason)
    history = _request_phone_data(number["_id"], token)
    if history.get("status") == "refused":
        raise HTTPException(status_code=409, detail=HISTORY_REFUSED)
    if history.get("status") == "failed":
        raise HTTPException(
            status_code=502,
            detail=f"WhatsApp could not be asked for the earlier chats just now ({history.get('error')}). "
                   "Try again in a minute.",
        )
    return store.public_number(store.numbers().find_one({"_id": number["_id"]}), manage=True)


# --------------------------------------------------------------------------- #
#  Chats
# --------------------------------------------------------------------------- #
VIEWS = ("all", "mine", "unassigned", "unread", "closed")


@router.get("/chats")
def list_chats(
    number: Optional[str] = Query(default=None),
    view: str = Query(default="all"),
    q: str = Query(default="", max_length=80),
    before: Optional[datetime] = Query(default=None),
    limit: int = Query(default=40, ge=1, le=100),
    user: dict = Depends(inbox_user),
) -> dict:
    if view not in VIEWS:
        raise HTTPException(status_code=422, detail=f"view must be one of {', '.join(VIEWS)}")
    allowed = {row["_id"]: row for row in store.numbers_for(user)}
    if number:
        if number not in allowed:
            raise HTTPException(status_code=404, detail="Number not found")
        wanted = [number]
    else:
        wanted = list(allowed)
    if not wanted:
        return {"items": [], "has_more": False}

    query: dict = {"phone_number_id": {"$in": wanted}, "last_message_at": {"$exists": True}}
    if view == "closed":
        query["status"] = "closed"
    else:
        query["status"] = {"$ne": "closed"}
    if view == "mine":
        query["assigned_to"] = user["id"]
    elif view == "unassigned":
        query["assigned_to"] = None
    elif view == "unread":
        query["unread_count"] = {"$gt": 0}
    if before:
        query["last_message_at"] = {"$exists": True, "$lt": before}

    text = q.strip()
    if text:
        pattern = {"$regex": re.escape(text), "$options": "i"}
        ors: list[dict] = [{"contact_name": pattern}, {"profile_name": pattern}]
        number_part = store.digits(text)
        if number_part and len(number_part) >= 3:
            ors.append({"wa_id": {"$regex": re.escape(number_part)}})
        named = [
            str(row["_id"])
            for row in store.candidates().find({"profile.full_name": pattern}, {"_id": 1}).limit(100)
        ]
        if named:
            ors.append({"candidate_id": {"$in": named}})
        query["$or"] = ors

    rows = list(store.chats().find(query).sort("last_message_at", -1).limit(limit + 1))
    return {"items": _public_chats(rows[:limit], allowed), "has_more": len(rows) > limit}


@router.get("/chats/{chat_id}")
def get_chat(chat_id: str, user: dict = Depends(inbox_user)) -> dict:
    chat, number = _chat_or_404(chat_id, user)
    return _public_chats([chat], {number["_id"]: number})[0]


class ChatChange(BaseModel):
    #: Present and null means "nobody"; absent means "leave it".
    assigned_to: Optional[str] = None
    status: Optional[str] = Field(default=None, pattern="^(open|closed)$")


def _announce_chat(chat_id: str, number: dict) -> dict:
    payload = events.chat_payload(chat_id, number)
    events._emit(number, {"type": "inbox_chat", "chat_id": chat_id, "chat": payload})
    return payload


@router.patch("/chats/{chat_id}")
def update_chat(chat_id: str, payload: ChatChange, user: dict = Depends(inbox_user)) -> dict:
    chat, number = _chat_or_404(chat_id, user)
    changes: dict = {}
    if "assigned_to" in payload.model_fields_set:
        if payload.assigned_to:
            person = users.get(payload.assigned_to)
            if not person or not person.active or not store.can_use(number, person.to_public()):
                raise HTTPException(status_code=422, detail="That person cannot use this WhatsApp number")
            changes.update({"assigned_to": person.id, "assigned_name": person.name or person.email})
        else:
            changes.update({"assigned_to": None, "assigned_name": ""})
    if payload.status:
        changes["status"] = payload.status
    if changes:
        changes["updated_at"] = store.now()
        store.chats().update_one({"_id": chat["_id"]}, {"$set": changes})
    return _announce_chat(chat["_id"], number)


@router.post("/chats/{chat_id}/read")
def mark_read(chat_id: str, user: dict = Depends(inbox_user)) -> dict:
    chat, number = _chat_or_404(chat_id, user)
    if int(chat.get("unread_count") or 0):
        store.chats().update_one({"_id": chat["_id"]}, {"$set": {"unread_count": 0}})
        return _announce_chat(chat["_id"], number)
    return _public_chats([chat], {number["_id"]: number})[0]


class CandidateLink(BaseModel):
    candidate_id: Optional[str] = Field(default=None, max_length=64)


@router.post("/chats/{chat_id}/candidate")
def link_chat_candidate(chat_id: str, payload: CandidateLink, user: dict = Depends(inbox_user)) -> dict:
    """Say which candidate this chat is with, or that it is none of them."""
    chat, number = _chat_or_404(chat_id, user)
    if payload.candidate_id:
        if payload.candidate_id not in store.candidate_summaries([payload.candidate_id]):
            raise HTTPException(status_code=404, detail="Candidate not found")
        store.chats().update_one({"_id": chat["_id"]}, {"$set": {"candidate_id": payload.candidate_id}})
    else:
        store.chats().update_one({"_id": chat["_id"]}, {"$unset": {"candidate_id": ""}})
    return _announce_chat(chat["_id"], number)


# --------------------------------------------------------------------------- #
#  Messages
# --------------------------------------------------------------------------- #
def _older_than(message: dict) -> dict:
    return {"$or": [{"ts": {"$lt": message["ts"]}}, {"ts": message["ts"], "seq": {"$lt": message["seq"]}}]}


def _newer_than(message: dict) -> dict:
    return {"$or": [{"ts": {"$gt": message["ts"]}}, {"ts": message["ts"], "seq": {"$gt": message["seq"]}}]}


@router.get("/chats/{chat_id}/messages")
def list_messages(
    chat_id: str,
    before: Optional[str] = Query(default=None, description="A message id: return the page older than it"),
    after: Optional[str] = Query(default=None, description="A message id: return what came after it"),
    limit: int = Query(default=50, ge=1, le=200),
    user: dict = Depends(inbox_user),
) -> dict:
    """A page of one conversation, oldest first.

    With neither marker, the newest page. `after` is how a screen that lost its
    connection catches up without reloading the conversation.
    """
    chat, _number = _chat_or_404(chat_id, user)
    query: dict = {"chat_id": chat["_id"]}
    if after:
        anchor = store.messages().find_one({"_id": after, "chat_id": chat["_id"]})
        if anchor:
            query.update(_newer_than(anchor))
        rows = list(store.messages().find(query).sort([("ts", 1), ("seq", 1)]).limit(limit + 1))
        return {"items": [store.public_message(row) for row in rows[:limit]], "has_more": len(rows) > limit}
    if before:
        anchor = store.messages().find_one({"_id": before, "chat_id": chat["_id"]})
        if anchor:
            query.update(_older_than(anchor))
    rows = list(store.messages().find(query).sort([("ts", -1), ("seq", -1)]).limit(limit + 1))
    page = list(reversed(rows[:limit]))
    return {"items": [store.public_message(row) for row in page], "has_more": len(rows) > limit}


class Reply(BaseModel):
    text: str = Field(min_length=1, max_length=outbound.MAX_TEXT)
    #: The newest message on the sender's screen, so a reply written without
    #: seeing somebody else's is stopped instead of doubling it.
    seen: Optional[str] = Field(default=None, max_length=64)


@router.post("/chats/{chat_id}/messages", status_code=201)
def send_message(chat_id: str, payload: Reply, user: dict = Depends(inbox_user)) -> dict:
    chat, number = _chat_or_404(chat_id, user)
    try:
        message = outbound.send_text(chat, number, user, payload.text, seen=payload.seen)
    except outbound.SendRefused as err:
        raise _refused(err) from err
    return store.public_message(message)


def _message_or_404(message_id: str, user: dict) -> tuple[dict, dict, dict]:
    message = store.messages().find_one({"_id": message_id})
    if not message:
        raise HTTPException(status_code=404, detail="Message not found")
    try:
        chat, number = _chat_or_404(message["chat_id"], user)
    except HTTPException as err:
        raise HTTPException(status_code=404, detail="Message not found") from err
    return message, chat, number


@router.post("/messages/{message_id}/retry")
def retry_message(message_id: str, user: dict = Depends(inbox_user)) -> dict:
    message, chat, number = _message_or_404(message_id, user)
    try:
        return store.public_message(outbound.retry(message, chat, number))
    except outbound.SendRefused as err:
        raise _refused(err) from err


@router.get("/messages/{message_id}/media")
def message_media(message_id: str, user: dict = Depends(inbox_user)) -> Response:
    from app.storage.factory import get_storage_backend

    message, _chat, _number = _message_or_404(message_id, user)
    media = message.get("media") or {}
    if media.get("state") != "stored" or not media.get("storage_key"):
        raise HTTPException(status_code=404, detail="This file is not available")
    try:
        data = get_storage_backend(media.get("storage_backend") or None).load(media["storage_key"])
    except Exception as err:  # noqa: BLE001 - a missing object, whatever the backend calls it
        raise HTTPException(status_code=404, detail="This file is not available") from err
    mime = media.get("mime_type") or "application/octet-stream"
    name = media.get("filename") or f"whatsapp-{message_id[:8]}"
    disposition = "inline" if _INLINE_TYPES.match(mime) else "attachment"
    return Response(
        content=data,
        media_type=mime,
        headers={
            # RFC 5987, so a filename in Tamil or Arabic survives the header.
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(name, safe='')}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=3600",
        },
    )
