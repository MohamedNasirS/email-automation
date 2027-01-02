"""The mailboxes CVs are sent to: set on the server, and connected on the Configuration page."""
from __future__ import annotations

import imaplib
import json
import smtplib
import socket
import ssl
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock

import mongomock
import pytest
from fastapi.testclient import TestClient

from app.api.routes import app, current_user  # first: the routers below import from it
from app import mailboxes, mailboxes_api
from app.config import settings
from app.email_client import factory, login_check, providers
from app.email_client.smtp_imap_client import FolderMissing, MailLoginRefused, PasswordLoginOff, SMTPIMAPClient

ON_SERVER = "cv@agency.test"
SECRET_WORD = "server-side-password"


def account(address: str = ON_SERVER, server: str = "imap.hostinger.com") -> dict:
    return {
        "provider": "smtp_imap", "imap_server": server, "imap_port": 993, "imap_use_ssl": True,
        "imap_username": address, "imap_password": SECRET_WORD, "imap_folder": "INBOX",
        "smtp_server": server.replace("imap", "smtp"), "smtp_port": 465, "smtp_use_ssl": True,
        "smtp_use_tls": False, "smtp_username": address, "smtp_password": SECRET_WORD,
    }


@pytest.fixture
def env(monkeypatch):
    db = mongomock.MongoClient(tz_aware=True)["crm"]
    checked: list[dict] = []
    told: list[tuple] = []
    answers: dict[str, Exception] = {}

    def check(config: dict) -> None:
        checked.append(config)
        problem = answers.get(config["imap_server"]) or answers.get("*")
        if problem:
            raise login_check.MailboxRefused(
                login_check.describe(problem, server=config["imap_server"], service=config.get("service", "")))

    monkeypatch.setattr(type(settings), "email_accounts", property(lambda _self: [account()]))
    monkeypatch.setattr(settings, "imap_username", "")
    monkeypatch.setattr(settings, "smtp_username", "")
    monkeypatch.setattr(mailboxes, "get_db", lambda: db)
    monkeypatch.setattr("app.db.ledger.get_ledger_collection", lambda: db["ingest_ledger"])
    monkeypatch.setattr(login_check, "check", check)
    monkeypatch.setattr(providers, "find", lambda address: providers.by_id("zoho"))
    monkeypatch.setattr("app.notifications.notify_mailbox_problem", lambda *args: told.append(args))
    monkeypatch.setattr(mailboxes_api, "_attempts", {})
    app.dependency_overrides[current_user] = lambda: {"id": "a1", "role": "admin", "name": "Admin"}
    yield {"api": TestClient(app), "db": db, "checked": checked, "told": told, "answers": answers}
    app.dependency_overrides.clear()
    factory.reset_email_clients()


def connect(env, address: str = "new@agency.test", **extra):
    return env["api"].post("/api/mailboxes", json={"address": address, "password": "typed-by-admin", **extra})


def listed(env) -> dict[str, dict]:
    return {row["address"]: row for row in env["api"].get("/api/mailboxes").json()["items"]}


def read(env_accounts: list[dict]) -> dict[str, str]:
    return {a["imap_username"]: a["imap_password"] for a in env_accounts}


# ---- what is read --------------------------------------------------------- #
def test_with_nothing_saved_the_servers_own_mailboxes_are_read_as_before(env):
    [config] = mailboxes.accounts()
    assert {k: config[k] for k in account()} == account()
    assert not config.get("checked_server")
    assert listed(env)[ON_SERVER]["set_on"] == "server"


def test_a_database_that_is_down_leaves_the_servers_own_mailboxes(env, monkeypatch):
    def down():
        raise RuntimeError("no database")

    monkeypatch.setattr(mailboxes, "get_db", down)
    assert mailboxes.accounts() == [account()]


def test_a_connected_mailbox_is_read_beside_the_servers(env):
    assert connect(env).status_code == 201
    assert read(mailboxes.accounts()) == {ON_SERVER: SECRET_WORD, "new@agency.test": "typed-by-admin"}


