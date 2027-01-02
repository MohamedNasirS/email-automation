"""Trying a mailbox before it is saved, and saying in plain words why it fails.

The check signs in through the same client the poller uses, so a mailbox that
passes here is one the poller can read. `describe` is shared with the poller:
the sentence an administrator sees while connecting a mailbox is the one they
see when it stops working a month later.
"""
from __future__ import annotations

import smtplib
import socket
import ssl
from dataclasses import dataclass

from app.config import settings
from app.email_client import providers
from app.email_client.smtp_imap_client import (
    FolderMissing,
    MailLoginRefused,
    PasswordLoginOff,
    SMTPIMAPClient,
)

#: A person is waiting for the answer, so less patience than the poller has.
CHECK_SECONDS = 15

LOGIN_REFUSED = "login_refused"
APP_PASSWORD_NEEDED = "app_password_needed"
IMAP_OFF = "imap_off"
PASSWORD_LOGIN_OFF = "password_login_off"
FOLDER_MISSING = "folder_missing"
SERVER_NOT_FOUND = "server_not_found"
SERVER_NOT_ALLOWED = "server_not_allowed"
BAD_CERTIFICATE = "bad_certificate"
CANNOT_SEND = "cannot_send"
PASSWORD_LOST = "password_lost"
BUSY = "busy"
UNREACHABLE = "unreachable"

#: Problems that stay until somebody changes something. The rest may pass.
LASTING = frozenset({
    LOGIN_REFUSED, APP_PASSWORD_NEEDED, IMAP_OFF, PASSWORD_LOGIN_OFF, FOLDER_MISSING, SERVER_NOT_ALLOWED,
    PASSWORD_LOST,
})

MICROSOFT_REFUSES = (
    "Microsoft 365 and Outlook.com don't let other programs sign in with a password, so this mailbox "
    "can't be connected. Connect a Gmail, Zoho or web-hosting mailbox instead, and set this one to forward "
    "résumés to it."
)


class PasswordLost(ValueError):
    """The saved password does not open any more: the server's key was changed."""


@dataclass(frozen=True)
class Problem:
    code: str
    message: str

    @property
    def lasting(self) -> bool:
        return self.code in LASTING


class MailboxRefused(Exception):
    """The mailbox could not be opened with what was given."""

    def __init__(self, problem: Problem):
        self.problem = problem
        super().__init__(problem.message)


def _login_problem(answer: str, server: str, service: str) -> Problem:
    """What a refused sign-in means, from the provider and the server's own words."""
    said = answer.lower()
    if any(words in said for words in ("[unavailable]", "[limit]", "too many", "try again", "temporar")):
        return Problem(BUSY, f"{server} is turning sign-ins away for the moment. The CRM keeps trying.")
    if "imap" in said and any(words in said for words in ("disabled", "not enabled", "enable imap", "yet to enable")):
        return Problem(IMAP_OFF, "IMAP access is switched off for this mailbox. Switch it on in the mailbox's "
                                 "settings, then try again.")
    if service == "google":
        return Problem(APP_PASSWORD_NEEDED, (
            "Google refused this sign-in. It takes a 16-letter app password here, not the mailbox's own password. "
            "Turn on 2-Step Verification for the account, then create one at myaccount.google.com/apppasswords."))
    if service in ("yahoo", "icloud") or "application-specific" in said or "app password" in said:
        name = getattr(providers.by_id(service), "name", "") or server
        return Problem(APP_PASSWORD_NEEDED, (
            f"{name} refused this sign-in. It takes an app password here, not the mailbox's own password. "
            "Create one in the account's security settings."))
    if service == "zoho":
        return Problem(LOGIN_REFUSED, (
            "Zoho refused this sign-in. Check the password, and that IMAP access is on in Zoho Mail (Settings, "
            "Mail Accounts). If the account signs in with a second step, use an app password."))
    return Problem(LOGIN_REFUSED, f"{server} refused this sign-in. Check the email address and the password.")


def describe(error: BaseException, *, server: str, service: str = "") -> Problem:
    """An error from a mail server as something an administrator can act on."""
    server = server or "The mail server"
    if isinstance(error, MailboxRefused):
        return error.problem
    if isinstance(error, PasswordLost):
        return Problem(PASSWORD_LOST, "The saved password can no longer be opened. Enter the mailbox's password again.")
    if isinstance(error, PasswordLoginOff):
        if service == "microsoft" or server.endswith(("office365.com", "outlook.com")):
            return Problem(PASSWORD_LOGIN_OFF, MICROSOFT_REFUSES)
        return Problem(PASSWORD_LOGIN_OFF, f"{server} doesn't let other programs sign in with a password.")
    if isinstance(error, MailLoginRefused):
        return _login_problem(str(error), server, service)
    if isinstance(error, smtplib.SMTPAuthenticationError):
        return Problem(CANNOT_SEND, f"{server} refused to let this mailbox send mail, so replies can't go out. "
                                    "Check the outgoing mail server.")
    if isinstance(error, FolderMissing):
        return Problem(FOLDER_MISSING, f"This mailbox has no folder called {error.folder}.")
    if isinstance(error, providers.PrivateServer):
        return Problem(SERVER_NOT_ALLOWED, f"{server} is not a mail server on the internet.")
    if isinstance(error, ssl.SSLCertVerificationError):
        return Problem(BAD_CERTIFICATE, f"{server} could not prove who it is: its security certificate isn't valid "
                                        "for that name. Use the server name your mail provider gives you.")
    if isinstance(error, socket.gaierror):
        return Problem(SERVER_NOT_FOUND, f"There is no mail server called {server}. Check the name.")
    if isinstance(error, UnicodeError):
        return Problem(LOGIN_REFUSED, "The password has a character this mail server can't take. Change the "
                                      "mailbox's password, or create an app password for the CRM.")
    return Problem(UNREACHABLE, f"{server} didn't answer. Check the server name, or try again in a few minutes.")


def check(config: dict) -> None:
    """Sign in with `config` and open its folder, or raise `MailboxRefused`.

    Sending is tried as well where applicants get an automatic reply
    (`AUTO_REPLY_ENABLED`), because the reply leaves from this mailbox.
    """
    service = config.get("service", "")
    client = SMTPIMAPClient({**config, "timeout": CHECK_SECONDS})
    try:
        try:
            client.check_inbox()
        except Exception as exc:  # noqa: BLE001 - every failure is an answer for the administrator
            raise MailboxRefused(describe(exc, server=client.imap_server, service=service)) from exc
        if settings.auto_reply_enabled:
            try:
                client.check_outbox()
            except Exception as exc:  # noqa: BLE001
                problem = describe(exc, server=client.smtp_server, service=service)
                message = problem.message if problem.code == CANNOT_SEND else (
                    f"The mailbox can be read, but not used to send replies. {problem.message}")
                raise MailboxRefused(Problem(CANNOT_SEND, message)) from exc
    finally:
        client.close()
