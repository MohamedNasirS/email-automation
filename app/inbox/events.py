"""What a webhook from Meta turns into.

The webhook route does one thing with a payload: `store_event`, then it answers
Meta. Everything else happens here, afterwards, from the stored copy, and all of
it can be run twice without harm:

* a message is filed once, on WhatsApp's own id for it (`wamid`);
* a delivery report only ever moves a message forward;
* an unread count goes up only for a message that was actually new.

That is what lets a failed or interrupted event simply be run again by `sweep`.

Six kinds of change arrive, per number:

    messages             what a person wrote to the number, and delivery reports
    smb_message_echoes   what the number's owner sent from the WhatsApp Business
                         app on their phone
    bot_message_echoes   what the WhatsApp bot sent on the number. Not Meta's:
                         Meta sends an app no copy of its own messages, so the
                         bot hands them over itself (`sent.py`)
    history              the chats already on that phone when it was connected
    smb_app_state_sync   the names in that phone's address book
    account_update       the number was disconnected, or came back
"""
from __future__ import annotations

import json
import mimetypes
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from pymongo import ReturnDocument
from pymongo.errors import BulkWriteError, DuplicateKeyError

from app.config import settings
from app.db.users import ADMIN_ROLE
from app.inbox import graph, people, sent, store
from app.logging_config import get_logger

log = get_logger(__name__)

#: A worker that died mid-event holds its claim this long before it is retaken.
STALE_CLAIM = timedelta(minutes=5)
#: How long `sweep` leaves a new event to whoever was told to process it.
PENDING_GRACE = timedelta(seconds=20)
MAX_EVENT_ATTEMPTS = 6
MAX_MEDIA_ATTEMPTS = 4

MEDIA_TYPES = ("image", "video", "audio", "document", "sticker")

#: Meta's code for "the business chose not to share its chat history".
HISTORY_DECLINED = 2593109

#: The change the WhatsApp bot makes up for what it sent. Not one of Meta's
#: fields, and in Meta's envelope all the same, so that it is stored, retried
#: and filed once exactly like everything else that arrives.
BOT_ECHOES = "bot_message_echoes"


# --------------------------------------------------------------------------- #
#  Live updates
# --------------------------------------------------------------------------- #
def publish(event: dict) -> None:
    """Hand an update to the open browsers. A seam: tests replace it."""
    from app.api.websocket import publish_event

    publish_event(event)


def _emit(number: dict, payload: dict) -> None:
    try:
        publish({
            **payload,
            "channel": "inbox",
            "number_id": number["_id"],
            "target_user_ids": store.audience(number),
            "target_role": ADMIN_ROLE,
        })
    except Exception as err:  # noqa: BLE001 - a missed push is caught up on the next read
        log.debug("Could not push an inbox update: %s", err)


def chat_payload(chat_id: str, number: dict) -> Optional[dict]:
    chat = store.chats().find_one({"_id": chat_id})
    if not chat:
        return None
    candidate = None
    if chat.get("candidate_id"):
        candidate = store.candidate_summaries([chat["candidate_id"]]).get(chat["candidate_id"])
    return store.public_chat(chat, number, candidate, people.directory())


def emit_message(number: dict, message: dict, *, live: bool = True) -> None:
    _emit(number, {
        "type": "inbox_message",
        "chat_id": message["chat_id"],
        "message": store.public_message(message),
        "chat": chat_payload(message["chat_id"], number),
        "live": live,
    })


# --------------------------------------------------------------------------- #
#  The stored copy of each webhook
# --------------------------------------------------------------------------- #
def store_event(body: str) -> str:
    """Keep what Meta sent, exactly as sent. Returns the id to process it by."""
    event_id = uuid.uuid4().hex
    store.events().insert_one({
        "_id": event_id,
        "received_at": store.now(),
        # Arrival order, finer than Meta's one-second timestamps: two messages
        # sent in the same second are shown in the order they reached us.
        "received_ns": time.time_ns(),
        "state": "pending",
        "attempts": 0,
        # When `sweep` may take it: after whoever was told about it has had
        # their chance, and later still each time it fails.
        "due_at": store.now() + PENDING_GRACE,
        "body": body,
    })
    return event_id


def only_ours(payload) -> Optional[dict]:
    """A delivery cut down to the numbers this inbox holds. None when none of it is.

    For what the bot passes on. The stored copy of a delivery is kept for two
    weeks, and the bot's Meta app hears every number the agency runs, so
    anything about a number this CRM was never given is dropped before it is
    stored rather than ignored afterwards.
    """
    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        return None
    rows = list(store.numbers().find({"status": {"$ne": store.STATUS_REMOVED}}, {"waba_id": 1}))
    phones = {str(row["_id"]) for row in rows}
    accounts = {str(row["waba_id"]) for row in rows if row.get("waba_id")}
    entries = []
    for entry in payload.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        kept = []
        for change in entry.get("changes") or []:
            if not isinstance(change, dict):
                continue
            value = change.get("value") if isinstance(change.get("value"), dict) else {}
            if change.get("field") == "account_update":
                info = value.get("waba_info") if isinstance(value.get("waba_info"), dict) else {}
                if str(info.get("waba_id") or entry.get("id") or "") in accounts:
                    kept.append(change)
                continue
            metadata = value.get("metadata") if isinstance(value.get("metadata"), dict) else {}
            if str(metadata.get("phone_number_id") or "") in phones:
                kept.append(change)
        if kept:
            entries.append({**entry, "changes": kept})
    return {**payload, "entry": entries} if entries else None


