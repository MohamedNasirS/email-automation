"""Factory module for selecting the configured email client (SMTP/IMAP or Gmail API)."""
from __future__ import annotations

import atexit
import hashlib
import threading
from typing import Any, List

from app.config import settings
from app.email_client.smtp_imap_client import SMTPIMAPClient
from app.gmail.client import GmailClient
from app.logging_config import get_logger

log = get_logger(__name__)


# One client per account, kept for the life of the process.
#
# A client owns a pool of logged-in IMAP connections, and that pool exists
# precisely to avoid paying a TCP handshake, a TLS handshake and a LOGIN before
# every fetch. Building a fresh client per poll threw the pool away each time
# and handed the saving straight back: a manual sync spent around 26 seconds on
# connection setup before it had looked at a single message, and every poll paid
# it again from cold.
#
# Keyed on the account's own connection details, so editing a mailbox in
# `email_accounts.json` or `.env` produces a new client rather than quietly
# reusing one still logged in as the old user.
_clients: dict[tuple, Any] = {}
_clients_lock = threading.Lock()


def _client_key(provider: str, config: dict | None) -> tuple:
    source = config or {}

    def field(name: str, fallback: Any) -> Any:
        return source.get(name, fallback) if config else fallback

    return (
        provider,
        field("imap_server", settings.imap_server),
        field("imap_port", settings.imap_port),
        field("imap_username", settings.imap_username),
        field("imap_folder", settings.imap_folder),
        field("smtp_server", settings.smtp_server),
        field("smtp_port", settings.smtp_port),
        source.get("read_from"),
        source.get("uid_epoch") or "",
        bool(source.get("checked_server")),
        # Hashed, not stored: this key ends up in a module-level dict, and a
        # mailbox password has no business sitting in one.
        hashlib.sha256(str(field("imap_password", settings.imap_password)).encode()).hexdigest(),
    )


def get_email_client(config: dict | None = None) -> Any:
    """The client for one account, reused across polls.

    Reused rather than rebuilt so its connection pool survives; see `_clients`.
    Callers get a shared object, so anything stateful on a client has to be safe
    to keep — the fetched-message cache is bounded for exactly that reason.
    """
    if config is None and (settings.email_provider or "smtp_imap").lower().strip() != "gmail":
        from app import mailboxes

        config = mailboxes.default_account()
    if config:
        provider = config.get("provider", "smtp_imap").lower().strip()
    else:
        provider = (settings.email_provider or "smtp_imap").lower().strip()

    key = _client_key(provider, config)
    with _clients_lock:
        client = _clients.get(key)
        if client is not None:
            # The default client and the list's client for the same mailbox are
            # one object; whoever asked first may not have brought the monitor.
            if config and config.get("monitor") is not None and getattr(client, "monitor", None) is None:
                client.monitor = config["monitor"]
            return client

        if provider == "gmail":
            log.debug("Instantiating GmailClient (Google API OAuth)")
            client = GmailClient()
        else:
            log.debug("Instantiating SMTPIMAPClient (Email & Password)")
            client = SMTPIMAPClient(config=config)

        _clients[key] = client
        return client


def close_email_clients() -> None:
    """Log every cached client out of its mailbox and forget it.

    The process-exit half of session hygiene. A client's pooled IMAP
    connections and its SMTP session are each a login the provider is still
    counting; LOGOUT and QUIT end them now, where a socket that simply closes
    with the process leaves the session on the books until it times out. Runs
    from `atexit`, the Celery worker shutdown signals and the API's shutdown
    hook, and is safe to run more than once.
    """
    with _clients_lock:
        clients = list(_clients.values())
        _clients.clear()
    for client in clients:
        close = getattr(client, "close", None)
        if close is None:
            continue
        try:
            close()
        except Exception as exc:  # noqa: BLE001 — shutdown must not raise
            log.debug("Closing mail client failed: %s", exc)


def reset_email_clients() -> None:
    """Drop every cached client. For tests, and for a credentials change."""
    close_email_clients()


atexit.register(close_email_clients)


def get_all_email_clients() -> List[Any]:
    """A client for each mailbox that is read: the ones set up in the CRM and on the server."""
    from app import mailboxes

    accounts = mailboxes.accounts()
    clients = [get_email_client(config=account) for account in accounts]
    _log_out_replaced(clients)
    return clients


def _log_out_replaced(current: List[Any]) -> None:
    """Log out of mailboxes an administrator has since changed or removed.

    Only clients built from the list of mailboxes, which are the ones with a
    monitor: the default client is not on that list and is left alone.
    """
    keep = {id(client) for client in current}
    with _clients_lock:
        stale = [key for key, client in _clients.items()
                 if getattr(client, "monitor", None) is not None and id(client) not in keep]
        replaced = [_clients.pop(key) for key in stale]
    for client in replaced:
        try:
            client.close()  # anything still reading through it finishes, then logs out too
        except Exception as exc:  # noqa: BLE001
            log.debug("Closing a replaced mail client failed: %s", exc)


def get_client_for_address(address: str | None = None) -> Any:
    """Find the email client corresponding to a specific recipient/account address."""
    if not address:
        return get_email_client()
    address_clean = address.lower().strip()
    all_clients = get_all_email_clients()
    for client in all_clients:
        user = (getattr(client, "imap_username", "") or getattr(client, "smtp_username", "") or "").lower().strip()
        if user and (user in address_clean or address_clean in user):
            return client
    return get_email_client()