def test_a_password_changed_on_the_page_replaces_the_one_on_the_server(env):
    row = listed(env)[ON_SERVER]
    answer = env["api"].patch(f"/api/mailboxes/{row['id']}", json={"password": "the-new-one"})
    assert answer.status_code == 200, answer.text
    assert answer.json()["set_on"] == "crm"
    assert read(mailboxes.accounts()) == {ON_SERVER: "the-new-one"}


def test_a_removed_mailbox_is_not_read_though_the_server_still_names_it(env):
    row = listed(env)[ON_SERVER]
    assert env["api"].delete(f"/api/mailboxes/{row['id']}").status_code == 200
    assert mailboxes.accounts() == []
    assert listed(env)[ON_SERVER]["stopped"]

    assert env["api"].post(f"/api/mailboxes/{row['id']}/start").status_code == 200
    assert read(mailboxes.accounts()) == {ON_SERVER: SECRET_WORD}


def test_removing_a_mailbox_connected_here_forgets_its_password(env):
    row = connect(env).json()
    env["api"].delete(f"/api/mailboxes/{row['id']}")
    assert "new@agency.test" not in listed(env)
    assert "password_enc" not in env["db"]["mailboxes"].find_one({"_id": "new@agency.test"})
    assert env["api"].get("/api/mailboxes").status_code == 200
    assert env["api"].post(f"/api/mailboxes/{row['id']}/check").status_code == 404


def test_the_default_client_does_not_go_on_using_a_password_that_was_replaced(env, monkeypatch):
    monkeypatch.setattr(settings, "imap_username", ON_SERVER)
    assert mailboxes.default_account() is None
    row = listed(env)[ON_SERVER]
    env["api"].patch(f"/api/mailboxes/{row['id']}", json={"password": "the-new-one"})
    assert mailboxes.default_account()["imap_password"] == "the-new-one"


# ---- connecting ----------------------------------------------------------- #
def test_the_password_is_never_shown_nor_kept_readable(env):
    answer = connect(env)
    kept = json.dumps(list(env["db"]["mailboxes"].find({})), default=str)
    for text in (answer.text, env["api"].get("/api/mailboxes").text, kept):
        assert "typed-by-admin" not in text and SECRET_WORD not in text


def test_a_mailbox_that_cannot_be_opened_is_not_saved(env):
    env["answers"]["*"] = MailLoginRefused("AUTHENTICATIONFAILED")
    answer = connect(env)
    assert answer.status_code == 422
    assert answer.json()["detail"]["code"] == "login_refused"
    assert "new@agency.test" not in listed(env)


def test_connecting_the_same_mailbox_twice_is_refused(env):
    assert connect(env, ON_SERVER).status_code == 409


def test_an_unknown_provider_asks_for_the_servers(env, monkeypatch):
    monkeypatch.setattr(providers, "find", lambda address: None)
    monkeypatch.setattr(providers, "guess", lambda address: ())
    assert connect(env).json()["detail"]["code"] == mailboxes_api.SERVERS_NEEDED
    answer = connect(env, imap_server="mail.agency.test", smtp_port=587)
    assert answer.status_code == 201
    config = env["checked"][-1]
    assert (config["imap_server"], config["smtp_server"], config["smtp_port"], config["smtp_use_tls"]) == (
        "mail.agency.test", "mail.agency.test", 587, True)


def test_a_new_server_needs_the_password_again(env):
    row = connect(env).json()
    url = f"/api/mailboxes/{row['id']}"
    answer = env["api"].patch(url, json={"imap_server": "imap.elsewhere.test"})
    assert answer.status_code == 422 and answer.json()["detail"]["code"] == mailboxes_api.PASSWORD_NEEDED
    assert all(c["imap_server"] != "imap.elsewhere.test" for c in env["checked"])
    assert env["api"].patch(url, json={"imap_server": "imap.elsewhere.test", "password": "x1"}).status_code == 200