def _claim(event_id: str) -> Optional[dict]:
    current = store.now()
    return store.events().find_one_and_update(
        {
            "_id": event_id,
            "$or": [
                {"state": "pending"},
                {"state": "processing", "claimed_at": {"$lt": current - STALE_CLAIM}},
            ],
        },
        {"$set": {"state": "processing", "claimed_at": current}, "$inc": {"attempts": 1}},
        return_document=ReturnDocument.AFTER,
    )


def process_event(event_id: str) -> bool:
    """Work through one stored webhook. False when it was not ours to take, or failed."""
    event = _claim(event_id)
    if not event:
        return False
    try:
        handle(json.loads(event["body"]), received_ns=int(event.get("received_ns") or time.time_ns()))
    except Exception as err:  # noqa: BLE001 - anything at all means "try it again"
        log.exception("Inbox event %s failed (attempt %s)", event_id, event.get("attempts"))
        attempts = int(event.get("attempts") or 0)
        store.events().update_one(
            {"_id": event_id},
            {"$set": {
                "state": "failed" if attempts >= MAX_EVENT_ATTEMPTS else "pending",
                "error": f"{type(err).__name__}: {err}"[:500],
                "due_at": store.now() + timedelta(seconds=min(60 * attempts, 600)),
            }},
        )
        return False
    current = store.now()
    store.events().update_one(
        {"_id": event_id},
        {"$set": {"state": "done", "done_at": current, "expire_at": current + store.EVENT_RETENTION},
         "$unset": {"error": ""}},
    )
    return True


def sweep(limit: int = 200) -> dict:
    """Run whatever was left behind: events nobody finished, files not yet fetched.

    And, a few people at a time, the WhatsApp bot's messages from before it
    handed the inbox a copy of each (`bot_history`).
    """
    current = store.now()
    waiting = store.events().find(
        {"$or": [
            {"state": "pending", "due_at": {"$lt": current}},
            {"state": "processing", "claimed_at": {"$lt": current - STALE_CLAIM}},
        ]},
        {"_id": 1},
    ).sort("received_at", 1).limit(limit)
    done = sum(1 for row in list(waiting) if process_event(row["_id"]))
    swept = {"events": done, "media": fetch_pending_media(), "numbers": check_numbers()}
    try:
        from app.inbox import bot_history  # it files through this module

        swept["bot_history"] = bot_history.backfill()
    except Exception as err:  # noqa: BLE001 - the inbox's own work comes first; the next sweep tries again
        log.warning("Could not bring in the WhatsApp bot's earlier messages: %s", err)
        swept["bot_history"] = 0
    return swept


# --------------------------------------------------------------------------- #
#  Is each number still ours to use?
# --------------------------------------------------------------------------- #
#: How often a connected number is asked about.
NUMBER_CHECK_EVERY = timedelta(hours=6)
NUMBER_FIRST_CHECK = timedelta(minutes=10)
#: Meta's codes for "this token does not work any more".
_TOKEN_GONE = frozenset({190})
#: The same, plus what a lookup of the number itself answers once access to it
#: was withdrawn. Not used for a send, where 100 only means a bad parameter.
_ACCESS_GONE = frozenset({190, 10, 200, 100})


def note_access_error(number: dict, err: graph.GraphError, *, lookup: bool = False) -> bool:
    """Mark a number disconnected when Meta says our access to it is gone."""
    if err.code not in (_ACCESS_GONE if lookup else _TOKEN_GONE):
        return False
    changed = store.numbers().update_one(
        {"_id": number["_id"], "status": store.STATUS_CONNECTED},
        {"$set": {
            "status": store.STATUS_DISCONNECTED,
            "disconnect_reason": "ACCESS_LOST",
            "disconnected_at": store.now(),
        }},
    )
    if changed.modified_count:
        log.warning("WhatsApp number %s is no longer reachable with its token (Meta code %s)", number["_id"], err.code)
        fresh = store.numbers().find_one({"_id": number["_id"]}) or number
        _emit(fresh, {"type": "inbox_number", "number": store.public_number(fresh)})
    return True


def note_platform(number: dict, info: dict) -> None:
    """Record whether Meta's API can use this number, and say so if that changed."""
    platform = str(info.get("platform_type") or "")
    if number.get("platform_type") == platform:
        return
    store.numbers().update_one({"_id": number["_id"]}, {"$set": {"platform_type": platform}})
    fresh = store.numbers().find_one({"_id": number["_id"]}) or number
    if store.api_linked(fresh) != store.api_linked(number):
        _emit(fresh, {"type": "inbox_number", "number": store.public_number(fresh)})


