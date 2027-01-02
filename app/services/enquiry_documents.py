"""The papers behind a B2B enquiry: a company certificate, and who sent it.

The WhatsApp bot asks a business contact for one company certificate and their
Aadhaar, then files the enquiry and sends each file in a call of its own. This
module keeps the bytes in the CRM's storage and hangs a description of each one
on the enquiry, under `documents.<kind>`.

One file per kind. A second one replaces the first, because the bot only sends
another when the person did. The same file again changes nothing, so the bot can
retry a call that timed out.

File names are made here, never taken from the sender: an Aadhaar downloaded
from UIDAI carries the enrolment number in its name.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Optional

from app.db import b2b_enquiries
from app.db.dedup import sha256_hex
from app.logging_config import get_logger
from app.services import identity_files
from app.storage.factory import get_storage_backend

log = get_logger(__name__)

COMPANY_CERTIFICATE = "company_certificate"
KINDS = (COMPANY_CERTIFICATE, "aadhaar_front", "aadhaar_back", "id_proof")

#: Administrators only, as an Aadhaar scan on a candidate is: the card is the
#: number. `id_proof` is whichever identity card the sender chose, so it may be
#: an Aadhaar too.
RESTRICTED_KINDS = frozenset(KINDS) - {COMPANY_CERTIFICATE}

_EXTENSIONS = {
    "application/pdf": "pdf",
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/heic": "heic",
    "image/heif": "heif",
    "image/webp": "webp",
    "image/tiff": "tiff",
}


def _discard(block: Optional[Dict[str, Any]]) -> None:
    """Delete one stored file. Failing leaves an orphan, never an error."""
    if not block or not block.get("storage_key"):
        return
    try:
        get_storage_backend(block.get("storage_backend") or None).delete(block["storage_key"])
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not delete the enquiry file %s: %s", block["storage_key"], exc)


def store(
    enquiry: Dict[str, Any], kind: str, data: bytes, mime_type: Optional[str]
) -> Optional[Dict[str, Any]]:
    """Keep one file and return the enquiry as it now is, or None if it has gone.

    Raises `identity_files.IdentityRejected` for a file that cannot be one.
    """
    content_type = identity_files.validate_identity(data, mime_type)
    digest = sha256_hex(data)
    previous = (enquiry.get("documents") or {}).get(kind)
    if previous and previous.get("sha256") == digest:
        return enquiry

    now = datetime.now(timezone.utc)
    name = f"{enquiry['id']}_{kind}.{_EXTENSIONS[content_type]}"
    backend = get_storage_backend()
    # The digest is in the key so that a replacement never overwrites the file
    # the enquiry still points at.
    key = f"{now:%Y/%m}/b2b_{digest[:12]}_{name}"
    backend.save(key, data, content_type=content_type)
    block = {
        "storage_backend": backend.name,
        "storage_key": key,
        "filename": name,
        "mime_type": content_type,
        "size": len(data),
        "sha256": digest,
        "received_at": now,
    }
    updated = b2b_enquiries.attach_document(enquiry["id"], kind, block)
    if updated is None:
        _discard(block)
        return None
    _discard(previous)
    log.info("Stored the %s for B2B enquiry %s (%d bytes)", kind, enquiry["id"], len(data))
    return updated


def load(block: Dict[str, Any]) -> bytes:
    """The bytes. Raises `IdentityFileMissing` or `IdentityFileUnavailable`."""
    return identity_files._load(block.get("storage_backend") or "", block["storage_key"])


def discard_all(enquiry: Dict[str, Any]) -> None:
    """Delete every file of an enquiry that has been removed."""
    for block in (enquiry.get("documents") or {}).values():
        _discard(block)
