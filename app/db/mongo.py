"""MongoDB connection + index bootstrap.

Sync PyMongo client (the pipeline and Celery workers are synchronous). The
FastAPI layer reuses the same repository via a threadpool. A cached client is
shared per-process.
"""
from __future__ import annotations

import re
from functools import lru_cache

from pymongo import ASCENDING, DESCENDING, MongoClient
from pymongo.collection import Collection
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from app.config import settings
from app.logging_config import get_logger

log = get_logger(__name__)


def _redact_uri(uri: str) -> str:
    """Strip credentials before logging. The raw URI carries the DB password,
    and log files are far more widely readable than .env is."""
    return re.sub(r"://[^@/]+@", "://***:***@", uri)


def _setup_dns_resolver() -> None:
    try:
        import dns.resolver
        res = dns.resolver.Resolver(configure=True)
        res.nameservers.extend(["8.8.8.8", "1.1.1.1"])
        dns.resolver.default_resolver = res
    except Exception:
        pass



@lru_cache(maxsize=1)
def get_client() -> MongoClient:
    _setup_dns_resolver()
    log.info("Connecting to MongoDB at %s", _redact_uri(settings.mongo_uri))
    return MongoClient(
        settings.mongo_uri,
        tz_aware=True,
        maxPoolSize=50,
        minPoolSize=1,
        maxIdleTimeMS=120000,
        connectTimeoutMS=20000,
        socketTimeoutMS=30000,
        serverSelectionTimeoutMS=20000,
        retryWrites=True,
        retryReads=True,
    )


def get_db() -> Database:
    return get_client()[settings.mongo_db]


def get_candidates_collection() -> Collection:
    return get_db()[settings.mongo_candidates_collection]


def ensure_index(collection: Collection, keys, name: str, **options) -> bool:
    """Create one index, tolerating a cluster that already has an equivalent.

    An index that exists under a *different* name is not an error to recover
    from — it is the same index, put there by an earlier version of this
    function or by hand in Atlas, and the queries it serves are already fast.
    Mongo disagrees and raises `IndexOptionsConflict`, which used to abort the
    whole of `ensure_indexes` at the first mismatch: everything declared after
    it, including the unique index on user emails, then silently never ran.

    So each index stands or falls on its own, and a failure is reported rather
    than being allowed to take the rest of the list with it.
    """
    from pymongo.errors import OperationFailure

    try:
        collection.create_index(keys, name=name, **options)
        return True
    except OperationFailure as exc:
        # 85 IndexOptionsConflict / 86 IndexKeySpecsConflict — same keys,
        # different name or options.
        if exc.code in (85, 86):
            log.debug("Index %s.%s already present in another form: %s", collection.name, name, exc)
            return True
        log.warning("Could not create index %s.%s: %s", collection.name, name, exc)
        return False
    except Exception as exc:  # noqa: BLE001 — never block startup on an index
        log.warning("Could not create index %s.%s: %s", collection.name, name, exc)
        return False


def _claim_identity_key(collection: Collection, row: dict, field: str, key: str) -> None:
    """Give a record the key that says it is this person, if it lacks it.

    Asked last, once every later record has let the key go: with the unique
    index already built, claiming it first is refused. A record saved while this
    runs can still hold it, and one such refusal must not end the whole startup
    step, which used to leave every index declared after it unbuilt.
    """
    if row.get(field) == key:
        return
    try:
        collection.update_one({"_id": row["_id"]}, {"$set": {field: key}})
    except DuplicateKeyError:
        log.warning("Another candidate took the %s of %s first; left for the next start", field, row["_id"])


