"""Collections, indexes and the small rules everything else in the inbox rests on.

One document per connected WhatsApp number, per chat (a number and one person
on WhatsApp), and per message. The webhook writes what Meta sent into
`wa_events` before it answers, and everything else is derived from that, so a
crash between the answer and the processing loses nothing.

Who sees a chat is decided by the number it is on, never by the chat: an
administrator sees every number, everybody else the numbers they own or were
given (`can_use`).
"""
from __future__ import annotations

import base64
import hashlib
import re
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from pymongo import ASCENDING, DESCENDING

from app.config import settings
from app.db.mongo import ensure_index, get_db
from app.db.users import ADMIN_ROLE
from app.logging_config import get_logger

log = get_logger(__name__)

NUMBERS = "wa_numbers"
CHATS = "wa_chats"
MESSAGES = "wa_messages"
EVENTS = "wa_events"
CONTACTS = "wa_contacts"
ORPHAN_STATUSES = "wa_status_orphans"
RELAY = "wa_relay"
#: Second copies of a message taken out by `repeats.py`, kept so it can be undone.
REPEATS = "wa_messages_repeats"
#: Meta's wording of the templates the WhatsApp bot sends, by account, name and language.
TEMPLATES = "wa_templates"

#: Where the Meta app belongs to the WhatsApp bot, Meta delivers every number's
#: webhooks to the bot, and the bot passes on a copy of those for the inbox's
#: numbers (`api.py`, "The bot's copy"). The bot asks which numbers those are
#: about once a minute; having asked this recently is how it is known to be there.
RELAY_ALIVE_FOR = timedelta(minutes=5)

#: Stamped on every number, chat and message. The CRM serves one agency per
#: deployment today; the field is here so the day it serves several, the inbox
#: already knows whose each row is.
AGENCY_ID = "default"

#: A number on the WhatsApp Business app as well as the API (Meta's
#: "Coexistence"): a staff member's own phone. `cloud_api` is an API-only line.
KIND_BUSINESS_APP = "business_app"
KIND_CLOUD_API = "cloud_api"
KINDS = (KIND_BUSINESS_APP, KIND_CLOUD_API)

STATUS_CONNECTED = "connected"
STATUS_DISCONNECTED = "disconnected"
STATUS_REMOVED = "removed"

#: How far a delivery report has got. A report only ever moves a message
#: forward, so "delivered" arriving after "read" changes nothing.
STATUS_RANK = {"sending": 0, "sent": 1, "delivered": 2, "read": 3, "played": 4, "failed": 9}

#: Meta lets a business answer freely for this long after a person last wrote.
REPLY_WINDOW = timedelta(hours=24)

#: Processed webhooks are kept this long, for replaying a bad day.
EVENT_RETENTION = timedelta(days=14)


def now() -> datetime:
    return datetime.now(timezone.utc)


def numbers():
    return get_db()[NUMBERS]


def chats():
    return get_db()[CHATS]


def messages():
    return get_db()[MESSAGES]


def repeats():
    return get_db()[REPEATS]


def events():
    return get_db()[EVENTS]


def contacts():
    return get_db()[CONTACTS]


def orphan_statuses():
    return get_db()[ORPHAN_STATUSES]


def candidates():
    return get_db()[settings.mongo_candidates_collection]


def relay():
    return get_db()[RELAY]


def templates():
    return get_db()[TEMPLATES]


def note_relay_seen() -> None:
    """The bot has just asked which numbers to pass on, so it is there and passing."""
    relay().update_one({"_id": "bot"}, {"$set": {"seen_at": now()}}, upsert=True)


def relay_alive() -> bool:
    """Whether the WhatsApp bot is passing this inbox's numbers on at the moment."""
    row = relay().find_one({"_id": "bot"}) or {}
    seen = as_utc(row.get("seen_at"))
    return bool(seen and seen > now() - RELAY_ALIVE_FOR)


def relay_known() -> bool:
    """Whether a WhatsApp bot has ever asked for this inbox's numbers.

    That is what says the Meta app is the bot's: the app's own callback is the
    bot, and the bot answers whatever reaches it. It stays true while the bot is
    down for a while, which `relay_alive` does not, and decisions about where a
    number's messages go at Meta must not flip because the bot restarted.
    """
    return relay().find_one({"_id": "bot"}, {"_id": 1}) is not None


#: The index that lets a message be filed once on each line.
ONE_PER_LINE = "wa_message_once_per_line"


