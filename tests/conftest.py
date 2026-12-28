"""Keep the test suite off the real database.

`MONGO_URI` in .env points at the production Atlas cluster, and a test that
forgets to patch a collaborator will happily write to it — that is how a
`candidate-alice` tombstone ended up in the live `ingest_ledger`. Every code
path to Mongo goes through `app.db.mongo.get_client`, so refusing there turns a
silent production write into a loud, local failure.

A test that genuinely needs a database should pass its own fake collection
(`IngestLedger(collection=...)`) or patch the repository, as the existing tests
do — never reach for the real one.
"""
from __future__ import annotations

import pytest


class RealDatabaseUsedInTests(RuntimeError):
    pass


@pytest.fixture(autouse=True)
def isolated_ingestion_checkpoints(monkeypatch):
    """Intake now requires durable checkpoints; fake that collaborator per test."""
    import mongomock
    from app.db import ingestion_checkpoints

    database = mongomock.MongoClient(tz_aware=True)["intake_checkpoints_test"]
    monkeypatch.setattr(ingestion_checkpoints, "get_checkpoint_collection",
                        lambda: database[ingestion_checkpoints.CHECKPOINT_COLLECTION])
    monkeypatch.setattr(ingestion_checkpoints, "get_extraction_collection",
                        lambda: database[ingestion_checkpoints.EXTRACTION_COLLECTION])


@pytest.fixture(autouse=True)
def isolated_email_suppressions(monkeypatch):
    """Intake asks this list about every sender; it starts empty in each test."""
    import mongomock
    from app.db import email_suppressions

    database = mongomock.MongoClient(tz_aware=True)["email_suppressions_test"]
    monkeypatch.setattr(email_suppressions, "collection",
                        lambda: database[email_suppressions.COLLECTION])


@pytest.fixture(autouse=True)
def no_real_database(monkeypatch, request):
    """Fail any test that opens a Mongo connection.

    Opt out with `@pytest.mark.real_database` if a test is ever meant to run
    against a live cluster — nothing does today.
    """
    if "real_database" in request.keywords:
        return

    from app.db import mongo

    # The client is cached per process; a connection opened by an earlier test
    # would otherwise stay usable for every test after it. Hold the real one:
    # by teardown, `mongo.get_client` is still the refusing stub.
    real_get_client = mongo.get_client
    real_get_client.cache_clear()

    def _refuse(*_args, **_kwargs):
        raise RealDatabaseUsedInTests(
            "This test reached the real MongoDB. Patch the repository, ledger, or "
            "collection it uses (see tests/conftest.py)."
        )

    monkeypatch.setattr(mongo, "get_client", _refuse)
    yield
    real_get_client.cache_clear()


@pytest.fixture(autouse=True)
def no_real_whatsapp_bot(monkeypatch):
    """Keep fixtures off real phones.

    With `WA_BOT_URL` and `WA_BOT_API_KEY` in the environment, every SLA and
    assignment test relayed its fixture to the live bot, which sent admins
    "Candidate c1 / Assigned Staff: Sam" alerts on WhatsApp. Blank both so the
    relay is disabled; tests of the relay itself configure a fake URL and patch
    `urlopen` inside the test.
    """
    from app.config import settings

    monkeypatch.setattr(settings, "wa_bot_url", "")
    monkeypatch.setattr(settings, "wa_bot_api_key", "")