def check_numbers(limit: int = 5) -> int:
    """Ask Meta about the connected numbers nobody has asked about lately.

    A disconnection is normally announced by the `account_update` webhook, but
    Meta delivers that one to the app's own callback only. On a Meta app shared
    with the bot it never arrives here, so each number is asked directly: a
    number whose owner removed the connection on their phone would otherwise
    look connected until somebody's reply failed.
    """
    current = store.now()
    due = list(store.numbers().find({
        "status": store.STATUS_CONNECTED,
        "$or": [
            {"checked_at": {"$exists": False}},
            {"checked_at": {"$lt": current - NUMBER_CHECK_EVERY}},
            # A number saved before the inbox recorded whether Meta's API can
            # use it is asked soon rather than in six hours; the short wait is
            # so that a Meta outage is not answered with a call every sweep.
            {"platform_type": {"$exists": False}, "checked_at": {"$lt": current - NUMBER_FIRST_CHECK}},
        ],
    }).limit(limit))
    for number in due:
        store.numbers().update_one({"_id": number["_id"]}, {"$set": {"checked_at": current}})
        token = store.token_for(number)
        if not token:
            continue
        try:
            info = graph.phone_info(number["_id"], token)
        except graph.GraphError as err:
            note_access_error(number, err, lookup=True)
            continue
        note_platform(number, info)
    return len(due)


# --------------------------------------------------------------------------- #
#  Reading one webhook
# --------------------------------------------------------------------------- #
class _Sequence:
    """Tie-breaker for messages Meta stamped with the same second."""

    def __init__(self, start: int):
        self._next = start

    def take(self) -> int:
        self._next += 1
        return self._next


def handle(payload: dict, received_ns: Optional[int] = None) -> None:
    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        return
    sequence = _Sequence(received_ns or time.time_ns())
    for entry in payload.get("entry") or []:
        for change in (entry or {}).get("changes") or []:
            field = (change or {}).get("field")
            value = (change or {}).get("value") or {}
            if field == "account_update":
                _account_update(entry, value)
                continue
            phone_number_id = (value.get("metadata") or {}).get("phone_number_id")
            number = store.numbers().find_one({"_id": str(phone_number_id)}) if phone_number_id else None
            if not number or number.get("status") == store.STATUS_REMOVED:
                # A number this CRM was never given, or was told to forget.
                continue
            store.numbers().update_one({"_id": number["_id"]}, {"$set": {"last_event_at": store.now()}})
            if field == "messages":
                _messages(number, value, sequence)
            elif field == "smb_message_echoes":
                _echoes(number, value, sequence)
            elif field == BOT_ECHOES:
                _bot_echoes(number, value, sequence)
            elif field == "history":
                _history(number, value, sequence)
            elif field == "smb_app_state_sync":
                _state_sync(number, value)


def _when(value) -> datetime:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return store.now()
    if seconds > 10**12:  # milliseconds
        seconds //= 1000
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return store.now()


# --------------------------------------------------------------------------- #
#  Chats
# --------------------------------------------------------------------------- #
def _chat_for(
    number: dict,
    wa_id: Optional[str],
    bsuid: Optional[str],
    *,
    profile_name: Optional[str] = None,
    username: Optional[str] = None,
) -> Optional[dict]:
    """The chat between this number and this person, created on first sight.

    A person is their phone number where WhatsApp gives one, and otherwise
    their business-scoped user id (someone who has taken a username and hidden
    their number).
    """
    if not wa_id and not bsuid:
        return None
    phone_number_id = number["_id"]
    chat = None
    if wa_id:
        chat = store.chats().find_one({"_id": store.chat_id(phone_number_id, wa_id)})
    if not chat and bsuid:
        chat = store.chats().find_one({"phone_number_id": phone_number_id, "bsuid": bsuid})

    if chat:
        changes = {}
        if profile_name and chat.get("profile_name") != profile_name:
            changes["profile_name"] = profile_name
        if bsuid and chat.get("bsuid") != bsuid:
            changes["bsuid"] = bsuid
        if username and chat.get("username") != username:
            changes["username"] = username
        if wa_id and not chat.get("wa_id"):
            changes["wa_id"] = wa_id
        if changes:
            store.chats().update_one({"_id": chat["_id"]}, {"$set": changes})
            chat.update(changes)
        return chat

    current = store.now()
    key = wa_id or bsuid
    chat = {
        "_id": store.chat_id(phone_number_id, key),
        "agency_id": number.get("agency_id") or store.AGENCY_ID,
        "phone_number_id": phone_number_id,
        "status": "open",
        "unread_count": 0,
        "created_at": current,
        "updated_at": current,
    }
    if wa_id:
        chat["wa_id"] = wa_id
    if bsuid:
        chat["bsuid"] = bsuid
    if profile_name:
        chat["profile_name"] = profile_name
    if username:
        chat["username"] = username
    saved = store.contacts().find_one({"_id": chat["_id"]})
    if saved and saved.get("name"):
        chat["contact_name"] = saved["name"]
    candidate = store.link_candidate(wa_id)
    if candidate:
        chat["candidate_id"] = str(candidate["_id"])
    # A staff member's own phone: its chats are theirs until someone moves one.
    if number.get("owner_user_id"):
        chat["assigned_to"] = number["owner_user_id"]
        chat["assigned_name"] = number.get("owner_name") or ""
    try:
        store.chats().insert_one(chat)
    except DuplicateKeyError:
        # Two webhooks for a new person at once: the other one made the chat.
        chat = store.chats().find_one({"_id": chat["_id"]})
    return chat