def ensure_inbox_indexes() -> None:
    ensure_index(numbers(), [("waba_id", ASCENDING)], "wa_number_waba")

    ensure_index(chats(), [("phone_number_id", ASCENDING), ("last_message_at", DESCENDING)], "wa_chat_number_recent")
    ensure_index(chats(), [("phone_number_id", ASCENDING), ("bsuid", ASCENDING)], "wa_chat_number_bsuid", sparse=True)
    ensure_index(chats(), [("candidate_id", ASCENDING)], "wa_chat_candidate", sparse=True)

    # The one that makes "Meta sent it twice" a non-event. Once per line, because
    # WhatsApp tells every line a person writes to that they changed number, and
    # gives all of those notices one id. Only where there is an id: a message
    # being sent from the inbox has none until Meta answers.
    ensure_index(
        messages(),
        [("wamid", ASCENDING), ("phone_number_id", ASCENDING)],
        ONE_PER_LINE,
        unique=True,
        partialFilterExpression={"wamid": {"$exists": True}},
    )
    ensure_index(
        messages(),
        [("chat_id", ASCENDING), ("ts", DESCENDING), ("seq", DESCENDING)],
        "wa_message_chat_order",
    )
    ensure_index(messages(), [("media.state", ASCENDING)], "wa_message_media_state", sparse=True)

    ensure_index(events(), [("state", ASCENDING), ("received_at", ASCENDING)], "wa_event_state")
    ensure_index(events(), [("expire_at", ASCENDING)], "wa_event_expiry", expireAfterSeconds=0)

    ensure_index(orphan_statuses(), [("created_at", ASCENDING)], "wa_orphan_expiry", expireAfterSeconds=7 * 86400)
    ensure_index(contacts(), [("phone_number_id", ASCENDING)], "wa_contact_number")


# --------------------------------------------------------------------------- #
#  Tokens
# --------------------------------------------------------------------------- #
def _fernet():
    from cryptography.fernet import Fernet

    secret = settings.whatsapp_token_key or settings.auth_secret
    key = hashlib.sha256(f"whatsapp-inbox-token:{secret}".encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def encrypt_token(token: str) -> str:
    return _fernet().encrypt(token.encode("utf-8")).decode("ascii")


def decrypt_token(value: Optional[str]) -> Optional[str]:
    """The number's Meta token, or None when there is none or the key changed."""
    if not value:
        return None
    try:
        return _fernet().decrypt(value.encode("ascii")).decode("utf-8")
    except Exception:  # noqa: BLE001 - a key rotated under it, or a damaged value
        log.warning("A stored WhatsApp token could not be decrypted; the number needs reconnecting")
        return None


def token_for(number: dict) -> Optional[str]:
    return decrypt_token(number.get("token_enc"))


# --------------------------------------------------------------------------- #
#  Who may see what
# --------------------------------------------------------------------------- #
def is_admin(user: dict) -> bool:
    return user.get("role") == ADMIN_ROLE


def can_use(number: dict, user: dict) -> bool:
    if is_admin(user):
        return True
    return user["id"] == number.get("owner_user_id") or user["id"] in (number.get("staff_ids") or [])


def numbers_for(user: dict) -> list[dict]:
    """Every number this account may read, removed ones included for an administrator."""
    if is_admin(user):
        query: dict = {}
    else:
        query = {
            "status": {"$ne": STATUS_REMOVED},
            "$or": [{"owner_user_id": user["id"]}, {"staff_ids": user["id"]}],
        }
    return sorted(numbers().find(query), key=lambda row: (row.get("label") or "").lower())


def audience(number: dict) -> list[str]:
    """The accounts a live update about this number goes to, administrators aside."""
    people = [number.get("owner_user_id"), *(number.get("staff_ids") or [])]
    return sorted({person for person in people if person})


# --------------------------------------------------------------------------- #
#  Phone numbers and names
# --------------------------------------------------------------------------- #
def digits(value) -> Optional[str]:
    found = re.sub(r"\D", "", str(value or ""))
    return found or None


def chat_id(phone_number_id: str, contact_key: str) -> str:
    return f"{phone_number_id}:{contact_key}"


def link_candidate(wa_id: Optional[str]) -> Optional[dict]:
    """The one candidate this WhatsApp number certainly belongs to, else None.

    The CRM compares phones on their last ten digits, which two people in
    different countries can share. A chat shows a person's file beside it, so a
    near miss here would put a stranger's documents next to somebody's
    messages. A record whose number carries a different country code is
    therefore not a match, and two candidates that both fit are no match
    either: the recruiter links the right one by hand.
    """
    if not wa_id or len(wa_id) < 7:
        return None
    key = wa_id[-10:]
    rows = list(
        candidates().find(
            {"$or": [{"phone_key": key}, {"contacts.key": key}]},
            {"profile.full_name": 1, "profile.email": 1, "profile.phone": 1, "profile.phone_e164": 1,
             "contacts": 1, "candidate_code": 1},
        ).limit(6)
    )
    fits = [row for row in rows if _number_fits(row, wa_id, key)]
    if len(fits) != 1:
        return None
    return fits[0]


def _number_fits(row: dict, wa_id: str, key: str) -> bool:
    profile = row.get("profile") or {}
    values = [profile.get("phone_e164"), profile.get("phone")]
    for contact in row.get("contacts") or []:
        if isinstance(contact, dict):
            values.extend([contact.get("e164"), contact.get("value"), contact.get("number")])
    seen_same_tail = False
    for value in values:
        found = digits(value)
        if not found or found[-10:] != key:
            continue
        raw = str(value).strip()
        # A leading 0 is a trunk prefix (098765 43210), not a country code.
        bare = found.lstrip("0")
        international = raw.startswith("+") or raw.startswith("00") or len(bare) > 10
        if international and bare != wa_id:
            # The same last ten digits under another country code: someone else.
            continue
        seen_same_tail = True
    return seen_same_tail


def candidate_summaries(candidate_ids: Iterable[str]) -> dict[str, dict]:
    from app.db.repository import _id_filter

    found: dict[str, dict] = {}
    for candidate_id in {value for value in candidate_ids if value}:
        row = candidates().find_one(
            _id_filter(candidate_id),
            {"profile.full_name": 1, "profile.email": 1, "candidate_code": 1,
             "evaluation_status": 1, "assigned_staff_name": 1, "fullName": 1},
        )
        if not row:
            continue
        profile = row.get("profile") or {}
        found[candidate_id] = {
            "id": str(row["_id"]),
            "name": profile.get("full_name") or row.get("fullName") or profile.get("email") or "Unnamed candidate",
            "code": row.get("candidate_code") or "",
            "status": row.get("evaluation_status") or "",
            "assigned_staff_name": row.get("assigned_staff_name") or "",
        }
    return found


# --------------------------------------------------------------------------- #
#  What the browser is given
# --------------------------------------------------------------------------- #
def iso(value) -> Optional[str]:
    if isinstance(value, datetime):
        return value.replace(tzinfo=value.tzinfo or timezone.utc).isoformat()
    return value


def as_utc(value) -> Optional[datetime]:
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=value.tzinfo or timezone.utc)


