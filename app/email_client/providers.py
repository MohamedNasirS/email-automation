"""Which mail servers an address uses, so an administrator types only the address and its password.

The big providers are known by their domain. Any other domain is looked up in
DNS: its MX records say who runs its mail. When neither answers, the usual
names on the domain itself (imap., mail.) are tried, and after that the
administrator is asked. The provider can also be picked from a list (`choices`).

The servers come from what an administrator types, so every connection goes
through `connect`, which keeps them outside this server's own network.
"""
from __future__ import annotations

import ipaddress
import re
import smtplib
import socket
import ssl
from dataclasses import dataclass
from typing import Callable, Optional, TypeVar

import dns.exception
import dns.resolver

from app.logging_config import get_logger

log = get_logger(__name__)

IMAP_PORT = 993
#: 465 is TLS from the start, 587 is STARTTLS. Nothing that would send a
#: password in the clear is offered.
SMTP_PORTS = (465, 587)
#: What each port is called in a mail program's settings.
SMTP_SECURITY = {465: "SSL", 587: "STARTTLS"}

_DNS_SECONDS = 4.0
#: How many of a server's addresses are tried before giving up on it.
_ADDRESSES_TRIED = 4
_Session = TypeVar("_Session")
_HOST_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}$")


@dataclass(frozen=True)
class Provider:
    id: str
    name: str
    #: (IMAP server, SMTP server), in the order they are tried.
    servers: tuple[tuple[str, str], ...] = ()
    smtp_port: int = 465
    #: The provider takes only an app password, never the mailbox's own.
    app_password: bool = False
    help_url: str = ""
    #: False: the provider lets no other program sign in with a password.
    supported: bool = True


# Google Workspace mailboxes on a company's own domain use Gmail's servers.
GOOGLE = Provider(
    "google", "Gmail / Google Workspace", (("imap.gmail.com", "smtp.gmail.com"),),
    app_password=True, help_url="https://myaccount.google.com/apppasswords",
)
YAHOO = Provider(
    "yahoo", "Yahoo Mail", (("imap.mail.yahoo.com", "smtp.mail.yahoo.com"),),
    app_password=True, help_url="https://login.yahoo.com/account/security",
)
ICLOUD = Provider(
    "icloud", "iCloud Mail", (("imap.mail.me.com", "smtp.mail.me.com"),), smtp_port=587,
    app_password=True, help_url="https://account.apple.com",
)
MICROSOFT = Provider("microsoft", "Microsoft 365 / Outlook.com", supported=False)
HOSTINGER = Provider("hostinger", "Hostinger", (("imap.hostinger.com", "smtp.hostinger.com"),))
TITAN = Provider("titan", "Titan Email", (("imap.titan.email", "smtp.titan.email"),))
GODADDY = Provider("godaddy", "GoDaddy", (("imap.secureserver.net", "smtpout.secureserver.net"),))
REDIFFMAIL_PRO = Provider(
    "rediffmailpro", "Rediffmail Pro", (("imap.rediffmailpro.com", "smtp.rediffmailpro.com"),))
PRIVATE_EMAIL = Provider(
    "privateemail", "Namecheap Private Email", (("mail.privateemail.com", "mail.privateemail.com"),))


def _zoho(region: str) -> Provider:
    # Zoho gives paid organisations servers of their own ("pro"), and an
    # address does not say which kind it is, so both are tried.
    return Provider(
        "zoho", "Zoho Mail",
        ((f"imappro.zoho.{region}", f"smtppro.zoho.{region}"), (f"imap.zoho.{region}", f"smtp.zoho.{region}")),
        help_url=f"https://accounts.zoho.{region}/home#security/app_password",
    )


#: Zoho keeps an account in one region, which is in the address of its web mail (mail.zoho.in).
ZOHO_REGIONS = {"in": "India", "com": "United States", "eu": "Europe"}
ZOHO = {region: _zoho(region) for region in ZOHO_REGIONS}