def refresh_last(chat_id: str) -> None:
    """Set the chat's last line from its newest message, whatever order they came in.

    A quiet message (a template the bot sent, see `_bot_echoes`) is never that
    message: a chat that holds nothing else has no last line, and is not listed.
    """
    newest = store.messages().find_one(
        {"chat_id": chat_id, "quiet": {"$ne": True}}, sort=[("ts", -1), ("seq", -1)]
    )
    if not newest:
        return
    store.chats().update_one(
        {"_id": chat_id},
        {"$set": {
            "last_message_at": newest["ts"],
            "last_message": {
                "text": store.preview(newest),
                "type": newest.get("type") or "text",
                "direction": newest["direction"],
                "status": newest.get("status") or "",
            },
            "updated_at": store.now(),
        }},
    )


def _touch_chat(chat_id: str, message: dict, *, live: bool) -> None:
    if live and message["direction"] == "in":
        store.chats().update_one(
            {"_id": chat_id},
            {"$inc": {"unread_count": 1},
             "$max": {"last_inbound_at": message["ts"]},
             "$set": {"status": "open"}},
        )
    elif live and message.get("origin") == "phone_app":
        # They answered on the phone, so they have seen what came before it.
        store.chats().update_one({"_id": chat_id}, {"$set": {"unread_count": 0}})
    refresh_last(chat_id)


# --------------------------------------------------------------------------- #
#  Messages
# --------------------------------------------------------------------------- #
def _content(message: dict) -> dict:
    """The parts of a WhatsApp message the inbox keeps, whatever its type."""
    kind = message.get("type") or "unknown"
    body = message.get(kind)
    body = body if isinstance(body, dict) else {}
    found: dict = {"type": kind}

    if kind == "text":
        found["text"] = body.get("body") or ""
    elif kind in MEDIA_TYPES:
        if body.get("caption"):
            found["text"] = body["caption"]
        found["media"] = {
            "id": body.get("id"),
            "mime_type": body.get("mime_type") or "",
            "sha256": body.get("sha256") or "",
            "filename": body.get("filename") or "",
            "voice": bool(body.get("voice")),
            # History older than two weeks names the file but no longer offers it.
            "state": "pending" if body.get("id") else "unavailable",
            "attempts": 0,
        }
    elif kind == "media_placeholder":
        found["media"] = {"state": "unavailable", "attempts": 0}
    elif kind == "location":
        found["location"] = {
            "latitude": body.get("latitude"),
            "longitude": body.get("longitude"),
            "name": body.get("name") or "",
            "address": body.get("address") or "",
        }
        found["text"] = ", ".join(part for part in (body.get("name"), body.get("address")) if part)
    elif kind == "contacts":
        cards = message.get("contacts") if isinstance(message.get("contacts"), list) else []
        lines = []
        for card in cards:
            if not isinstance(card, dict):
                continue
            name = (card.get("name") or {}).get("formatted_name") or ""
            phones = ", ".join(
                str(phone.get("phone") or phone.get("wa_id") or "")
                for phone in card.get("phones") or [] if isinstance(phone, dict)
            )
            lines.append(" ".join(part for part in (name, phones) if part))
        found["text"] = "; ".join(line for line in lines if line)
    elif kind == "interactive":
        reply = body.get("button_reply") or body.get("list_reply") or {}
        found["text"] = reply.get("title") or ""
    elif kind == "button":
        found["text"] = body.get("text") or ""
    elif kind == "system":
        found["text"] = body.get("body") or ""
    elif kind == "unsupported":
        errors = message.get("errors") if isinstance(message.get("errors"), list) else []
        if errors and isinstance(errors[0], dict):
            found["error"] = {"code": errors[0].get("code"), "message": errors[0].get("title") or ""}

    context = message.get("context")
    if isinstance(context, dict) and context.get("id"):
        found["context_id"] = context["id"]
    return found


def _message_doc(
    number: dict,
    chat: dict,
    message: dict,
    *,
    direction: str,
    origin: str,
    seq: int,
    status: Optional[str] = None,
) -> dict:
    doc = {
        "_id": uuid.uuid4().hex,
        "agency_id": number.get("agency_id") or store.AGENCY_ID,
        "chat_id": chat["_id"],
        "phone_number_id": number["_id"],
        "direction": direction,
        "origin": origin,
        "ts": _when(message.get("timestamp")),
        "seq": seq,
        "created_at": store.now(),
        # The bot's own message comes as the request it made, not as a delivery.
        **(sent.content(number, message, _content) if origin == "bot" else _content(message)),
    }
    if message.get("id"):
        doc["wamid"] = message["id"]
    if origin == "bot" and doc.get("type") == "template":
        doc["quiet"] = True
    if direction == "out":
        doc["status"] = status or "sent"
        doc["status_rank"] = store.STATUS_RANK.get(doc["status"], 1)
        if origin in ("phone_app", "history") and number.get("owner_user_id"):
            doc["sender_user_id"] = number["owner_user_id"]
            doc["sender_name"] = number.get("owner_name") or ""
    return doc


