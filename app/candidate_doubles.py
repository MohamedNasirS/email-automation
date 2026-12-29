"""Join the records of people who were filed more than once.

Until the intake learned to recognise them, somebody writing from a second
number got a second record, and the bot's own copy of a conversation stayed
beside the record the CRM made from it. This finds both and leaves one.

    python -m app.candidate_doubles            says what it would do, changes nothing
    python -m app.candidate_doubles --apply    does it
    python -m app.candidate_doubles --undo     puts every removed record back

The record with the profile and the CV stays. The latest decision stays with it,
together with the desk that made it; earlier ones go into its history. Every
removed record is copied to `candidate_doubles` first and is never deleted from
there by this tool. A pair that does not clearly agree is left for a person.

It also gives back the CV of anybody whose copy was refused because somebody
else had sent the same file.
"""
from __future__ import annotations

import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Optional

from pymongo.errors import DuplicateKeyError

from app.config import settings
from app.core.models import utcnow
from app.db.dedup import normalize_phone
from app.db.mongo import get_candidates_collection
from app.website.people import birth_dates_differ, full_date, same_name

ARCHIVE = "candidate_doubles"

#: What a decision is made of. Moved together or not at all.
_DECISION = ("evaluation_status", "evaluation_score", "evaluation_notes", "evaluated_at",
             "evaluated_by", "callback_at")
_DESK = ("assigned_staff_id", "assigned_staff_name", "assigned_at", "manually_assigned")
_ANCIENT = datetime.min.replace(tzinfo=timezone.utc)


def _when(value: Any) -> datetime:
    if not isinstance(value, datetime):
        return _ANCIENT
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _name(doc: dict) -> str:
    return (doc.get("profile") or {}).get("full_name") or doc.get("fullName") or ""


def _born(doc: dict):
    return full_date((doc.get("profile") or {}).get("date_of_birth") or doc.get("dateOfBirth"))


