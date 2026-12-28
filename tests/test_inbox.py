"""The shared WhatsApp inbox (`app.inbox`): Meta's webhook in, the Inbox screen's API out.

Every test drives the real routes. Meta is played by `Meta` below, which
records the Graph calls and answers them; nothing reaches the network.

The cast: one number, a staff member's own phone on the WhatsApp Business app
(Ravi's, "919000000001"), which Asha was also given. Kumar has no number.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import mongomock
import pytest
from fastapi.testclient import TestClient

from app.api.routes import app, current_user
from app.config import settings
from app.core import security
from app.db.users import UserRepository, pages_for
from app.inbox import api as inbox_api
from app.inbox import bot_history, events, graph, outbound, repeats, store

SECRET = "app-secret-for-tests"
APP_ID = "2751464248635856"
NUMBER = "106540352242922"
WABA = "102290129340398"
BUSINESS = "919000000001"
PRIYA = "919876543210"


class Meta:
    """Graph API stand-in: answers every call the inbox makes and remembers it."""

    def __init__(self):
        self.calls: list[tuple] = []
        self.on_biz_app = True
        #: What Meta says of the number: "CLOUD_API" once its API can use it.
        self.platform = "CLOUD_API"
        #: What it starts saying once our app is subscribed, as after a sign-up.
        self.platform_once_subscribed: str | None = None
        self.fail_send: graph.GraphError | None = None
        self.fail_info: graph.GraphError | None = None
        self.fail_override: graph.GraphError | None = None
        #: The Meta apps already subscribed to the WABA before the inbox asks.
        self.subscribed: list[str] = []
        #: The app Meta says the token belongs to. None: it will not say.
        self.token_app: str | None = None
        #: What Meta answers when a phone is asked for its contacts and chats.
        self.fail_sync: graph.GraphError | None = None
        self.files: dict[str, bytes] = {"media-1": b"\x89PNG fake image bytes"}
        #: The account's message templates as Meta describes them. None: the token may not read them.
        self.templates: list[dict] | None = None
        self.sent = 0

    def request(self, method, path, *, token=None, params=None, json=None):
        self.calls.append((method, path, json or params))
        if path == "oauth/access_token":
            return {"access_token": "business-token-from-signup"}
        if path == "app" and self.token_app:
            return {"id": self.token_app}
        if path.endswith("/subscribed_apps"):
            if method == "GET":
                return {"data": [{"whatsapp_business_api_data": {"id": app_id}} for app_id in self.subscribed]}
            if self.platform_once_subscribed:
                self.platform = self.platform_once_subscribed
            return {"success": True}
        if path.endswith("/phone_numbers"):
            return {"data": [{"id": NUMBER, "display_phone_number": "+91 90000 00001"}]}
        if path.endswith("/message_templates"):
            if self.templates is None:
                raise graph.GraphError("(#10) Application does not have permission for this action", code=10, status=403)
            return {"data": [row for row in self.templates if params["name"] in row["name"]]}
        if path.endswith("/smb_app_data"):
            if self.fail_sync:
                raise self.fail_sync
            return {"messaging_product": "whatsapp", "request_id": f"req-{json['sync_type']}"}
        if path.endswith("/messages"):
            if self.fail_send:
                raise self.fail_send
            self.sent += 1
            return {"messages": [{"id": f"wamid.SENT{self.sent}"}]}
        if path == NUMBER and method == "POST":
            if self.fail_override and json["webhook_configuration"]["override_callback_uri"]:
                raise self.fail_override
            return {"success": True}
        if path == NUMBER:
            if self.fail_info:
                raise self.fail_info
            return {
                "id": NUMBER,
                "display_phone_number": "+91 90000 00001",
                "verified_name": "Ravi Recruiter",
                "is_on_biz_app": self.on_biz_app,
                **({"platform_type": self.platform} if self.platform else {}),
            }
        if path in self.files:
            return {"url": f"https://files.test/{path}", "mime_type": "image/png", "file_size": len(self.files[path])}
        raise graph.GraphError("Unsupported get request", code=100, status=400)

    def download(self, url, token, max_bytes):
        data = self.files[url.rsplit("/", 1)[1]]
        if len(data) > max_bytes:
            raise graph.GraphError("too large", code=-1)
        return data

    def paths(self, method: str) -> list[str]:
        return [path for verb, path, _ in self.calls if verb == method]

    def overrides(self) -> list[str]:
        """Each callback address a number was pointed at, in order; "" is a clearing."""
        return [
            body["webhook_configuration"]["override_callback_uri"]
            for verb, path, body in self.calls
            if verb == "POST" and path == NUMBER
        ]


class MemoryStorage:
    name = "memory"

    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def save(self, key, data, content_type=None):
        self.objects[key] = data
        return key

    def load(self, key):
        return self.objects[key]

    def exists(self, key):
        return key in self.objects

    def delete(self, key):
        self.objects.pop(key, None)


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(security, "_ITERATIONS", 1_000)
    monkeypatch.setattr(settings, "whatsapp_app_secret", SECRET)
    monkeypatch.setattr(settings, "whatsapp_app_id", APP_ID)
    monkeypatch.setattr(settings, "whatsapp_webhook_verify_token", "verify-me")
    monkeypatch.setattr(settings, "whatsapp_embedded_signup_config_id", "")
    monkeypatch.setattr(settings, "whatsapp_webhook_override_url", "")
    monkeypatch.setattr(settings, "whatsapp_service_key", "")
    client = mongomock.MongoClient(tz_aware=True)
    db = client["inbox"]
    users = UserRepository(collection=client["users"]["users"])
    people = {
        "admin": users.create("admin@adira.test", "pw", name="Admin", role="admin"),
        "ravi": users.create("ravi@adira.test", "pw", name="Ravi", role="staff"),
        "asha": users.create("asha@adira.test", "pw", name="Asha", role="staff"),
        "kumar": users.create("kumar@adira.test", "pw", name="Kumar", role="staff"),
    }
    meta = Meta()
    storage = MemoryStorage()
    pushed: list[dict] = []
    with patch("app.inbox.store.get_db", return_value=db), \
         patch("app.inbox.api.users", users), \
         patch("app.inbox.api._queued", return_value=False), \
         patch("app.inbox.events.publish", pushed.append), \
         patch("app.inbox.graph._request", meta.request), \
         patch("app.inbox.graph.media_bytes", meta.download), \
         patch("app.storage.factory.get_storage_backend", lambda name=None: storage):
        store.ensure_inbox_indexes()
        yield {
            "client": TestClient(app), "db": db, "people": people, "meta": meta,
            "storage": storage, "pushed": pushed,
        }
    app.dependency_overrides.clear()


def as_user(env, who: str) -> TestClient:
    app.dependency_overrides[current_user] = lambda: env["people"][who].to_public()
    return env["client"]


def connect(env, **overrides) -> dict:
    """Ravi's phone, with Asha also given access."""
    payload = {
        "phone_number_id": NUMBER,
        "waba_id": WABA,
        "access_token": "EAAG-a-long-system-user-token-for-tests",
        "label": "Ravi's phone",
        "owner_user_id": env["people"]["ravi"].id,
        "staff_ids": [env["people"]["asha"].id],
        **overrides,
    }
    response = as_user(env, "admin").post("/api/inbox/numbers", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


# --------------------------------------------------------------------------- #
#  Playing Meta
# --------------------------------------------------------------------------- #
def envelope(field: str, value: dict, entry_id: str = WABA) -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": entry_id,
            "changes": [{
                "field": field,
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"display_phone_number": BUSINESS, "phone_number_id": NUMBER},
                    **value,
                },
            }],
        }],
    }


def deliver(env, payload: dict, *, signed: bool = True, secret: str = SECRET):
    raw = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if signed:
        headers["X-Hub-Signature-256"] = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return env["client"].post("/webhooks/whatsapp", content=raw, headers=headers)


def stamp(minutes_ago: float = 0) -> str:
    return str(int((datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).timestamp()))


def inbound(text: str = "Hello, is the Dubai job still open?", *, wamid: str = "wamid.IN1", sender: str = PRIYA,
            minutes_ago: float = 0, name: str = "Priya N", **message) -> dict:
    body = {"from": sender, "id": wamid, "timestamp": stamp(minutes_ago), "type": "text", "text": {"body": text}}
    body.update(message)
    return envelope("messages", {
        "contacts": [{"profile": {"name": name}, "wa_id": sender}],
        "messages": [body],
    })


def echo(text: str = "Yes, send your CV please", *, wamid: str = "wamid.ECHO1", to: str = PRIYA,
         minutes_ago: float = 0) -> dict:
    return envelope("smb_message_echoes", {
        "message_echoes": [{
            "from": BUSINESS, "to": to, "id": wamid, "timestamp": stamp(minutes_ago),
            "type": "text", "text": {"body": text},
        }],
    })


def status(wamid: str, state: str, **extra) -> dict:
    return envelope("messages", {
        "statuses": [{"id": wamid, "status": state, "timestamp": stamp(), "recipient_id": PRIYA, **extra}],
    })


def chat_id(contact: str = PRIYA) -> str:
    return f"{NUMBER}:{contact}"


def thread(env, who: str = "ravi", contact: str = PRIYA) -> list[dict]:
    response = as_user(env, who).get(f"/api/inbox/chats/{chat_id(contact)}/messages")
    assert response.status_code == 200, response.text
    return response.json()["items"]


# --------------------------------------------------------------------------- #
#  The webhook itself
# --------------------------------------------------------------------------- #
def test_meta_can_verify_the_callback_url_only_with_the_right_word(env):
    ok = env["client"].get("/webhooks/whatsapp", params={
        "hub.mode": "subscribe", "hub.verify_token": "verify-me", "hub.challenge": "1158201444",
    })
    assert ok.status_code == 200
    assert ok.text == "1158201444"
    wrong = env["client"].get("/webhooks/whatsapp", params={
        "hub.mode": "subscribe", "hub.verify_token": "guess", "hub.challenge": "1158201444",
    })
    assert wrong.status_code == 403


def test_a_webhook_meta_did_not_sign_is_refused_and_nothing_is_kept(env):
    connect(env)
    assert deliver(env, inbound(), signed=False).status_code == 401
    assert deliver(env, inbound(), secret="someone-elses-secret").status_code == 401
    assert env["db"][store.EVENTS].count_documents({}) == 0
    assert env["db"][store.MESSAGES].count_documents({}) == 0


