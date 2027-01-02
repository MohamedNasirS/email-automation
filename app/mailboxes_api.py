"""Connecting the mailboxes CVs are sent to, from the Configuration page.

An administrator types an email address and its password. The server finds the
mail servers (`app.email_client.providers`), signs in, and saves the mailbox
only when that worked, so a connected mailbox is one that can be read. From
then on the mail poll reads it like any other, starting at once.

A mailbox set in the server's own settings is listed here too. Giving it a new
password saves it in the CRM, which is used from then on.

Administrators only. The password goes in and is never given back.
"""
from __future__ import annotations

import sys
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, SecretStr

from app import mailboxes
from app.api.routes import require_admin
from app.config import settings
from app.email_client import login_check, providers
from app.logging_config import get_logger

log = get_logger(__name__)

router = APIRouter(prefix="/api/mailboxes", tags=["mailboxes"])

IST = timezone(timedelta(hours=5, minutes=30))
#: Sign-ins tried in a minute. Enough to correct a typo many times over, too
#: few to guess somebody's password through this server.
CHECKS_PER_MINUTE = 10
LOOKUPS_PER_MINUTE = 30

SERVERS_NEEDED = "servers_needed"
#: A change of server, port or sign-in name came without the mailbox's password.
PASSWORD_NEEDED = "password_needed"


class Address(BaseModel):
    address: str = Field(max_length=254)


class NewMailbox(Address):
    password: SecretStr = Field(min_length=1, max_length=512)
    #: The sign-in name, when it is not the email address.
    username: str = Field(default="", max_length=254)
    imap_server: str = Field(default="", max_length=253)
    smtp_server: str = Field(default="", max_length=253)
    smtp_port: Literal[465, 587] = 465
    #: A provider's id from `GET /providers`. Its servers are tried instead of
    #: ones found from the address; servers typed in are tried instead of both.
    service: str = Field(default="", max_length=40)
    #: "today": mail that arrives from today on. "recent": also the unread mail
    #: already waiting, as far back as the poll looks.
    read_from: Literal["today", "recent"] = "today"


class MailboxChange(BaseModel):
    """Only what is sent is changed."""

    password: Optional[SecretStr] = Field(default=None, max_length=512)
    username: Optional[str] = Field(default=None, max_length=254)
    imap_server: Optional[str] = Field(default=None, max_length=253)
    smtp_server: Optional[str] = Field(default=None, max_length=253)
    smtp_port: Optional[Literal[465, 587]] = None


# --------------------------------------------------------------------------- #
#  Helpers
# --------------------------------------------------------------------------- #
def _refuse(message: str, code: str, status: int = 422) -> HTTPException:
    return HTTPException(status_code=status, detail={"message": message, "code": code})


_attempts: dict[str, deque] = {}
_attempts_lock = threading.Lock()


def _slow_down(what: str, per_minute: int) -> None:
    now = time.monotonic()
    with _attempts_lock:
        recent = _attempts.setdefault(what, deque())
        while recent and now - recent[0] > 60:
            recent.popleft()
        if len(recent) >= per_minute:
            raise HTTPException(
                status_code=429, detail="Too many attempts. Wait a minute and try again.",
                headers={"Retry-After": "60"})
        recent.append(now)


def _address(value: str) -> str:
    try:
        return mailboxes.clean_address(value)
    except mailboxes.MailboxError as exc:
        raise _refuse(str(exc), "bad_address") from exc


def _server(value: str, what: str) -> str:
    host = (value or "").strip().lower()
    if host and not providers.valid_host(host):
        raise _refuse(f"Enter the {what} mail server's name, for example mail.yourcompany.com.", "bad_server")
    return host


def _listed(choice: providers.Choice) -> dict:
    provider = choice.provider
    imap_server, smtp_server = provider.servers[0] if provider.servers else ("", "")
    return {
        "id": choice.id,
        "name": choice.name,
        "imap_server": imap_server,
        "smtp_server": smtp_server,
        "smtp_port": provider.smtp_port,
        "app_password": provider.app_password,
        "help_url": provider.help_url,
        "supported": provider.supported,
        "hint": choice.hint,
    }


def _password(value: Optional[SecretStr], service: str) -> str:
    password = value.get_secret_value().strip() if value else ""
    provider = providers.by_id(service)
    if provider and provider.app_password:
        # Shown in groups of four, and copied with the spaces.
        password = "".join(password.split())
    return password


