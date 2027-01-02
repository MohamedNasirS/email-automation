"""The mailboxes CVs are sent to, as an administrator sets them up in the CRM.

Two places can name a mailbox:

* the server's own settings (`EMAIL_ACCOUNTS_JSON` and the older single
  account, `settings.email_accounts`), which is how the first ones were set up;
* this collection, filled from the Configuration page (`app.mailboxes_api`).

They are read together by `accounts`. For one address the record saved in the
CRM wins, so a password changed on the page takes effect without touching the
server, and a mailbox nobody has edited goes on exactly as it was. An address
an administrator removed is not read, even when the server still names it.

The password is encrypted with a key kept in the environment and is opened only
to build the mail client that logs in with it.

The same record holds how the mailbox is doing. `Monitor` writes down every
poll's outcome, asks a failing server less and less often, and tells the
administrators once when a mailbox has stopped working.
"""
from __future__ import annotations

import base64
import hashlib
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from app.config import settings
from app.db.mongo import get_db
from app.email_client import login_check, providers
from app.logging_config import get_logger

log = get_logger(__name__)

COLLECTION = "mailboxes"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

#: Minutes to wait before asking again, by how often in a row it has failed.
#: A refused password is not asked about every minute: providers lock accounts
#: for that.
_LASTING_WAITS = (5, 15, 60, 360)
_PASSING_WAITS = (1, 2, 5, 10, 15)
#: Failures in a row before the administrators are told.
_LASTING_ALERT = 2
_PASSING_ALERT = 5

#: What a mailbox looks like once it is seen to work.
_HEALTHY = {
    "problem": None, "failures": 0, "failing_since": None, "next_check_at": None, "alerted": False,
}

#: Where a mailbox's password is sent, and under which sign-in name.
CONNECTION_FIELDS = (
    "imap_server", "imap_port", "imap_use_ssl", "imap_username",
    "smtp_server", "smtp_port", "smtp_use_ssl", "smtp_use_tls", "smtp_username",
)
PASSWORD_NEEDED = "Enter the mailbox's password again to change its mail server, port or sign-in name."


class MailboxError(ValueError):
    pass


def _coll():
    return get_db()[COLLECTION]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