def test_with_no_app_secret_the_webhook_is_a_closed_door(env, monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_app_secret", "")
    assert deliver(env, inbound()).status_code == 503


def test_a_message_for_a_number_nobody_connected_is_dropped(env):
    assert deliver(env, inbound()).status_code == 200
    assert env["db"][store.CHATS].count_documents({}) == 0


# --------------------------------------------------------------------------- #
#  Messages in
# --------------------------------------------------------------------------- #
def test_a_candidates_message_opens_a_chat_assigned_to_the_phones_owner(env):
    connect(env)
    assert deliver(env, inbound()).status_code == 200

    chats = as_user(env, "ravi").get("/api/inbox/chats").json()["items"]
    assert len(chats) == 1
    chat = chats[0]
    assert chat["name"] == "Priya N"
    assert chat["phone"] == "+919876543210"
    assert chat["unread_count"] == 1
    assert chat["assigned_to"] == env["people"]["ravi"].id
    assert chat["last_message"]["text"] == "Hello, is the Dubai job still open?"
    assert chat["can_reply"] is True

    messages = thread(env)
    assert [(m["direction"], m["origin"], m["text"]) for m in messages] == [
        ("in", "contact", "Hello, is the Dubai job still open?"),
    ]


def test_the_same_message_sent_three_times_by_meta_is_shown_once(env):
    connect(env)
    for _ in range(3):
        assert deliver(env, inbound()).status_code == 200
    assert len(thread(env)) == 1
    chat = as_user(env, "ravi").get(f"/api/inbox/chats/{chat_id()}").json()
    assert chat["unread_count"] == 1
    assert env["db"][store.EVENTS].count_documents({"state": "done"}) == 3


def test_a_message_meta_first_calls_unsupported_is_shown_once_its_words_arrive(env):
    connect(env)
    deliver(env, inbound(type="unsupported", errors=[{"code": 131051, "title": "Message type unknown"}]))
    deliver(env, inbound("The real words"))
    # And the other way round: the placeholder must not wipe out what was said.
    deliver(env, inbound(type="unsupported", errors=[{"code": 131051, "title": "Message type unknown"}]))

    (row,) = env["db"][store.MESSAGES].find({})
    assert (row["type"], row["text"]) == ("text", "The real words") and "error" not in row
    chat = as_user(env, "ravi").get(f"/api/inbox/chats/{chat_id()}").json()
    assert chat["unread_count"] == 1 and chat["last_message"]["text"] == "The real words"


def test_one_notice_to_two_of_our_lines_is_kept_on_both(env):
    row = {"wamid": "wamid.NOTICE", "type": "system"}
    env["db"][store.MESSAGES].insert_many([
        {"_id": "one", "phone_number_id": "line-1", **row}, {"_id": "two", "phone_number_id": "line-2", **row},
        {"_id": "sending", "phone_number_id": "line-1"}, {"_id": "sending too", "phone_number_id": "line-1"},
    ])
    assert not events._insert({"_id": "again", "phone_number_id": "line-1", **row})
    assert repeats.find() == ([], [])


# --------------------------------------------------------------------------- #
#  Taking out what was filed twice before the index existed
# --------------------------------------------------------------------------- #
def _filed(env, key: str, wamid: str, second: int, **fields) -> None:
    at = datetime(2026, 12, 11, 12, 0, second, tzinfo=timezone.utc)
    env["db"][store.MESSAGES].insert_one({
        "_id": key, "wamid": wamid, "phone_number_id": NUMBER, "chat_id": chat_id(), "direction": "in",
        "ts": at, "seq": second, "created_at": at, "type": "text", "text": "Hello", **fields,
    })


@pytest.fixture
def filed_twice(env):
    connect(env)
    deliver(env, inbound(minutes_ago=60 * 24 * 60))
    messages = env["db"][store.MESSAGES]
    messages.delete_many({})
    messages.drop_index(store.ONE_PER_LINE)
    _filed(env, "same-1", "w.same", 1)
    _filed(env, "same-2", "w.same", 2)
    _filed(env, "real-1", "w.real", 3, type="unsupported", text="", error={"code": 1})
    _filed(env, "real-2", "w.real", 4, text="What was meant")
    _filed(env, "gone-1", "w.gone", 5, type="video", text="", revoked=True)
    _filed(env, "gone-2", "w.gone", 6, type="video", text="",
           media={"state": "stored", "sha256": "x", "storage_key": "video-copy"})
    _filed(env, "read-1", "w.read", 7, direction="out", status="sent", status_rank=1)
    _filed(env, "read-2", "w.read", 8, direction="out", status="read", status_rank=3)
    _filed(env, "alone", "w.alone", 9, text="Only once")
    env["storage"].objects["video-copy"] = b"video"
    return env


def _ids(env, name: str = store.MESSAGES) -> set[str]:
    return {row["_id"] for row in env["db"][name].find({})}


def test_looking_for_repeats_changes_nothing(filed_twice, capsys):
    before = list(filed_twice["db"][store.MESSAGES].find({}))
    assert repeats.main([]) == 0
    assert "extra copies 4, need a person 0" in capsys.readouterr().out
    assert list(filed_twice["db"][store.MESSAGES].find({})) == before
    assert _ids(filed_twice, store.REPEATS) == set() and not repeats.protected()


def test_the_copy_that_is_the_message_as_it_stands_is_the_one_kept(filed_twice):
    before = {row["_id"]: row for row in filed_twice["db"][store.MESSAGES].find({})}
    assert repeats.main(["--apply"]) == 0

    kept = {row["_id"]: row for row in filed_twice["db"][store.MESSAGES].find({})}
    assert set(kept) == {"same-1", "real-2", "gone-1", "read-2", "alone"}
    assert all(kept[key] == before[key] for key in kept), "a kept message is never altered"
    assert _ids(filed_twice, store.REPEATS) == {"same-2", "real-1", "gone-2", "read-1"}
    assert "video-copy" in filed_twice["storage"].objects
    assert repeats.protected() and repeats.main(["--apply"]) == 0

    # Everything can be put back exactly as it was.
    assert repeats.main(["--undo"]) == 0
    assert {row["_id"]: row for row in filed_twice["db"][store.MESSAGES].find({})} == before
    assert _ids(filed_twice, store.REPEATS) == set()


def test_copies_that_say_different_things_are_left_for_a_person(filed_twice):
    _filed(filed_twice, "odd-1", "w.odd", 10, text="One thing")
    _filed(filed_twice, "odd-2", "w.odd", 11, text="Another")
    assert repeats.main(["--apply"]) == 1, "the index cannot be built while they are there"
    assert {"odd-1", "odd-2"} <= _ids(filed_twice)
    assert "same-2" not in _ids(filed_twice)


def test_nothing_is_removed_that_was_not_backed_up(filed_twice, monkeypatch):
    monkeypatch.setattr(filed_twice["db"][store.REPEATS], "count_documents", lambda *_a, **_k: 0)
    before = _ids(filed_twice)
    with pytest.raises(RuntimeError):
        repeats.main(["--apply"])
    assert _ids(filed_twice) == before


def test_a_deletion_request_takes_the_removed_copies_and_their_files_too(filed_twice):
    repeats.main(["--apply"])
    events.purge_chats({"_id": chat_id()})
    assert _ids(filed_twice, store.REPEATS) == set() and "video-copy" not in filed_twice["storage"].objects


def test_a_new_message_is_pushed_to_the_owner_the_people_given_access_and_admins(env):
    connect(env)
    env["pushed"].clear()
    deliver(env, inbound())
    event = next(item for item in env["pushed"] if item["type"] == "inbox_message")
    assert sorted(event["target_user_ids"]) == sorted([env["people"]["ravi"].id, env["people"]["asha"].id])
    assert event["target_role"] == "admin"
    assert event["message"]["text"] == "Hello, is the Dubai job still open?"
    assert event["chat"]["unread_count"] == 1


def test_messages_stamped_with_the_same_second_keep_the_order_they_arrived_in(env):
    connect(env)
    same_second = stamp()
    for index in range(5):
        payload = inbound(f"line {index}", wamid=f"wamid.BURST{index}")
        payload["entry"][0]["changes"][0]["value"]["messages"][0]["timestamp"] = same_second
        deliver(env, payload)
    assert [m["text"] for m in thread(env)] == [f"line {index}" for index in range(5)]


def test_what_the_owner_sends_from_their_phone_appears_as_theirs_and_clears_unread(env):
    connect(env)
    deliver(env, inbound(minutes_ago=2))
    deliver(env, echo())

    messages = thread(env)
    assert [(m["direction"], m["origin"]) for m in messages] == [("in", "contact"), ("out", "phone_app")]
    assert messages[1]["sender_name"] == "Ravi"
    assert messages[1]["status"] == "sent"
    chat = as_user(env, "ravi").get(f"/api/inbox/chats/{chat_id()}").json()
    assert chat["unread_count"] == 0
    assert chat["last_message"]["direction"] == "out"


def test_a_message_the_candidate_deletes_or_edits_changes_the_one_on_screen(env):
    connect(env)
    deliver(env, inbound("My pasport number is K1234567", wamid="wamid.TYPO"))
    deliver(env, envelope("messages", {"messages": [{
        "from": PRIYA, "id": "wamid.EDIT", "timestamp": stamp(), "type": "edit",
        "edit": {"original_message_id": "wamid.TYPO",
                 "message": {"type": "text", "text": {"body": "My passport number is K1234567"}}},
    }]}))
    edited = thread(env)
    assert len(edited) == 1
    assert edited[0]["text"] == "My passport number is K1234567"
    assert edited[0]["edited"] is True

    deliver(env, envelope("messages", {"messages": [{
        "from": PRIYA, "id": "wamid.REVOKE", "timestamp": stamp(), "type": "revoke",
        "revoke": {"original_message_id": "wamid.TYPO"},
    }]}))
    gone = thread(env)
    assert len(gone) == 1
    assert gone[0]["revoked"] is True
    assert gone[0]["text"] == ""
    chat = as_user(env, "ravi").get(f"/api/inbox/chats/{chat_id()}").json()
    assert chat["last_message"]["text"] == "This message was deleted"


# --------------------------------------------------------------------------- #
#  Who sees what
# --------------------------------------------------------------------------- #
def test_only_the_owner_people_given_access_and_admins_can_see_a_numbers_chats(env):
    connect(env)
    deliver(env, inbound())

    for who in ("ravi", "asha", "admin"):
        assert len(as_user(env, who).get("/api/inbox/chats").json()["items"]) == 1, who
        assert as_user(env, who).get(f"/api/inbox/chats/{chat_id()}/messages").status_code == 200, who

    kumar = as_user(env, "kumar")
    assert kumar.get("/api/inbox/numbers").json()["items"] == []
    assert kumar.get("/api/inbox/chats").json()["items"] == []
    assert kumar.get(f"/api/inbox/chats/{chat_id()}").status_code == 404
    assert kumar.get(f"/api/inbox/chats/{chat_id()}/messages").status_code == 404
    assert kumar.post(f"/api/inbox/chats/{chat_id()}/messages", json={"text": "hi"}).status_code == 404
    assert kumar.get("/api/inbox/chats", params={"number": NUMBER}).status_code == 404


def test_a_number_is_called_after_the_staff_member_whose_own_phone_number_it_is(env):
    """Six numbers all read "Adira Enterprises": nobody had been named as the owner of any of them."""
    connect(env, owner_user_id=None, label="")
    people = inbox_api.users

    def named() -> str:
        return as_user(env, "admin").get("/api/inbox/numbers").json()["items"][0]["staff_name"]

    assert named() == "", "nobody's staff record carries this number"

    # Kumar's record has it the way people write a number: no country, a trunk 0, spaces.
    people.update_user(env["people"]["kumar"].id, phone="090000 00001")
    assert named() == "Kumar"
    assert as_user(env, "kumar").get("/api/inbox/numbers").json()["items"] == [], "being named is not being given access"

    # The same digits under another country's code is somebody else's phone.
    people.update_user(env["people"]["kumar"].id, phone="+971 9000000001")
    assert named() == ""
    people.update_user(env["people"]["kumar"].id, phone="+91 90000 00001")
    assert named() == "Kumar"

    # A record that holds two numbers is read as two numbers.
    people.update_user(env["people"]["kumar"].id, phone="98400 11111 / 90000 00001")
    assert named() == "Kumar"

    # Two people on one phone name neither, and someone who has left names nothing.
    people.update_user(env["people"]["asha"].id, phone="9000000001")
    assert named() == ""
    people.update_user(env["people"]["kumar"].id, active=False)
    assert named() == "Asha"


def test_a_chat_with_a_colleague_is_called_after_them_and_never_by_the_business_name(env):
    """Every phone of the agency shows the business's name on WhatsApp, so chats
    with colleagues all read "Adira Enterprises" (here the stand-in business is
    "Ravi Recruiter")."""
    connect(env)
    inbox_api.users.update_user(env["people"]["kumar"].id, phone="+91 98111 22222")
    # Another of the agency's numbers, with the person whose phone it is chosen.
    store.numbers().insert_one({
        "_id": "222000000000001", "display_phone_number": "919833344444", "label": "Ravi Recruiter",
        "verified_name": "Ravi Recruiter", "owner_name": "Asha", "status": "connected",
    })

    deliver(env, inbound("Can you take my 3 pm call?", sender="919811122222", name="Ravi Recruiter", wamid="wamid.K1"))
    assert env["pushed"][-1]["chat"]["name"] == "Kumar", "the live update names them too"
    deliver(env, inbound("Sending you two CVs", sender="919833344444", name="Ravi Recruiter", wamid="wamid.A1"))
    deliver(env, inbound("Is the Dubai job open?", sender=PRIYA, name="Ravi Recruiter", wamid="wamid.P1"))
    deliver(env, inbound("Hello", sender="919844455555", name="Meena", wamid="wamid.M1"))

    names = {chat["phone"]: chat["name"] for chat in listed(env)}
    assert names["+919811122222"] == "Kumar", "the phone on their staff record"
    assert names["+919833344444"] == "Asha", "one of the inbox's own numbers, by whose phone it is"
    assert names[f"+{PRIYA}"] == f"+{PRIYA}", "the business's own name names nobody: the number does"
    assert names["+919844455555"] == "Meena", "anyone else keeps their WhatsApp name"


def test_everyone_can_read_which_line_an_id_is_and_nothing_else_about_it(env):
    connect(env)
    # Kumar has no number of his own, and still opens candidates who wrote to this one.
    assert as_user(env, "kumar").get("/whatsapp-lines").json() == {
        "items": [{"id": NUMBER, "phone": BUSINESS, "name": "Ravi's phone"}]
    }


def test_only_an_administrator_can_connect_or_change_a_number(env):
    connect(env)
    ravi = as_user(env, "ravi")
    assert ravi.post("/api/inbox/numbers", json={
        "phone_number_id": "999999", "waba_id": "888888", "access_token": "x" * 40,
    }).status_code == 403
    assert ravi.patch(f"/api/inbox/numbers/{NUMBER}", json={"label": "Mine"}).status_code == 403
    assert ravi.delete(f"/api/inbox/numbers/{NUMBER}").status_code == 403
    listed = ravi.get("/api/inbox/numbers").json()["items"][0]
    assert "staff_ids" not in listed and "waba_id" not in listed


def test_the_inbox_page_is_on_every_roles_floor(env):
    for role in ("admin", "manager", "finance_manager", "staff"):
        assert "inbox" in pages_for(role), role


# --------------------------------------------------------------------------- #
#  Connecting a number
# --------------------------------------------------------------------------- #
def test_connecting_a_phone_subscribes_to_it_and_asks_for_its_contacts_and_chats(env):
    number = connect(env)
    assert number["kind"] == "business_app"
    assert number["phone"] == "919000000001"
    assert number["owner_name"] == "Ravi"
    assert number["history"]["status"] == "requested"

    posts = env["meta"].paths("POST")
    assert f"{WABA}/subscribed_apps" in posts
    synced = [body["sync_type"] for verb, path, body in env["meta"].calls if path.endswith("/smb_app_data")]
    assert synced == ["smb_app_state_sync", "history"]


def test_a_numbers_token_is_never_stored_or_returned_in_the_clear(env):
    connect(env)
    stored = env["db"][store.NUMBERS].find_one({"_id": NUMBER})
    assert "EAAG-a-long-system-user-token-for-tests" not in json.dumps(stored, default=str)
    assert store.token_for(stored) == "EAAG-a-long-system-user-token-for-tests"
    listed = as_user(env, "admin").get("/api/inbox/numbers").json()["items"][0]
    assert listed["has_token"] is True
    assert "token" not in {key for key in listed if key != "has_token"}
    assert "EAAG" not in json.dumps(listed)


def test_an_api_only_line_is_connected_without_asking_for_phone_history(env):
    env["meta"].on_biz_app = False
    number = connect(env, owner_user_id=None, label="Gulf hiring line")
    assert number["kind"] == "cloud_api"
    assert number["history"]["status"] == "none"
    assert not [path for path in env["meta"].paths("POST") if path.endswith("/smb_app_data")]
    # A shared line has no owner, so its chats start unassigned.
    deliver(env, inbound())
    chat = as_user(env, "asha").get(f"/api/inbox/chats/{chat_id()}").json()
    assert chat["assigned_to"] is None
    assert len(as_user(env, "asha").get("/api/inbox/chats", params={"view": "unassigned"}).json()["items"]) == 1


def test_a_phone_whose_app_was_never_linked_to_the_api_cannot_be_connected_by_hand(env):
    """Meta lists the phone and gives it an id, but sends its chats nowhere."""
    env["meta"].platform = "NOT_APPLICABLE"
    response = as_user(env, "admin").post("/api/inbox/numbers", json={
        "phone_number_id": NUMBER, "waba_id": WABA, "access_token": "EAAG-a-long-system-user-token-for-tests",
    })
    assert response.status_code == 409
    assert "has not been linked to WhatsApp's API" in response.json()["detail"]
    assert "Connect with WhatsApp" in response.json()["detail"]
    assert env["db"][store.NUMBERS].count_documents({}) == 0, "it must not sit in the list looking connected"
    assert not [path for path in env["meta"].paths("POST") if path.endswith(("/subscribed_apps", "/smb_app_data"))]


def test_an_api_line_that_was_never_registered_is_turned_away_as_well(env):
    env["meta"].on_biz_app = False
    env["meta"].platform = "NOT_APPLICABLE"
    response = as_user(env, "admin").post("/api/inbox/numbers", json={
        "phone_number_id": NUMBER, "waba_id": WABA, "access_token": "EAAG-a-long-system-user-token-for-tests",
    })
    assert response.status_code == 409
    assert "not registered on WhatsApp's Cloud API" in response.json()["detail"]


def test_a_number_meta_says_nothing_about_is_connected_as_before(env):
    env["meta"].platform = ""
    number = connect(env)
    assert number["status"] == "connected" and number["api_linked"] is None


def test_finishing_the_sign_up_is_what_links_a_phone_so_it_is_asked_again_afterwards(env):
    env["meta"].platform = "NOT_APPLICABLE"
    env["meta"].platform_once_subscribed = "CLOUD_API"
    response = as_user(env, "admin").post("/api/inbox/numbers/signup", json={
        "code": "AQBhlXsctMxJYbwbrpybxlo9tLPGy", "waba_id": WABA, "owner_user_id": env["people"]["ravi"].id,
    })
    assert response.status_code == 201, response.text
    assert response.json()["api_linked"] is True
    assert response.json()["history"]["status"] == "requested"


def test_a_sign_up_that_did_not_link_the_phone_is_kept_and_shown_for_what_it_is(env):
    """The code is spent either way, so the number is saved rather than thrown back."""
    env["meta"].platform = "NOT_APPLICABLE"
    response = as_user(env, "admin").post("/api/inbox/numbers/signup", json={
        "code": "AQBhlXsctMxJYbwbrpybxlo9tLPGy", "waba_id": WABA, "owner_user_id": env["people"]["ravi"].id,
    })
    assert response.status_code == 201, response.text
    assert response.json()["api_linked"] is False


def test_a_number_saved_before_this_was_checked_is_found_out_and_can_be_checked_again(env):
    connect(env)
    numbers = env["db"][store.NUMBERS]
    numbers.update_one({"_id": NUMBER}, {"$unset": {"platform_type": ""}, "$set": {"history.status": "failed"}})
    env["meta"].platform = "NOT_APPLICABLE"
    assert events.check_numbers() == 0, "connected a moment ago: Meta is not asked on every sweep"

    numbers.update_one({"_id": NUMBER}, {"$set": {"checked_at": store.now() - timedelta(minutes=11)}})
    env["pushed"].clear()
    assert events.check_numbers() == 1
    admin = as_user(env, "admin")
    assert admin.get("/api/inbox/numbers").json()["items"][0]["api_linked"] is False
    assert [item["type"] for item in env["pushed"]] == ["inbox_number"]
    assert events.check_numbers() == 0

    # Asking for its chats says what is wrong instead of passing on Meta's refusal.
    env["meta"].calls.clear()
    refused = admin.post(f"/api/inbox/numbers/{NUMBER}/sync")
    assert refused.status_code == 409
    assert "has not been linked to WhatsApp's API" in refused.json()["detail"]
    assert not [path for path in env["meta"].paths("POST") if path.endswith("/smb_app_data")]

    # The owner links the app on the phone; the same button now finds that out.
    env["meta"].platform = "CLOUD_API"
    linked = admin.post(f"/api/inbox/numbers/{NUMBER}/sync")
    assert linked.status_code == 200, linked.text
    assert linked.json()["api_linked"] is True
    assert linked.json()["history"]["status"] == "requested"


def test_an_api_line_that_is_registered_later_is_found_by_checking_again(env):
    env["meta"].on_biz_app = False
    env["meta"].platform = "NOT_APPLICABLE"
    admin = as_user(env, "admin")
    saved = admin.post("/api/inbox/numbers/signup", json={"code": "AQBhlXsctMxJYbwbrpybxlo9tLPGy", "waba_id": WABA})
    assert saved.status_code == 201 and saved.json()["api_linked"] is False

    still = admin.post(f"/api/inbox/numbers/{NUMBER}/check")
    assert still.status_code == 409 and "not registered on WhatsApp's Cloud API" in still.json()["detail"]
    assert as_user(env, "asha").post(f"/api/inbox/numbers/{NUMBER}/check").status_code in (403, 404)

    env["meta"].platform = "CLOUD_API"
    again = as_user(env, "admin").post(f"/api/inbox/numbers/{NUMBER}/check")
    assert again.status_code == 200 and again.json()["api_linked"] is True


def test_embedded_signup_spends_the_code_on_the_server_and_finds_the_number(env):
    response = as_user(env, "admin").post("/api/inbox/numbers/signup", json={
        "code": "AQBhlXsctMxJYbwbrpybxlo9tLPGy", "waba_id": WABA,
        "owner_user_id": env["people"]["ravi"].id,
    })
    assert response.status_code == 201, response.text
    assert response.json()["id"] == NUMBER
    exchange = next(body for verb, path, body in env["meta"].calls if path == "oauth/access_token")
    assert exchange["code"] == "AQBhlXsctMxJYbwbrpybxlo9tLPGy"
    assert exchange["client_secret"] == SECRET
    stored = env["db"][store.NUMBERS].find_one({"_id": NUMBER})
    assert store.token_for(stored) == "business-token-from-signup"


def test_removing_a_number_hides_it_and_purging_deletes_what_it_held(env):
    connect(env)
    deliver(env, inbound())
    admin = as_user(env, "admin")

    assert admin.delete(f"/api/inbox/numbers/{NUMBER}").json()["status"] == "removed"
    assert as_user(env, "ravi").get("/api/inbox/numbers").json()["items"] == []
    assert f"{WABA}/subscribed_apps" in env["meta"].paths("DELETE")
    # Meta keeps sending for a moment; a removed number takes nothing new.
    deliver(env, inbound("still there?", wamid="wamid.LATE"))
    assert env["db"][store.MESSAGES].count_documents({}) == 1

    purged = as_user(env, "admin").delete(f"/api/inbox/numbers/{NUMBER}", params={"purge": True}).json()
    assert purged["chats"] == 1 and purged["messages"] == 1
    assert env["db"][store.NUMBERS].count_documents({}) == 0
    assert env["db"][store.CHATS].count_documents({}) == 0


# --------------------------------------------------------------------------- #
#  A Meta app shared with the WhatsApp bot
# --------------------------------------------------------------------------- #
HERE = "https://api.adira.test/webhooks/whatsapp"


def test_on_an_app_shared_with_the_bot_a_number_is_routed_here_and_nothing_else_moves(env, monkeypatch):
    """The app's own callback is the bot's. Only the connected number comes here."""
    monkeypatch.setattr(settings, "whatsapp_webhook_override_url", HERE)
    env["meta"].subscribed = [APP_ID]  # the bot's app already listens to this account

    connect(env)
    assert env["meta"].overrides() == [HERE]
    override = next(body for verb, path, body in env["meta"].calls if verb == "POST" and path == NUMBER)
    assert override["webhook_configuration"]["verify_token"] == "verify-me"
    # Subscribing again would clear a callback override on the account: the bot's.
    assert f"{WABA}/subscribed_apps" not in env["meta"].paths("POST")
    # The address is set before the phone is asked for its chats, so they arrive here.
    order = [path for verb, path, _ in env["meta"].calls if verb == "POST"]
    assert order.index(NUMBER) < order.index(f"{NUMBER}/smb_app_data")

    as_user(env, "admin").delete(f"/api/inbox/numbers/{NUMBER}")
    assert env["meta"].paths("DELETE") == [], "the bot still needs the app subscribed"
    assert env["meta"].overrides() == [HERE], "cleared, the number's chats would go to the bot"


def test_a_subscription_the_inbox_made_is_undone_when_its_last_number_goes(env, monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_webhook_override_url", HERE)
    connect(env)
    assert f"{WABA}/subscribed_apps" in env["meta"].paths("POST")

    as_user(env, "admin").delete(f"/api/inbox/numbers/{NUMBER}")
    assert env["meta"].paths("DELETE") == [f"{WABA}/subscribed_apps"]
    assert env["meta"].overrides() == [HERE, ""]


def test_a_number_that_cannot_be_routed_here_is_not_left_half_connected(env, monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_webhook_override_url", HERE)
    env["meta"].fail_override = graph.GraphError("Callback verification failed", code=2200, status=400)

    response = as_user(env, "admin").post("/api/inbox/numbers", json={
        "phone_number_id": NUMBER, "waba_id": WABA, "access_token": "EAAG-a-long-system-user-token-for-tests",
    })
    assert response.status_code == 502
    assert "Callback verification failed" in response.json()["detail"]
    assert env["db"][store.NUMBERS].count_documents({}) == 0
    assert env["meta"].paths("DELETE") == [f"{WABA}/subscribed_apps"], "or its chats would reach the bot"


def test_the_override_needs_a_verify_word_before_anything_is_asked_of_meta(env, monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_webhook_override_url", HERE)
    monkeypatch.setattr(settings, "whatsapp_webhook_verify_token", "")
    response = as_user(env, "admin").post("/api/inbox/numbers", json={
        "phone_number_id": NUMBER, "waba_id": WABA, "access_token": "EAAG-a-long-system-user-token-for-tests",
    })
    assert response.status_code == 503
    assert env["meta"].calls == []


# --------------------------------------------------------------------------- #
#  A line the bot works on: the bot keeps it and passes a copy on
# --------------------------------------------------------------------------- #
BOT_KEY = "the-key-the-bot-and-the-crm-share"
BOT = {"X-Service-Key": BOT_KEY}
BY_HAND = {"phone_number_id": NUMBER, "waba_id": WABA, "access_token": "EAAG-a-long-system-user-token-for-tests"}


def a_server_meta_cannot_reach(env, monkeypatch):
    """Production as it was found: the Meta app is the bot's, and this server holds none of its settings."""
    monkeypatch.setattr(settings, "whatsapp_app_secret", "")
    monkeypatch.setattr(settings, "whatsapp_app_id", "")
    monkeypatch.setattr(settings, "whatsapp_webhook_verify_token", "")
    monkeypatch.setattr(settings, "whatsapp_service_key", BOT_KEY)
    env["meta"].token_app = APP_ID
    env["meta"].subscribed = [APP_ID]  # the bot's app has been listening to this account all along


def bot_asks(env):
    response = env["client"].get("/whatsapp/inbox-lines", headers=BOT)
    assert response.status_code == 200, response.text
    return response.json()


def bot_passes_on(env, payload: dict, headers: dict | None = None):
    return env["client"].post("/whatsapp/inbox-events", json=payload, headers=BOT if headers is None else headers)


def test_a_number_is_not_saved_where_nothing_could_ever_reach_it(env, monkeypatch):
    """What happened: the number sat in the list as "Connected" and stayed empty."""
    a_server_meta_cannot_reach(env, monkeypatch)
    admin = as_user(env, "admin")
    assert admin.get("/api/inbox/config").json()["webhook_ready"] is False

    response = admin.post("/api/inbox/numbers", json=BY_HAND)
    assert response.status_code == 503
    assert "cannot receive WhatsApp messages yet" in response.json()["detail"]
    assert env["db"][store.NUMBERS].count_documents({}) == 0
    assert env["meta"].calls == [], "nothing is asked of Meta for a number that could not fill"


def test_the_bot_asking_for_the_numbers_is_how_the_inbox_knows_it_is_there(env, monkeypatch):
    a_server_meta_cannot_reach(env, monkeypatch)
    assert env["client"].get("/whatsapp/inbox-lines").status_code == 401
    assert env["client"].get("/whatsapp/inbox-lines", headers={"X-Service-Key": "a-guess"}).status_code == 401
    assert as_user(env, "admin").get("/api/inbox/config").json()["webhook_ready"] is False

    assert as_user(env, "admin").get("/api/inbox/config").json()["relay_known"] is False
    assert bot_asks(env) == {"phone_number_ids": [], "waba_ids": []}
    config = as_user(env, "admin").get("/api/inbox/config").json()
    assert (config["webhook_ready"], config["relay"], config["relay_known"]) == (True, True, True)
    told_to_staff = as_user(env, "ravi").get("/api/inbox/config").json()
    assert told_to_staff["webhook_ready"] is True and told_to_staff["relay_known"] is None

    # A bot that has stopped asking has stopped passing things on. That it ever
    # did is still known: "the bot went quiet" is not "nobody set this up".
    env["db"][store.RELAY].update_one({"_id": "bot"}, {"$set": {"seen_at": store.now() - timedelta(minutes=6)}})
    config = as_user(env, "admin").get("/api/inbox/config").json()
    assert (config["webhook_ready"], config["relay"], config["relay_known"]) == (False, False, True)


def test_a_line_the_bot_works_on_stays_with_the_bot_and_its_copy_fills_the_inbox(env, monkeypatch):
    a_server_meta_cannot_reach(env, monkeypatch)
    bot_asks(env)

    number = connect(env)
    assert number["status"] == "connected" and number["api_linked"] is True
    # Nothing is moved at Meta: the bot goes on hearing the line exactly as before.
    assert f"{WABA}/subscribed_apps" not in env["meta"].paths("POST")
    assert env["meta"].overrides() == []
    assert bot_asks(env) == {"phone_number_ids": [NUMBER], "waba_ids": [WABA]}

    assert bot_passes_on(env, inbound()).json() == {"received": True, "kept": True}
    assert bot_passes_on(env, echo()).status_code == 200
    assert [(m["direction"], m["text"]) for m in thread(env)] == [
        ("in", "Hello, is the Dubai job still open?"), ("out", "Yes, send your CV please"),
    ]
    assert as_user(env, "admin").get("/api/inbox/numbers").json()["items"][0]["last_event_at"]

    # Taking the number out of the inbox must not take the account away from the bot.
    as_user(env, "admin").delete(f"/api/inbox/numbers/{NUMBER}")
    assert env["meta"].paths("DELETE") == []
    assert bot_asks(env) == {"phone_number_ids": [], "waba_ids": []}


def test_the_bots_copy_is_taken_only_with_the_key_and_only_for_this_inboxs_numbers(env, monkeypatch):
    a_server_meta_cannot_reach(env, monkeypatch)
    bot_asks(env)
    connect(env)

    assert bot_passes_on(env, inbound(), headers={}).status_code == 401
    assert bot_passes_on(env, inbound(), headers={"X-Service-Key": "a-guess"}).status_code == 401
    assert env["db"][store.EVENTS].count_documents({}) == 0

    # The bot's app hears every number the agency runs. One of those is not this inbox's.
    someone_elses = {
        "field": "messages",
        "value": {
            "messaging_product": "whatsapp",
            "metadata": {"display_phone_number": "919111111111", "phone_number_id": "999999999999"},
            "contacts": [{"profile": {"name": "A candidate of the bot's"}, "wa_id": "919222222222"}],
            "messages": [{"from": "919222222222", "id": "wamid.NOT-OURS", "timestamp": stamp(),
                          "type": "text", "text": {"body": "my passport number is K1234567"}}],
        },
    }
    mixed = inbound()
    mixed["entry"][0]["changes"].append(someone_elses)
    assert bot_passes_on(env, mixed).json()["kept"] is True
    kept = env["db"][store.EVENTS].find_one({})["body"]
    assert "wamid.IN1" in kept
    assert "K1234567" not in kept and "999999999999" not in kept, "not ours, so not kept for a single day"

    env["db"][store.EVENTS].delete_many({})
    nothing_ours = {"object": "whatsapp_business_account", "entry": [{"id": "1", "changes": [someone_elses]}]}
    assert bot_passes_on(env, nothing_ours).json() == {"received": True, "kept": False}
    assert env["db"][store.EVENTS].count_documents({}) == 0
    assert env["client"].post("/whatsapp/inbox-events", content=b"not json", headers=BOT).status_code == 400


def test_a_message_that_arrives_from_meta_and_from_the_bot_is_filed_once(env, monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_service_key", BOT_KEY)
    connect(env)
    assert deliver(env, inbound()).status_code == 200
    assert bot_passes_on(env, inbound()).status_code == 200
    assert len(thread(env)) == 1
    assert env["db"][store.CHATS].find_one({"_id": chat_id()})["unread_count"] == 1


def test_the_bots_copy_brings_the_news_that_a_phone_was_disconnected(env, monkeypatch):
    """Meta sends that only to the app's own callback, so only the bot hears it."""
    a_server_meta_cannot_reach(env, monkeypatch)
    bot_asks(env)
    connect(env)
    bot_passes_on(env, {
        "object": "whatsapp_business_account",
        "entry": [{"id": "2949482758682047", "changes": [{
            "field": "account_update",
            "value": {"event": "PARTNER_REMOVED", "waba_info": {"waba_id": WABA},
                      "disconnection_info": {"reason": "PRIMARY_INACTIVITY", "initiated_by": "SYSTEM"}},
        }]}],
    })
    number = as_user(env, "ravi").get("/api/inbox/numbers").json()["items"][0]
    assert (number["status"], number["disconnect_reason"]) == ("disconnected", "PRIMARY_INACTIVITY")


def test_an_account_the_bot_does_not_hear_yet_is_not_handed_to_it(env, monkeypatch):
    """Subscribing it would put a number the bot has never worked on in front of the bot."""
    a_server_meta_cannot_reach(env, monkeypatch)
    env["meta"].subscribed = []
    bot_asks(env)
    response = as_user(env, "admin").post("/api/inbox/numbers", json=BY_HAND)
    assert response.status_code == 409
    assert "WhatsApp bot, which answers whatever reaches it" in response.json()["detail"]
    assert f"{WABA}/subscribed_apps" not in env["meta"].paths("POST")
    assert env["db"][store.NUMBERS].count_documents({}) == 0


def test_with_an_address_to_route_to_only_a_number_new_to_the_app_is_routed_here(env, monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_webhook_override_url", HERE)
    monkeypatch.setattr(settings, "whatsapp_service_key", BOT_KEY)
    bot_asks(env)

    env["meta"].subscribed = [APP_ID]  # a line the bot already works on
    connect(env)
    assert env["meta"].overrides() == [], "pointed here, the bot would go deaf on its own line"
    assert f"{WABA}/subscribed_apps" not in env["meta"].paths("POST")

    env["db"][store.NUMBERS].delete_many({})
    env["meta"].calls.clear()
    env["meta"].subscribed = []  # a staff phone the app has never heard
    connect(env)
    assert f"{WABA}/subscribed_apps" in env["meta"].paths("POST")
    assert env["meta"].overrides() == [HERE], "or the bot would start answering on a staff phone"

    # That one is the inbox's own doing, so removing the number undoes it.
    as_user(env, "admin").delete(f"/api/inbox/numbers/{NUMBER}")
    assert env["meta"].paths("DELETE") == [f"{WABA}/subscribed_apps"]


def test_a_bot_that_is_down_for_a_while_does_not_lose_its_line_to_the_inbox(env, monkeypatch):
    """Where a number's messages go at Meta must not depend on whether the bot is up this minute."""
    monkeypatch.setattr(settings, "whatsapp_webhook_override_url", HERE)
    monkeypatch.setattr(settings, "whatsapp_service_key", BOT_KEY)
    bot_asks(env)
    env["db"][store.RELAY].update_one({"_id": "bot"}, {"$set": {"seen_at": store.now() - timedelta(hours=3)}})
    assert store.relay_alive() is False and store.relay_known() is True

    env["meta"].subscribed = [APP_ID]  # the line agents send CVs to
    connect(env)
    assert env["meta"].overrides() == [], "the bot came back up deaf on its own line"
    assert f"{WABA}/subscribed_apps" not in env["meta"].paths("POST")


def test_connect_with_whatsapp_is_offered_only_where_a_new_phone_would_reach_the_crm_alone(env, monkeypatch):
    """By the time the server hears of a sign-up the phone is already linked, so this is settled before."""
    monkeypatch.setattr(settings, "whatsapp_embedded_signup_config_id", "1234567890")
    admin = as_user(env, "admin")
    config = admin.get("/api/inbox/config").json()
    assert config["signup"] == {
        "app_id": APP_ID, "config_id": "1234567890", "graph_version": settings.whatsapp_graph_version,
    }
    assert config["signup_missing"] == []

    # The Meta app turns out to be the bot's. A phone linked now would have its chats answered by the bot.
    monkeypatch.setattr(settings, "whatsapp_service_key", BOT_KEY)
    bot_asks(env)
    config = admin.get("/api/inbox/config").json()
    assert config["signup"] is None
    assert config["signup_missing"] == ["WHATSAPP_WEBHOOK_OVERRIDE_URL"]

    monkeypatch.setattr(settings, "whatsapp_webhook_override_url", HERE)
    config = admin.get("/api/inbox/config").json()
    assert config["signup"]["app_id"] == APP_ID and config["signup_missing"] == []

    told_to_staff = as_user(env, "ravi").get("/api/inbox/config").json()
    assert told_to_staff["signup"] is None and told_to_staff["signup_missing"] is None


def test_the_numbers_screen_can_say_what_the_server_was_never_given(env, monkeypatch):
    a_server_meta_cannot_reach(env, monkeypatch)
    bot_asks(env)
    assert as_user(env, "admin").get("/api/inbox/config").json()["signup_missing"] == [
        "WHATSAPP_APP_ID", "WHATSAPP_APP_SECRET", "WHATSAPP_EMBEDDED_SIGNUP_CONFIG_ID",
        "WHATSAPP_WEBHOOK_VERIFY_TOKEN", "WHATSAPP_WEBHOOK_OVERRIDE_URL",
    ]


def test_a_phone_linked_from_here_on_the_bots_app_comes_to_the_crm_alone_with_its_earlier_chats(env, monkeypatch):
    """The concept: link a staff phone, and its chats so far come in as well as the new ones."""
    monkeypatch.setattr(settings, "whatsapp_embedded_signup_config_id", "1234567890")
    monkeypatch.setattr(settings, "whatsapp_webhook_override_url", HERE)
    monkeypatch.setattr(settings, "whatsapp_service_key", BOT_KEY)
    bot_asks(env)
    env["meta"].subscribed = []  # a staff phone, new to the app
    env["meta"].platform = "NOT_APPLICABLE"
    env["meta"].platform_once_subscribed = "CLOUD_API"

    saved = as_user(env, "admin").post(
        "/api/inbox/numbers/signup", json={"code": "AQBhlXsctMxJYbwbrpybxlo9tLPGy", "waba_id": WABA, "label": "Ravi"},
    )
    assert saved.status_code == 201, saved.text
    number = saved.json()
    assert (number["status"], number["api_linked"], number["history"]["status"]) == ("connected", True, "requested")
    assert env["meta"].overrides() == [HERE], "its chats would have gone to the bot"
    asked_for = [call[2]["sync_type"] for call in env["meta"].calls if call[1].endswith("/smb_app_data")]
    assert asked_for == ["smb_app_state_sync", "history"]

    # The bot is not given this number's messages, but Meta tells only the app's
    # own callback when a phone is disconnected, so it still passes that on.
    assert bot_asks(env) == {"phone_number_ids": [NUMBER], "waba_ids": [WABA]}


def test_a_subscription_nobody_can_vouch_for_is_never_undone(env, monkeypatch):
    """Unsubscribing an account the bot listens to silences the bot on every number in it."""
    # A record from before: the server did not know its app id, subscribed
    # anyway, and wrote down that the subscription was its own.
    connect(env)
    env["db"][store.NUMBERS].update_one(
        {"_id": NUMBER}, {"$set": {"subscribed_by_inbox": True}, "$unset": {"subscription_ours": ""}},
    )
    as_user(env, "admin").delete(f"/api/inbox/numbers/{NUMBER}")
    assert env["meta"].paths("DELETE") == []

    # And now: with no way to tell whose subscription it is, it is made (an app
    # of the inbox's own needs it) but never claimed.
    env["db"][store.NUMBERS].delete_many({})
    env["meta"].calls.clear()
    monkeypatch.setattr(settings, "whatsapp_app_id", "")
    connect(env)
    assert f"{WABA}/subscribed_apps" in env["meta"].paths("POST")
    assert not env["db"][store.NUMBERS].find_one({"_id": NUMBER}).get("subscription_ours")
    as_user(env, "admin").delete(f"/api/inbox/numbers/{NUMBER}")
    assert env["meta"].paths("DELETE") == []


def test_meta_is_asked_which_app_a_token_belongs_to_before_the_servers_own_setting(env, monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_app_id", "")
    env["meta"].token_app = APP_ID
    env["meta"].subscribed = [APP_ID]
    connect(env)
    assert f"{WABA}/subscribed_apps" not in env["meta"].paths("POST"), "already subscribed: left exactly as it is"


NOT_ONBOARDED = "This API is only available to WhatsApp Business App phone numbers onboarded on to WhatsApp Business Platform"


def test_a_phone_linked_long_ago_keeps_its_earlier_chats_and_the_reason_is_said_plainly(env):
    """Rafi's line: on the bot for weeks before it was added here. Meta's own words explain nothing."""
    env["meta"].fail_sync = graph.GraphError(NOT_ONBOARDED, code=100, status=400)
    number = connect(env)
    assert number["status"] == "connected", "the number is connected all the same, and new messages arrive"
    assert number["history"]["status"] == "refused"
    # Meta's own words are kept for the administrator, next to the explanation, and for nobody else.
    assert number["history"]["error"] == NOT_ONBOARDED
    assert "error" not in as_user(env, "ravi").get("/api/inbox/numbers").json()["items"][0]["history"]

    again = as_user(env, "admin").post(f"/api/inbox/numbers/{NUMBER}/sync")
    assert again.status_code == 409
    detail = again.json()["detail"]
    assert "first 24 hours" in detail and "New messages are not affected" in detail
    assert NOT_ONBOARDED not in detail

    deliver(env, inbound())
    assert len(thread(env)) == 1


def test_metas_sentence_about_the_phone_is_a_refusal_whatever_code_comes_with_it(env):
    """Its documentation lists no code for it, so the sentence is what it is known by."""
    env["meta"].fail_sync = graph.GraphError(NOT_ONBOARDED, code=131000, status=500)
    assert connect(env)["history"]["status"] == "refused"


def test_a_phone_that_was_disconnected_and_linked_again_can_be_asked_again(env):
    """The one way to its earlier chats once WhatsApp has refused: so the refusal must not be final here."""
    env["meta"].fail_sync = graph.GraphError(NOT_ONBOARDED, code=100, status=400)
    connect(env)
    env["meta"].fail_sync = None  # the owner disconnected the phone and linked it again
    asked = as_user(env, "admin").post(f"/api/inbox/numbers/{NUMBER}/sync")
    assert asked.status_code == 200, asked.text
    assert asked.json()["history"] == {"status": "requested", "progress": None}, "the old refusal is not kept"


def test_a_history_request_that_did_not_get_through_can_be_tried_again(env):
    env["meta"].fail_sync = graph.GraphError("Could not reach Meta: ConnectTimeout")
    assert connect(env)["history"]["status"] == "failed"
    busy = as_user(env, "admin").post(f"/api/inbox/numbers/{NUMBER}/sync")
    assert busy.status_code == 502 and "Try again in a minute" in busy.json()["detail"]

    env["meta"].fail_sync = graph.GraphError("Too many calls", code=4, status=400)
    as_user(env, "admin").post(f"/api/inbox/numbers/{NUMBER}/sync")
    assert env["db"][store.NUMBERS].find_one({"_id": NUMBER})["history"]["status"] == "failed", "a rate limit is not an answer"

    env["meta"].fail_sync = None
    assert as_user(env, "admin").post(f"/api/inbox/numbers/{NUMBER}/sync").json()["history"]["status"] == "requested"


def test_a_number_whose_access_was_withdrawn_is_found_without_a_webhook(env):
    """`account_update` goes to the app's own callback, which may be the bot's."""
    connect(env)
    assert events.check_numbers() == 0, "just connected: not due yet"

    env["db"][store.NUMBERS].update_one(
        {"_id": NUMBER}, {"$set": {"checked_at": store.now() - events.NUMBER_CHECK_EVERY - timedelta(minutes=1)}},
    )
    env["meta"].fail_info = graph.GraphError("Error validating access token", code=190, status=401)
    env["pushed"].clear()
    assert events.check_numbers() == 1

    number = as_user(env, "ravi").get("/api/inbox/numbers").json()["items"][0]
    assert (number["status"], number["disconnect_reason"]) == ("disconnected", "ACCESS_LOST")
    assert [item["type"] for item in env["pushed"]] == ["inbox_number"]
    assert events.check_numbers() == 0, "a disconnected number is not asked about again"


def test_a_slow_answer_from_meta_does_not_disconnect_a_number(env):
    connect(env)
    env["db"][store.NUMBERS].update_one({"_id": NUMBER}, {"$unset": {"checked_at": ""}})
    env["meta"].fail_info = graph.GraphError("Could not reach Meta: ReadTimeout")
    assert events.check_numbers() == 1
    assert as_user(env, "ravi").get("/api/inbox/numbers").json()["items"][0]["status"] == "connected"


def test_a_reply_refused_for_a_dead_token_marks_the_number_disconnected(env):
    connect(env)
    deliver(env, inbound())
    env["meta"].fail_send = graph.GraphError("Error validating access token", code=190, status=401)
    failed = as_user(env, "ravi").post(f"/api/inbox/chats/{chat_id()}/messages", json={"text": "Hello"})
    assert failed.json()["status"] == "failed"
    chat = as_user(env, "ravi").get(f"/api/inbox/chats/{chat_id()}").json()
    assert (chat["can_reply"], chat["reason"]) == (False, "number_disconnected")


# --------------------------------------------------------------------------- #
#  What the bot itself sends
# --------------------------------------------------------------------------- #
#  Meta tells an app what became of a message it sent and never what it said.
#  So the bot hands the inbox the request it made of Meta, in Meta's envelope.
AGENT = "919811111111"
BOT_TEXT = {"type": "text", "text": {"preview_url": False, "body": "Thanks Priya. Which country are you applying for?"}}
BOT_BUTTONS = {
    "type": "interactive",
    "interactive": {
        "type": "button",
        "body": {"text": "Do you have a passport?"},
        "action": {"buttons": [
            {"type": "reply", "reply": {"id": "passport_yes", "title": "Yes"}},
            {"type": "reply", "reply": {"id": "passport_no", "title": "No"}},
        ]},
    },
}
BOT_LIST = {
    "type": "interactive",
    "interactive": {
        "type": "list",
        "body": {"text": "Which country?"},
        "action": {"button": "Choose", "sections": [{"rows": [
            {"id": "ae", "title": "UAE", "description": "Dubai, Abu Dhabi"},
            {"id": "sa", "title": "Saudi Arabia"},
        ]}]},
    },
}
JOB_ORDER = {
    "type": "template",
    "template": {
        "name": "agent_job_order",
        "language": {"code": "en"},
        "components": [
            {"type": "header", "parameters": [{"type": "image", "image": {"link": "https://files.test/poster.png"}}]},
            {"type": "body", "parameters": [
                {"type": "text", "text": "Ramesh"}, {"type": "text", "text": "UAE"}, {"type": "text", "text": "Electrician"},
            ]},
        ],
    },
}
JOB_ORDER_AT_META = {
    "name": "agent_job_order",
    "language": "en",
    "status": "APPROVED",
    "parameter_format": "POSITIONAL",
    "components": [
        {"type": "HEADER", "format": "IMAGE"},
        {"type": "BODY", "text": "Hello {{1}},\n\nCountry: {{2}}\nPosition: {{3}}"},
        {"type": "FOOTER", "text": "Adira Enterprises"},
        {"type": "BUTTONS", "buttons": [{"type": "QUICK_REPLY", "text": "I have candidates"}]},
    ],
}


def bot_sent(message: dict, *, wamid: str = "wamid.BOT1", to: str = PRIYA, minutes_ago: float = 0) -> dict:
    """One message the bot sent: the request it made of Meta, WhatsApp's id for it, and when."""
    return envelope("bot_message_echoes", {
        "message_echoes": [{"id": wamid, "to": to, "timestamp": stamp(minutes_ago), **message}],
    })


def a_line_the_bot_works_on(env, monkeypatch):
    a_server_meta_cannot_reach(env, monkeypatch)
    bot_asks(env)
    connect(env)


def listed(env, who: str = "ravi") -> list[dict]:
    return as_user(env, who).get("/api/inbox/chats").json()["items"]


def asked_for_templates(env) -> list[dict]:
    return [asked for verb, path, asked in env["meta"].calls if path == f"{WABA}/message_templates"]


def test_what_the_bot_sends_is_in_the_chat_as_the_bots_own(env, monkeypatch):
    """What was missing: the line showed what people wrote and nothing the bot answered."""
    a_line_the_bot_works_on(env, monkeypatch)
    bot_passes_on(env, inbound(minutes_ago=1))
    env["pushed"].clear()

    assert bot_passes_on(env, bot_sent(BOT_TEXT)).json() == {"received": True, "kept": True}
    asked, answered = thread(env)
    assert (answered["direction"], answered["origin"], answered["status"]) == ("out", "bot", "sent")
    assert answered["text"] == "Thanks Priya. Which country are you applying for?"
    assert (answered["sender_name"], answered["sender_user_id"]) == ("", None), "the bot's, not the phone owner's"

    chat = listed(env)[0]
    assert (chat["last_message"]["text"], chat["last_message"]["direction"]) == (answered["text"], "out")
    assert chat["unread_count"] == 1, "the bot answering is not a person having read it"
    assert [item["type"] for item in env["pushed"]] == ["inbox_message"]


def test_the_choices_the_bot_offered_are_kept_with_its_words(env, monkeypatch):
    a_line_the_bot_works_on(env, monkeypatch)
    bot_passes_on(env, inbound(minutes_ago=3))
    bot_passes_on(env, bot_sent(BOT_BUTTONS, wamid="wamid.BOT-BUTTONS", minutes_ago=2))
    bot_passes_on(env, bot_sent(BOT_LIST, wamid="wamid.BOT-LIST", minutes_ago=1))
    where = {"type": "interactive", "interactive": {
        "type": "location_request_message",
        "body": {"text": "Share your location to check in."},
        "action": {"name": "send_location"},
    }}
    bot_passes_on(env, bot_sent(where, wamid="wamid.BOT-WHERE"))

    written, *offered = thread(env)
    assert written["choices"] == []
    assert [(m["type"], m["text"], m["choices"]) for m in offered] == [
        ("interactive", "Do you have a passport?", ["Yes", "No"]),
        ("interactive", "Which country?", ["UAE", "Saudi Arabia"]),
        ("interactive", "Share your location to check in.", ["Send location"]),
    ]
    assert listed(env)[0]["last_message"]["text"] == "Share your location to check in."


def test_a_bot_message_gets_its_ticks_from_metas_reports_whichever_arrives_first(env, monkeypatch):
    a_line_the_bot_works_on(env, monkeypatch)
    bot_passes_on(env, inbound(minutes_ago=1))
    # Meta's report can reach the bot, and so the inbox, before the bot's own copy does.
    bot_passes_on(env, status("wamid.BOT1", "delivered"))
    bot_passes_on(env, bot_sent(BOT_TEXT))
    assert thread(env)[-1]["status"] == "delivered"
    bot_passes_on(env, status("wamid.BOT1", "read"))
    assert thread(env)[-1]["status"] == "read"

    bot_passes_on(env, bot_sent(BOT_BUTTONS, wamid="wamid.BOT2"))
    bot_passes_on(env, status("wamid.BOT2", "failed", errors=[{"code": 131026, "title": "Message undeliverable"}]))
    refused = thread(env)[-1]
    assert (refused["status"], refused["error"]["code"]) == ("failed", 131026)
    # It was the bot's to send, so it is not the inbox's to send again.
    again = as_user(env, "ravi").post(f"/api/inbox/messages/{refused['id']}/retry")
    assert again.status_code == 409 and again.json()["detail"]["code"] == "not_failed"


def test_a_bot_message_handed_over_more_than_once_is_filed_once(env, monkeypatch):
    a_line_the_bot_works_on(env, monkeypatch)
    bot_passes_on(env, inbound(minutes_ago=1))
    for _ in range(3):
        assert bot_passes_on(env, bot_sent(BOT_TEXT)).status_code == 200
    assert [m["direction"] for m in thread(env)] == ["in", "out"]


def test_a_bot_message_on_a_number_this_inbox_does_not_read_is_not_kept(env, monkeypatch):
    a_line_the_bot_works_on(env, monkeypatch)
    elsewhere = bot_sent(BOT_TEXT)
    elsewhere["entry"][0]["changes"][0]["value"]["metadata"]["phone_number_id"] = "999999999999"
    assert bot_passes_on(env, elsewhere).json() == {"received": True, "kept": False}
    assert env["db"][store.MESSAGES].count_documents({}) == 0


def test_a_template_reads_as_the_person_received_it_and_meta_is_asked_for_its_words_once(env, monkeypatch):
    a_line_the_bot_works_on(env, monkeypatch)
    env["meta"].templates = [{**JOB_ORDER_AT_META, "name": "agent_job_order_details"}, JOB_ORDER_AT_META]
    bot_passes_on(env, inbound(minutes_ago=5))
    bot_passes_on(env, bot_sent(JOB_ORDER, wamid="wamid.JOB1"))

    template = thread(env)[-1]
    assert (template["type"], template["origin"]) == ("template", "bot")
    assert template["text"] == (
        "https://files.test/poster.png\n\n"
        "Hello Ramesh,\n\nCountry: UAE\nPosition: Electrician\n\n"
        "Adira Enterprises"
    )
    assert template["choices"] == ["I have candidates"]

    # A broadcast is one template to everyone it goes to: Meta is asked about it once.
    bot_passes_on(env, bot_sent(JOB_ORDER, wamid="wamid.JOB2", to=AGENT))
    assert [asked["name"] for asked in asked_for_templates(env)] == ["agent_job_order"]


def test_a_template_meta_will_not_describe_is_shown_by_its_name_and_values(env, monkeypatch):
    """A token that may not read templates must not cost the inbox the message."""
    a_line_the_bot_works_on(env, monkeypatch)
    bot_passes_on(env, inbound(minutes_ago=5))
    bot_passes_on(env, bot_sent(JOB_ORDER, wamid="wamid.JOB1"))
    assert thread(env)[-1]["text"] == "Template: agent_job_order\nhttps://files.test/poster.png\nRamesh\nUAE\nElectrician"

    bot_passes_on(env, bot_sent(JOB_ORDER, wamid="wamid.JOB2"))
    assert len(asked_for_templates(env)) == 1, "Meta is not asked again for every message of a broadcast"

    # Later it is, and from then on the words are Meta's.
    env["db"][store.TEMPLATES].update_many({}, {"$set": {"asked_at": store.now() - timedelta(minutes=31)}})
    env["meta"].templates = [JOB_ORDER_AT_META]
    bot_passes_on(env, bot_sent(JOB_ORDER, wamid="wamid.JOB3"))
    assert len(asked_for_templates(env)) == 2
    assert thread(env)[-1]["text"].startswith("https://files.test/poster.png\n\nHello Ramesh,")

    # Words it once gave are kept while it will not give them again.
    env["db"][store.TEMPLATES].update_many({}, {"$set": {"asked_at": store.now() - timedelta(hours=13)}})
    env["meta"].templates = None
    bot_passes_on(env, bot_sent(JOB_ORDER, wamid="wamid.JOB4"))
    assert len(asked_for_templates(env)) == 3
    assert thread(env)[-1]["text"].startswith("https://files.test/poster.png\n\nHello Ramesh,")


def test_a_broadcast_is_in_each_chat_without_filling_the_list_or_moving_a_chat_up_it(env, monkeypatch):
    a_line_the_bot_works_on(env, monkeypatch)
    bot_passes_on(env, inbound(minutes_ago=30))
    before = listed(env)[0]
    env["pushed"].clear()

    # To Priya, who has a chat, and to an agent who has never written to this number.
    bot_passes_on(env, bot_sent(JOB_ORDER, wamid="wamid.JOB-PRIYA"))
    bot_passes_on(env, bot_sent(JOB_ORDER, wamid="wamid.JOB-AGENT", to=AGENT))
    bot_passes_on(env, status("wamid.JOB-AGENT", "delivered"))

    chats = listed(env)
    assert [chat["id"] for chat in chats] == [chat_id()], "no chat appears for someone who never wrote"
    assert chats[0]["last_message_at"] == before["last_message_at"], "and Priya's has not moved"
    assert chats[0]["last_message"]["text"] == "Hello, is the Dubai job still open?"
    assert [m["type"] for m in thread(env)] == ["text", "template"], "it is there when her chat is opened"
    # Only the chat that can be on a screen is told about.
    assert [item["chat_id"] for item in env["pushed"] if item["type"] == "inbox_message"] == [chat_id()]
    assert as_user(env, "ravi").get("/api/inbox/chats", params={"view": "mine"}).json()["items"][0]["id"] == chat_id()
    assert len(as_user(env, "ravi").get("/api/inbox/chats", params={"view": "mine"}).json()["items"]) == 1

    # The agent answers the job order. Now there is a chat, with the job order above the answer.
    bot_passes_on(env, inbound("I have two electricians", wamid="wamid.AGENT-IN", sender=AGENT, name="Ramesh Agency"))
    assert [chat["id"] for chat in listed(env)] == [chat_id(AGENT), chat_id()]
    answered = thread(env, contact=AGENT)
    assert [(m["direction"], m["type"], m["status"]) for m in answered] == [("out", "template", "delivered"), ("in", "text", "")]


def test_staff_are_told_when_the_bot_has_answered_since_they_last_looked(env, monkeypatch):
    a_line_the_bot_works_on(env, monkeypatch)
    bot_passes_on(env, inbound())
    seen = thread(env)[-1]["id"]
    bot_passes_on(env, bot_sent(BOT_TEXT))

    response = as_user(env, "ravi").post(
        f"/api/inbox/chats/{chat_id()}/messages", json={"text": "Yes it is open", "seen": seen},
    )
    assert response.status_code == 409
    assert response.json()["detail"]["message"] == "The WhatsApp bot has just replied. Read it before you send yours."
    assert not [path for path in env["meta"].paths("POST") if path.endswith("/messages")]


def test_a_file_the_bot_sent_by_its_address_is_shown_as_words_with_nothing_to_fetch(env, monkeypatch):
    a_line_the_bot_works_on(env, monkeypatch)
    bot_passes_on(env, inbound(minutes_ago=1))
    by_address = {"type": "document", "document": {"link": "https://files.test/offer.pdf", "caption": "Your offer letter"}}
    quoting = {**by_address, "context": {"message_id": "wamid.IN1"}}
    bot_passes_on(env, bot_sent(quoting))
    last = thread(env)[-1]
    assert (last["type"], last["media"], last["text"]) == ("document", None, "Your offer letter\nhttps://files.test/offer.pdf")
    assert last["reply_to"] == "wamid.IN1"
    assert events.fetch_pending_media() == 0


# --------------------------------------------------------------------------- #
#  What the bot sent before it handed the inbox copies
# --------------------------------------------------------------------------- #
#  The bot keeps its conversation with each person and every job order it sent
#  an agent; `bot_history` asks it for them, one person at a time.
class Bot:
    """The WhatsApp bot's API as `bot_history` reads it: the numbers it sends from, and what it said to whom."""

    def __init__(self):
        self.lines = [NUMBER]
        self.said: dict[str, list[dict]] = {}
        self.asked: list[str] = []
        #: Not answering about people (its list of numbers still loads).
        self.down = False
        #: A bot from before the route existed: 404 on all of it.
        self.old = False

    def get(self, path: str):
        self.asked.append(path)
        if self.old:
            return None
        if path == bot_history.HISTORY_PATH:
            return {"lines": self.lines}
        if self.down:
            raise bot_history.BotHistoryError("could not reach the bot: URLError")
        wa_id = path.rsplit("/", 1)[1]
        return {"waId": wa_id, "lines": self.lines, "messages": self.said.get(wa_id, [])}

    def people_asked(self) -> list[str]:
        return [path.rsplit("/", 1)[1] for path in self.asked if path != bot_history.HISTORY_PATH]


@pytest.fixture
def bot(env, monkeypatch):
    fake = Bot()
    monkeypatch.setattr(settings, "wa_bot_url", "https://bot.test")
    monkeypatch.setattr(settings, "wa_bot_api_key", "bot-api-key")
    monkeypatch.setattr(bot_history, "_get", fake.get)
    monkeypatch.setattr(bot_history, "_idle_until", 0.0)
    return fake


def said_at(minutes_ago: float) -> str:
    """A time as the bot gives it: milliseconds."""
    return str(int((datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).timestamp() * 1000))


def they_wrote(wamid: str, minutes_ago: float) -> dict:
    return {"direction": "in", "id": wamid, "timestamp": said_at(minutes_ago)}


def bot_answered(text: str, wamid: str, minutes_ago: float, to: str = PRIYA) -> dict:
    return {"direction": "out", "id": wamid, "to": to, "timestamp": said_at(minutes_ago),
            "type": "text", "text": {"body": text}}


def test_the_bots_earlier_answers_are_brought_into_the_chat_they_answered(env, monkeypatch, bot):
    """What was missing: the chats showed what people wrote before the copy began, and none of the bot's answers."""
    a_line_the_bot_works_on(env, monkeypatch)
    bot_passes_on(env, inbound("Is the Dubai job open?", wamid="wamid.IN1", minutes_ago=50))
    bot_passes_on(env, inbound("I am an electrician", wamid="wamid.IN2", minutes_ago=40))
    bot_passes_on(env, status("wamid.OLD2", "read"))  # Meta's report came in; the message never did
    as_user(env, "ravi").post(f"/api/inbox/chats/{chat_id()}/read")
    env["pushed"].clear()
    bot.said[PRIYA] = [
        they_wrote("wamid.IN1", 50),
        bot_answered("Thanks Priya. Which country are you applying for?", "wamid.OLD1", 49.9),
        they_wrote("wamid.IN2", 40),
        bot_answered("Do you have a passport?", "wamid.OLD2", 39.9),
        # Written to a number this inbox does not read: neither it nor the answer to it is here.
        they_wrote("wamid.ELSEWHERE", 30),
        bot_answered("Please send your CV", "wamid.OLD3", 29.9),
    ]

    assert events.sweep()["bot_history"] == 2
    shown = thread(env)
    assert [(m["direction"], m["text"]) for m in shown] == [
        ("in", "Is the Dubai job open?"),
        ("out", "Thanks Priya. Which country are you applying for?"),
        ("in", "I am an electrician"),
        ("out", "Do you have a passport?"),
    ]
    assert [(m["origin"], m["sender_name"]) for m in shown if m["direction"] == "out"] == [("bot", ""), ("bot", "")]
    assert shown[-1]["status"] == "read", "the report that came first is applied"

    chat = listed(env)[0]
    assert chat["unread_count"] == 0, "the bot's answers are not something new to read"
    assert chat["last_message"]["text"] == "Do you have a passport?", "it was the last thing said"
    assert {(item["type"], item.get("live")) for item in env["pushed"] if item["type"] == "inbox_message"} == {
        ("inbox_message", False)
    }, "open screens place them without announcing them"

    # Each person is asked about once.
    assert bot.people_asked() == [PRIYA]
    monkeypatch.setattr(bot_history, "_idle_until", 0.0)
    assert events.sweep()["bot_history"] == 0
    assert bot.people_asked() == [PRIYA]


def test_job_orders_sent_before_the_copy_began_are_in_the_agents_chat_quietly(env, monkeypatch, bot):
    a_line_the_bot_works_on(env, monkeypatch)
    env["meta"].templates = [JOB_ORDER_AT_META]
    bot_passes_on(env, inbound("Hello", wamid="wamid.P-IN", minutes_ago=5))
    bot_passes_on(env, inbound("I have two electricians", wamid="wamid.AGENT-IN", sender=AGENT, name="Ramesh Agency",
                               minutes_ago=30))
    before = {chat["id"]: chat["last_message_at"] for chat in listed(env)}
    # A job order says which number it left from; agents' own messages are not in the bot's conversations.
    bot.said[AGENT] = [{"direction": "out", "id": "wamid.JOB-OLD", "to": AGENT, "timestamp": said_at(60 * 24),
                        "line": NUMBER, **JOB_ORDER}]

    assert events.sweep()["bot_history"] == 1
    shown = thread(env, contact=AGENT)
    assert [(m["direction"], m["type"], m["origin"]) for m in shown] == [
        ("out", "template", "bot"), ("in", "text", shown[1]["origin"]),
    ]
    assert "Electrician" in shown[0]["text"], "the job order reads as the agent received it"
    assert {chat["id"]: chat["last_message_at"] for chat in listed(env)} == before, "no chat moved"
    assert sorted(bot.people_asked()) == sorted([PRIYA, AGENT])


def test_only_chats_on_the_bots_own_numbers_are_asked_about(env, monkeypatch, bot):
    connect(env)
    deliver(env, inbound())
    bot.lines = ["999000000000001"]  # the bot sends from another number altogether

    assert events.sweep()["bot_history"] == 0
    assert bot.people_asked() == []
    assert store.chats().find_one({"_id": chat_id()}).get("bot_history_at") is None


def test_a_bot_that_does_not_answer_is_asked_again_later_and_nothing_is_marked_done(env, monkeypatch, bot):
    a_line_the_bot_works_on(env, monkeypatch)
    bot_passes_on(env, inbound(wamid="wamid.IN1", minutes_ago=5))
    bot.said[PRIYA] = [they_wrote("wamid.IN1", 5), bot_answered("Thanks", "wamid.OLD1", 4.9)]
    bot.down = True

    assert events.sweep()["bot_history"] == 0
    held = store.chats().find_one({"_id": chat_id()})
    assert held.get("bot_history_at") is None and held["bot_history_due"] > store.now()

    bot.down = False
    monkeypatch.setattr(bot_history, "_idle_until", 0.0)
    assert events.sweep()["bot_history"] == 0, "not before its time"
    store.chats().update_one({"_id": chat_id()}, {"$set": {"bot_history_due": store.now() - timedelta(minutes=1)}})
    monkeypatch.setattr(bot_history, "_idle_until", 0.0)
    assert events.sweep()["bot_history"] == 1
    assert [m["text"] for m in thread(env)] == ["Hello, is the Dubai job still open?", "Thanks"]
    assert listed(env)[0]["last_message"]["text"] == "Thanks", "the list shows the bot's answer as the last thing said"


def test_a_bot_too_old_to_say_is_left_alone(env, monkeypatch, bot):
    a_line_the_bot_works_on(env, monkeypatch)
    bot_passes_on(env, inbound())
    bot.old = True

    assert events.sweep()["bot_history"] == 0
    assert bot.asked == [bot_history.HISTORY_PATH], "asked which numbers it sends from, and nothing more"
    monkeypatch.setattr(bot_history, "_idle_until", 0.0)
    events.sweep()
    assert bot.asked == [bot_history.HISTORY_PATH], "and not again before it is due"


# --------------------------------------------------------------------------- #
#  Replying
# --------------------------------------------------------------------------- #
def test_a_reply_inside_the_window_goes_out_and_carries_the_senders_name(env):
    connect(env)
    deliver(env, inbound())
    seen = thread(env, "asha")[-1]["id"]

    response = as_user(env, "asha").post(
        f"/api/inbox/chats/{chat_id()}/messages", json={"text": "  Yes, it is. Please share your CV.  ", "seen": seen},
    )
    assert response.status_code == 201, response.text
    sent = response.json()
    assert sent["status"] == "sent"
    assert sent["origin"] == "inbox"
    assert sent["sender_name"] == "Asha"
    assert sent["text"] == "Yes, it is. Please share your CV."

    verb, path, body = next(call for call in env["meta"].calls if call[1].endswith("/messages"))
    assert (verb, path) == ("POST", f"{NUMBER}/messages")
    assert body["to"] == PRIYA
    assert body["text"]["body"] == "Yes, it is. Please share your CV."
    chat = as_user(env, "asha").get(f"/api/inbox/chats/{chat_id()}").json()
    assert chat["unread_count"] == 0


def test_free_text_is_refused_once_24_hours_have_passed_and_nothing_is_sent(env):
    connect(env)
    deliver(env, inbound(minutes_ago=24 * 60 + 5))
    chat = as_user(env, "ravi").get(f"/api/inbox/chats/{chat_id()}").json()
    assert chat["can_reply"] is False
    assert chat["reason"] == "window_closed"

    response = as_user(env, "ravi").post(f"/api/inbox/chats/{chat_id()}/messages", json={"text": "Are you there?"})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "window_closed"
    assert not [path for path in env["meta"].paths("POST") if path.endswith("/messages")]
    assert len(thread(env)) == 1


def test_a_chat_that_only_has_phone_history_cannot_be_replied_to_from_the_inbox(env):
    """Meta opens the reply window only for a message that arrives after connecting."""
    connect(env)
    deliver(env, echo())
    response = as_user(env, "ravi").post(f"/api/inbox/chats/{chat_id()}/messages", json={"text": "Hello"})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "window_not_open"


def test_a_second_reply_is_stopped_when_someone_else_answered_first(env):
    connect(env)
    deliver(env, inbound())
    seen = thread(env)[-1]["id"]
    # Ravi answers from his phone while Asha is still typing in the inbox.
    deliver(env, echo("Yes, still open"))

    response = as_user(env, "asha").post(
        f"/api/inbox/chats/{chat_id()}/messages", json={"text": "Yes it is open", "seen": seen},
    )
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "someone_replied"
    assert "Ravi" in detail["message"] and "phone" in detail["message"]
    assert not [path for path in env["meta"].paths("POST") if path.endswith("/messages")]

    # Having read it, she may still send.
    seen = thread(env, "asha")[-1]["id"]
    again = as_user(env, "asha").post(
        f"/api/inbox/chats/{chat_id()}/messages", json={"text": "Also send your passport copy", "seen": seen},
    )
    assert again.status_code == 201


def test_a_message_meta_refuses_stays_in_the_chat_with_the_reason_and_can_be_retried(env):
    connect(env)
    deliver(env, inbound())
    env["meta"].fail_send = graph.GraphError("Message undeliverable", code=131026, status=400)

    failed = as_user(env, "ravi").post(f"/api/inbox/chats/{chat_id()}/messages", json={"text": "Hello Priya"})
    assert failed.status_code == 201
    message = failed.json()
    assert message["status"] == "failed"
    assert message["error"] == {"code": 131026, "message": "Message undeliverable"}

    env["meta"].fail_send = None
    retried = as_user(env, "ravi").post(f"/api/inbox/messages/{message['id']}/retry")
    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "sent"
    assert retried.json()["error"] is None
    assert [m["text"] for m in thread(env)] == ["Hello, is the Dubai job still open?", "Hello Priya"]


# --------------------------------------------------------------------------- #
#  Delivery reports
# --------------------------------------------------------------------------- #
def sent_message(env) -> dict:
    connect(env)
    deliver(env, inbound())
    return as_user(env, "ravi").post(f"/api/inbox/chats/{chat_id()}/messages", json={"text": "Hello Priya"}).json()


def test_ticks_move_forward_and_never_back(env):
    message = sent_message(env)
    deliver(env, status("wamid.SENT1", "read"))
    deliver(env, status("wamid.SENT1", "delivered"))  # late, out of order
    deliver(env, status("wamid.SENT1", "sent"))
    assert thread(env)[-1]["status"] == "read"
    pushed = [item for item in env["pushed"] if item["type"] == "inbox_status"]
    assert [item["status"] for item in pushed] == ["read"]
    assert pushed[0]["message_id"] == message["id"]


def test_a_report_that_arrives_before_its_message_is_applied_when_the_message_lands(env):
    connect(env)
    deliver(env, inbound(minutes_ago=1))
    deliver(env, status("wamid.ECHO1", "delivered"))
    assert env["db"][store.ORPHAN_STATUSES].count_documents({}) == 1
    deliver(env, echo())
    assert thread(env)[-1]["status"] == "delivered"
    assert env["db"][store.ORPHAN_STATUSES].count_documents({}) == 0


def test_a_failure_report_shows_metas_reason(env):
    sent_message(env)
    deliver(env, status("wamid.SENT1", "failed", errors=[{
        "code": 131047, "title": "Re-engagement message",
        "error_data": {"details": "More than 24 hours have passed since the customer last replied."},
    }]))
    last = thread(env)[-1]
    assert last["status"] == "failed"
    assert last["error"]["code"] == 131047
    assert "24 hours" in last["error"]["message"]


# --------------------------------------------------------------------------- #
#  The chats already on the phone
# --------------------------------------------------------------------------- #
def history(threads: list, progress: int = 55) -> dict:
    return envelope("history", {
        "history": [{"metadata": {"phase": 0, "chunk_order": 1, "progress": progress}, "threads": threads}],
    })


def old(minutes: int) -> str:
    return stamp(minutes_ago=minutes)


def test_phone_history_is_imported_in_order_without_marking_anything_unread(env):
    connect(env)
    payload = history([
        {"id": PRIYA, "messages": [
            {"from": BUSINESS, "id": "wamid.H1", "timestamp": old(3000), "type": "text",
             "text": {"body": "We have an opening for electricians in Dubai"}, "history_context": {"status": "read"}},
            {"from": PRIYA, "id": "wamid.H2", "timestamp": old(2990), "type": "text",
             "text": {"body": "I am interested"}, "history_context": {"status": "read"}},
            {"from": BUSINESS, "id": "wamid.H3", "timestamp": old(2980), "type": "media_placeholder",
             "history_context": {"status": "delivered"}},
        ]},
        {"id": "971501234567", "messages": [
            {"from": BUSINESS, "id": "wamid.H4", "timestamp": old(5000), "type": "text",
             "text": {"body": "Your visa is stamped"}, "history_context": {"status": "delivered"}},
        ]},
    ])
    assert deliver(env, payload).status_code == 200
    assert deliver(env, payload).status_code == 200  # Meta repeats itself here too

    chats = as_user(env, "ravi").get("/api/inbox/chats").json()["items"]
    assert [chat["phone"] for chat in chats] == ["+919876543210", "+971501234567"]
    assert all(chat["unread_count"] == 0 for chat in chats)
    assert all(chat["can_reply"] is False for chat in chats), "history never opens Meta's reply window"

    messages = thread(env)
    assert [(m["direction"], m["origin"], m["type"]) for m in messages] == [
        ("out", "history", "text"), ("in", "history", "text"), ("out", "history", "media_placeholder"),
    ]
    assert messages[0]["status"] == "read"
    assert messages[0]["sender_name"] == "Ravi"

    number = as_user(env, "admin").get("/api/inbox/numbers").json()["items"][0]
    assert number["history"] == {"status": "syncing", "progress": 55}
    deliver(env, history([], progress=100))
    number = as_user(env, "admin").get("/api/inbox/numbers").json()["items"][0]
    assert number["history"] == {"status": "done", "progress": 100}


def test_a_history_photo_arrives_later_and_fills_its_placeholder(env):
    connect(env)
    deliver(env, history([{"id": PRIYA, "messages": [
        {"from": BUSINESS, "id": "wamid.H3", "timestamp": old(200), "type": "media_placeholder",
         "history_context": {"status": "delivered"}},
    ]}]))
    deliver(env, envelope("history", {"message_echoes": [{
        "from": BUSINESS, "to": PRIYA, "id": "wamid.H3", "timestamp": old(200), "type": "image",
        "image": {"caption": "Offer letter", "mime_type": "image/png", "sha256": "abc", "id": "media-1"},
    }]}))
    messages = thread(env)
    assert len(messages) == 1
    assert messages[0]["type"] == "image"
    assert messages[0]["text"] == "Offer letter"
    assert messages[0]["media"]["state"] == "stored"


def test_a_phone_that_declines_to_share_history_is_recorded_as_such(env):
    connect(env)
    deliver(env, envelope("history", {"history": [{"errors": [{
        "code": 2593109, "title": "History sync is turned off by the business from the WhatsApp Business App",
    }]}]}))
    number = as_user(env, "admin").get("/api/inbox/numbers").json()["items"][0]
    assert number["history"]["status"] == "declined"


def test_names_from_the_phones_address_book_label_its_chats(env):
    connect(env)
    deliver(env, inbound(name="~P"))
    deliver(env, envelope("smb_app_state_sync", {"state_sync": [{
        "type": "contact", "action": "add",
        "contact": {"full_name": "Priya Electrician Dubai", "first_name": "Priya", "phone_number": PRIYA},
        "metadata": {"timestamp": stamp()},
    }]}))
    chat = as_user(env, "ravi").get(f"/api/inbox/chats/{chat_id()}").json()
    assert chat["name"] == "Priya Electrician Dubai"
    assert len(as_user(env, "ravi").get("/api/inbox/chats", params={"q": "electrician"}).json()["items"]) == 1

    deliver(env, envelope("smb_app_state_sync", {"state_sync": [{
        "type": "contact", "action": "remove", "contact": {"phone_number": PRIYA},
        "metadata": {"timestamp": stamp()},
    }]}))
    chat = as_user(env, "ravi").get(f"/api/inbox/chats/{chat_id()}").json()
    assert chat["name"] == "~P"


# --------------------------------------------------------------------------- #
#  Files
# --------------------------------------------------------------------------- #
def photo(media_id: str = "media-1", wamid: str = "wamid.PHOTO") -> dict:
    return inbound(wamid=wamid, type="image",
                   image={"id": media_id, "mime_type": "image/png", "sha256": "abc", "caption": "My passport"})


def test_a_photo_is_stored_at_once_and_served_only_to_people_who_can_read_the_chat(env):
    connect(env)
    deliver(env, photo())
    message = thread(env)[0]
    assert message["type"] == "image"
    assert message["text"] == "My passport"
    assert message["media"]["state"] == "stored"
    assert len(env["storage"].objects) == 1

    served = as_user(env, "asha").get(f"/api/inbox/messages/{message['id']}/media")
    assert served.status_code == 200
    assert served.content == b"\x89PNG fake image bytes"
    assert served.headers["content-type"] == "image/png"
    assert served.headers["content-disposition"].startswith("inline")
    assert as_user(env, "kumar").get(f"/api/inbox/messages/{message['id']}/media").status_code == 404


def test_a_file_that_cannot_be_fetched_is_retried_then_marked_unavailable(env):
    connect(env)
    deliver(env, photo(media_id="media-gone"))
    assert thread(env)[0]["media"]["state"] == "pending"
    for _ in range(events.MAX_MEDIA_ATTEMPTS):
        events.fetch_pending_media()
    message = thread(env)[0]
    assert message["media"]["state"] == "unavailable"
    assert as_user(env, "ravi").get(f"/api/inbox/messages/{message['id']}/media").status_code == 404


def test_a_file_that_cannot_be_stored_right_now_is_kept_for_later_not_written_off(env):
    """Storage being down is our problem, and must not cost anybody their photo."""
    connect(env)
    real_save = env["storage"].save

    def down(key, data, content_type=None):
        raise OSError("disk is full")

    env["storage"].save = down
    assert deliver(env, photo()).status_code == 200, "Meta is still told we have it"
    for _ in range(events.MAX_MEDIA_ATTEMPTS + 2):
        assert events.fetch_pending_media() == 0
    assert thread(env)[0]["media"]["state"] == "pending"

    env["storage"].save = real_save
    assert events.sweep()["media"] == 1
    assert thread(env)[0]["media"]["state"] == "stored"


def test_a_file_larger_than_the_limit_is_listed_but_not_stored(env, monkeypatch):
    monkeypatch.setattr(settings, "inbox_media_max_bytes", 4)
    connect(env)
    deliver(env, photo())
    assert thread(env)[0]["media"]["state"] == "too_large"
    assert env["storage"].objects == {}


def test_a_document_that_is_not_safe_to_show_in_place_is_sent_as_a_download(env):
    env["meta"].files["media-html"] = b"<script>alert(1)</script>"
    connect(env)
    deliver(env, inbound(wamid="wamid.DOC", type="document",
                         document={"id": "media-html", "mime_type": "text/html", "filename": "விண்ணப்பம்.html"}))
    message = thread(env)[0]
    served = as_user(env, "ravi").get(f"/api/inbox/messages/{message['id']}/media")
    assert served.status_code == 200
    assert served.headers["content-disposition"].startswith("attachment")
    assert served.headers["x-content-type-options"] == "nosniff"


# --------------------------------------------------------------------------- #
#  Candidates
# --------------------------------------------------------------------------- #
def candidate(env, _id: str, name: str, phone: str, e164: str | None = None) -> None:
    env["db"]["candidates"].insert_one({
        "_id": _id, "candidate_code": f"C-{_id}", "phone_key": phone[-10:],
        "profile": {"full_name": name, "phone": phone, "phone_e164": e164},
        "evaluation_status": "shortlisted",
    })


def test_a_chat_is_linked_to_the_candidate_whose_number_it_is(env):
    candidate(env, "c1", "Priya Natarajan", "9876543210", "+919876543210")
    connect(env)
    deliver(env, inbound(name="~P"))
    chat = as_user(env, "ravi").get(f"/api/inbox/chats/{chat_id()}").json()
    assert chat["candidate"] == {
        "id": "c1", "name": "Priya Natarajan", "code": "C-c1", "status": "shortlisted", "assigned_staff_name": "",
    }
    assert chat["name"] == "Priya Natarajan"
    assert len(as_user(env, "ravi").get("/api/inbox/chats", params={"q": "natarajan"}).json()["items"]) == 1


def test_the_same_last_ten_digits_in_another_country_is_not_the_same_person(env):
    # A UAE number sharing its last ten digits with the Indian one that wrote in.
    candidate(env, "c2", "Somebody Else", "+971 9876543210", "+9719876543210")
    connect(env)
    deliver(env, inbound())
    assert as_user(env, "ravi").get(f"/api/inbox/chats/{chat_id()}").json()["candidate"] is None


def test_two_candidates_on_one_number_are_left_for_a_person_to_choose(env):
    candidate(env, "c1", "Priya Natarajan", "9876543210")
    candidate(env, "c3", "Priya N (duplicate)", "09876543210")
    connect(env)
    deliver(env, inbound())
    ravi = as_user(env, "ravi")
    assert ravi.get(f"/api/inbox/chats/{chat_id()}").json()["candidate"] is None

    linked = ravi.post(f"/api/inbox/chats/{chat_id()}/candidate", json={"candidate_id": "c1"})
    assert linked.status_code == 200
    assert linked.json()["candidate"]["id"] == "c1"
    assert ravi.post(f"/api/inbox/chats/{chat_id()}/candidate", json={"candidate_id": "nope"}).status_code == 404
    assert ravi.post(f"/api/inbox/chats/{chat_id()}/candidate", json={}).json()["candidate"] is None


def test_deleting_a_candidate_takes_their_chats_and_files_with_them(env):
    candidate(env, "c1", "Priya Natarajan", "9876543210", "+919876543210")
    connect(env)
    deliver(env, photo())
    deliver(env, inbound("Other person", wamid="wamid.OTHER", sender="919111111111", name="Someone"))
    assert len(env["storage"].objects) == 1

    removed = events.purge_chats({"candidate_id": "c1"})
    assert removed == {"chats": 1, "messages": 1}
    assert env["storage"].objects == {}
    assert [chat["_id"] for chat in env["db"][store.CHATS].find()] == [chat_id("919111111111")]


# --------------------------------------------------------------------------- #
#  Working a chat
# --------------------------------------------------------------------------- #
def test_opening_a_chat_marks_it_read_for_everyone(env):
    connect(env)
    deliver(env, inbound())
    assert as_user(env, "asha").post(f"/api/inbox/chats/{chat_id()}/read").json()["unread_count"] == 0
    assert as_user(env, "ravi").get("/api/inbox/chats", params={"view": "unread"}).json()["items"] == []
    assert as_user(env, "ravi").get("/api/inbox/numbers").json()["items"][0]["unread"] == 0


def test_the_rail_badge_counts_chats_waiting_on_this_account_only(env):
    connect(env)
    deliver(env, inbound())  # Ravi's phone, so the chat starts out his
    deliver(env, inbound("Second person", wamid="wamid.IN9", sender="919111111111", name="Someone"))

    def waiting(who: str) -> int:
        return as_user(env, who).get("/api/inbox/unread").json()["chats"]

    assert waiting("ravi") == 2
    assert waiting("asha") == 0, "she can read them, but they are waiting on Ravi"
    assert waiting("admin") == 0
    assert waiting("kumar") == 0

    as_user(env, "ravi").patch(f"/api/inbox/chats/{chat_id()}", json={"assigned_to": None})
    assert (waiting("ravi"), waiting("asha"), waiting("admin"), waiting("kumar")) == (2, 1, 1, 0)

    as_user(env, "asha").post(f"/api/inbox/chats/{chat_id()}/read")
    as_user(env, "ravi").patch(f"/api/inbox/chats/{chat_id('919111111111')}", json={"status": "closed"})
    assert (waiting("ravi"), waiting("asha")) == (0, 0)


def test_a_chat_can_be_handed_to_someone_with_access_and_to_nobody_else(env):
    connect(env)
    deliver(env, inbound())
    ravi = as_user(env, "ravi")
    asha_id = env["people"]["asha"].id

    moved = ravi.patch(f"/api/inbox/chats/{chat_id()}", json={"assigned_to": asha_id})
    assert moved.status_code == 200
    assert moved.json()["assigned_name"] == "Asha"
    assert len(as_user(env, "asha").get("/api/inbox/chats", params={"view": "mine"}).json()["items"]) == 1
    assert as_user(env, "ravi").get("/api/inbox/chats", params={"view": "mine"}).json()["items"] == []

    refused = as_user(env, "ravi").patch(
        f"/api/inbox/chats/{chat_id()}", json={"assigned_to": env["people"]["kumar"].id},
    )
    assert refused.status_code == 422
    freed = as_user(env, "ravi").patch(f"/api/inbox/chats/{chat_id()}", json={"assigned_to": None})
    assert freed.json()["assigned_to"] is None


def test_a_closed_chat_leaves_the_list_and_reopens_when_the_candidate_writes_again(env):
    connect(env)
    deliver(env, inbound(minutes_ago=5))
    ravi = as_user(env, "ravi")
    assert ravi.patch(f"/api/inbox/chats/{chat_id()}", json={"status": "closed"}).json()["status"] == "closed"
    assert ravi.get("/api/inbox/chats").json()["items"] == []
    assert len(ravi.get("/api/inbox/chats", params={"view": "closed"}).json()["items"]) == 1

    deliver(env, inbound("One more question", wamid="wamid.IN2"))
    assert len(ravi.get("/api/inbox/chats").json()["items"]) == 1


def test_a_screen_that_lost_its_connection_can_ask_for_only_what_it_missed(env):
    connect(env)
    for index in range(4):
        deliver(env, inbound(f"message {index}", wamid=f"wamid.M{index}", minutes_ago=10 - index))
    ravi = as_user(env, "ravi")
    everything = thread(env)
    missed = ravi.get(f"/api/inbox/chats/{chat_id()}/messages", params={"after": everything[1]["id"]}).json()
    assert [m["text"] for m in missed["items"]] == ["message 2", "message 3"]

    newest = ravi.get(f"/api/inbox/chats/{chat_id()}/messages", params={"limit": 2}).json()
    assert [m["text"] for m in newest["items"]] == ["message 2", "message 3"]
    assert newest["has_more"] is True
    older = ravi.get(f"/api/inbox/chats/{chat_id()}/messages",
                     params={"limit": 2, "before": newest["items"][0]["id"]}).json()
    assert [m["text"] for m in older["items"]] == ["message 0", "message 1"]
    assert older["has_more"] is False


# --------------------------------------------------------------------------- #
#  Things going wrong
# --------------------------------------------------------------------------- #
def test_when_whatsapp_disconnects_the_number_replies_stop_with_a_reason(env):
    connect(env)
    deliver(env, inbound())
    env["pushed"].clear()
    deliver(env, {
        "object": "whatsapp_business_account",
        "entry": [{"id": "2949482758682047", "time": 1739212624, "changes": [{
            "field": "account_update",
            "value": {
                "event": "PARTNER_REMOVED",
                "waba_info": {"waba_id": WABA, "owner_business_id": "2329417887457253"},
                "disconnection_info": {"reason": "PRIMARY_INACTIVITY", "initiated_by": "SYSTEM"},
            },
        }]}],
    })
    number = as_user(env, "ravi").get("/api/inbox/numbers").json()["items"][0]
    assert number["status"] == "disconnected"
    assert number["disconnect_reason"] == "PRIMARY_INACTIVITY"
    assert [item["type"] for item in env["pushed"]] == ["inbox_number"]

    refused = as_user(env, "ravi").post(f"/api/inbox/chats/{chat_id()}/messages", json={"text": "Hello"})
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "number_disconnected"


def test_an_event_that_fails_is_kept_and_finished_by_the_next_sweep(env):
    connect(env)
    real = events.handle
    failures = {"left": 1}

    def flaky(payload, received_ns=None):
        if failures["left"]:
            failures["left"] -= 1
            raise RuntimeError("database blinked")
        return real(payload, received_ns=received_ns)

    with patch("app.inbox.events.handle", flaky):
        assert deliver(env, inbound()).status_code == 200, "Meta is still told we have it"
        assert env["db"][store.MESSAGES].count_documents({}) == 0
        waiting = env["db"][store.EVENTS].find_one({})
        assert waiting["state"] == "pending" and "database blinked" in waiting["error"]

        env["db"][store.EVENTS].update_one({"_id": waiting["_id"]}, {"$set": {"due_at": store.now() - timedelta(seconds=1)}})
        assert events.sweep()["events"] == 1
    assert [m["text"] for m in thread(env)] == ["Hello, is the Dubai job still open?"]
    assert env["db"][store.EVENTS].find_one({})["state"] == "done"


def test_an_event_another_worker_is_already_on_is_left_alone(env):
    connect(env)
    event_id = events.store_event(json.dumps(inbound()))
    assert events._claim(event_id) is not None
    assert events.process_event(event_id) is False
    assert env["db"][store.MESSAGES].count_documents({}) == 0


def test_send_rules_live_in_one_place(env):
    """`outbound.send_text` refuses on its own, whoever calls it."""
    connect(env)
    deliver(env, inbound(minutes_ago=24 * 60 + 1))
    chat = env["db"][store.CHATS].find_one({"_id": chat_id()})
    number = env["db"][store.NUMBERS].find_one({"_id": NUMBER})
    with pytest.raises(outbound.SendRefused) as refused:
        outbound.send_text(chat, number, env["people"]["ravi"].to_public(), "Hello")
    assert refused.value.code == "window_closed"
    assert inbox_api.VIEWS == ("all", "mine", "unassigned", "unread", "closed")