def test_new_mail_only_unless_the_waiting_mail_is_asked_for(env):
    connect(env, "today@agency.test")
    connect(env, "recent@agency.test", read_from="recent")
    from_day = {a["imap_username"]: a.get("read_from") for a in mailboxes.accounts()}
    assert isinstance(from_day["today@agency.test"], date)
    assert from_day["recent@agency.test"] is None


def test_staff_cannot_see_or_change_mailboxes(env):
    app.dependency_overrides[current_user] = lambda: {"id": "s1", "role": "staff"}
    assert env["api"].get("/api/mailboxes").status_code == 403
    assert connect(env).status_code == 403


def test_too_many_sign_ins_in_a_minute_are_refused(env):
    env["answers"]["*"] = MailLoginRefused("no")
    codes = [connect(env).status_code for _ in range(mailboxes_api.CHECKS_PER_MINUTE + 1)]
    assert codes[-1] == 429 and 429 not in codes[:-1]


def test_the_cvs_each_mailbox_brought_are_counted(env):
    at = datetime(2027, 1, 1, tzinfo=timezone.utc)
    env["db"]["ingest_ledger"].insert_many([
        {"_id": "1", "message_id": f"{ON_SERVER}:1", "status": "ingested", "created_at": at},
        {"_id": "2", "message_id": f"{ON_SERVER}:2", "status": "ignored", "created_at": at},
        {"_id": "3", "message_id": f"x{ON_SERVER}:3", "status": "ingested", "created_at": at},
    ])
    assert listed(env)[ON_SERVER]["cv_count"] == 1


# ---- message numbers ------------------------------------------------------ #
def test_a_mailbox_that_moves_to_another_server_starts_a_new_run_of_ids(env):
    row = listed(env)[ON_SERVER]
    env["api"].patch(f"/api/mailboxes/{row['id']}", json={"password": "same-server"})
    assert mailboxes.accounts()[0]["uid_epoch"] == ""
    env["api"].patch(f"/api/mailboxes/{row['id']}", json={"password": "p", "imap_server": "imap.zoho.com"})
    config = mailboxes.accounts()[0]
    assert config["uid_epoch"]

    client = SMTPIMAPClient(config)
    new = client._qualified("12")
    assert new != f"{ON_SERVER}:12" and client._uid(new) == "12"
    assert client._uid_hint(new) == "12"
    assert client._uid_hint(f"{ON_SERVER}:12") == ""


def test_ids_stay_as_they_were_for_a_mailbox_that_never_moved():
    client = SMTPIMAPClient(account())
    assert client._qualified("12") == f"{ON_SERVER}:12"
    assert client._uid(f"{ON_SERVER}:12") == "12"


# ---- how it is doing ------------------------------------------------------ #
def state(env) -> dict:
    return env["db"]["mailboxes"].find_one({"_id": ON_SERVER}) or {}


def wait_over(env) -> None:
    env["db"]["mailboxes"].update_one(
        {"_id": ON_SERVER}, {"$set": {"next_check_at": datetime.now(timezone.utc) - timedelta(minutes=1)}})


def test_a_refused_password_is_reported_once_and_asked_about_less_often(env, monkeypatch):
    client = SMTPIMAPClient(mailboxes.accounts()[0])
    tries = []

    def refuse(_limit):
        tries.append(1)
        raise MailLoginRefused("AUTHENTICATIONFAILED")

    monkeypatch.setattr(client, "_search", refuse)
    assert client.search_message_ids() == []
    assert client.search_message_ids() == [] and len(tries) == 1  # still waiting
    assert env["told"] == []
    for _ in range(3):
        wait_over(env)
        client.search_message_ids()
    assert len(tries) == 4 and len(env["told"]) == 1
    assert env["told"][0][0] == ON_SERVER
    assert listed(env)[ON_SERVER]["problem"]["code"] == "login_refused"

    wait_over(env)
    monkeypatch.setattr(client, "_search", lambda _limit: ["m1"])
    assert client.search_message_ids() == ["m1"]
    assert listed(env)[ON_SERVER]["problem"] is None
    assert state(env)["alerted"] is False