def _digits(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _numbers(doc: dict) -> set[str]:
    profile = doc.get("profile") or {}
    found = [doc.get("phone_key"), profile.get("phone"), profile.get("phone_e164"), doc.get("waId")]
    for contact in doc.get("contacts") or []:
        found += [contact.get("key"), contact.get("normalized"), contact.get("number"), contact.get("value")]
    return {key for key in (normalize_phone(str(value)) for value in found if value) if key}


def _files(doc: dict) -> set[str]:
    info = (doc.get("profile") or {}).get("additional_info") or {}
    return {f for f in ((doc.get("resume") or {}).get("sha256"), info.get("cv_sha256")) if f}


def _passport(doc: dict) -> Optional[str]:
    return doc.get("passport_key") or doc.get("passportNumberNormalized")


def _agree(a: dict, b: dict) -> bool:
    """The same person, as far as what both records say goes."""
    if not same_name(_name(a), _name(b)) or birth_dates_differ(_born(a), _born(b)):
        return False
    if _passport(a) and _passport(b) and _passport(a) != _passport(b):
        return False
    return len(_name(a).split()) > 1 or bool(_born(a) and _born(b))


def _better(a: dict, b: dict) -> tuple[dict, dict]:
    """(the one that stays, the one that goes)."""
    def worth(doc: dict) -> tuple:
        return (bool(doc.get("profile")), bool(doc.get("resume")), -_when(doc.get("created_at")).timestamp()
                if doc.get("created_at") else float("-inf"))
    return (a, b) if worth(a) >= worth(b) else (b, a)


def find(coll) -> tuple[list[tuple[Any, Any, str]], int]:
    """Every (kept id, extra id, why), and how many pairs need a person."""
    fields = {f: 1 for f in ("phone_key", "contacts", "waId", "fullName", "dateOfBirth", "applicationId",
                             "passport_key", "passportNumberNormalized", "created_at", "resume.sha256",
                             "registration.application_id", "profile.full_name", "profile.date_of_birth",
                             "profile.phone", "profile.phone_e164", "profile.additional_info.cv_sha256")}
    docs = list(coll.find({}, fields))
    records = [d for d in docs if "profile" in d]
    pairs, unclear, gone = [], 0, set()

    by_application = {a: d for d in records if (a := (d.get("registration") or {}).get("application_id"))}
    by_phone = defaultdict(list)
    for doc in records:
        by_phone[_digits((doc.get("profile") or {}).get("phone_e164"))].append(doc)
    for copy in (d for d in docs if "profile" not in d):
        same = by_application.get(copy.get("applicationId"))
        why = "the bot's copy of the same registration"
        if same is None:
            same = next(iter(by_phone.get(_digits(copy.get("waId"))) or []), None) if copy.get("waId") else None
            why = "the bot's copy, same WhatsApp number"
        if same is None:
            continue
        if not _agree(same, copy) and not (why.endswith("registration") and same_name(_name(same), _name(copy))):
            unclear += 1
            continue
        pairs.append((same["_id"], copy["_id"], why))
        gone.add(copy["_id"])

    shared = defaultdict(list)
    for doc in records:
        for mark in _numbers(doc) | _files(doc):
            shared[mark].append(doc)
    seen = set()
    for group in shared.values():
        for i, a in enumerate(group):
            for b in group[i + 1:]:
                ids = frozenset((str(a["_id"]), str(b["_id"])))
                if len(ids) < 2 or ids in seen or not same_name(_name(a), _name(b)):
                    continue
                seen.add(ids)
                if not _agree(a, b):
                    unclear += 1
                    continue
                if a["_id"] in gone or b["_id"] in gone:
                    continue  # Joined already; the next run looks again.
                kept, extra = _better(a, b)
                pairs.append((kept["_id"], extra["_id"], "same name and the same number or CV"))
                gone.add(extra["_id"])
    # A copy may point at a record that itself goes. Follow it to the one that stays.
    goes_to = {extra: kept for kept, extra, _ in pairs}
    def last(target):
        while target in goes_to:
            target = goes_to[target]
        return target
    return [(last(kept), extra, why) for kept, extra, why in pairs], unclear


def changes_for(kept: dict, extra: dict) -> dict:
    """The fields the kept record takes from the one that goes."""
    change: dict = {}
    if _when(extra.get("evaluated_at")) > _when(kept.get("evaluated_at")):
        change.update({f: extra.get(f) for f in _DECISION})
        if extra.get("assigned_staff_id"):
            change.update({f: extra.get(f) for f in _DESK})
    elif not kept.get("assigned_staff_id") and extra.get("assigned_staff_id"):
        change.update({f: extra.get(f) for f in _DESK})
    if not kept.get("viewed_at") and extra.get("viewed_at"):
        change["viewed_at"] = extra["viewed_at"]

    history = [{**e, "from_candidate_code": extra.get("candidate_code")}
               for e in extra.get("evaluation_history") or []]
    if history:
        change["evaluation_history"] = sorted(
            [*(kept.get("evaluation_history") or []), *history], key=lambda e: _when(e.get("at"))
        )
    known = _numbers({"contacts": kept.get("contacts"), "phone_key": kept.get("phone_key")})
    added = []
    for number in ((extra.get("profile") or {}).get("phone_e164"), extra.get("waId") and f"+{_digits(extra['waId'])}"):
        key = normalize_phone(number)
        if key and key not in known:
            known.add(key)
            added.append({"value": number, "e164": number, "key": key, "sources": ["whatsapp"]})
    if added:
        change["contacts"] = [*(kept.get("contacts") or []), *added]

    keys = [k for k in (extra.get("idempotency_key"), *(extra.get("idempotency_aliases") or []))
            if k and k != kept.get("idempotency_key")]
    if keys:
        change["idempotency_aliases"] = list(dict.fromkeys([*(kept.get("idempotency_aliases") or []), *keys]))
    if not kept.get("resume") and extra.get("resume") and "profile" in extra:
        change["resume"] = extra["resume"]
        if extra.get("resume_hash"):
            change["resume_hash"] = extra["resume_hash"]
    if not kept.get("passport_key") and extra.get("passport_key"):
        change["passport_key"] = extra["passport_key"]
        change["passport_key_source"] = extra.get("passport_key_source")
    return change


def _linked() -> tuple[str, ...]:
    return (settings.mongo_aadhaar_collection, settings.mongo_passport_collection,
            settings.mongo_document_collection, "notifications", "sla_alerts", "ingest_ledger",
            "ingestion_state", "wa_chats", "candidate_match_reviews")


def _set(coll, _id, change: dict) -> None:
    put = {k: v for k, v in change.items() if v is not None}
    drop = {k: "" for k, v in change.items() if v is None}
    update = {op: value for op, value in (("$set", put), ("$unset", drop)) if value}
    if update:
        coll.update_one({"_id": _id}, update)


def join(coll, kept_id, extra_id, why: str) -> bool:
    db = coll.database
    kept, extra = coll.find_one({"_id": kept_id}), coll.find_one({"_id": extra_id})
    if not kept or not extra:
        return False
    change = changes_for(kept, extra)
    archive = db[ARCHIVE]
    archive.replace_one({"_id": extra_id}, {
        "_id": extra_id, "kept_id": kept_id, "why": why, "record": extra, "changed": change,
        "before": {field: kept.get(field) for field in change}, "moved": {}, "removed_at": utcnow(),
    }, upsert=True)
    # Unique keys can be held by one record at a time, so the extra goes first.
    # It is safe in the archive, and `--undo` puts it back.
    if (archive.find_one({"_id": extra_id}) or {}).get("record", {}).get("_id") != extra_id:
        raise RuntimeError("the copy was not saved; nothing was removed")
    coll.delete_one({"_id": extra_id})
    try:
        _set(coll, kept_id, {**change, "updated_at": utcnow()})
    except DuplicateKeyError:
        coll.insert_one(extra)
        archive.delete_one({"_id": extra_id})
        return False
    for name in _linked():
        moved = []
        for row in db[name].find({"candidate_id": str(extra_id)}, {"_id": 1}):
            try:
                db[name].update_one({"_id": row["_id"]}, {"$set": {"candidate_id": str(kept_id)}})
                moved.append(row["_id"])
            except DuplicateKeyError:
                pass  # The kept record has its own.
        if moved:
            archive.update_one({"_id": extra_id}, {"$set": {f"moved.{name}": moved}})
    return True


def undo(coll) -> int:
    db, count = coll.database, 0
    for row in list(db[ARCHIVE].find().sort("removed_at", -1)):
        kept = coll.find_one({"_id": row["kept_id"]}) or {}
        # Only what is still as this tool left it. Later work on the record stays.
        back = {f: old for f, old in row["before"].items() if kept.get(f) == row["changed"].get(f)}
        if kept:
            _set(coll, row["kept_id"], back)
        coll.replace_one({"_id": row["_id"]}, row["record"], upsert=True)
        for name, ids in (row.get("moved") or {}).items():
            db[name].update_many({"_id": {"$in": ids}}, {"$set": {"candidate_id": str(row["_id"])}})
        db[ARCHIVE].delete_one({"_id": row["_id"]})
        count += 1
    return count


def give_back_cvs(coll, apply: bool) -> Counter:
    """The CV of somebody whose own upload was refused as another person's."""
    from app.db.repository import CandidateRepository
    from app.core.models import StoredResume
    from app.services.resume_store import store_resume
    from app.storage.factory import get_storage_backend

    done: Counter = Counter()
    query = {"resume": {"$exists": False}, "profile.additional_info.cv_sha256": {"$type": "string"}}
    for doc in coll.find(query, {"profile.additional_info.cv_sha256": 1}):
        digest = doc["profile"]["additional_info"]["cv_sha256"]
        holder = coll.find_one({"resume.sha256": digest}, {"resume": 1})
        if not holder:
            done["not in the CRM"] += 1
            continue
        if not apply:
            done["can be given back"] += 1
            continue
        held = StoredResume.model_validate(holder["resume"])
        try:
            stored = store_resume(
                candidate_id=str(doc["_id"]), data=get_storage_backend(held.storage_backend).load(held.storage_key),
                filename=held.original_filename, mime_type=held.mime_type,
            )
            CandidateRepository(coll).attach_shared_resume(str(doc["_id"]), stored)
            done["given back"] += 1
        except Exception as exc:  # noqa: BLE001 - one file must not stop the rest
            done[f"failed: {type(exc).__name__}"] += 1
    return done


def main(argv: list[str]) -> None:
    coll = get_candidates_collection()
    if "--undo" in argv:
        print(f"Put back: {undo(coll)}")
        return
    apply = "--apply" in argv
    pairs, unclear = find(coll)
    print("Doubles:", dict(Counter(why for *_, why in pairs)), "| left for a person:", unclear)
    decided, codes = Counter(), []
    for kept_id, extra_id, _ in pairs:
        kept, extra = (coll.find_one({"_id": i}, {**{f: 1 for f in (*_DECISION, *_DESK)}, "candidate_code": 1})
                       for i in (kept_id, extra_id))
        a, b = kept.get("evaluation_status") or "pending", extra.get("evaluation_status") or "pending"
        later = _when(extra.get("evaluated_at")) > _when(kept.get("evaluated_at"))
        decided["same decision" if a == b else "takes the later decision" if later else "keeps its own, later decision"] += 1
        decided["moves to another desk"] += bool(
            later and extra.get("assigned_staff_id") and extra["assigned_staff_id"] != kept.get("assigned_staff_id"))
        codes.append(f"{extra.get('candidate_code')} into {kept.get('candidate_code')}")
    print("Decisions:", dict(decided))
    if "--list" in argv:
        print("\n".join(codes))
    if apply:
        print("Joined:", sum(join(coll, *pair) for pair in pairs), "of", len(pairs))
    print("CVs:", dict(give_back_cvs(coll, apply)))


if __name__ == "__main__":
    main(sys.argv[1:])
