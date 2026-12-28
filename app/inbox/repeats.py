"""Take out WhatsApp messages that were filed more than once.

Until the index in `store.ensure_inbox_indexes` could be built, a message Meta
delivered twice was filed twice. The index cannot be built while such copies
exist, so this removes them and then builds it.

    python -m app.inbox.repeats            says what it would do, changes nothing
    python -m app.inbox.repeats --apply    does it
    python -m app.inbox.repeats --undo     puts every removed copy back

One message is kept of each set and is never altered. The others are copied to
`wa_messages_repeats` first and stay there until the chat itself is purged,
which takes their files too. This deletes no file.
A set whose copies do not say the same thing is left for a person to look at.
"""
from __future__ import annotations

import sys
from collections import Counter

from app.inbox import events, store


def _worth(row: dict) -> tuple:
    """Highest first: which copy is the message as it now stands."""
    return (
        bool(row.get("revoked")),  # The person deleted it. No copy may go on showing it.
        bool(row.get("edited")),
        row.get("type") != "unsupported",
        int(row.get("status_rank") or 0),
        (row.get("media") or {}).get("state") == "stored",
        bool(row.get("reaction")),
    )


def _alike(rows: list[dict]) -> bool:
    if len({(row["chat_id"], row["direction"]) for row in rows}) > 1:
        return False
    # A deleted, edited or unsupported copy is expected to read differently.
    plain = [
        row for row in rows
        if not row.get("revoked") and not row.get("edited") and row.get("type") != "unsupported"
    ]
    said = {
        (row.get("type"), row.get("text") or "", (row.get("media") or {}).get("sha256") or "",
         str(row.get("location") or ""))
        for row in plain
    }
    return len(said) <= 1


def find() -> tuple[list[tuple[dict, list[dict]]], list[list[dict]]]:
    """Every (kept, extra copies), and the sets that need a person."""
    sets = store.messages().aggregate(
        [
            {"$match": {"wamid": {"$exists": True}}},
            {"$group": {"_id": {"wamid": "$wamid", "line": "$phone_number_id"},
                        "ids": {"$push": "$_id"}, "count": {"$sum": 1}}},
            {"$match": {"count": {"$gt": 1}}},
        ],
        allowDiskUse=True,
    )
    clear, unclear = [], []
    for group in sets:
        rows = sorted(
            store.messages().find({"_id": {"$in": group["ids"]}}), key=lambda row: (row["created_at"], row["_id"])
        )
        if len(rows) < 2:
            continue
        if not _alike(rows):
            unclear.append(rows)
            continue
        # `max` returns the first of equals, which is the one filed first.
        kept = max(rows, key=_worth)
        clear.append((kept, [row for row in rows if row["_id"] != kept["_id"]]))
    return clear, unclear


def remove(clear: list[tuple[dict, list[dict]]]) -> int:
    removed = 0
    current = store.now()
    for kept, extras in clear:
        for row in extras:
            store.repeats().replace_one(
                {"_id": row["_id"]},
                {"_id": row["_id"], "kept_id": kept["_id"], "message": row, "removed_at": current},
                upsert=True,
            )
        ids = [row["_id"] for row in extras]
        if store.repeats().count_documents({"_id": {"$in": ids}}) != len(ids):
            raise RuntimeError("The copies could not be backed up, so nothing more was removed")
        removed += store.messages().delete_many({"_id": {"$in": ids}}).deleted_count
        events.refresh_last(kept["chat_id"])
    return removed


def undo() -> int:
    """Put the copies back. The index has to go first, or it refuses them."""
    if store.ONE_PER_LINE in store.messages().index_information():
        store.messages().drop_index(store.ONE_PER_LINE)
    back = 0
    for row in list(store.repeats().find({})):
        store.messages().replace_one({"_id": row["_id"]}, row["message"], upsert=True)
        store.repeats().delete_one({"_id": row["_id"]})
        events.refresh_last(row["message"]["chat_id"])
        back += 1
    return back


def protected() -> bool:
    return store.ONE_PER_LINE in store.messages().index_information()


def main(arguments: list[str]) -> int:
    if arguments not in ([], ["--apply"], ["--undo"]):
        print(__doc__)
        return 2
    if arguments == ["--undo"]:
        print(f"put back {undo()} copies; repeats are possible again until this is run with --apply")
        return 0

    clear, unclear = find()
    extras = [row for _, rows in clear for row in rows]
    print(f"messages {store.messages().estimated_document_count()}")
    print(f"filed more than once {len(clear)}, extra copies {len(extras)}, need a person {len(unclear)}")
    print("extra copies by type", dict(Counter(row.get("type") for row in extras)))
    print("kept message was deleted by its sender", sum(bool(kept.get("revoked")) for kept, _ in clear))
    print("kept message replaces an unsupported one",
          sum(kept.get("type") != "unsupported" and any(row.get("type") == "unsupported" for row in rows)
              for kept, rows in clear))
    for rows in unclear:
        print("  look at", [row["_id"] for row in rows])
    if not arguments:
        print("nothing was changed")
        return 0

    print(f"removed {remove(clear)}")
    # Another copy can land between the removal and the index, so once more if so.
    for _ in range(3):
        store.ensure_inbox_indexes()
        if protected():
            break
        remove(find()[0])
    print("protected from now on" if protected() else "NOT protected: the index could not be built")
    return 0 if protected() else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