def _insert(doc: dict) -> bool:
    try:
        store.messages().insert_one(doc)
        return True
    except DuplicateKeyError:
        return False


def _fill_in(number: dict, doc: dict) -> None:
    """Meta sent a message it had first called "unsupported", now with what it says.

    Both come under one id, seconds apart. The first is on screen as a message
    that cannot be shown, so the second takes its place there. It is not a new
    message: nothing is counted as unread again.
    """
    if doc["type"] == "unsupported":
        return
    changes = {key: doc[key] for key in ("type", "text", "media", "location", "context_id") if key in doc}
    filled = store.messages().find_one_and_update(
        {"wamid": doc["wamid"], "phone_number_id": doc["phone_number_id"], "type": "unsupported"},
        {"$set": changes, "$unset": {"error": ""}},
    )
    if filled:
        _changed(number, filled["_id"])


def _special(number: dict, message: dict) -> bool:
    """Deletions, edits and reactions change an earlier message instead of adding one."""
    kind = message.get("type")
    body = message.get(kind) if isinstance(message.get(kind), dict) else {}
    if kind == "revoke":
        target = store.messages().find_one({"wamid": body.get("original_message_id")})
        if target:
            _drop_media(target)
            store.messages().update_one(
                {"_id": target["_id"]},
                {"$set": {"revoked": True, "text": ""}, "$unset": {"media": "", "location": ""}},
            )
            _changed(number, target["_id"])
        return True
    if kind == "edit":
        target = store.messages().find_one({"wamid": body.get("original_message_id")})
        edited = body.get("message") if isinstance(body.get("message"), dict) else {}
        if target and edited:
            text = _content(edited).get("text")
            if text is not None:
                store.messages().update_one({"_id": target["_id"]}, {"$set": {"text": text, "edited": True}})
                _changed(number, target["_id"])
        return True
    if kind == "reaction":
        target = store.messages().find_one({"wamid": body.get("message_id")})
        if target:
            store.messages().update_one({"_id": target["_id"]}, {"$set": {"reaction": body.get("emoji") or ""}})
            _changed(number, target["_id"], refresh=False)
        return True
    return False


def _changed(number: dict, message_id: str, *, refresh: bool = True) -> None:
    message = store.messages().find_one({"_id": message_id})
    if not message:
        return
    if refresh:
        refresh_last(message["chat_id"])
    emit_message(number, message, live=False)


def _ingest(
    number: dict,
    chat: Optional[dict],
    message: dict,
    *,
    direction: str,
    origin: str,
    sequence: _Sequence,
) -> None:
    if not isinstance(message, dict) or _special(number, message):
        return
    if not chat:
        return
    doc = _message_doc(number, chat, message, direction=direction, origin=origin, seq=sequence.take())
    if not _insert(doc):
        _fill_in(number, doc)
        return  # Meta sent it twice.
    if direction == "out":
        apply_orphan_status(number, doc)
        doc = store.messages().find_one({"_id": doc["_id"]}) or doc
    _touch_chat(chat["_id"], doc, live=True)
    if doc.get("quiet") and not _listed(chat["_id"]):
        return  # The chat is on nobody's screen, and this must not put it there.
    emit_message(number, doc, live=True)


def _listed(chat_id: str) -> bool:
    """Whether the chat shows in the inbox: it does once it has a last line."""
    return store.chats().find_one({"_id": chat_id, "last_message_at": {"$exists": True}}, {"_id": 1}) is not None


def _messages(number: dict, value: dict, sequence: _Sequence) -> None:
    by_phone: dict[str, dict] = {}
    by_user: dict[str, dict] = {}
    for contact in value.get("contacts") or []:
        if not isinstance(contact, dict):
            continue
        if store.digits(contact.get("wa_id")):
            by_phone[store.digits(contact.get("wa_id"))] = contact
        if contact.get("user_id"):
            by_user[contact["user_id"]] = contact

    for message in value.get("messages") or []:
        if not isinstance(message, dict):
            continue
        wa_id = store.digits(message.get("from"))
        bsuid = message.get("from_user_id")
        contact = by_phone.get(wa_id or "") or by_user.get(bsuid or "") or {}
        profile = contact.get("profile") if isinstance(contact.get("profile"), dict) else {}
        chat = _chat_for(
            number,
            wa_id,
            bsuid or contact.get("user_id"),
            profile_name=profile.get("name"),
            username=profile.get("username"),
        )
        _ingest(number, chat, message, direction="in", origin="contact", sequence=sequence)

    for report in value.get("statuses") or []:
        if isinstance(report, dict):
            _status(number, report)


