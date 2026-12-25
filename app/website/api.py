"""POST /website/submissions: where the website's server delivers.

A form with a `payload` field (JSON, see website-submissions-contract.md) and an
optional `file`. The website holds its own key, separate from the WhatsApp
bot's, so either can be changed without the other noticing.
"""
from __future__ import annotations

import json
import traceback
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import ValidationError
from starlette.datastructures import UploadFile

from app.api.routes import repo, users
from app.config import settings
from app.core.security import verify_service_key
from app.db import mongo
from app.logging_config import get_logger
from app.services.candidate_upload_intake import UploadedDocument
from app.website.payload import Submission
from app.website.submissions import receive

log = get_logger(__name__)

router = APIRouter(prefix="/website", tags=["website"])

#: The website's own limit for a resume.
MAX_FILE_BYTES = 10 * 1024 * 1024


def require_website_key(x_website_key: Optional[str] = Header(default=None)) -> None:
    """Our website's server and nobody else. No key configured refuses everyone."""
    if not verify_service_key(x_website_key, settings.website_service_key):
        raise HTTPException(status_code=401, detail="Invalid or missing website key")


@router.post("/submissions")
async def receive_submission(request: Request, _key: None = Depends(require_website_key)) -> dict:
    # The body is taken from the request here, not declared as parameters:
    # FastAPI reads a declared body before it runs the key check.
    try:
        async with request.form(max_files=1, max_fields=5) as form:
            submission = _parse(form.get("payload"))
            upload = await _read_file(form.get("file"), submission)
    except HTTPException as exc:
        raise HTTPException(status_code=422, detail=exc.detail) from None

    try:
        return await run_in_threadpool(
            receive, submission, upload, repository=repo(), users=users, database=mongo.get_db())
    except Exception as exc:  # noqa: BLE001
        # Where it broke, without the error's own words: a database or validation
        # error quotes the record it was given, which is somebody's details.
        log.error("Website submission %s failed (%s)\n%s", submission.application_id, type(exc).__name__,
                  "".join(traceback.format_tb(exc.__traceback__)))
        raise HTTPException(status_code=500, detail="The submission could not be filed; send it again") from None


def _parse(payload: object) -> Submission:
    if not isinstance(payload, str):
        raise HTTPException(status_code=422, detail="A `payload` field with JSON is required")
    try:
        return Submission.model_validate(json.loads(payload))
    except ValidationError as exc:
        fields = sorted({str(error["loc"][0]) for error in exc.errors() if error["loc"]})
        raise HTTPException(status_code=422, detail=f"Check these fields: {', '.join(fields) or 'payload'}") from None
    except ValueError:
        raise HTTPException(status_code=422, detail="`payload` is not valid JSON") from None


async def _read_file(file: object, submission: Submission) -> Optional[UploadedDocument]:
    if not isinstance(file, UploadFile):
        return None
    data = await file.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        log.warning("Website submission %s came with a file over the limit; filed without it",
                    submission.application_id)
        submission.file_missing = True
        return None
    return UploadedDocument(data=data, filename=file.filename or submission.resume_name or "resume",
                            mime_type=file.content_type or "application/octet-stream")
