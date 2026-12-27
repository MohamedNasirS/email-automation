"""Keeping the browser's candidate list current without downloading it again."""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from unittest.mock import patch

import mongomock
import pytest
from fastapi.testclient import TestClient

from app.api import routes
from app.api.routes import app, current_user
from app.db.directory_feed import MAX_CHANGES, DirectoryFeed
from app.db.repository import CandidateRepository

ADMIN = {"id": "admin-1", "email": "a@x.com", "name": "Admin", "role": "admin",
         "pages": ["candidates", "job-orders"], "actions": []}


# ---- the feed itself ------------------------------------------------------ #
def _feed(rows: dict) -> DirectoryFeed:
    return DirectoryFeed(lambda: [{"id": key, "value": value} for key, value in rows.items()])


def test_only_what_changed_is_sent():
    rows = {"a": 1, "b": 2}
    feed = _feed(rows)
    start = feed.cursor()
    assert feed.changes(start).items == []

    rows["b"] = 3
    rows["c"] = 4
    del rows["a"]
    changes = feed.changes(start)
    assert {row["id"] for row in changes.items} == {"b", "c"}
    assert changes.removed == ["a"]
    assert changes.total == 2
    # Asked again from there, nothing is repeated.
    after = feed.changes(changes.cursor)
    assert (after.items, after.removed, after.cursor) == ([], [], changes.cursor)


def test_a_reader_left_behind_still_catches_up():
    rows = {"a": 1}
    feed = _feed(rows)
    old = feed.cursor()
    for value in (2, 3):
        rows["a"] = value
        feed.changes(feed.cursor())
    assert feed.changes(old).items == [{"id": "a", "value": 3}]


def test_a_row_that_left_and_came_back_is_not_reported_gone():
    rows = {"a": 1}
    feed = _feed(rows)
    old = feed.cursor()
    del rows["a"]
    feed.changes(old)
    rows["a"] = 1
    changes = feed.changes(old)
    assert [row["id"] for row in changes.items] == ["a"]
    assert changes.removed == []


@pytest.mark.parametrize("since", ["", "junk", "other.1", "{epoch}.99", "{epoch}.-1", "{epoch}.x"])
def test_an_unknown_position_starts_over(since):
    feed = _feed({"a": 1})
    epoch = feed.cursor().split(".")[0]
    assert feed.changes(since.format(epoch=epoch)) is None


def test_too_many_changes_starts_over():
    rows: dict = {}
    feed = _feed(rows)
    start = feed.cursor()
    rows.update({str(index): index for index in range(MAX_CHANGES + 1)})
    assert feed.changes(start) is None


def test_readers_asking_together_share_one_read():
    """The first is reading; everyone who asked meanwhile waits for one more."""
    reading, go = threading.Event(), threading.Event()
    reads = []

    def load():
        reads.append(1)
        if len(reads) == 2:
            reading.set()
            go.wait(5)
        return [{"id": "a"}]

    feed = DirectoryFeed(load)
    since = feed.cursor()
    threads = [threading.Thread(target=feed.changes, args=(since,)) for _ in range(6)]
    threads[0].start()
    assert reading.wait(5)
    for thread in threads[1:]:
        thread.start()
    threading.Event().wait(0.3)
    go.set()
    for thread in threads:
        thread.join(5)
    assert len(reads) == 3


# ---- through the API ------------------------------------------------------- #
@pytest.fixture()
def api():
    collection = mongomock.MongoClient()["crm"]["candidates"]
    collection.insert_many([
        {
            "_id": f"cand-{index}", "candidate_code": f"C{index}", "status": "processed",
            "resume_hash": "f" * 64,
            "created_at": datetime(2026, 12, 1, 0, index, tzinfo=timezone.utc),
            "profile": {
                "full_name": f"Candidate {index}",
                "work_experience": [{"designation": "Welder", "company": "Acme", "description": "x" * 400}],
            },
        }
        for index in range(5)
    ])
    app.dependency_overrides[current_user] = lambda: ADMIN
    # The feeds outlive a request, so each test starts its own.
    with (
        patch.object(routes, "repo", lambda: CandidateRepository(collection)),
        patch.object(routes, "_directory_feed", DirectoryFeed(routes._directory_feed._load)),
        patch.object(routes, "_pool_feed", DirectoryFeed(routes._pool_feed._load)),
    ):
        client = TestClient(app)
        client.collection = collection
        yield client
    app.dependency_overrides.pop(current_user, None)