def _echoes(number: dict, value: dict, sequence: _Sequence) -> None:
    """What the owner sent from the WhatsApp Business app on their phone."""
    for message in value.get("message_echoes") or []:
        if not isinstance(message, dict):
            continue
        chat = _chat_for(number, store.digits(message.get("to")), message.get("to_user_id"))
        _ingest(number, chat, message, direction="out", origin="phone_app", sequence=sequence)


def _bot_echoes(number: dict, value: dict, sequence: _Sequence) -> None:
    """What the WhatsApp bot sent on this number through Meta's API.

    Each is filed in the chat with the person it went to, as the bot's. The
    delivery reports Meta sends for it arrive as they do for any message, and
    find it by WhatsApp's id.

    A template is filed quietly. The bot sends one to start a conversation: a
    job order to every agent, a nudge to a candidate who went silent. Hundreds
    go out together and most are never answered, so one does not move its chat
    up the list, and does not put a chat in the list for someone who has never
    written. It is there, in its place, when the chat is opened, and the chat
    appears as soon as the person answers.
    """
    for message in value.get("message_echoes") or []:
        if not isinstance(message, dict):
            continue
        chat = _chat_for(number, store.digits(message.get("to")), message.get("to_user_id"))
        _ingest(number, chat, message, direction="out", origin="bot", sequence=sequence)


# --------------------------------------------------------------------------- #
#  Delivery reports
# --------------------------------------------------------------------------- #
def _status(number: dict, report: dict) -> None:
    wamid = report.get("id")
    status = report.get("status")
    rank = store.STATUS_RANK.get(status or "")
    if not wamid or rank is None:
        return
    errors = report.get("errors") if isinstance(report.get("errors"), list) else []
    error = None
    if errors and isinstance(errors[0], dict):
        first = errors[0]
        details = (first.get("error_data") or {}).get("details") if isinstance(first.get("error_data"), dict) else None
        error = {"code": first.get("code"), "message": details or first.get("title") or first.get("message") or ""}
    at = _when(report.get("timestamp"))
    if apply_status(number, wamid, status, rank, at, error) is None:
        # The report beat the message here. Keep it for when the message lands.
        held = store.orphan_statuses().find_one({"_id": wamid})
        if not held or int(held.get("rank") or 0) < rank:
            store.orphan_statuses().replace_one(
                {"_id": wamid},
                {"_id": wamid, "status": status, "rank": rank, "at": at, "error": error, "created_at": store.now()},
                upsert=True,
            )


def apply_status(
    number: dict, wamid: str, status: str, rank: int, at: datetime, error: Optional[dict]
) -> Optional[bool]:
    """Move a message forward. None when there is no such message yet."""
    query: dict = {"wamid": wamid, "direction": "out"}
    # A failure after delivery would be a contradiction; one before it is final.
    query["status_rank"] = {"$lte": store.STATUS_RANK["sent"]} if status == "failed" else {"$lt": rank}
    changes: dict = {"status": status, "status_rank": rank, f"status_at.{status}": at}
    if error:
        changes["error"] = error
    message = store.messages().find_one_and_update(query, {"$set": changes}, return_document=ReturnDocument.AFTER)
    if not message:
        return False if store.messages().find_one({"wamid": wamid}, {"_id": 1}) else None
    refresh_last(message["chat_id"])
    _emit(number, {
        "type": "inbox_status",
        "chat_id": message["chat_id"],
        "message_id": message["_id"],
        "status": status,
        "error": message.get("error"),
    })
    return True


def apply_orphan_status(number: dict, message: dict) -> None:
    """Apply a delivery report that arrived before the message it is about."""
    wamid = message.get("wamid")
    if not wamid:
        return
    held = store.orphan_statuses().find_one_and_delete({"_id": wamid})
    if held:
        apply_status(number, wamid, held["status"], int(held["rank"]), held.get("at") or store.now(), held.get("error"))


# --------------------------------------------------------------------------- #
#  The chats already on the phone
# --------------------------------------------------------------------------- #
_HISTORY_STATUS = {"error": "failed", "pending": "sending"}