def _login(username: str, password: str) -> str:
    try:
        return mailboxes.clean_login(username, password)
    except mailboxes.MailboxError as exc:
        raise _refuse(str(exc), "bad_login") from exc


def _sending(port: int) -> dict:
    return {"smtp_port": port, "smtp_use_ssl": port == 465, "smtp_use_tls": port != 465}


def _refused(exc: login_check.MailboxRefused) -> HTTPException:
    log.info("A mailbox was refused: %s", exc.problem.code)
    return _refuse(exc.problem.message, exc.problem.code)


def _start_reading() -> None:
    """Read the mail now instead of at the next tick."""
    if not settings.mail_autopoll_enabled or "pytest" in sys.modules:
        return
    from app.ingestion.autopoll import run_one_cycle

    threading.Thread(target=run_one_cycle, name="mailbox-first-read", daemon=True).start()


def _known(mailbox_id: str) -> dict:
    found = mailboxes.find(mailbox_id)
    if not found:
        raise HTTPException(status_code=404, detail="That mailbox isn't connected.")
    return found


def _one(address: str) -> dict:
    return mailboxes.public(_known(mailboxes.mailbox_id(address)))


# --------------------------------------------------------------------------- #
#  Endpoints
# --------------------------------------------------------------------------- #
@router.get("")
def list_mailboxes(_user: dict = Depends(require_admin)) -> dict:
    return {
        "items": mailboxes.public_list(),
        # Whether anything reads them, where a read CV is put, and how far back a poll looks.
        "automatic": settings.mail_autopoll_enabled,
        "processed_folder": settings.imap_processed_folder,
        "lookback_days": settings.mail_lookback_days,
        "auto_reply": settings.auto_reply_enabled,
    }


@router.get("/providers")
def list_providers(_user: dict = Depends(require_admin)) -> dict:
    """The mail providers that can be picked, with the settings each one fills in."""
    return {"items": [_listed(choice) for choice in providers.choices()]}


@router.post("/lookup")
def lookup(body: Address, _user: dict = Depends(require_admin)) -> dict:
    """Who runs this address's mail, so the form can say which password it takes.

    A POST, so the address is not written into access logs.
    """
    _slow_down("lookup", LOOKUPS_PER_MINUTE)
    provider = providers.find(_address(body.address))
    return {
        "service": provider.id if provider else "",
        "name": provider.name if provider else "",
        "supported": provider.supported if provider else True,
        "message": "" if provider is None or provider.supported else login_check.MICROSOFT_REFUSES,
        "app_password": bool(provider and provider.app_password),
        "help_url": provider.help_url if provider else "",
    }


@router.post("", status_code=201)
def connect(body: NewMailbox, user: dict = Depends(require_admin)) -> dict:
    address = _address(body.address)
    if mailboxes.is_read(address):
        raise _refuse(f"{address} is already connected. To change its password, use Edit beside it.",
                      "already_connected", 409)
    picked = None
    if body.service:
        picked = providers.choice(body.service)
        if picked is None:
            raise _refuse("Choose your mail provider from the list, or enter the mail servers.", "bad_service")

    imap_server = _server(body.imap_server, "incoming")
    smtp_server = _server(body.smtp_server, "outgoing")
    if imap_server:
        provider = providers.by_server(imap_server)
        pairs: tuple = ((imap_server, smtp_server or imap_server),)
        port = body.smtp_port
    else:
        provider = picked.provider if picked else providers.find(address)
        pairs = provider.servers if provider else providers.guess(address)
        port = provider.smtp_port if provider else 465
    if provider and not provider.supported:
        raise _refuse(login_check.MICROSOFT_REFUSES, login_check.PASSWORD_LOGIN_OFF)
    if not pairs:
        raise _refuse(
            f"We couldn't find the mail server for {providers.domain_of(address)}. Enter its name below. Your "
            "email provider lists it as the IMAP or incoming server.", SERVERS_NEEDED)
    service = provider.id if provider else ""

    _slow_down("check", CHECKS_PER_MINUTE)
    password = _password(body.password, service)
    username = _login(body.username or address, password)
    refused: Optional[login_check.MailboxRefused] = None
    for incoming, outgoing in pairs:
        config = {
            "service": service, "checked_server": True,
            "imap_server": incoming, "imap_username": username, "imap_password": password,
            "smtp_server": outgoing, "smtp_username": username, "smtp_password": password, **_sending(port),
        }
        try:
            login_check.check(config)
            break
        except login_check.MailboxRefused as exc:
            if exc.problem.code == login_check.CANNOT_SEND:
                raise _refused(exc) from exc  # the right server: the mailbox opened
            if refused is None or exc.problem.lasting:
                refused = exc
    else:
        raise _refused(refused) from refused

    today = datetime.now(IST).date()
    mailboxes.save(address, config, read_from=today if body.read_from == "today" else None, by=user["id"])
    _start_reading()
    return _one(address)