def _prepare_email_keys(collection: Collection) -> None:
    """Backfill email keys and flag legacy collisions before indexing.

    ``email_key`` is what "this is the same person" has always meant on the
    ingestion path — `find_by_email_or_phone` returns a duplicate on an email
    match alone — but nothing enforced it. The check was a read followed by an
    insert, and a read cannot win the race it exists for: one application
    delivered to two of the polled mailboxes is fetched as two messages, and
    `ingestion_max_workers` processes them at the same time. Both threads look
    for the address, both find nothing, and both insert. That is one candidate
    arriving twice with two ids, two allocations and two auto-replies.

    Backfilled from ``profile.email`` as well as the stored key, because records
    written before the key existed carry only the address, and a key that is
    absent cannot collide — which would let the very duplicates this is meant to
    stop keep their place.

    Unlike the passport routine, a colliding record is flagged but **not** given
    ``status: "duplicate"``. A passport number is a hard identity; an email
    address read off a degraded scan is not, and hiding a real candidate from
    the CRM on that evidence is the worse error of the two. The key is released
    so the index can build, the collision is recorded on both records for an
    operator to settle, and the row stays where its recruiter can see it. New
    duplicates never get this far — `CandidateRepository.insert` resolves them
    to the canonical record.

    Flagging is only for building the index. Once it exists the database refuses
    a second claim by itself, and a record that shares an address without
    claiming it is one the repository saved that way on purpose: an agent's
    address on many people's applications. Marking those would take real
    candidates out of matching, so then a key is only given where nobody has it.
    """
    from app.core.models import utcnow
    from app.db.dedup import normalize_email

    indexed = "email_key_unique" in collection.index_information()

    rows = list(
        collection.find(
            {}, {"_id": 1, "created_at": 1, "email_key": 1, "profile.email": 1, "duplicate_of": 1},
        ).sort([("created_at", ASCENDING), ("_id", ASCENDING)])
    )
    order = {str(row["_id"]): position for position, row in enumerate(rows)}

    groups: dict[str, list[dict]] = {}
    for row in rows:
        profile = row.get("profile") or {}
        key = normalize_email(row.get("email_key") or profile.get("email"))
        if key:
            groups.setdefault(key, []).append(row)

    now = utcnow()
    for key, candidates in groups.items():
        candidates.sort(key=lambda row: order[str(row["_id"])])
        canonical = candidates[0]
        canonical_id = str(canonical["_id"])
        if indexed:
            if not any(row.get("email_key") for row in candidates):
                _claim_identity_key(collection, canonical, "email_key", key)
            continue
        # Only what would actually change something. This runs at every startup
        # over every candidate, and an unconditional write per distinct address
        # is thousands of round trips on a settled collection to set each field
        # to the value it already holds.
        unsettled = [
            row for row in candidates[1:]
            if row.get("email_key") or row.get("duplicate_of") != canonical_id
        ]
        if not unsettled:
            _claim_identity_key(collection, canonical, "email_key", key)
            continue

        candidate_ids = [str(row["_id"]) for row in candidates]
        review = {
            "reason": "duplicate_email",
            "email_key": key,
            "candidate_ids": candidate_ids,
            "flagged_at": now,
        }
        collection.update_one(
            {"_id": canonical["_id"]}, {"$set": {"identity_review": review}}
        )
        for duplicate in unsettled:
            collection.update_one(
                {"_id": duplicate["_id"]},
                {
                    "$unset": {"email_key": ""},
                    "$set": {
                        "duplicate_of": canonical_id,
                        "identity_review": review,
                        "updated_at": now,
                    },
                },
            )
        _claim_identity_key(collection, canonical, "email_key", key)
        log.warning(
            "Email %s is attached to %d candidates (%s); kept %s as canonical and "
            "flagged the rest for review",
            key, len(candidates), ", ".join(candidate_ids), canonical_id,
        )