_BY_DOMAIN: dict[str, Provider] = {
    **dict.fromkeys(("gmail.com", "googlemail.com"), GOOGLE),
    **dict.fromkeys(("yahoo.com", "yahoo.in", "yahoo.co.in", "ymail.com", "rocketmail.com"), YAHOO),
    **dict.fromkeys(("icloud.com", "me.com", "mac.com"), ICLOUD),
    **dict.fromkeys(("outlook.com", "outlook.in", "hotmail.com", "live.com", "live.in", "msn.com"), MICROSOFT),
    **dict.fromkeys(("zohomail.in", "zoho.in"), ZOHO["in"]),
    **dict.fromkeys(("zohomail.com", "zoho.com"), ZOHO["com"]),
}

#: The end of an MX host's name, and whose it is.
_BY_MX: tuple[tuple[str, Provider], ...] = (
    ("google.com", GOOGLE),
    ("googlemail.com", GOOGLE),
    ("mail.protection.outlook.com", MICROSOFT),
    ("mx.microsoft", MICROSOFT),
    ("olc.protection.outlook.com", MICROSOFT),
    ("zoho.in", ZOHO["in"]),
    ("zoho.com", ZOHO["com"]),
    ("zoho.eu", ZOHO["eu"]),
    ("hostinger.com", HOSTINGER),
    ("hostinger.in", HOSTINGER),
    ("titan.email", TITAN),
    ("secureserver.net", GODADDY),
    ("pro.rediff.akadns.net", REDIFFMAIL_PRO),
    ("rediffmailpro.com", REDIFFMAIL_PRO),
    ("privateemail.com", PRIVATE_EMAIL),
    ("yahoodns.net", YAHOO),
    ("mail.icloud.com", ICLOUD),
)

_BY_ID: dict[str, Provider] = {p.id: p for p in (*_BY_DOMAIN.values(), *(p for _, p in _BY_MX))}


@dataclass(frozen=True)
class Choice:
    """A provider as the Configuration page lists it, to be picked instead of found from the address."""

    #: Sent back as the mailbox's `service`. Each Zoho region has its own.
    id: str
    name: str
    provider: Provider
    #: One line under its name: which password it takes, or why it can't be connected.
    hint: str


_OWN_PASSWORD = "The mailbox's own password"

#: Most used first; the ones that take only an app password after them.
_CHOICES: tuple[Choice, ...] = (
    Choice(GOOGLE.id, GOOGLE.name, GOOGLE, "Use an app password. Google refuses the mailbox's normal password."),
    Choice(HOSTINGER.id, HOSTINGER.name, HOSTINGER, f"{_OWN_PASSWORD}, the one set for it in hPanel."),
    Choice(TITAN.id, TITAN.name, TITAN, f"{_OWN_PASSWORD}, the one you use for Titan webmail."),
    *(
        Choice(f"zoho-{region}", f"Zoho Mail ({place})", ZOHO[region],
               f"If you sign in at mail.zoho.{region}. {_OWN_PASSWORD}, or an app password if it has 2-step sign-in.")
        for region, place in ZOHO_REGIONS.items()
    ),
    Choice(GODADDY.id, GODADDY.name, GODADDY, f"{_OWN_PASSWORD}. Not for Microsoft 365 bought from GoDaddy."),
    Choice(REDIFFMAIL_PRO.id, REDIFFMAIL_PRO.name, REDIFFMAIL_PRO, f"{_OWN_PASSWORD}."),
    Choice(PRIVATE_EMAIL.id, PRIVATE_EMAIL.name, PRIVATE_EMAIL, f"{_OWN_PASSWORD}."),
    Choice(YAHOO.id, YAHOO.name, YAHOO, "Use an app password. Yahoo refuses the mailbox's normal password."),
    Choice(ICLOUD.id, ICLOUD.name, ICLOUD, "Use an app password. Apple refuses the account's normal password."),
    Choice(MICROSOFT.id, MICROSOFT.name, MICROSOFT, "Microsoft doesn't let other programs sign in with a password."),
)
_CHOICE_BY_ID: dict[str, Choice] = {choice.id: choice for choice in _CHOICES}


class PrivateServer(ValueError):
    """The server named is inside a private network."""


def domain_of(address: str) -> str:
    return (address or "").strip().lower().rpartition("@")[2].rstrip(".")


def valid_host(host: str) -> bool:
    return bool(_HOST_RE.match((host or "").strip().lower()))


def by_id(provider_id: str) -> Optional[Provider]:
    return _BY_ID.get(provider_id or "")


def choices() -> tuple[Choice, ...]:
    """Every provider an administrator can pick, in the order the list shows them."""
    return _CHOICES