def test_a_short_outage_is_not_reported(env):
    monitor = mailboxes.Monitor(ON_SERVER, "imap.hostinger.com")
    for _ in range(4):
        monitor.report(TimeoutError())
    assert env["told"] == []
    monitor.report(TimeoutError())
    assert len(env["told"]) == 1


def test_a_restart_asks_again_at_once(env):
    monitor = mailboxes.Monitor(ON_SERVER, "imap.hostinger.com")
    monitor.report(MailLoginRefused("no"))
    assert not monitor.due()
    mailboxes.ask_all_again()
    assert monitor.due()


def test_a_mailbox_whose_saved_password_does_not_open_does_not_stop_the_others(env, monkeypatch):
    connect(env)
    monkeypatch.setattr(settings, "whatsapp_token_key", "another-key")
    assert read(mailboxes.accounts()) == {ON_SERVER: SECRET_WORD}
    assert listed(env)["new@agency.test"]["problem"]["code"] == "password_lost"


def test_a_replaced_client_is_logged_out(env, monkeypatch):
    closed = []
    monkeypatch.setattr(SMTPIMAPClient, "close", lambda self: closed.append(self.imap_password))
    [before] = factory.get_all_email_clients()
    assert factory.get_all_email_clients() == [before] and closed == []
    row = listed(env)[ON_SERVER]
    env["api"].patch(f"/api/mailboxes/{row['id']}", json={"password": "the-new-one"})
    [after] = factory.get_all_email_clients()
    assert after is not before and closed == [SECRET_WORD]


# ---- the client ----------------------------------------------------------- #
def test_a_refused_sign_in_is_told_apart_from_a_dropped_connection(monkeypatch):
    server = MagicMock(capabilities=("IMAP4REV1",))
    monkeypatch.setattr(imaplib, "IMAP4_SSL", lambda *a, **k: server)
    client = SMTPIMAPClient(account())
    server.login.side_effect = imaplib.IMAP4.error("bad password")
    with pytest.raises(MailLoginRefused):
        client._connect_imap()
    server.login.side_effect = imaplib.IMAP4.abort("gone")
    with pytest.raises(imaplib.IMAP4.abort):
        client._connect_imap()
    server.login.side_effect = None
    server.capabilities = ("IMAP4REV1", "LOGINDISABLED")
    with pytest.raises(PasswordLoginOff):
        client._connect_imap()


def test_a_server_typed_on_the_page_must_be_public_and_prove_its_name(monkeypatch):
    client = SMTPIMAPClient({**account(server="imap.inside.test"), "checked_server": True})
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 993))])
    with pytest.raises(providers.PrivateServer):
        client._connect_imap()

    seen = {}
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 993))])

    def open_ssl(host, port, ssl_context=None, timeout=None):
        seen.update(host=host, context=ssl_context)
        return MagicMock(capabilities=())

    monkeypatch.setattr(imaplib, "IMAP4_SSL", open_ssl)
    client._connect_imap()
    assert seen["host"] == "93.184.216.34"
    assert seen["context"].verify_mode == ssl.CERT_REQUIRED


@pytest.mark.parametrize("error, service, code", [
    (MailLoginRefused("Invalid credentials"), "google", "app_password_needed"),
    (MailLoginRefused("IMAP is disabled for this account"), "zoho", "imap_off"),
    (MailLoginRefused("Too many login attempts, try again"), "", "busy"),
    (PasswordLoginOff("x"), "microsoft", "password_login_off"),
    (smtplib.SMTPAuthenticationError(535, b"no"), "", "cannot_send"),
    (FolderMissing("INBOX"), "", "folder_missing"),
    (socket.gaierror(), "", "server_not_found"),
    (ssl.SSLCertVerificationError(), "", "bad_certificate"),
    (TimeoutError(), "", "unreachable"),
])
def test_each_failure_says_what_to_do(error, service, code):
    problem = login_check.describe(error, server="imap.agency.test", service=service)
    assert problem.code == code and problem.message