def _prepare_passport_keys(collection: Collection, passport_collection: Collection) -> None:
    """Backfill passport keys and quarantine legacy collisions before indexing.

    Older records kept the number only in ``profile`` or in the passport
    collection. If historical records already collide, the oldest remains the
    canonical owner. Later records keep all their data but are marked as
    duplicates and no longer claim the unique key.
    """
    from app.core.models import utcnow
    from app.db.dedup import normalize_passport

    rows = list(
        collection.find(
            {},
            {"_id": 1, "created_at": 1, "passport_key": 1, "profile.passport_number": 1, "duplicate_of": 1},
        ).sort([("created_at", ASCENDING), ("_id", ASCENDING)])
    )
    by_id = {str(row["_id"]): row for row in rows}
    order = {str(row["_id"]): position for position, row in enumerate(rows)}

    # Email bundles normally keep the number in the separate identity
    # collection. It is still the same person-level identity.
    try:
        identity_rows = passport_collection.find(
            {"candidate_id": {"$nin": [None, ""]}, "passport_number": {"$nin": [None, ""]}},
            {"candidate_id": 1, "passport_number": 1},
        )
        for identity in identity_rows:
            candidate_id = str(identity.get("candidate_id"))
            candidate = by_id.get(candidate_id)
            if candidate and not candidate.get("_identity_passport_number"):
                candidate["_identity_passport_number"] = identity.get("passport_number")
    except Exception as exc:  # noqa: BLE001 - candidate-side values still suffice
        log.warning("Could not include passport identity rows in key backfill: %s", exc)

    groups: dict[str, list[dict]] = {}
    for row in rows:
        profile = row.get("profile") or {}
        key = normalize_passport(
            row.get("passport_key")
            or profile.get("passport_number")
            or row.get("_identity_passport_number")
        )
        if key:
            groups.setdefault(key, []).append(row)

    now = utcnow()
    for key, candidates in groups.items():
        candidates.sort(key=lambda row: order[str(row["_id"])])
        canonical = candidates[0]
        canonical_id = str(canonical["_id"])
        # A record settled on an earlier start is left as it is: marking it again
        # would undo whatever a recruiter has decided about it since.
        unsettled = [
            row for row in candidates[1:]
            if row.get("passport_key") or row.get("duplicate_of") != canonical_id
        ]
        if not unsettled:
            _claim_identity_key(collection, canonical, "passport_key", key)
            continue

        candidate_ids = [str(row["_id"]) for row in candidates]
        review = {
            "reason": "duplicate_passport",
            "passport_key": key,
            "candidate_ids": candidate_ids,
            "flagged_at": now,
        }
        collection.update_one(
            {"_id": canonical["_id"]},
            {"$set": {"identity_review": review}},
        )
        for duplicate in unsettled:
            collection.update_one(
                {"_id": duplicate["_id"]},
                {
                    "$unset": {"passport_key": "", "passport_key_source": ""},
                    "$set": {
                        "status": "duplicate",
                        "duplicate_of": canonical_id,
                        "identity_review": review,
                        "updated_at": now,
                    },
                },
            )
        _claim_identity_key(collection, canonical, "passport_key", key)
        log.warning(
            "Passport ending %s was attached to %d candidates; kept %s as canonical",
            key[-2:],
            len(candidates),
            canonical_id,
        )