@router.patch("/{mailbox_id}")
def change(mailbox_id: str, body: MailboxChange, user: dict = Depends(require_admin)) -> dict:
    """Change a mailbox's password, servers or sign-in name, once they have worked."""
    found = _known(mailbox_id)
    address = found["address"]
    if found["doc"].get("stopped"):
        raise _refuse("This mailbox was removed. Start it again first.", "stopped", 409)
    try:
        before = mailboxes.current_config(found)
    except login_check.PasswordLost:
        # Everything but the password is still there to go by.
        before = {**mailboxes._saved_config(found["doc"], "")}

    changes: dict = {}
    if body.username is not None:
        login = body.username.strip() or address
        changes.update(imap_username=login, smtp_username=login)
    if body.imap_server is not None:
        server = _server(body.imap_server, "incoming")
        if not server:
            raise _refuse("Enter the incoming mail server.", "bad_server")
        changes["imap_server"] = server
    if body.smtp_server is not None:
        changes["smtp_server"] = _server(body.smtp_server, "outgoing")
    if body.smtp_port is not None:
        changes.update(_sending(body.smtp_port))
    changes = {key: value for key, value in changes.items() if before.get(key) != value}

    service = before.get("service", "")
    if "imap_server" in changes:
        provider = providers.by_server(changes["imap_server"])
        service = provider.id if provider else ""
    password = _password(body.password, service)
    if not password and mailboxes.moves_password(before, changes):
        raise _refuse(mailboxes.PASSWORD_NEEDED, PASSWORD_NEEDED)
    if not password and not changes:
        return mailboxes.public(found)

    after = {**before, **changes, "service": service, "checked_server": True, "imap_password": password,
             "smtp_password": password}
    # The port goes with the server: both are the provider's ordinary secure ones from here on.
    after.update(imap_port=providers.IMAP_PORT, imap_use_ssl=True)
    _login(after.get("imap_username") or address, password)
    _slow_down("check", CHECKS_PER_MINUTE)
    try:
        login_check.check(after)
    except login_check.MailboxRefused as exc:
        raise _refused(exc) from exc
    mailboxes.save(address, after, read_from=before.get("read_from"), by=user["id"])
    _start_reading()
    return _one(address)


@router.post("/{mailbox_id}/check")
def check_now(mailbox_id: str, _user: dict = Depends(require_admin)) -> dict:
    """Sign in now and read what is waiting; the answer's `problem` says how it went."""
    found = _known(mailbox_id)
    if found["doc"].get("stopped"):
        raise _refuse("This mailbox was removed. Start it again first.", "stopped", 409)
    _slow_down("check", CHECKS_PER_MINUTE)
    shown = mailboxes.public(found)
    try:
        login_check.check(mailboxes.current_config(found))
    except (login_check.MailboxRefused, login_check.PasswordLost) as exc:
        mailboxes.Monitor(found["address"], shown["imap_server"], shown["service"]).report(exc)
    else:
        mailboxes.mark_working(found["address"])
        _start_reading()
    return _one(found["address"])


@router.post("/{mailbox_id}/start")
def start(mailbox_id: str, user: dict = Depends(require_admin)) -> dict:
    """Read a mailbox from the server's settings again, after it was removed here."""
    found = _known(mailbox_id)
    if not found["doc"].get("stopped") or not found["server"]:
        return mailboxes.public(found)
    _slow_down("check", CHECKS_PER_MINUTE)
    try:
        login_check.check(mailboxes.current_config(found))
    except login_check.MailboxRefused as exc:
        raise _refused(exc) from exc
    mailboxes.start_again(found["address"], by=user["id"])
    _start_reading()
    return _one(found["address"])


@router.delete("/{mailbox_id}")
def remove(mailbox_id: str, user: dict = Depends(require_admin)) -> dict:
    """Stop reading the mailbox and forget its password here. Candidates it brought in stay."""
    found = _known(mailbox_id)
    mailboxes.stop(found, by=user["id"])
    return {"status": "removed", "address": found["address"]}