# --------------------------------------------------------------------------- #
#  Passwords
# --------------------------------------------------------------------------- #
def _fernet():
    from cryptography.fernet import Fernet

    secret = settings.whatsapp_token_key or settings.auth_secret
    key = hashlib.sha256(f"mailbox-password:{secret}".encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _seal(password: str) -> str:
    return _fernet().encrypt(password.encode("utf-8")).decode("ascii")


def _unseal(value: str) -> str:
    try:
        return _fernet().decrypt((value or "").encode("ascii")).decode("utf-8")
    except Exception as exc:  # noqa: BLE001 - the key was changed, or the value is damaged
        raise login_check.PasswordLost("The saved password does not open") from exc


# --------------------------------------------------------------------------- #
#  What was typed
# --------------------------------------------------------------------------- #
def clean_address(address: str) -> str:
    address = (address or "").strip().lower()
    # The ASCII check is the mail protocols' own: they sign in with plain ASCII.
    if len(address) > 254 or not address.isascii() or not EMAIL_RE.match(address) or _CONTROL_RE.search(address):
        raise MailboxError("Enter the mailbox's full email address, for example cv@yourcompany.com.")
    return address


def clean_login(username: str, password: str) -> str:
    """The sign-in name, once it and the password are fit to send to a mail server.

    Both go into a command line the server reads, so neither may end it.
    """
    login = (username or "").strip()
    if not password:
        raise MailboxError("Enter the mailbox's password (an app password where the provider has them).")
    if not login.isascii() or " " in login or _CONTROL_RE.search(login):
        raise MailboxError("The sign-in name can't have spaces or special characters in it.")
    if _CONTROL_RE.search(password):
        raise MailboxError("The password has a character a mail server can't take. Type it instead of pasting it.")
    return login


# --------------------------------------------------------------------------- #
#  The mailboxes there are
# --------------------------------------------------------------------------- #
def mailbox_id(address: str) -> str:
    """What a mailbox is called in a URL, so no address is written into access logs."""
    return hashlib.sha256(f"mailbox:{address}".encode("utf-8")).hexdigest()[:20]


def _address_of(account: dict) -> str:
    return str(account.get("imap_username") or account.get("smtp_username") or "").strip().lower()


def _server_accounts() -> dict[str, dict]:
    """The accounts set on the server, by address. An account with no address is left out."""
    found: dict[str, dict] = {}
    for account in settings.email_accounts or []:
        address = _address_of(account)
        if address and address not in found:
            found[address] = account
    return found


def _service_of(server: str) -> str:
    provider = providers.by_server(server)
    return provider.id if provider else ""


def _saved_config(doc: dict, password: str) -> dict:
    """A record saved in the CRM as the mail client's config."""
    read_from = doc.get("read_from")
    username = doc.get("imap_username") or doc["_id"]
    return {
        "provider": "smtp_imap",
        "service": doc.get("service", ""),
        "imap_server": doc.get("imap_server", ""),
        "imap_port": doc.get("imap_port", 993),
        "imap_use_ssl": doc.get("imap_use_ssl", True),
        "imap_folder": doc.get("imap_folder") or "INBOX",
        "imap_username": username,
        "imap_password": password,
        "smtp_server": doc.get("smtp_server", ""),
        "smtp_port": doc.get("smtp_port", 465),
        "smtp_use_ssl": doc.get("smtp_use_ssl", True),
        "smtp_use_tls": doc.get("smtp_use_tls", False),
        "smtp_username": doc.get("smtp_username") or username,
        "smtp_password": password,
        "read_from": date.fromisoformat(read_from) if read_from else None,
        "uid_epoch": doc.get("uid_epoch") or "",
        # The server was typed in by somebody: its certificate is checked, and
        # it has to be out on the internet (`providers.connect`).
        "checked_server": True,
    }


def _server_config(account: dict, doc: Optional[dict] = None) -> dict:
    return {
        **account,
        "service": _service_of(str(account.get("imap_server") or "")),
        "uid_epoch": (doc or {}).get("uid_epoch") or "",
    }


def accounts() -> list[dict]:
    """Every mailbox that is read, as the mail client's config.

    A database that cannot be read leaves the server's own accounts, which is
    what the poll ran on before there was a collection at all. A mailbox whose
    password no longer opens is left out and says so on the page, rather than
    stopping the others.
    """
    on_server = _server_accounts()
    try:
        saved = {doc["_id"]: doc for doc in _coll().find({})}
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not read the mailboxes saved in the CRM (%s); using the server's own", exc)
        return list(settings.email_accounts or [])
    if not on_server and not any(doc.get("password_enc") for doc in saved.values()):
        # Nothing is set up anywhere. The unnamed account (the Gmail API's, or
        # an empty one) is handed on as it always was.
        return list(settings.email_accounts or [])

    configs: list[dict] = []
    for address in [*on_server, *sorted(set(saved) - set(on_server))]:
        doc = saved.get(address)
        if doc and doc.get("stopped"):
            continue
        if doc and doc.get("password_enc"):
            monitor = Monitor(address, doc.get("imap_server", ""), doc.get("service", ""))
            try:
                configs.append({**_saved_config(doc, _unseal(doc["password_enc"])), "monitor": monitor})
            except login_check.PasswordLost as exc:
                log.error("The saved password of mailbox %s cannot be opened", address)
                if monitor.due():
                    monitor.report(exc)
        elif address in on_server:
            config = _server_config(on_server[address], doc)
            monitor = Monitor(address, str(config.get("imap_server") or ""), config["service"])
            configs.append({**config, "monitor": monitor})
    # The Gmail API signs in with a file and has no address to go by.
    configs += [a for a in settings.email_accounts or []
                if not _address_of(a) and str(a.get("provider") or "").lower() == "gmail"]
    return configs


def ask_all_again() -> None:
    """Forget every wait. Run at start-up: a restart is how a password changed on the server arrives."""
    try:
        _coll().update_many({"next_check_at": {"$ne": None}}, {"$set": {"next_check_at": None}})
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not clear the mailboxes' waits: %s", exc)


def default_account() -> Optional[dict]:
    """What `get_email_client()` uses when nobody says which mailbox, or None for the server's setting.

    None in the ordinary case. Something else only where an administrator has
    changed or removed that very mailbox in the CRM, so that an old password is
    not used behind their back.
    """
    address = (settings.imap_username or settings.smtp_username or "").strip().lower()
    if not address:
        return None
    try:
        doc = _coll().find_one({"_id": address}, {"stopped": 1, "password_enc": 1})
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not look up the default mailbox (%s)", exc)
        return None
    if not doc or not (doc.get("stopped") or doc.get("password_enc")):
        return None
    configs = accounts()
    return next((c for c in configs if _address_of(c) == address), configs[0] if configs else None)


def find(wanted: str) -> Optional[dict]:
    """One mailbox by its id: {"address", "doc", "server"}; None when it is not connected."""
    on_server = _server_accounts()
    for doc in _coll().find({}):
        if mailbox_id(doc["_id"]) == wanted:
            address = doc["_id"]
            if not doc.get("password_enc") and address not in on_server:
                return None  # removed, and only remembered
            return {"address": address, "doc": doc, "server": on_server.get(address)}
    for address, account in on_server.items():
        if mailbox_id(address) == wanted:
            return {"address": address, "doc": {}, "server": account}
    return None


def is_read(address: str) -> bool:
    return any(_address_of(account) == address for account in accounts())


def current_config(found: dict) -> dict:
    """What a mailbox is signed in to with now. Raises `login_check.PasswordLost`."""
    doc = found["doc"]
    if doc.get("password_enc"):
        return _saved_config(doc, _unseal(doc["password_enc"]))
    return _server_config(found["server"] or {}, doc)


def moves_password(before: dict, changes: dict) -> bool:
    """Whether `changes` would send a mailbox's password to another server,
    over another port or kind of connection, or under another sign-in name.

    The saved password was given for the servers and the name saved with it.
    It is never sent anywhere else: such a change needs the password again.
    """
    return any(key in changes and changes[key] != before.get(key) for key in CONNECTION_FIELDS)


# --------------------------------------------------------------------------- #
#  Saving
# --------------------------------------------------------------------------- #
def _uid_epoch(address: str, server: str, doc: Optional[dict]) -> str:
    """What is put in front of this mailbox's message numbers, "" for the first server it was on.

    A mail server numbers its messages from 1, so message 12 on a new server is
    not the message 12 already filed under this address, and a CV under that
    number would be passed over without a word. A mailbox that moves to another
    server therefore starts a new run of ids.
    """
    doc = doc or {}
    before = doc.get("imap_server") or str(_server_accounts().get(address, {}).get("imap_server") or "")
    if before and before.strip().lower() != server:
        return str(int(time.time()))
    return doc.get("uid_epoch") or ""


def save(address: str, config: dict, *, read_from: Optional[date] = None, by: str = "") -> None:
    """Store a mailbox whose `config` has just been signed in with."""
    address = clean_address(address)
    login = clean_login(config.get("imap_username") or address, config.get("imap_password") or "")
    server = (config.get("imap_server") or "").strip().lower()
    if not server:
        raise MailboxError("Enter the incoming (IMAP) mail server, for example imap.zoho.com.")
    before = _coll().find_one({"_id": address})
    now = _now()
    _coll().update_one(
        {"_id": address},
        {
            "$set": {
                "service": config.get("service") or _service_of(server),
                "imap_server": server,
                "imap_port": int(config.get("imap_port") or 993),
                "imap_use_ssl": bool(config.get("imap_use_ssl", True)),
                "imap_folder": config.get("imap_folder") or "INBOX",
                "imap_username": login,
                "smtp_server": (config.get("smtp_server") or "").strip().lower(),
                "smtp_port": int(config.get("smtp_port") or 465),
                "smtp_use_ssl": bool(config.get("smtp_use_ssl", True)),
                "smtp_use_tls": bool(config.get("smtp_use_tls", False)),
                "smtp_username": (config.get("smtp_username") or login).strip(),
                "password_enc": _seal(config["imap_password"]),
                "read_from": read_from.isoformat() if read_from else None,
                "uid_epoch": _uid_epoch(address, server, before),
                "stopped": False,
                "updated_at": now,
                "updated_by": by,
                "checked_at": now,
                **_HEALTHY,
            },
            "$setOnInsert": {"created_at": now},
        },
        upsert=True,
    )
    log.info("Mailbox %s saved", address)


def stop(found: dict, by: str = "") -> None:
    """Stop reading a mailbox and forget the password saved for it here.

    A record stays behind: it keeps the server's own account of the same name
    from being read, and remembers which server the message numbers came from.
    """
    server = (found["doc"].get("imap_server") or str((found["server"] or {}).get("imap_server") or "")).lower()
    _coll().update_one(
        {"_id": found["address"]},
        {
            "$set": {"stopped": True, "imap_server": server, "stopped_at": _now(), "updated_by": by, **_HEALTHY},
            "$unset": {"password_enc": ""},
            "$setOnInsert": {"created_at": _now()},
        },
        upsert=True,
    )
    log.info("Mailbox %s removed", found["address"])


def start_again(address: str, by: str = "") -> None:
    """Read a mailbox set on the server once more, after it was removed here."""
    _coll().update_one(
        {"_id": address},
        {"$set": {"stopped": False, "updated_at": _now(), "updated_by": by, "checked_at": _now(), **_HEALTHY}},
    )


def mark_working(address: str) -> None:
    """Somebody just signed in with it: forget the failures and poll it again."""
    _coll().update_one({"_id": address}, {"$set": {**_HEALTHY, "checked_at": _now()}}, upsert=True)


# --------------------------------------------------------------------------- #
#  Showing
# --------------------------------------------------------------------------- #
def _received_by(account: str) -> dict:
    """How many CVs came in through one mailbox, and when the last one did.

    Read from the intake ledger, whose message ids start with the mailbox they
    came from (`app.core.message_ids`).
    """
    from app.db.ledger import get_ledger_collection

    rows = list(get_ledger_collection().aggregate([
        {"$match": {"message_id": {"$regex": f"^{re.escape(account)}:"}, "status": "ingested"}},
        {"$group": {"_id": None, "count": {"$sum": 1}, "last": {"$max": "$created_at"}}},
    ]))
    return rows[0] if rows else {}


def public(found: dict) -> dict:
    """A mailbox as the page may show it: never the password."""
    address, doc, server = found["address"], found["doc"], found["server"] or {}
    saved = bool(doc.get("password_enc"))
    source = doc if saved else server
    login = str(source.get("imap_username") or address)
    service = (doc.get("service") if saved else "") or _service_of(str(source.get("imap_server") or ""))
    received = _received_by(login)
    problem = doc.get("problem") or None
    return {
        "id": mailbox_id(address),
        "address": address,
        "service": service,
        "service_name": getattr(providers.by_id(service), "name", ""),
        "username": login,
        "imap_server": str(source.get("imap_server") or ""),
        "smtp_server": str(source.get("smtp_server") or ""),
        "smtp_port": int(source.get("smtp_port") or 465),
        # "server": still on the password in the server's settings.
        "set_on": "crm" if saved else "server",
        # Whether removing it here leaves it in the server's settings, to be started again from there.
        "on_server": bool(server),
        "stopped": bool(doc.get("stopped")),
        "read_from": doc.get("read_from") if saved else None,
        "checked_at": _aware(doc.get("checked_at")),
        "problem": {"code": problem.get("code", ""), "message": problem.get("message", "")} if problem else None,
        "failing_since": _aware(doc.get("failing_since")),
        "cv_count": received.get("count", 0),
        "last_cv_at": _aware(received.get("last")),
    }


def public_list() -> list[dict]:
    on_server = _server_accounts()
    saved = {doc["_id"]: doc for doc in _coll().find({})}
    return [
        public({"address": address, "doc": saved.get(address) or {}, "server": on_server.get(address)})
        for address in sorted({*on_server, *(a for a, doc in saved.items() if doc.get("password_enc"))})
    ]


# --------------------------------------------------------------------------- #
#  Health
# --------------------------------------------------------------------------- #
class Monitor:
    """Writes down how one mailbox's polls go, and says when to ask again.

    Never raises: what is recorded about a poll must not be able to stop it.
    """

    def __init__(self, address: str, server: str = "", service: str = ""):
        self.address = address
        self.server = server
        self.service = service

    def due(self) -> bool:
        """Whether to ask the server now: not while waiting after a failure,
        and not once the mailbox has been removed."""
        try:
            doc = _coll().find_one({"_id": self.address}, {"next_check_at": 1, "stopped": 1}) or {}
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not read how %s is doing: %s", self.address, exc)
            return True
        if doc.get("stopped"):
            return False
        wait = _aware(doc.get("next_check_at"))
        return wait is None or wait <= _now()

    def report(self, error: Optional[BaseException]) -> None:
        """Record one attempt: `None` when the mailbox was read."""
        try:
            self._worked() if error is None else self._failed(error)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not record how %s is doing: %s", self.address, exc)

    def _worked(self) -> None:
        before = _coll().find_one({"_id": self.address}, {"problem": 1}) or {}
        _coll().update_one({"_id": self.address}, {"$set": {**_HEALTHY, "checked_at": _now()}}, upsert=True)
        if before.get("problem"):
            log.info("Mailbox %s is being read again", self.address)
            self._tell_screens()

    def _failed(self, error: BaseException) -> None:
        problem = login_check.describe(error, server=self.server, service=self.service)
        now = _now()
        doc = _coll().find_one({"_id": self.address}) or {}
        failures = int(doc.get("failures") or 0) + 1
        waits = _LASTING_WAITS if problem.lasting else _PASSING_WAITS
        wait = waits[min(failures, len(waits)) - 1]
        if problem.code == login_check.BUSY:
            wait = max(wait, 15)
        _coll().update_one({"_id": self.address}, {"$set": {
            "problem": {"code": problem.code, "message": problem.message},
            "failures": failures,
            "failing_since": doc.get("failing_since") or now,
            "next_check_at": now + timedelta(minutes=wait),
            "checked_at": now,
        }}, upsert=True)
        log.warning("Mailbox %s could not be read (%s, %d in a row); asking again in %d min",
                    self.address, problem.code, failures, wait)
        if (doc.get("problem") or {}).get("code") != problem.code:
            self._tell_screens()
        if failures >= (_LASTING_ALERT if problem.lasting else _PASSING_ALERT):
            # Claimed in the database, so two processes don't both tell them.
            claimed = _coll().update_one(
                {"_id": self.address, "alerted": {"$ne": True}}, {"$set": {"alerted": True}})
            if claimed.modified_count:
                from app.notifications import notify_mailbox_problem

                notify_mailbox_problem(self.address, problem.message)

    @staticmethod
    def _tell_screens() -> None:
        from app.api import websocket as ws

        ws.publish_event(ws.mailbox_event())