def _repair_recruitment_statuses(coll) -> None:
    """Move outcome values out of the fields that never defined them.

    Recording an interview outcome used to write "selected" or "offer_declined"
    into `evaluation_status`, which defines neither, and into
    `recruitment_status`, which defines the first but not the second. Those
    values reached the database, matched no status the console can draw, and
    left the profile showing a blank chip.

    Each affected record is repaired to the model the rest of the system now
    uses: the outcome moves to `last_outcome`, `evaluation_status` goes back to
    a verdict it actually defines, and a candidate whose outcome released them
    returns to the pool. Idempotent, so a restart mid-run costs nothing.

    Safe by construction: the queries only match the invalid values, so a record
    written since the fix is never touched.
    """
    from app.core.models import (
        EVALUATION_STATUSES,
        OUTCOME_TO_EVALUATION_STATUS,
        OUTCOMES_RETURNING_TO_POOL,
        RECRUITMENT_STATUSES,
    )

    stray_evaluations = [
        value for value in ("selected", "offer_declined", "offer_accepted", "offer_issued")
        if value not in EVALUATION_STATUSES
    ]
    for doc in coll.find(
        {"evaluation_status": {"$in": stray_evaluations}},
        {"_id": 1, "evaluation_status": 1, "recruitment_status": 1},
    ):
        outcome = doc["evaluation_status"]
        updates = {
            "last_outcome": outcome,
            # An outcome is not a verdict on the profile. Where the two share a
            # word the mapping keeps it; otherwise the review returns to the
            # state it was actually in before the outcome overwrote it.
            "evaluation_status": OUTCOME_TO_EVALUATION_STATUS.get(outcome, "interviewing"),
        }
        if outcome in OUTCOMES_RETURNING_TO_POOL:
            updates["recruitment_status"] = "available"
            updates["placement_locked"] = False
        coll.update_one({"_id": doc["_id"]}, {"$set": updates})

    # `offer_declined` and `offer_rejected` were written as recruitment statuses
    # by the old offer route. Neither is one; both mean "available again".
    coll.update_many(
        {"recruitment_status": {"$in": ["offer_declined", "offer_rejected"]}},
        {"$set": {
            "recruitment_status": "available",
            "last_outcome": "offer_declined",
            "placement_locked": False,
        }},
    )

    # Anything still outside the vocabulary is returned to the pool rather than
    # left as a value nothing can render.
    coll.update_many(
        {"recruitment_status": {"$nin": list(RECRUITMENT_STATUSES), "$exists": True}},
        {"$set": {"recruitment_status": "available"}},
    )