def _history(number: dict, value: dict, sequence: _Sequence) -> None:
    business = store.digits(number.get("display_phone_number"))
    progress = None
    touched: set[str] = set()

    for block in value.get("history") or []:
        if not isinstance(block, dict):
            continue
        errors = block.get("errors") if isinstance(block.get("errors"), list) else []
        if errors:
            declined = any(isinstance(item, dict) and item.get("code") == HISTORY_DECLINED for item in errors)
            store.numbers().update_one(
                {"_id": number["_id"]},
                {"$set": {"history.status": "declined" if declined else "failed", "history.updated_at": store.now()}},
            )
            continue
        meta = block.get("metadata") if isinstance(block.get("metadata"), dict) else {}
        if meta.get("progress") is not None:
            progress = max(progress or 0, int(meta["progress"]))

        for thread in block.get("threads") or []:
            if not isinstance(thread, dict):
                continue
            context = thread.get("context") if isinstance(thread.get("context"), dict) else {}
            wa_id = store.digits(thread.get("id")) or store.digits(context.get("wa_id"))
            chat = _chat_for(number, wa_id, context.get("user_id"), username=context.get("username"))
            if not chat:
                continue
            docs = []
            for message in thread.get("messages") or []:
                if not isinstance(message, dict) or _special(number, message):
                    continue
                sender = store.digits(message.get("from"))
                outgoing = not message.get("from_user_id") and bool(sender) and sender == business
                state = (message.get("history_context") or {}).get("status") if isinstance(
                    message.get("history_context"), dict) else None
                docs.append(_message_doc(
                    number, chat, message,
                    direction="out" if outgoing else "in",
                    origin="history",
                    seq=sequence.take(),
                    status=_HISTORY_STATUS.get(state or "", state) if outgoing else None,
                ))
            if docs:
                _insert_many(docs)
                touched.add(chat["_id"])

    # A media message arrives in history as a placeholder; its file follows in
    # a second webhook, under one of these two lists.
    for message in value.get("message_echoes") or []:
        if isinstance(message, dict):
            chat_id = _history_media(number, message, "out", sequence)
            if chat_id:
                touched.add(chat_id)
    for message in value.get("messages") or []:
        if isinstance(message, dict):
            chat_id = _history_media(number, message, "in", sequence)
            if chat_id:
                touched.add(chat_id)

    for chat_id in touched:
        refresh_last(chat_id)

    if progress is not None:
        store.numbers().update_one(
            {"_id": number["_id"]},
            {"$set": {
                "history.status": "done" if progress >= 100 else "syncing",
                "history.progress": progress,
                "history.updated_at": store.now(),
            }},
        )
    if touched or progress is not None:
        fresh = store.numbers().find_one({"_id": number["_id"]}) or number
        _emit(fresh, {"type": "inbox_history", "number": store.public_number(fresh), "chats": len(touched)})


def _insert_many(docs: list[dict]) -> None:
    known = {
        row["wamid"]
        for row in store.messages().find(
            {"wamid": {"$in": [doc["wamid"] for doc in docs if doc.get("wamid")]}}, {"wamid": 1}
        )
    }
    fresh = [doc for doc in docs if doc.get("wamid") not in known]
    if not fresh:
        return
    try:
        store.messages().insert_many(fresh, ordered=False)
    except BulkWriteError:
        # Another worker filed some of them in between. One at a time settles it.
        for doc in fresh:
            _insert(doc)


def _history_media(number: dict, message: dict, direction: str, sequence: _Sequence) -> Optional[str]:
    wamid = message.get("id")
    if not wamid:
        return None
    content = _content(message)
    existing = store.messages().find_one({"wamid": wamid})
    if existing:
        if existing.get("type") == "media_placeholder":
            changes = {"type": content["type"], "media": content.get("media")}
            if content.get("text"):
                changes["text"] = content["text"]
            store.messages().update_one({"_id": existing["_id"]}, {"$set": changes})
        return existing["chat_id"]
    if direction == "out":
        chat = _chat_for(number, store.digits(message.get("to")), message.get("to_user_id"))
    else:
        chat = _chat_for(number, store.digits(message.get("from")), message.get("from_user_id"))
    if not chat:
        return None
    _insert(_message_doc(number, chat, message, direction=direction, origin="history", seq=sequence.take()))
    return chat["_id"]


# --------------------------------------------------------------------------- #
#  The phone's address book
# --------------------------------------------------------------------------- #
def _state_sync(number: dict, value: dict) -> None:
    for item in value.get("state_sync") or []:
        if not isinstance(item, dict) or item.get("type") != "contact":
            continue
        contact = item.get("contact") if isinstance(item.get("contact"), dict) else {}
        key = store.digits(contact.get("phone_number")) or contact.get("user_id")
        if not key:
            continue
        contact_id = store.chat_id(number["_id"], key)
        if item.get("action") == "remove":
            store.contacts().delete_one({"_id": contact_id})
            store.chats().update_one({"_id": contact_id}, {"$unset": {"contact_name": ""}})
            continue
        name = (contact.get("full_name") or contact.get("first_name") or "").strip()
        if not name:
            continue
        store.contacts().update_one(
            {"_id": contact_id},
            {"$set": {"phone_number_id": number["_id"], "name": name, "updated_at": store.now()}},
            upsert=True,
        )
        store.chats().update_one({"_id": contact_id}, {"$set": {"contact_name": name}})


# --------------------------------------------------------------------------- #
#  A number disconnecting
# --------------------------------------------------------------------------- #
def _account_update(entry: dict, value: dict) -> None:
    event = value.get("event")
    info = value.get("waba_info") if isinstance(value.get("waba_info"), dict) else {}
    waba_id = str(info.get("waba_id") or (entry or {}).get("id") or "")
    if not waba_id:
        return
    if event in ("PARTNER_REMOVED", "ACCOUNT_OFFBOARDED"):
        reason = (value.get("disconnection_info") or {}).get("reason") if isinstance(
            value.get("disconnection_info"), dict) else None
        changes = {
            "status": store.STATUS_DISCONNECTED,
            "disconnect_reason": reason or event,
            "disconnected_at": store.now(),
        }
        wanted = {"waba_id": waba_id, "status": store.STATUS_CONNECTED}
    elif event == "ACCOUNT_RECONNECTED":
        changes = {"status": store.STATUS_CONNECTED, "disconnect_reason": ""}
        wanted = {"waba_id": waba_id, "status": store.STATUS_DISCONNECTED}
    else:
        return
    for number in list(store.numbers().find(wanted)):
        store.numbers().update_one({"_id": number["_id"]}, {"$set": changes})
        fresh = store.numbers().find_one({"_id": number["_id"]}) or number
        _emit(fresh, {"type": "inbox_number", "number": store.public_number(fresh)})


