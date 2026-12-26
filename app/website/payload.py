"""One submission as the website's server sends it.

Strict about the id and the kind, forgiving about everything else. The website
treats a 422 as final, so refusing a long message or an odd value would lose a
real person's application: text is trimmed to its limit instead, nonsense reads
as unknown, and fields this build does not know are ignored.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Any, List, Literal, Optional

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, TypeAdapter, ValidationError

SHORT, LONG, LIST_LIMIT = 200, 10_000, 30


def _text(limit: int):
    def read(value: Any) -> Optional[str]:
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            return None
        return str(value).strip()[:limit].strip() or None
    return BeforeValidator(read)


Text = Annotated[Optional[str], _text(SHORT)]
LongText = Annotated[Optional[str], _text(LONG)]

_DATETIME = TypeAdapter(datetime)


def _moment(value: Any) -> Optional[datetime]:
    try:
        moment = _DATETIME.validate_python(value)
    except ValidationError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _block(value: Any) -> Any:
    return value if isinstance(value, dict) else {}


def _rows(value: Any) -> List[dict]:
    return [row for row in value if isinstance(row, dict)][:LIST_LIMIT] if isinstance(value, list) else []


class _Part(BaseModel):
    model_config = ConfigDict(extra="ignore")


class Job(_Part):
    id: Text = None
    title: Text = None
    country: Text = None


class Education(_Part):
    degree: Text = None
    institution: Text = None
    year: Text = None


class Experience(_Part):
    title: Text = None
    company: Text = None
    years: Text = None


class Details(_Part):
    experience_years: Text = None
    current_employer: Text = None
    linkedin: Text = None
    education: Annotated[List[Education], BeforeValidator(_rows)] = Field(default_factory=list)
    experience: Annotated[List[Experience], BeforeValidator(_rows)] = Field(default_factory=list)


QueryType = Literal["general", "employer_partnerships", "job_seeker", "visa"]
QUERY_TYPES = ("general", "employer_partnerships", "job_seeker", "visa")


class Query(_Part):
    type: Annotated[QueryType, BeforeValidator(lambda v: v if v in QUERY_TYPES else "general")] = "general"
    message: LongText = None
    looking_for: Text = None
    #: Staff had dealt with it on the website before it was sent here.
    answered: Annotated[bool, BeforeValidator(lambda v: v is True)] = False


class Employer(_Part):
    company: Text = None
    hiring_country: Text = None
    roles_needed: LongText = None
    hiring_timeframe: Text = None
    message: LongText = None


class Submission(_Part):
    #: The website's own id for the application. One id, one CRM record.
    application_id: str = Field(min_length=1, max_length=200)
    kind: Literal["candidate", "query", "employer"]
    form: Text = None
    submitted_at: Annotated[Optional[datetime], BeforeValidator(_moment)] = None

    name: Text = None
    email: Text = None
    phone: Text = None
    whatsapp: Text = None
    city: Text = None
    state: Text = None
    #: Where the applicant lives. Never the destination: that is the job's.
    country: Text = None

    job: Annotated[Job, BeforeValidator(_block)] = Field(default_factory=Job)
    details: Annotated[Details, BeforeValidator(_block)] = Field(default_factory=Details)
    query: Annotated[Query, BeforeValidator(_block)] = Field(default_factory=Query)
    employer: Annotated[Employer, BeforeValidator(_block)] = Field(default_factory=Employer)

    resume_name: Text = None
    #: There was a resume, but its file is no longer on the website's server.
    file_missing: Annotated[bool, BeforeValidator(lambda v: v is True)] = False
