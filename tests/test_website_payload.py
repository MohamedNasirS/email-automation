"""The shape of a website submission: strict about its id, forgiving about text.

The website marks a 422 as Failed for good, so a long message or an odd value
has to be trimmed or dropped. Only a submission nobody could file is refused.
"""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.website.payload import Submission
from tests.website_world import job_application


def read(**changes):
    return Submission.model_validate(job_application(**changes))


def test_a_full_application_is_read():
    submission = read()
    assert (submission.name, submission.job.title, submission.submitted_at.year) == ("Ravi Kumar", "Welder", 2026)


@pytest.mark.parametrize("changes", [
    {"application_id": ""}, {"application_id": None}, {"application_id": "x" * 201},
    {"application_id": {"$ne": 1}}, {"kind": "visa"}, {"kind": None},
])
def test_a_submission_nobody_could_file_is_refused(changes):
    with pytest.raises(ValidationError):
        read(**changes)


def test_only_the_id_and_kind_are_required():
    submission = Submission.model_validate({"application_id": "a", "kind": "query"})
    assert submission.name is None and submission.query.message is None and submission.details.education == []


def test_long_text_is_trimmed_not_refused():
    submission = read(name="R" * 5000, query={"message": "அ" * 20000})
    assert len(submission.name) == 200
    assert submission.query.message == "அ" * 10000


@pytest.mark.parametrize("value", ["", "   ", None, [], {"a": 1}])
def test_blanks_and_nonsense_read_as_unknown(value):
    assert read(name=value).name is None


def test_numbers_are_read_as_text():
    assert read(phone=9876543210).phone == "9876543210"


def test_odd_blocks_and_dates_do_not_refuse_the_application():
    submission = read(job="Welder", details=None, submitted_at="yesterday", extra_field=1,
                      query={"type": "other"}, employer=[])
    assert submission.job.title is None and submission.submitted_at is None
    assert submission.query.type == "general"


def test_lists_are_capped():
    rows = [{"degree": f"d{i}"} for i in range(100)] + ["junk"]
    assert len(read(details={"education": rows}).details.education) == 30
