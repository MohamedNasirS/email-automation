"""When is a website applicant somebody the CRM already knows?

The rules are the table in the website's design document: a name alone never
counts, the same file or email always does, and the same phone counts only when
nothing says these are two people.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import mongomock
import pytest

from app.config import settings
from app.core.models import CandidateProfile, CandidateRecord, WebsiteApplication
from app.db.dedup import normalize_email, normalize_phone
from app.db.repository import CandidateRepository
from app.website.people import (
    applicant_birth_date,
    birth_dates_differ,
    find_person,
    full_date,
    known_birth_date,
    same_name,
)

NOW = datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc)
PHONE = "9876543210"


@pytest.fixture
def database():
    return mongomock.MongoClient(tz_aware=True)["website_people_test"]


@pytest.fixture
def repository(database):
    return CandidateRepository(database["candidates"])


def known(repository, candidate_id="old", name="Ravi Kumar", email="ravi@example.com", phone=PHONE,
          *, age_days=5, not_same_as=(), **extra):
    profile = extra.pop("profile", {})
    repository.insert(CandidateRecord(
        id=candidate_id, source="website",
        profile=CandidateProfile(full_name=name, email=email, phone=phone, **profile),
        email_key=normalize_email(email), phone_key=normalize_phone(phone),
        created_at=NOW - timedelta(days=age_days), **extra,
    ), not_same_as=not_same_as)


def passport(database, candidate_id="old", born="1990-03-14", **extra):
    database[settings.mongo_passport_collection].insert_one(
        {"candidate_id": candidate_id, "date_of_birth": born, "check_digits_valid": True, **extra})


def look(repository, database, name="Ravi Kumar", email="new@example.com", phone=PHONE, **extra):
    match, others = find_person(repository, database, name=name, email=email, phone=phone, **extra)
    return (match.record.id, match.reason) if match else None, others


# ---- the table ------------------------------------------------------------ #
def test_same_email_is_the_same_person_whatever_the_name(repository, database):
    known(repository)
    assert look(repository, database, name="Someone Else", email="RAVI@example.com ", phone="9000000000")[0] == ("old", "email")


def test_same_file_is_the_same_person(repository, database):
    known(repository, resume_hash="hash-1")
    assert look(repository, database, name="Other", phone="9000000000", resume_hash="hash-1")[0] == ("old", "file")


def test_same_phone_and_name_is_the_same_person(repository, database):
    known(repository, name="Ravi  KUMAR.")
    assert look(repository, database, name="ravi kumar")[0] == ("old", "phone")


def test_same_phone_and_name_but_different_birth_dates_are_two_people(repository, database):
    known(repository)
    passport(database, born="1990-03-14")
    assert look(repository, database, birth_date=date(1995, 7, 1)) == (None, ["old"])


def test_same_phone_different_name_are_two_people(repository, database):
    known(repository, name="Kumar Raja")
    assert look(repository, database) == (None, ["old"])


def test_a_name_alone_never_counts(repository, database):
    known(repository)
    assert look(repository, database, phone="9000000000") == (None, [])


# ---- the bullets under it ------------------------------------------------- #
def test_without_an_email_on_one_side_the_phone_is_enough(repository, database):
    known(repository, name="Kumar Raja", email=None)
    assert look(repository, database)[0] == ("old", "phone")


def test_without_an_email_different_birth_dates_are_still_two_people(repository, database):
    known(repository, name="Kumar Raja", email=None)
    passport(database, born="1960-01-20")
    assert look(repository, database, birth_date=date(1995, 7, 1)) == (None, ["old"])


@pytest.mark.parametrize("mine, theirs", [(None, "Ravi Kumar"), ("Ravi Kumar", None), ("", None)])
def test_unknown_name_with_different_emails_is_two_people(repository, database, mine, theirs):
    known(repository, name=theirs)
    assert look(repository, database, name=mine) == (None, ["old"])


def test_one_unknown_birth_date_leaves_them_the_same_person(repository, database):
    known(repository)
    assert look(repository, database, birth_date=date(1995, 7, 1))[0] == ("old", "phone")


def test_swapped_day_and_month_is_the_same_date(repository, database):
    known(repository)
    passport(database, born="1990-04-03")
    assert look(repository, database, birth_date=date(1990, 3, 4))[0] == ("old", "phone")


def test_same_email_wins_even_when_birth_dates_differ(repository, database):
    known(repository)
    passport(database, born="1990-03-14")
    assert look(repository, database, email="ravi@example.com", birth_date=date(1995, 7, 1))[0] == ("old", "email")


# ---- shared phones -------------------------------------------------------- #
def test_checks_every_candidate_on_a_shared_phone(repository, database):
    known(repository, "father", "Kumar Raja", "kumar@example.com", age_days=90)
    known(repository, "son", "Ravi Kumar", "ravi@example.com", age_days=10)
    assert look(repository, database) == (("son", "phone"), ["father"])


def test_a_matching_name_beats_a_missing_email(repository, database):
    known(repository, "no-email", "Kumar Raja", None, age_days=90)
    known(repository, "son", "Ravi Kumar", "ravi@example.com", age_days=10, not_same_as=["no-email"])
    assert look(repository, database)[0] == ("son", "phone")


def test_same_last_ten_digits_in_two_countries_is_not_the_same_phone(repository, database):
    known(repository, phone="+971 9876543210")
    assert look(repository, database, phone="+91 9876543210") == (None, ["old"])


# ---- what they typed on an earlier application ---------------------------- #
def typed(**extra):
    details = {"name": "Ravi Kumar", "email": "typed@example.com", "phone": "+91 90909 09090", **extra}
    return WebsiteApplication(
        application_id="a", email_key=normalize_email(details["email"]),
        phone_key=normalize_phone(details["phone"]), **details)


def test_the_email_typed_before_is_the_same_person(repository, database):
    known(repository, website_applications=[typed()])
    assert look(repository, database, name="Other", email="Typed@example.com", phone=None)[0] == ("old", "email")


def test_the_phone_typed_before_with_either_name_is_the_same_person(repository, database):
    known(repository, name="R KUMAR", website_applications=[typed()])
    assert look(repository, database, name="ravi kumar", phone="9090909090")[0] == ("old", "phone")
    assert look(repository, database, name="r kumar", phone="9090909090")[0] == ("old", "phone")
    assert look(repository, database, name="Someone", resume_name="R. Kumar", phone="9090909090")[0] == ("old", "phone")
    assert look(repository, database, name="Someone", phone="9090909090") == (None, ["old"])


def test_the_phone_typed_before_in_another_country_is_not_the_same_phone(repository, database):
    known(repository, website_applications=[typed()])
    assert look(repository, database, phone="+971 9090909090") == (None, ["old"])


def test_nothing_to_compare_finds_nobody(repository, database):
    known(repository)
    assert look(repository, database, name=None, email=None, phone=None) == (None, [])


# ---- names and dates ------------------------------------------------------ #
def test_names_ignore_capitals_spacing_and_punctuation():
    assert same_name("S. Ravi-Kumar", "s ravi kumar")
    assert same_name("முருகன்", " முருகன் ")
    assert not same_name("Ravi Kumar", "Ravi Shankar")
    assert not same_name(None, None)
    assert not same_name("..", "-")


@pytest.mark.parametrize("text, expected", [
    ("1990-03-14", date(1990, 3, 14)),
    ("14/03/1990", date(1990, 3, 14)),
    ("14-03-1990", date(1990, 3, 14)),
    ("14.03.1990", date(1990, 3, 14)),
    ("03/14/1990", date(1990, 3, 14)),
    ("14 March 1990", date(1990, 3, 14)),
    ("14th Mar, 1990", date(1990, 3, 14)),
    ("March 14, 1990", date(1990, 3, 14)),
    ("14-MAR-1990", date(1990, 3, 14)),
    ("1990", None), ("March 1990", None), ("03/1990", None), ("14/03/90", None),
    ("31/02/1990", None), ("14/03/1890", None), ("14/03/2090", None),
    ("", None), (None, None), ("not given", None),
])
def test_only_full_dates_are_read(text, expected):
    assert full_date(text) == expected


def test_birth_dates_differ_only_when_both_are_known():
    assert birth_dates_differ(date(1990, 3, 14), date(1991, 3, 14))
    assert not birth_dates_differ(date(1990, 3, 14), date(1990, 3, 14))
    assert not birth_dates_differ(None, date(1990, 3, 14))
    assert not birth_dates_differ(date(1990, 3, 4), date(1990, 4, 3))


@pytest.mark.parametrize("info, raw", [
    ({"personal_info": {"date_of_birth": "14/03/1990"}}, None),
    ({"personal_details": {"D.O.B": "14/03/1990"}}, None),
    ({"personal_details": {"Date of Birth": "14 March 1990"}}, None),
    ({"personal_details_raw": ["Father: Raja", "DOB - 14/03/1990"]}, None),
    ({}, {"personal_info": {"dob": "1990-03-14"}}),
])
def test_birth_date_is_found_where_ocr_puts_it(info, raw):
    profile = CandidateProfile(additional_info=info, raw_ocr=raw)
    assert applicant_birth_date(profile) == date(1990, 3, 14)


def test_no_birth_date_when_the_resume_has_none():
    assert applicant_birth_date(CandidateProfile(additional_info={"personal_info": {"nationality": "Indian"}})) is None
    assert applicant_birth_date(CandidateProfile()) is None


def test_existing_birth_date_comes_from_documents_before_the_resume(repository, database):
    known(repository, profile={"additional_info": {"personal_info": {"date_of_birth": "1980-01-01"}}})
    assert known_birth_date(repository.get("old"), database) == date(1980, 1, 1)
    database[settings.mongo_aadhaar_collection].insert_one({"candidate_id": "old", "date_of_birth": "14/03/1990"})
    assert known_birth_date(repository.get("old"), database) == date(1990, 3, 14)
    passport(database, born="1991-05-20")
    assert known_birth_date(repository.get("old"), database) == date(1991, 5, 20)


def test_a_passport_that_failed_its_checks_is_not_believed(repository, database):
    known(repository)
    passport(database, born="1991-05-20", check_digits_valid=False)
    assert known_birth_date(repository.get("old"), database) is None


def test_an_aadhaar_with_only_a_year_is_unknown(repository, database):
    known(repository)
    database[settings.mongo_aadhaar_collection].insert_one({"candidate_id": "old", "year_of_birth": "1990"})
    assert known_birth_date(repository.get("old"), database) is None


def test_an_earlier_website_application_supplies_the_date(repository, database):
    known(repository, website_applications=[WebsiteApplication(application_id="a", date_of_birth="1990-03-14")])
    assert known_birth_date(repository.get("old"), database) == date(1990, 3, 14)