# --------------------------------------------------------------------------- #
#  Files
# --------------------------------------------------------------------------- #
def fetch_pending_media(limit: int = 25) -> int:
    """Download the newest files still waiting. Meta's links expire, so soon."""
    waiting = list(store.messages().find({"media.state": "pending"}).sort("created_at", -1).limit(limit))
    stored = 0
    for message in waiting:
        try:
            stored += 1 if fetch_media(message) else 0
        except _StorageDown as err:
            # Nothing can be kept right now, so the rest would only be fetched
            # to be thrown away. They stay pending for the next sweep.
            log.warning("Inbox files cannot be stored at the moment: %s", err)
            break
        except Exception as err:  # noqa: BLE001 - one bad file must not hold up the rest
            log.warning("Could not fetch the file of inbox message %s: %s", message["_id"], err)
    return stored


class _StorageDown(RuntimeError):
    """The file was fetched, but there was nowhere to put it."""


def fetch_media(message: dict) -> bool:
    from app.storage.factory import get_storage_backend

    media = message.get("media") or {}
    number = store.numbers().find_one({"_id": message["phone_number_id"]})
    token = store.token_for(number) if number else None
    if not media.get("id") or not token:
        _media_state(message, "unavailable", error="The number is no longer connected" if not token else "")
        return False
    cap = settings.inbox_media_max_bytes
    try:
        info = graph.media_info(media["id"], token)
        if int(info.get("file_size") or 0) > cap:
            _media_state(message, "too_large", size=int(info.get("file_size") or 0))
            return False
        data = graph.media_bytes(str(info.get("url") or ""), token, cap)
    except graph.GraphError as err:
        attempts = int(media.get("attempts") or 0) + 1
        if err.code == -1:
            _media_state(message, "too_large")
        elif attempts >= MAX_MEDIA_ATTEMPTS:
            _media_state(message, "unavailable", error=err.message, attempts=attempts)
        else:
            store.messages().update_one({"_id": message["_id"]}, {"$set": {"media.attempts": attempts}})
        return False

    mime = (media.get("mime_type") or info.get("mime_type") or "application/octet-stream").split(";")[0].strip()
    extension = mimetypes.guess_extension(mime) or ""
    # A storage failure is ours, not Meta's: it does not use up one of the
    # attempts, or a database hiccup would write files off as "unavailable".
    try:
        backend = get_storage_backend()
        key = backend.save(f"inbox/{message['phone_number_id']}/{message['_id']}{extension}", data, content_type=mime)
    except Exception as err:  # noqa: BLE001 - whatever the backend raises
        raise _StorageDown(f"{type(err).__name__}: {err}") from err
    _media_state(message, "stored", storage_key=key, storage_backend=backend.name, size=len(data), mime_type=mime)
    return True


def _media_state(message: dict, state: str, **fields) -> None:
    changes = {"media.state": state, **{f"media.{name}": value for name, value in fields.items() if value != ""}}
    store.messages().update_one({"_id": message["_id"]}, {"$set": changes})
    number = store.numbers().find_one({"_id": message["phone_number_id"]})
    fresh = store.messages().find_one({"_id": message["_id"]})
    if number and fresh:
        emit_message(number, fresh, live=False)


def _drop_media(message: dict) -> None:
    """Delete a stored file: its message was deleted, or its chat is being purged."""
    media = message.get("media") or {}
    if not media.get("storage_key"):
        return
    try:
        from app.storage.factory import get_storage_backend

        get_storage_backend(media.get("storage_backend") or None).delete(media["storage_key"])
    except Exception as err:  # noqa: BLE001 - the row still goes; the file is retried by nothing
        log.warning("Could not delete inbox file %s: %s", media.get("storage_key"), err)


def purge_chats(query: dict) -> dict:
    """Remove chats, their messages and their files. For deletion requests."""
    removed = {"chats": 0, "messages": 0}
    for chat in list(store.chats().find(query, {"_id": 1})):
        for message in store.messages().find({"chat_id": chat["_id"], "media.storage_key": {"$exists": True}}):
            _drop_media(message)
        for copy in store.repeats().find({"message.chat_id": chat["_id"]}):
            _drop_media(copy["message"])
        store.repeats().delete_many({"message.chat_id": chat["_id"]})
        removed["messages"] += store.messages().delete_many({"chat_id": chat["_id"]}).deleted_count
        removed["chats"] += store.chats().delete_one({"_id": chat["_id"]}).deleted_count
    return removed