def ensure_indexes() -> None:
    """Create the indexes the pipeline relies on. Safe to call repeatedly."""
    db = get_db()
    coll = get_candidates_collection()
    # Add a public CRM id to records written before the field existed. The
    # generator is deterministic, so this is safe after interrupted startups
    # and produces the exact same value as a legacy detail read.
    from app.core.crm_ids import candidate_code

    for doc in coll.find(
        {"$or": [
            {"candidate_code": {"$exists": False}},
            {"candidate_code": None},
            {"candidate_code": ""},
        ]},
        {"_id": 1},
    ):
        coll.update_one(
            {"_id": doc["_id"]},
            {"$set": {"candidate_code": candidate_code(doc["_id"])}},
        )
    # Historical WhatsApp keys are `whatsapp/{phone_number_id}/{wa_user_id}`.
    # Backfill only the receiving bot id; the candidate's WhatsApp id remains private.
    for doc in coll.find(
        {
            "source": "whatsapp",
            "source_bot_id": {"$in": [None, ""]},
            "idempotency_key": {"$regex": "^whatsapp/[^/]+/"},
        },
        {"_id": 1, "idempotency_key": 1},
    ):
        parts = str(doc.get("idempotency_key", "")).split("/")
        if len(parts) > 1 and parts[1]:
            coll.update_one({"_id": doc["_id"]}, {"$set": {"source_bot_id": parts[1]}})
    _repair_recruitment_statuses(coll)
    ensure_index(
        coll,
        [("candidate_code", ASCENDING)],
        "candidate_code_unique",
        unique=True,
        sparse=True,
    )
    # Exact-duplicate detection: one candidate per resume file hash.
    ensure_index(coll, [("resume_hash", ASCENDING)], "resume_hash_unique", unique=True, sparse=True)
    # A CV a recruiter replaced is still recognised as this candidate's
    # (`find_by_resume_hash`), and that fallback runs for every genuinely new
    # file, so it must not scan the collection. Not unique: one file can be a
    # certificate on two candidates' records.
    ensure_index(coll, [("attachments.sha256", ASCENDING)], "attachment_sha_idx", sparse=True)
    # Person-level dedup lookups.
    _prepare_passport_keys(coll, db[settings.mongo_passport_collection])
    ensure_index(
        coll,
        [("passport_key", ASCENDING)],
        "passport_key_unique",
        unique=True,
        sparse=True,
    )
    # One candidate per email address, enforced rather than hoped for.
    #
    # Sparse, and safe to be: `CandidateRecord.to_mongo` dumps with
    # `exclude_none=True` and `normalize_email` returns None (never "") for a
    # blank, so a candidate with no address carries no `email_key` field at all
    # and is not indexed. A sparse index skips a *missing* field, not a null
    # one, which is the trap this would otherwise fall into — every email-less
    # candidate colliding on `null` and only the first being allowed to exist.
    #
    # Phone deliberately stays non-unique. One number legitimately reaches more
    # than one candidate — an agent's mobile on a family's applications — and
    # `find_by_email_or_phone` already documents that. Making it unique would
    # merge people who are not the same person.
    _prepare_email_keys(coll)
    ensure_index(
        coll, [("email_key", ASCENDING)], "email_key_unique", unique=True, sparse=True
    )
    ensure_index(coll, [("phone_key", ASCENDING)], "phone_key_idx", sparse=True)
    # "Has this website application been filed already?", asked on every one.
    ensure_index(
        coll,
        [("website_applications.application_id", ASCENDING)],
        "website_application_idx",
        sparse=True,
    )
    # "Did somebody type this address or number on the website before?"
    ensure_index(
        coll, [("website_applications.email_key", ASCENDING)], "website_email_idx", sparse=True
    )
    ensure_index(
        coll, [("website_applications.phone_key", ASCENDING)], "website_phone_idx", sparse=True
    )
    # Idempotency: don't reprocess the same Gmail message.
    ensure_index(coll, [("source_email.message_id", ASCENDING)], "source_msg_idx")
    # Idempotency for API submissions, and the only thing that actually makes
    # them idempotent.
    #
    # The intake service looks the key up before inserting, but a lookup cannot
    # win the race it exists for: two retries of the same WhatsApp submission
    # arriving together both read an empty collection and both insert. The
    # unique index is what turns the second insert into a DuplicateKeyError,
    # which `CandidateRepository.insert` catches and resolves by returning the
    # candidate the winner created. Without this index that path is unreachable
    # and concurrent retries quietly create two people.
    #
    # Sparse because email candidates carry no key: they are deduplicated by
    # message id and résumé hash, and a unique index over a field they all lack
    # would let exactly one of them exist.
    ensure_index(
        coll,
        [("idempotency_key", ASCENDING)],
        "idempotency_key_unique",
        unique=True,
        sparse=True,
    )
    # Candidate creation uses short-lived identity leases. Rows are normally
    # removed immediately; TTL cleans up leases left by a crashed worker.
    ensure_index(
        db["candidate_creation_locks"],
        [("expires_at", ASCENDING)],
        "candidate_creation_lock_ttl",
        expireAfterSeconds=0,
    )
    # Common future query paths (search/filter extension).
    ensure_index(coll, [("profile.skills", ASCENDING)], "skills_idx")
    ensure_index(coll, [("created_at", ASCENDING)], "created_at_idx")
    # Every staff-side read is scoped to one owner and sorted newest-first, and
    # the workload aggregation groups on the same key.
    ensure_index(
        coll,
        [("assigned_staff_id", ASCENDING), ("created_at", DESCENDING)],
        "assigned_staff_created_idx",
    )
    # The phone app copies a recruiter's whole list, a page at a time in `_id`
    # order (`GET /api/mobile/candidates?after=`); this serves each page
    # without sorting.
    ensure_index(
        coll,
        [("assigned_staff_id", ASCENDING), ("_id", ASCENDING)],
        "assigned_staff_id_walk_idx",
    )
    # The SLA sweep: assigned, past its deadline, still unopened or unjudged.
    ensure_index(coll, [("assigned_at", ASCENDING)], "assigned_at_idx", sparse=True)

    # Sourcing Clients & Job Orders Collections
    ensure_index(db["sourcing_clients"], [("id", ASCENDING)], "sourcing_client_id_idx", sparse=True)
    ensure_index(db["job_orders"], [("id", ASCENDING)], "job_order_id_idx", sparse=True)

    # Durable "already ingested / user deleted" ledger, the accounts, and the
    # notification feed — the last of which carries the TTL that stops the
    # collection growing without bound, so it is not optional.
    from app.assignment.turns import ensure_turn_indexes
    from app.db.b2b_enquiries import ensure_b2b_indexes
    from app.db.bot_suppression_numbers import ensure_bot_suppression_indexes
    from app.db.email_suppressions import ensure_email_suppression_indexes
    from app.db.general_queries import ensure_general_query_indexes
    from app.db.identity_records import ensure_identity_indexes
    from app.db.ingestion_state import ensure_ingestion_state_indexes
    from app.db.ingestion_checkpoints import ensure_ingestion_checkpoint_indexes
    from app.db.ledger import ensure_ledger_indexes
    from app.db.notifications import ensure_notification_indexes
    from app.db.repository import ensure_candidate_deletion_indexes
    from app.db.taxonomy import ensure_taxonomy_indexes, seed_taxonomy
    from app.db.users import ensure_user_deletion_indexes, ensure_user_indexes
    from app.attendance.repository import ensure_attendance_indexes
    from app.payroll import ensure_payroll_indexes
    from app.reimbursements import ensure_reimbursement_indexes
    from app.mobile_calls import ensure_mobile_call_indexes
    from app.inbox.store import ensure_inbox_indexes

    ensure_ledger_indexes()
    ensure_user_indexes()
    ensure_user_deletion_indexes()
    ensure_attendance_indexes()
    ensure_payroll_indexes()
    ensure_reimbursement_indexes()
    ensure_mobile_call_indexes()
    # The WhatsApp inbox. The unique index on a message's WhatsApp id is the
    # one that matters: it is what makes a webhook Meta sent twice harmless.
    ensure_inbox_indexes()
    ensure_notification_indexes()
    ensure_candidate_deletion_indexes()
    # Manpower requirements the bot collects from agents. The unique index on
    # `idempotency_key` is the one that matters: without it a retried
    # submission becomes a second vacancy and the agency fills one job twice.
    ensure_b2b_indexes()
    # Website queries, and whose turn it is to get the next one.
    ensure_general_query_indexes()
    ensure_turn_indexes()
    ensure_bot_suppression_indexes()
    ensure_email_suppression_indexes()
    # The jobs and countries an admin edits, and the CV rules hanging off them.
    # Seeded here rather than by a migration script so a fresh database answers
    # the same questions a long-running one does — and seeding is additive, so
    # a rule someone changed is never reset by a restart.
    ensure_taxonomy_indexes()
    seed_taxonomy()
    # The multipass state machine and the two identity collections it feeds.
    # The compound unique index is what stops a redelivered email queueing a
    # second Aadhaar job for a card that has already been read.
    ensure_ingestion_state_indexes()
    ensure_ingestion_checkpoint_indexes()
    ensure_identity_indexes()
    # Candidate/job-order matching: one recruiter decision per order and candidate.
    from app.matching.store import ensure_indexes as ensure_matching_indexes

    ensure_matching_indexes()

    log.info(
        "MongoDB indexes ensured on '%s', 'sourcing_clients', 'job_orders', "
        "'b2b_enquiries', 'general_queries', 'ingest_ledger', 'users', 'notifications', "
        "'ingestion_state', '%s' and '%s'",
        coll.name,
        settings.mongo_aadhaar_collection,
        settings.mongo_passport_collection,
    )