def choice(choice_id: str) -> Optional[Choice]:
    """The listed provider with this id; None for an id the list doesn't have."""
    return _CHOICE_BY_ID.get(choice_id or "")


def by_server(host: str) -> Optional[Provider]:
    """Whose incoming server this is, when it was typed rather than found."""
    host = (host or "").strip().lower()
    for provider in (*_BY_DOMAIN.values(), *(p for _, p in _BY_MX)):
        if any(host == imap for imap, _smtp in provider.servers):
            return provider
    return MICROSOFT if host.endswith(("office365.com", "outlook.com")) else None


def _mx_hosts(domain: str) -> list[str]:
    """The domain's mail exchangers, most preferred first; none when DNS has none to give."""
    try:
        answer = dns.resolver.resolve(domain, "MX", lifetime=_DNS_SECONDS)
    except dns.exception.DNSException as exc:
        log.info("No MX records for a mailbox's domain: %s", type(exc).__name__)
        return []
    rows = sorted(answer, key=lambda row: row.preference)
    return [str(row.exchange).rstrip(".").lower() for row in rows]


def _resolves(host: str) -> bool:
    try:
        return bool(socket.getaddrinfo(host, IMAP_PORT, type=socket.SOCK_STREAM))
    except OSError:
        return False


def find(address: str) -> Optional[Provider]:
    """Who runs this address's mail, when it is somebody known."""
    domain = domain_of(address)
    if not domain:
        return None
    known = _BY_DOMAIN.get(domain)
    if known:
        return known
    for host in _mx_hosts(domain):
        for suffix, provider in _BY_MX:
            if host == suffix or host.endswith("." + suffix):
                return provider
    return None


def guess(address: str) -> tuple[tuple[str, str], ...]:
    """(IMAP, SMTP) servers by the usual names on the address's own domain."""
    domain = domain_of(address)
    if not valid_host(domain):
        return ()
    smtp = f"smtp.{domain}"
    outgoing = smtp if _resolves(smtp) else ""
    return tuple(
        (host, (outgoing if host.startswith("imap.") else "") or host)
        for host in (f"imap.{domain}", f"mail.{domain}") if _resolves(host)
    )


def require_public(host: str) -> list[str]:
    """The addresses `host` has now, or `PrivateServer` when one is inside a private network.

    Asked again at every connection, not only when the mailbox is added: a name
    can be pointed somewhere else later. Connect to these addresses and not to
    the name, which could answer differently a moment from now (`connect` does).
    A name that does not resolve raises here for the same reason.
    """
    try:
        found = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except UnicodeError as exc:
        raise socket.gaierror(socket.EAI_NONAME, "not a server name") from exc
    addresses: list[str] = []
    for *_rest, sockaddr in found:
        address = ipaddress.ip_address(str(sockaddr[0]).partition("%")[0])
        address = getattr(address, "ipv4_mapped", None) or address
        if not address.is_global:
            raise PrivateServer(f"{host} is not a public mail server.")
        if str(address) not in addresses:
            addresses.append(str(address))
    if not addresses:
        raise socket.gaierror(socket.EAI_NONAME, "the name has no address")
    return addresses


def connect(host: str, open_at: Callable[[str], _Session]) -> _Session:
    """`open_at` one of the addresses `host` was just checked to have.

    The next address is tried only when nothing answered at the last one. A
    server that answered wrongly (its certificate, its greeting) is the answer.
    """
    unreachable = OSError("no address to connect to")
    for address in require_public(host)[:_ADDRESSES_TRIED]:
        try:
            return open_at(address)
        except (ssl.SSLError, smtplib.SMTPException):
            raise
        except OSError as exc:
            unreachable = exc
    raise unreachable


def tls_for(host: str) -> ssl.SSLContext:
    """TLS that asks for, and checks, the certificate of `host`.

    The mail libraries check it against whatever they connected to, and that is
    an address here.
    """
    context = ssl.create_default_context()
    wrap = context.wrap_socket

    def wrap_as_host(sock: socket.socket, *args, **kwargs) -> ssl.SSLSocket:
        return wrap(sock, *args, **{**kwargs, "server_hostname": host})

    context.wrap_socket = wrap_as_host  # type: ignore[method-assign]
    return context