@pytest.mark.parametrize("path", ["/candidates?scope=all&", "/job-orders/candidate-pool?"])
def test_pages_then_changes(api, path):
    first = api.get(f"{path}limit=2").json()
    assert first["total"] == 5 and first["cursor"]
    later = api.get(f"{path}limit=1000&skip=2").json()
    assert later["cursor"] is None
    held = {row["id"] for row in first["items"] + later["items"]}
    assert held == {f"cand-{index}" for index in range(5)}

    # Written the way the bot writes: straight in, with no `updated_at`.
    api.collection.update_one({"_id": "cand-1"}, {"$set": {"profile.full_name": "Renamed"}})
    api.collection.delete_one({"_id": "cand-2"})
    url = path.split("?")[0] + "/changes"
    changes = api.get(url, params={"since": first["cursor"]}).json()
    assert changes["reset"] is False
    assert [row["profile"]["full_name"] for row in changes["items"]] == ["Renamed"]
    assert changes["removed"] == ["cand-2"]
    assert changes["total"] == 4

    assert api.get(url, params={"since": "gone.1"}).json() == {"reset": True}


def test_a_changed_row_reads_the_same_as_a_listed_one(api):
    cursor = api.get("/candidates?scope=all&limit=2").json()["cursor"]
    api.collection.update_one({"_id": "cand-3"}, {"$set": {"evaluation_status": "selected"}})
    changed = api.get("/candidates/changes", params={"since": cursor}).json()["items"]
    listed = api.get("/candidates?scope=all").json()["items"]
    assert changed == [row for row in listed if row["id"] == "cand-3"]


def test_the_list_leaves_out_what_no_list_shows(api):
    assert "resume_hash" not in api.get("/candidates?scope=all").json()["items"][0]
    # Checked on the row itself: mongomock has no `$slice`, so it lists no jobs.
    stored = {
        "id": "a", "resume_hash": "f", "resume": {"original_filename": "cv.pdf"},
        "profile": {
            "full_name": "Asha", "phone_numbers": ["1"],
            "work_experience": [{"designation": "Welder", "company": "Acme", "description": "long"}],
        },
    }
    assert routes._directory_row(stored) == {
        "id": "a", "resume": {"original_filename": "cv.pdf"},
        "profile": {"full_name": "Asha", "work_experience": [{"designation": "Welder"}]},
    }
    # A copy: the caller's row is left as it was.
    assert stored["profile"]["work_experience"][0]["company"] == "Acme"


def test_the_overview_counts_everybody_and_names_nobody(api):
    api.collection.update_one({"_id": "cand-1"}, {"$set": {
        "status": "verified", "source": "whatsapp", "assigned_staff_id": "s1", "assigned_staff_name": "Asha",
        "evaluated_at": datetime(2026, 12, 2, tzinfo=timezone.utc), "placement_locked": True,
        "profile.destination_country": "Qatar", "job": {"country": {"destination_country": "Oman"}},
    }})
    api.collection.update_one({"_id": "cand-2"}, {"$set": {"job": {"country": {"destination_country": "Kuwait"}}}})
    response = api.get("/candidates/overview")
    assert "Candidate 1" not in response.text

    body = response.json()
    listed = api.get("/candidates?scope=all").json()["items"]
    assert body["count"] == len(listed) == 5
    column = lambda name: [body["columns"][name]["values"][at] for at in body["columns"][name]["index"]]  # noqa: E731
    # Row for row what the list itself says.
    for name in ("status", "source", "assigned_staff_name"):
        assert column(name) == [row.get(name) for row in listed]
    assert body["created_at"] == [row["created_at"] for row in listed]
    where = [row["id"] for row in listed].index("cand-1")
    for name in ("evaluated", "placement_locked", "assigned"):
        assert [at for at, value in enumerate(column(name)) if value] == [where]
    assert column("destination")[where] == "Qatar"
    assert column("destination").count("Kuwait") == 1


def test_a_placed_candidate_leaves_the_pool(api):
    cursor = api.get("/job-orders/candidate-pool").json()["cursor"]
    api.collection.update_one({"_id": "cand-4"}, {"$set": {"placement_locked": True}})
    changes = api.get("/job-orders/candidate-pool/changes", params={"since": cursor}).json()
    assert changes["removed"] == ["cand-4"]
    # And is not counted when the pool is read a page at a time.
    assert api.get("/job-orders/candidate-pool?limit=2").json()["total"] == 4


@pytest.mark.parametrize("path", ["/candidates/changes", "/candidates/overview", "/job-orders/candidate-pool/changes"])
def test_changes_need_the_page(api, path):
    app.dependency_overrides[current_user] = lambda: {**ADMIN, "role": "staff", "pages": ["tasks"]}
    # 404, like every page this account was not given (see `require_page`).
    assert api.get(path, params={"since": "a.1"}).status_code == 404
    assert api.get(path.removesuffix("/changes")).status_code == 404
