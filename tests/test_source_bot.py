"""Receiving WhatsApp line attribution stays distinct from candidate contact data."""
import mongomock

from app.api.routes import WhatsAppCandidateIn
from app.db.repository import CandidateRepository, LIST_PROJECTION


def test_candidate_payload_accepts_the_bot_display_number_alias():
    payload = WhatsAppCandidateIn.model_validate({
        "source": "whatsapp",
        "bot_number": "+91 90000 00000",
        "idempotency_key": "whatsapp/123456/user-1",
        "profile": {"full_name": "Candidate"},
    })
    assert payload.source_bot_number == "+91 90000 00000"
    # The key names the bot's main line for everybody, so it says nothing here.
    assert payload.source_bot_id is None


def _stored(collection):
    return collection.find_one({"_id": "candidate-1"})


def test_moving_to_a_line_with_no_known_number_drops_the_old_number():
    collection = mongomock.MongoClient()["source-bot"]["candidates"]
    collection.insert_one({"_id": "candidate-1", "source_bot_id": "111", "source_bot_number": "919000000001"})
    repo = CandidateRepository(collection=collection)
    repo.set_source_bot("candidate-1", phone_number_id="111")
    assert _stored(collection)["source_bot_number"] == "919000000001"
    repo.set_source_bot("candidate-1", phone_number_id="222")
    assert _stored(collection)["source_bot_id"] == "222"
    assert "source_bot_number" not in _stored(collection)
    # A bot that says nothing about the line leaves it as it was.
    repo.set_source_bot("candidate-1")
    assert _stored(collection)["source_bot_id"] == "222"


def test_source_bot_is_persisted_and_present_in_list_projection():
    collection = mongomock.MongoClient()["source-bot"]["candidates"]
    collection.insert_one({"_id": "candidate-1"})
    CandidateRepository(collection=collection).set_source_bot(
        "candidate-1", number="+91 90000 00000", phone_number_id="123456"
    )
    stored = collection.find_one({"_id": "candidate-1"})
    assert stored["source_bot_number"] == "+91 90000 00000"
    assert stored["source_bot_id"] == "123456"
    assert LIST_PROJECTION["source_bot_number"] == 1
    assert LIST_PROJECTION["source_bot_id"] == 1