#: What Meta calls a number its API can send and receive on. A number on the
#: WhatsApp Business app carries this only once its owner has linked the app
#: to the API ("coexistence"); until then Meta sends its chats nowhere.
PLATFORM_CLOUD = "CLOUD_API"


def api_linked(number: dict) -> Optional[bool]:
    """Whether Meta has this number on its API. None: not asked yet, or Meta did not say."""
    platform = number.get("platform_type")
    if not platform:
        return None
    return platform == PLATFORM_CLOUD


def public_number(number: dict, *, manage: bool = False) -> dict:
    row = {
        "id": number["_id"],
        "label": number.get("label") or "",
        "phone": number.get("display_phone_number") or "",
        "verified_name": number.get("verified_name") or "",
        "kind": number.get("kind") or KIND_CLOUD_API,
        "status": number.get("status") or STATUS_CONNECTED,
        "disconnect_reason": number.get("disconnect_reason") or "",
        "api_linked": api_linked(number),
        "owner_user_id": number.get("owner_user_id"),
        "owner_name": number.get("owner_name") or "",
        "history": {
            "status": (number.get("history") or {}).get("status") or "none",
            "progress": (number.get("history") or {}).get("progress"),
        },
        "connected_at": iso(number.get("connected_at")),
        "last_event_at": iso(number.get("last_event_at")),
    }
    if manage:
        row["staff_ids"] = list(number.get("staff_ids") or [])
        row["waba_id"] = number.get("waba_id") or ""
        row["has_token"] = bool(number.get("token_enc"))
        # WhatsApp's own words when it would not hand the earlier chats over.
        said = (number.get("history") or {}).get("error")
        if said:
            row["history"]["error"] = said
    return row


def display_name(chat: dict, candidate: Optional[dict] = None, people=None) -> str:
    """The name a recruiter would know this person by, best first.

    `people` (`people.Directory`) knows the agency's own phones. A chat with a
    colleague is called after them, and a name that is only the business's own
    ("Adira Enterprises", which every one of its phones shows on WhatsApp) is
    passed over: it would name every colleague the same.
    """
    phone = f"+{chat['wa_id']}" if chat.get("wa_id") else ""

    def personal(name) -> str:
        name = str(name or "").strip()
        return "" if people is not None and people.is_business_name(name) else name

    return (
        personal(chat.get("contact_name"))
        or (people.name_for(chat.get("wa_id")) if people is not None else "")
        or (candidate or {}).get("name")
        or personal(chat.get("profile_name"))
        or (f"@{chat['username']}" if chat.get("username") else "")
        or phone
        or "WhatsApp user"
    )


def reply_state(chat: dict, number: dict) -> dict:
    """Whether a free-text reply can go out from the inbox now, and if not, why."""
    if (number.get("status") or STATUS_CONNECTED) != STATUS_CONNECTED:
        return {"can_reply": False, "reason": "number_disconnected", "window_expires_at": None}
    if not chat.get("wa_id"):
        return {"can_reply": False, "reason": "no_phone_number", "window_expires_at": None}
    last = as_utc(chat.get("last_inbound_at"))
    if not last:
        return {"can_reply": False, "reason": "window_not_open", "window_expires_at": None}
    expires = last + REPLY_WINDOW
    if expires <= now():
        return {"can_reply": False, "reason": "window_closed", "window_expires_at": iso(expires)}
    return {"can_reply": True, "reason": "", "window_expires_at": iso(expires)}


def public_chat(chat: dict, number: dict, candidate: Optional[dict] = None, people=None) -> dict:
    last = chat.get("last_message") or {}
    return {
        "id": chat["_id"],
        "number_id": chat["phone_number_id"],
        "number_label": number.get("label") or number.get("display_phone_number") or "",
        "name": display_name(chat, candidate, people),
        "phone": f"+{chat['wa_id']}" if chat.get("wa_id") else "",
        "profile_name": chat.get("profile_name") or "",
        "contact_name": chat.get("contact_name") or "",
        "candidate": candidate,
        "status": chat.get("status") or "open",
        "assigned_to": chat.get("assigned_to"),
        "assigned_name": chat.get("assigned_name") or "",
        "unread_count": int(chat.get("unread_count") or 0),
        "last_message_at": iso(chat.get("last_message_at")),
        "last_message": {
            "text": last.get("text") or "",
            "type": last.get("type") or "",
            "direction": last.get("direction") or "",
            "status": last.get("status") or "",
        } if last else None,
        **reply_state(chat, number),
    }


def public_message(message: dict) -> dict:
    media = message.get("media")
    return {
        "id": message["_id"],
        "chat_id": message["chat_id"],
        "direction": message["direction"],
        "origin": message.get("origin") or "",
        "sender_user_id": message.get("sender_user_id"),
        "sender_name": message.get("sender_name") or "",
        "type": message.get("type") or "text",
        "text": message.get("text") or "",
        "media": {
            "state": media.get("state") or "unavailable",
            "mime_type": media.get("mime_type") or "",
            "filename": media.get("filename") or "",
            "size": media.get("size"),
            "voice": bool(media.get("voice")),
        } if media else None,
        "location": message.get("location"),
        # What the bot offered under its words: reply buttons, or the rows of a list.
        "choices": [str(choice) for choice in message.get("choices") or []],
        "reaction": message.get("reaction") or "",
        "status": message.get("status") or "",
        "error": message.get("error"),
        "edited": bool(message.get("edited")),
        "revoked": bool(message.get("revoked")),
        "reply_to": message.get("context_id"),
        "at": iso(message.get("ts")),
    }


_MEDIA_WORDS = {
    "image": "Photo",
    "video": "Video",
    "audio": "Voice message",
    "document": "Document",
    "sticker": "Sticker",
    "media_placeholder": "Media",
}


def preview(message: dict) -> str:
    """One line for the chat list: the words, or what kind of thing it was."""
    if message.get("revoked"):
        return "This message was deleted"
    text = (message.get("text") or "").strip()
    kind = message.get("type") or "text"
    word = _MEDIA_WORDS.get(kind)
    if word:
        name = (message.get("media") or {}).get("filename")
        label = f"{word}: {name}" if kind == "document" and name else word
        return f"{label} · {text}"[:160] if text else label
    if text:
        return text[:160]
    if kind == "location":
        return "Location"
    if kind == "contacts":
        return "Contact card"
    if kind == "unsupported":
        return "Message not available here"
    return kind.replace("_", " ").capitalize()
