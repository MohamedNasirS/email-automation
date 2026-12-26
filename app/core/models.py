"""Domain models shared across the pipeline.

Two families live here:
  * *Transport* models (EmailMessage, Attachment) — what we pull from Gmail.
  * *Persistence* models (CandidateProfile, StoredResume, CandidateRecord) —
    what we compute and write to MongoDB.

Keeping them explicit (rather than passing dicts around) makes every stage's
input/output contract obvious and gives future extensions — search, ranking,
scoring — a stable schema to build on.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- #
#  Transport: what we read from Gmail
# --------------------------------------------------------------------------- #
class Attachment(BaseModel):
    filename: str
    mime_type: str
    size: int
    attachment_id: str          # Gmail attachment handle (fetched lazily)
    data: Optional[bytes] = None  # populated once downloaded


class EmailMessage(BaseModel):
    message_id: str
    thread_id: str
    from_addr: str
    from_name: Optional[str] = None
    to_addr: Optional[str] = None
    subject: str = ""
    date: Optional[str] = None
    snippet: str = ""
    body_text: str = ""
    attachments: List[Attachment] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
#  Extraction output
# --------------------------------------------------------------------------- #
class PageText(BaseModel):
    """One page of a document, plus what the page classifier made of it."""

    page_number: int            # 1-based
    text: str = ""
    kind: str = "unknown"       # resume | certificate | experience_letter | id_document | other | blank
    score: float = 0.0          # how résumé-like the page is
    ocr_used: bool = False


class ExtractedDocument(BaseModel):
    text: str
    method: str                 # "pdf_text" | "pdf_ocr" | "docx" | "doc" | "image_ocr" | "plain"
    page_count: Optional[int] = None
    ocr_used: bool = False
    char_count: int = 0

    # Where the résumé lives inside a multi-document bundle. `text` always holds
    # everything that was extracted — nothing is thrown away — while these say
    # which slice of it is the candidate's profile, so OCR and the LLM can be
    # pointed at that slice alone.
    pages: List[PageText] = Field(default_factory=list)
    resume_pages: List[int] = Field(default_factory=list)   # 1-based
    is_resume: Optional[bool] = None                        # None = not classified
    classification_confidence: Optional[float] = None
    classification_reason: str = ""

    # The résumé extraction, already paid for.
    #
    # Locating the résumé sends its pages to the Veris résumé endpoint for a
    # better read, and that job's answer carries the structured fields as well
    # as the text. The parser then used to send the very same pages to the very
    # same endpoint again for the fields alone — one upload, one extraction and
    # one wait, all duplicated, differing only in idempotency key. Keeping the
    # payload here lets the parser use the answer instead of buying it twice.
    #
    # None when nothing was uploaded (no API key, a local read, a synchronous
    # call), and the parser then does exactly what it always did.
    veris_resume_result: Optional[dict] = None

    # Whose CV this is, decided from the local read before anything was
    # uploaded. `nationality` is the verdict and its evidence;
    # `nationality_accepted` is the gate's answer and `nationality_reason` the
    # sentence shown to whoever asks why a candidate never appeared.
    #
    # Decided once, in `_classified`, and carried rather than recomputed: the
    # same answer has to hold the Veris upload back and keep the record out of
    # the database, and two evaluations of one policy are two chances to
    # disagree. See `app/extraction/resume_nationality.py`.
    nationality: Optional[dict] = None
    nationality_accepted: Optional[bool] = None
    nationality_reason: str = ""

    @property
    def resume_text(self) -> str:
        """Only the pages carrying candidate profile data (all of it if unknown)."""
        if not self.pages or not self.resume_pages:
            return self.text
        wanted = set(self.resume_pages)
        parts = [p.text.strip() for p in self.pages if p.page_number in wanted and p.text.strip()]
        return "\n\n".join(parts) or self.text


# --------------------------------------------------------------------------- #
#  Structured candidate (the AI's job)
# --------------------------------------------------------------------------- #
class WorkExperience(BaseModel):
    model_config = ConfigDict(extra="allow")

    company: Optional[str] = None
    designation: Optional[str] = None
    title: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    location: Optional[str] = None
    country: Optional[str] = None
    is_overseas: Optional[bool] = None
    duration_human: Optional[str] = None
    duration_months: Optional[int] = None
    description: Optional[str] = None


class Education(BaseModel):
    model_config = ConfigDict(extra="allow")

    institution: Optional[str] = None
    # Indian and Gulf résumés name the awarding board separately from the school
    # ("SSLC, Govt. Higher Secondary School, Tamil Nadu State Board").
    board_or_university: Optional[str] = None
    degree: Optional[str] = None
    field_of_study: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    passing_year: Optional[str] = None
    grade: Optional[str] = None


class Project(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: Optional[str] = None
    description: Optional[str] = None
    technologies: List[str] = Field(default_factory=list)
    url: Optional[str] = None


class TradeLicense(BaseModel):
    """A licence or trade certificate, with the number that makes it checkable."""

    model_config = ConfigDict(extra="allow")

    name: Optional[str] = None
    number: Optional[str] = None
    issuer: Optional[str] = None
    issue_date: Optional[str] = None
    expiry_date: Optional[str] = None


class JobAnswer(BaseModel):
    """One screening question, as it was asked and as it was answered.

    The question text is stored alongside the id rather than looked up at read
    time, and that is deliberate: an admin rewords a question the week after a
    candidate answered it, and a profile that renders today's wording against
    last week's answer is a record of a conversation that never happened.
    """

    model_config = ConfigDict(extra="allow")

    #: The `job_questions` row this answers, when it came from one. Free-form
    #: questions the bot asked outside the taxonomy have no id and are still
    #: worth keeping.
    question_id: Optional[str] = None
    question: Optional[str] = None
    answer: Optional[str] = None
    #: "text" or "choice" — what the candidate was offered, not what they said.
    kind: Optional[str] = None
    asked_at: Optional[str] = None


class CandidateProfile(BaseModel):
    """The structured key/value profile the AI extracts from resume text."""
    model_config = ConfigDict(extra="allow")

    is_resume: bool = True
    confidence: float = 0.0     # 0..1 — the AI's confidence this is a real resume

    full_name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    # Trade résumés routinely carry a home number and a mobile in the Gulf; the
    # single `phone` above is the primary one, this keeps the rest.
    phone_numbers: List[str] = Field(default_factory=list)
    # The candidate's number in international form, kept alongside `phone`.
    #
    # `normalize_phone` compares the last ten digits, which is right for a
    # single-country mailbox and gets less safe the moment candidates arrive
    # from WhatsApp in any country code. Rather than change that function — the
    # email pipeline's deduplication rests on it — the full E.164 number is
    # stored here so a country-aware comparison has something to work from.
    phone_e164: Optional[str] = None
    location: Optional[str] = None
    city: Optional[str] = None
    # Where the candidate *lives*. Read off a résumé for email candidates, and
    # asked directly by the WhatsApp bot. Never where they want to work — see
    # `destination_country` below, which exists precisely so these two cannot be
    # confused. A recruiter filtering on residence must not get Malaysia back
    # for someone sitting in Tamil Nadu.
    country: Optional[str] = None

    # Where the candidate wants to work.
    #
    # One actual country, never a region or a pair: "Singapore", not
    # "Singapore/Malaysia" and not "GCC". The CV policy keys on this, and a
    # policy that cannot tell Singapore from Malaysia cannot express a rule
    # about either.
    destination_country: Optional[str] = None
    # Every country they would go to, in the order they ranked them, when a
    # recruiter captured more than one. `destination_country` above is the first
    # of these and stays the single value every rule reads: the CV policy, the
    # allocation balancer and the job-order matcher all key on one country, and
    # none of them is being taught to reason about a list here. This exists so
    # the other choices are not thrown away at the point of entry.
    destination_countries: List[str] = Field(default_factory=list)
    # What they want to do there, in their own words. Free text, for a person to
    # read.
    job_preference: Optional[str] = None
    # The same thing as a controlled value, for machines to read. This is what
    # the CV policy keys on; `job_preference` is never consulted for a decision
    # because free text cannot be matched reliably.
    job_category: Optional[str] = None

    # ---- the job they actually applied for --------------------------------- #
    # The `job_designations` row the candidate picked, id and title both. The id
    # is what the CV rules and any later report join on; the title is what a
    # recruiter reads, kept here so a job retired or reworded months later still
    # renders as the job this person applied for.
    job_id: Optional[str] = None
    job_title: Optional[str] = None
    # The trade qualification behind the application — "ITI Electrician",
    # "Diploma in Mechanical Engineering". Distinct from `education`, which is
    # the schooling history; this is the one line a client asks for.
    course_or_trade: Optional[str] = None
    # Where inside the destination they want to be — a state, an emirate, a
    # city. Below `destination_country` and never a substitute for it: the CV
    # policy reads the country and would not know what to do with "Kerala".
    state_preference: Optional[str] = None
    # When they can start, in their own words: "Immediately", "after 2 months",
    # "2026-03-01". Free text on purpose — a date field would force the bot to
    # invent one for every candidate who answered with a duration.
    available_from: Optional[str] = None
    # What they said to the screening questions attached to that job.
    job_answers: List[JobAnswer] = Field(default_factory=list)

    skills: List[str] = Field(default_factory=list)
    technical_skills: List[str] = Field(default_factory=list)
    # Machinery and trades ("EOT Crane", "TIG Welding", "CNC Lathe") — the part
    # of a blue-collar profile that a generic skills list flattens away.
    trade_skills: List[str] = Field(default_factory=list)
    languages: List[str] = Field(default_factory=list)

    work_experience: List[WorkExperience] = Field(default_factory=list)
    education: List[Education] = Field(default_factory=list)
    certifications: List[str] = Field(default_factory=list)
    licenses: List[TradeLicense] = Field(default_factory=list)
    projects: List[Project] = Field(default_factory=list)
    achievements: List[str] = Field(default_factory=list)

    linkedin_url: Optional[str] = None
    github_url: Optional[str] = None
    portfolio_url: Optional[str] = None

    current_company: Optional[str] = None
    current_designation: Optional[str] = None
    total_experience_years: Optional[float] = None
    # Experience as the candidate actually gave it.
    #
    # The WhatsApp bot offers bands ("2-5 years") rather than a number, because
    # that is how people answer the question out loud. Coercing a band into
    # `total_experience_years` above would mean inventing a figure — "3_5"
    # becoming 3.0, or 4.0, neither of which the candidate said — so the band is
    # kept as a band and the numeric field is left empty. A résumé that states
    # a figure still fills `total_experience_years`; the two coexist and neither
    # is derived from the other.
    total_experience_band: Optional[str] = None

    # ---- identity ---------------------------------------------------------- #
    # Passport only, and deliberately only passport.
    #
    # Overseas placement turns on it: a recruiter has to know whether a passport
    # expires inside the deployment window, and that is a question the CRM is
    # asked. Aadhaar and PAN are not stored here at all — no screen or workflow
    # in this system uses them, and copying an identifier into a second database
    # for no reason is exposure bought with nothing.
    #
    # Never logged. See `app.logging_config` and the intake service.
    passport_number: Optional[str] = None
    passport_expiry: Optional[str] = None

    resume_summary: Optional[str] = None
    # Anything the AI found that doesn't fit the schema above.
    additional_info: Optional[Dict[str, Any]] = Field(default_factory=dict)
    # Full unredacted raw OCR extraction JSON payload
    raw_ocr: Optional[Dict[str, Any]] = None


# --------------------------------------------------------------------------- #
#  What the WhatsApp conversation establishes
#
#  Three things the mailbox pipeline has no equivalent of, because a résumé
#  arriving by email is a document and a registration arriving by WhatsApp is a
#  conversation.
#
#   RegistrationState  how far through that conversation the candidate got. It
#                      exists because a registration now reaches this system
#                      while it is still happening, and a recruiter opening a
#                      half-filled record has to be able to tell that from a
#                      finished one — otherwise "no passport on file" reads as
#                      "this candidate has no passport" when it means "we have
#                      not asked yet".
#   AnsweredQuestion   a question and its answer, together. Some of the bot's
#                      questions are written per candidate for a trade no
#                      standard pack covers, so their text exists nowhere but on
#                      that one record: an answer arriving without its question
#                      would be a value with no meaning.
#   JobSection         what the agency actually decides on — what the candidate
#                      can do, where they will go and whether that is
#                      negotiable, what they are applying for, and when they can
#                      start.
# --------------------------------------------------------------------------- #
class RegistrationState(BaseModel):
    """Where the bot's conversation with this candidate has got to."""

    model_config = ConfigDict(extra="ignore")

    #: False while the candidate is still answering. The field every reader
    #: should consult before treating a blank as an answer.
    complete: bool = False
    #: The bot's own conversation stage, for the audit trail rather than for a
    #: decision — the vocabulary is the bot's and it is free to change.
    stage: Optional[str] = None
    #: The bot's candidate status.
    status: Optional[str] = None
    #: The Application ID the candidate was read out and can quote back.
    application_id: Optional[str] = None
    language: Optional[str] = None
    consent_at: Optional[str] = None
    started_at: Optional[str] = None
    updated_at: Optional[str] = None
    completed_at: Optional[str] = None
    #: Which documents the bot is still waiting for, so a panel can say what is
    #: missing rather than leaving a recruiter to infer it from what is absent.
    outstanding_documents: List[str] = Field(default_factory=list)


class AnsweredQuestion(BaseModel):
    """One question the bot asked, and the answer it got."""

    model_config = ConfigDict(extra="ignore")

    id: str
    question: str
    answer: str
    #: The candidate's own wording, where they typed rather than tapped. Kept
    #: beside the standardised answer, never instead of it.
    raw: Optional[str] = None


class JobCourseOrTrade(BaseModel):
    """What the candidate trained in and what they can actually do."""

    model_config = ConfigDict(extra="ignore")

    education: Optional[str] = None
    #: The course or trade itself — "ITI Welder", "Diploma in Mechanical".
    course: Optional[str] = None
    primary_trade: Optional[str] = None
    primary_trade_title: Optional[str] = None
    trade_packs: List[str] = Field(default_factory=list)
    #: Every trade question put to them, standard or written for them, with its
    #: answer.
    questions: List[AnsweredQuestion] = Field(default_factory=list)


class JobCountry(BaseModel):
    """Where they want to go, and how strictly they mean it."""

    model_config = ConfigDict(extra="ignore")

    #: The option they chose. May be a region ("gcc") rather than a country.
    preference: Optional[str] = None
    #: One actual country, where the answer named one. Never a region, because
    #: the CV policy keys on it and a policy that cannot tell Singapore from
    #: Malaysia cannot express a rule about either.
    destination_country: Optional[str] = None
    selected: List[str] = Field(default_factory=list)
    selected_names: List[str] = Field(default_factory=list)
    strictness: Optional[str] = None
    #: Hoisted out of `strictness` rather than left to be parsed, because it is
    #: the one thing on this panel that constrains what may be done with the
    #: candidate: a strict candidate must never be shortlisted outside their
    #: list without being asked first. A rule that important should not depend
    #: on matching a string.
    strict: bool = False


class JobAvailability(BaseModel):
    """When they can start."""

    model_config = ConfigDict(extra="ignore")

    band: Optional[str] = None
    date: Optional[str] = None
    note: Optional[str] = None


class JobSection(BaseModel):
    """Everything the conversation established about the work.

    Its own object rather than more fields on `CandidateProfile`, because a
    profile is what is true about a person and this is what is true about their
    application. The same person can apply twice for different jobs; they do not
    become two people.
    """

    model_config = ConfigDict(extra="ignore")

    #: The job they want, in their own words.
    job: Optional[str] = None
    #: The same thing as a controlled value, which the CV policy keys on.
    job_category: Optional[str] = None
    job_category_title: Optional[str] = None

    course_or_trade: Optional[JobCourseOrTrade] = None
    country: Optional[JobCountry] = None
    #: The job-preference questions, in the order they were asked.
    questions: List[AnsweredQuestion] = Field(default_factory=list)
    availability: Optional[JobAvailability] = None


# --------------------------------------------------------------------------- #
#  Persistence
# --------------------------------------------------------------------------- #
class StoredResume(BaseModel):
    """Pointer + fingerprint for the original resume file we kept."""

    original_filename: str
    mime_type: str
    size: int
    sha256: str                 # content hash — exact-duplicate detection
    storage_backend: str        # "local" | "s3" | "gcs"
    storage_key: str            # path/key within the backend
    extraction_method: str = ""
    ocr_used: bool = False


#: What a recruiter can file a document as. `previous_cv` is never picked by
#: hand: it is what a résumé becomes when a newer one replaces it, so the file a
#: reviewer formed a view from is never lost underneath them.
ATTACHMENT_KINDS = (
    "certificate",
    "experience_letter",
    "passport",
    "photo",
    "visa",
    "medical",
    "offer_letter",
    "other",
    "previous_cv",
    #: A resume from the website that did not become the candidate's own CV:
    #: they already have one, or OCR could not read it. Set by the server only.
    "website_resume",
)

#: Kinds the server assigns; a recruiter can neither pick nor change them.
SERVER_ATTACHMENT_KINDS = ("previous_cv", "website_resume")


class CandidateAttachment(BaseModel):
    """A file a recruiter added to a candidate, or a CV that was replaced.

    The same pointer-plus-fingerprint as `StoredResume`, plus who added it and
    when. Kept on the record rather than in a collection of its own: there are
    a handful per candidate at most, every reader of them already has the
    record, and deleting the candidate then deletes them with it.
    """

    model_config = ConfigDict(extra="ignore")

    id: str
    kind: str = "other"
    label: Optional[str] = None
    original_filename: str
    mime_type: str
    size: int
    sha256: str
    storage_backend: str
    storage_key: str
    uploaded_at: datetime = Field(default_factory=utcnow)
    #: The CRM user who added it. Absent on a replaced CV, which arrived with
    #: the candidate rather than from anyone's upload.
    uploaded_by: Optional[str] = None
    uploaded_by_name: Optional[str] = None


class SourceEmail(BaseModel):
    message_id: str
    thread_id: str
    from_addr: str
    from_name: Optional[str] = None
    to_addr: Optional[str] = None
    subject: str = ""
    received_date: Optional[str] = None



# The verdicts a reviewer can record. "pending" is the state every allocation
# starts in and the one the SLA clock runs against. Mirrored in
# frontend/src/types/index.ts.
EVALUATION_STATUSES = (
    "pending",
    "shortlisted",
    "interviewing",
    "rejected",
    "on_hold",
    "hired",
    #: Staff phoned the candidate and nobody picked up. Due for another call
    #: 24 hours after the verdict was recorded, or at the `callback_at` time
    #: set on the phone — see `/callbacks/due`.
    "callback",
)


# Where a candidate stands with the outside world, which is a different question
# from what our own reviewer thought of them.
#
# Four statuses describe a candidate and they are deliberately not interchangeable:
#
#   evaluation_status  our reviewer's verdict on the profile      (above)
#   recruitment_status where they are in the external pipeline    (here)
#   interview_status   whether one interview happened             (INTERVIEW_STATUSES)
#   offer_status       whether an offer was made and answered     (OFFER_STATUSES)
#
# They used to be conflated: recording an outcome wrote "selected" or
# "offer_declined" into `evaluation_status`, which accepts neither, so the value
# reached the database, failed to match any status the console knew how to draw,
# and left the profile showing a blank chip.
RECRUITMENT_STATUSES = (
    #: In the pool and matchable. The state every candidate starts in, and the
    #: one a rejected or declined candidate returns to.
    "available",
    "submitted_to_company",
    "submitted_to_associate",
    "interviewing",
    "interview_completed",
    "selected",
    "on_hold",
    "offer_issued",
    #: Terminal and locked: this person is committed to a placement.
    "offer_accepted",
)

INTERVIEW_STATUSES = ("pending", "scheduled", "completed", "unavailable")

OFFER_STATUSES = ("issued", "accepted", "declined")

#: The outcomes a company or associate can report after an interview.
INTERVIEW_OUTCOMES = ("selected", "on_hold", "rejected", "offer_declined")

#: Outcomes that release a candidate: they are not committed to anybody, so they
#: go back in the pool and can be matched against new job orders. Recorded in
#: `last_outcome` so the profile still says what happened, which "available"
#: alone would not.
OUTCOMES_RETURNING_TO_POOL = ("rejected", "offer_declined")

#: How an external outcome maps onto our own reviewer's verdict — only where the
#: two genuinely mean the same thing. "selected" and "offer_declined" have no
#: equivalent, so they leave `evaluation_status` alone rather than writing a
#: value it does not define.
OUTCOME_TO_EVALUATION_STATUS = {
    "rejected": "rejected",
    "on_hold": "on_hold",
}


# Where a candidate came from.
#
# "email" is everything this system did before: a résumé pulled out of a
# mailbox, which is why a CV is not optional there and never becomes optional.
# "whatsapp" is the recruitment bot, where a CV is required for some
# destination/job combinations and not for others — a question the CV policy
# answers, not the caller.
CANDIDATE_SOURCES = ("email", "whatsapp", "manual", "upload", "website")


#: Where a contact number came from. Not a preference order — a WhatsApp number
#: is not "better" than the one on the CV, it is a different fact about the same
#: person, and a documentation officer ringing them needs to know which is which.
CONTACT_SOURCES = ("whatsapp", "resume", "email", "manual", "website")


class CandidateContact(BaseModel):
    """One way to reach a candidate, and where we learned it.

    A person has more than one number: the handset they message from, and the
    one printed on the CV they wrote two years ago. Both are theirs. Storing
    only the first loses the number a documentation officer will actually get
    an answer on; treating the second as a *different person* is how one
    candidate becomes two records with half a registration each.

    So contacts are a list on the record, deduplicated on `key` — the same
    last-ten-digit normalisation the rest of the system compares phones with —
    with every source that produced the number kept alongside it. One number
    both sources gave is one entry naming both, not two entries.
    """

    #: As it was given, because that is what a person reads back to a candidate.
    value: str
    #: International form where one could be derived. Never invented.
    e164: Optional[str] = None
    #: The comparable form. `normalize_phone`, so it lines up with `phone_key`.
    key: str
    #: Every source that produced this number. See `CONTACT_SOURCES`.
    sources: List[str] = Field(default_factory=list)
    first_seen_at: Optional[datetime] = None
    last_seen_at: Optional[datetime] = None

    @model_validator(mode="before")
    @classmethod
    def _read_legacy_contact(cls, data: Any) -> Any:
        """Read bot contacts without changing the caller's stored document."""
        if not isinstance(data, dict) or not ({"number", "normalized"} & data.keys()):
            return data

        from app.db.dedup import normalize_phone

        contact = dict(data)
        number = contact.get("number")
        if "value" not in contact and isinstance(number, str) and normalize_phone(number):
            contact["value"] = number
        if "key" not in contact:
            value = contact.get("value")
            key = normalize_phone(value) if isinstance(value, str) else None
            if key:
                # The bot's `normalized` can include a country code. Derive the
                # CRM's last-ten key from the actual value, even if it disagrees.
                contact["key"] = key
        return contact


class NationalityCheck(BaseModel):
    """A WhatsApp candidate who looks foreign, for staff to look at.

    By email and on the website this resume is refused. The bot is in the middle
    of a conversation, so here the candidate is kept and marked instead.
    """

    country: str
    reasons: List[str] = Field(default_factory=list)


class IdentityReview(BaseModel):
    """Two records that look like one person, left for a human to settle.

    Raised, never acted on. Merging two candidates means choosing which
    allocation survives, which evaluation survives and which documents are
    thrown away, and every one of those is a decision with somebody's work
    inside it. A passport number appearing on a second record is strong
    evidence and it is still evidence — an OCR misread of one character
    produces exactly this, and so does a genuine data-entry error on a shared
    handset.

    So the conflict is written down, both records keep everything they have,
    and the submission that exposed it lands on the passport holder.
    """

    #: Machine-readable. `duplicate_passport` is the only one so far.
    reason: str
    passport_key: Optional[str] = None
    #: Every record the conflict spans, this one included, oldest first.
    candidate_ids: List[str] = Field(default_factory=list)
    flagged_at: Optional[datetime] = None
    #: Set when somebody has dealt with it. The flag is kept either way — that
    #: two records once collided is a fact about the data worth keeping.
    resolved_at: Optional[datetime] = None
    resolved_by: Optional[str] = None
    note: Optional[str] = None


class AgentSubmission(BaseModel):
    """Which Sourcing Hub agent sent a candidate's résumé over WhatsApp.

    A snapshot taken when the résumé arrived. The agent's Sourcing Hub record
    can be renamed or deleted later without changing who sent this candidate.
    """

    agent_id: str
    #: The agency name in the Sourcing Hub.
    agent_name: Optional[str] = None
    #: The person at the agency whose number sent it.
    contact_name: Optional[str] = None
    phone: Optional[str] = None
    #: The Meta phone-number id the résumé arrived on (Rafi's line).
    line_id: Optional[str] = None
    wamid: Optional[str] = None
    received_at: Optional[datetime] = None


class WebsiteApplication(BaseModel):
    """One application this person sent through adiragroups.com.

    A candidate can apply more than once, so these are a list on the record.
    `application_id` is the website's own id and makes a retry recognisable.
    """

    model_config = ConfigDict(extra="ignore")

    application_id: str
    #: Which form: "job" or "jobseeker".
    form: str = "job"
    submitted_at: Optional[datetime] = None
    received_at: Optional[datetime] = None
    #: The job they applied for, as the website listed it.
    job_id: Optional[str] = None
    job_title: Optional[str] = None
    job_country: Optional[str] = None
    #: As typed on the form. The profile holds what the resume says instead.
    name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    whatsapp: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    country: Optional[str] = None
    #: The longer form's answers, as `app.website.payload.Details`.
    details: Dict[str, Any] = Field(default_factory=dict)
    #: The typed email and phone, normalised, so that somebody who types them
    #: again is recognised although their profile holds the resume's.
    email_key: Optional[str] = None
    phone_key: Optional[str] = None
    #: A different address printed on the resume. Contacts hold phone numbers only.
    resume_email: Optional[str] = None
    #: ISO date read off the resume. Kept here and not on the profile, because
    #: job matching reads the profile's date and this must not change matching.
    date_of_birth: Optional[str] = None
    resume_filename: Optional[str] = None
    #: What happened to the file: "read", "none", "missing", or a failure code.
    resume_outcome: Optional[str] = None


class CandidateRecord(BaseModel):
    """The full MongoDB document for one ingested candidate."""

    id: str                     # stored as Mongo _id
    # Human-facing CRM identifier. The database id remains private and keeps
    # powering every route; this is what staff quote, search and see on screen.
    candidate_code: Optional[str] = None

    # Defaulted to "email" so every document written before this field existed
    # reads back as what it actually is. There is no backfill to run.
    # "agent" is a résumé a Sourcing Hub agent sent on WhatsApp; who sent it is
    # in `submitted_by_agent`.
    # "website" is an application sent through adiragroups.com; what they applied
    # for is in `website_applications`.
    source: Literal["email", "whatsapp", "manual", "upload", "agent", "website"] = "email"
    submitted_by_agent: Optional[AgentSubmission] = None
    #: Applications sent through the website, oldest first. Also filled on a
    #: candidate from any other source who later applies there.
    website_applications: List[WebsiteApplication] = Field(default_factory=list)
    # Receiving business line for WhatsApp candidates. `source_bot_id` is the
    # Meta phone-number id fallback when the caller cannot supply its display number.
    source_bot_number: Optional[str] = None
    source_bot_id: Optional[str] = None

    profile: CandidateProfile
    # Optional on the type, conditional in practice — see `_check_source_rules`
    # below, which is where "email always has a CV" is actually enforced. The
    # annotation had to loosen so a CV-less WhatsApp candidate can exist at all;
    # the rule did not.
    resume: Optional[StoredResume] = None
    source_email: Optional[SourceEmail] = None
    #: Certificates, letters, photos — and every CV a newer upload replaced.
    #: Detail reads only; `LIST_PROJECTION` leaves it out of directory rows.
    attachments: List[CandidateAttachment] = Field(default_factory=list)

    # Normalised dedup keys (also indexed in Mongo).
    email_key: Optional[str] = None
    phone_key: Optional[str] = None

    # ---- identity --------------------------------------------------------- #
    #: The normalised passport number, and the strongest identity this system
    #: has. One person, one passport: a submission carrying a number already on
    #: file belongs to that candidate whatever handset it came from, whichever
    #: of the agency's lines it arrived on, and however far through registration
    #: either record is.
    #:
    #: Absent until a passport turns up, which is usually late — documents are
    #: the last thing a registration collects. A candidate without one is not
    #: broken, they are unresolved, and they are matched the way they always
    #: were until the passport lands. See `app/services/candidate_intake`.
    passport_key: Optional[str] = None
    #: Which of the two things that can produce it did: an OCR'd passport page,
    #: or a number the candidate typed. Kept because they disagree, and when
    #: they do it is the scan that is worth believing.
    passport_key_source: Optional[str] = None

    #: Every number that reaches this person, with its source. See
    #: `CandidateContact` — a phone is a contact detail, not an identity.
    contacts: List[CandidateContact] = Field(default_factory=list)

    #: Set when this record's passport number is also on another record.
    #: Nothing is merged and nothing is deleted; a human decides.
    identity_review: Optional[IdentityReview] = None
    nationality_check: Optional[NationalityCheck] = None
    # None, never "".
    #
    # `resume_hash` carries a unique sparse index (`app/db/mongo.py`), and
    # "sparse" excludes documents where the field is *missing* — not documents
    # where it is empty. `to_mongo` drops None and keeps "", so the old default
    # wrote an empty string into a unique index: the first CV-less candidate
    # would insert cleanly and the second would collide with them. That is the
    # worst shape a bug can have, because the feature appears to work.
    #
    # With None the field is absent, the sparse index skips it, and any number
    # of CV-less candidates coexist while real résumé hashes stay unique.
    resume_hash: Optional[str] = None

    status: str = "ingested"    # ingested | duplicate | needs_review | error
    duplicate_of: Optional[str] = None
    # Written only by a send that actually returned. This is the durable answer
    # to "did this candidate get their reply", and the sweep in
    # `app/ingestion/pipeline.py` treats every ingested candidate where it is
    # still false as work still owed.
    auto_reply_sent: bool = False
    #: How many times sending has been tried and failed. The sweep retries
    #: forever otherwise, and a candidate who applied with a mistyped address
    #: would be re-attempted on every poll cycle for the life of the record.
    auto_reply_attempts: int = 0
    #: Why the last attempt failed, kept so a stuck candidate can be explained
    #: without going through the logs of the day it happened.
    auto_reply_error: str = ""
    raw_ocr: Optional[Dict[str, Any]] = None

    # ---- the WhatsApp conversation ---------------------------------------- #
    # Absent on every email candidate and on every WhatsApp candidate written
    # before registrations were delivered mid-conversation. A reader that finds
    # neither is looking at a record that was only ever written when it was
    # finished, which is what a missing `registration` means.
    registration: Optional[RegistrationState] = None
    job: Optional[JobSection] = None

    # ---- CV requirement --------------------------------------------------- #
    # What the policy said when this candidate registered, and which version of
    # the policy said it.
    #
    # A snapshot, not a live derivation. Rules change — a country opens up, a
    # client starts demanding CVs for a role that never needed one — and when
    # they do, every candidate already on file must go on reporting the
    # requirement that actually applied to them. Re-deriving would turn a
    # complete record into a non-compliant one overnight and leave nobody able
    # to answer "why has this candidate no CV?".
    #
    # Always True for email: the mailbox pipeline has no other mode.
    cv_required: bool = True
    cv_policy_version: Optional[str] = None

    # ---- idempotency ------------------------------------------------------ #
    # The caller's stable key for this candidate, unique-indexed in Mongo.
    #
    # A lookup followed by an insert is not idempotent: two retries arriving
    # together both find nothing and both insert. The unique index is what makes
    # the second one fail instead, so the intake service can catch the collision
    # and return the candidate the first one created. Absent on email
    # candidates, which are deduplicated by message id and résumé hash.
    idempotency_key: Optional[str] = None

    # ---- lifecycle -------------------------------------------------------- #
    # When the résumé was pulled out of the mailbox (or the Sourcing Hub), and
    # when the parser finished turning it into the profile above. Both are
    # stamped once, at ingestion, and never move again — `created_at` records
    # when the *document* was written, which is the same instant today but is
    # not the same fact, and an SLA clock that has to survive a backfill or an
    # import needs the one about the résumé.
    #
    # Documents written before these existed have neither. Every reader treats
    # a missing value as `created_at` rather than as zero, so an old record
    # reports the arrival time it always had instead of being permanently in
    # breach.
    ingested_at: Optional[datetime] = None
    processed_at: Optional[datetime] = None

    # ---- allocation ------------------------------------------------------- #
    # Who owns this profile. An unassigned candidate is one nobody is
    # accountable for and the SLA sweep cannot report, so ingestion places every
    # record it stores (see app.assignment.balancer).
    assigned_staff_id: Optional[str] = None
    assigned_staff_name: Optional[str] = None
    assigned_at: Optional[datetime] = None
    # A person chose this owner; automatic rebalancing leaves it alone.
    manually_assigned: bool = False
    # Manual reassignment remarks survive later changes of owner.
    assignment_history: List[Dict[str, Any]] = Field(default_factory=list)
    latest_assignment_remark: Optional[str] = None

    # ---- office ----------------------------------------------------------- #
    # Which of our own branches is handling this candidate. A managed taxonomy
    # row (see `app.db.taxonomy.list_offices`), not free text, so "Mount Road"
    # is one place rather than one per spelling.
    #
    # Distinct from `profile.destination_country`, which is where the candidate
    # wants to go: a candidate bound for Europe can be worked by the Mount Road
    # office, and moving them between the two is exactly what a reassignment is.
    office_id: Optional[str] = None
    office_name: Optional[str] = None

    # ---- evaluation ------------------------------------------------------- #
    # `viewed_at` is stamped once, on the owner's first open; while it is null
    # the SLA clock is running. Reassignment clears both this and the verdict.
    viewed_at: Optional[datetime] = None
    evaluation_status: str = "pending"
    evaluation_score: Optional[int] = None      # 1..5 stars
    evaluation_notes: Optional[str] = None
    evaluated_at: Optional[datetime] = None
    evaluated_by: Optional[str] = None          # staff id that recorded it
    # When the "call them again" reminder for a callback verdict was raised, so
    # it is raised once per callback rather than on every poll.
    callback_notified_at: Optional[datetime] = None
    # When to call back, as picked on the recruiter's phone after a call. While
    # set, the candidate is a task whatever the verdict (see `/tasks`), falling
    # due at this time instead of 24 hours after the verdict. Any verdict
    # recorded on the web clears it, as does a fresh allocation.
    callback_at: Optional[datetime] = None
    # Every verdict saved and every review completed or reopened, oldest first:
    # who did it, the status and rating they chose, and their remarks. The
    # verdict fields above only hold the latest; this is the audit trail the
    # profile's Logs button shows.
    evaluation_history: List[Dict[str, Any]] = Field(default_factory=list)

    # Recruitment activity after internal review. Each transition is appended
    # to history so submissions and outcomes remain auditable.
    recruitment_status: str = "available"
    submission_target_type: Optional[str] = None
    submission_target_name: Optional[str] = None
    submission_date: Optional[datetime] = None
    job_order_id: Optional[str] = None
    interview_status: Optional[str] = None
    interview_at: Optional[datetime] = None
    offer_status: Optional[str] = None
    #: The last thing a company or associate said about them — kept separately
    #: from `recruitment_status` because a rejected candidate goes back to
    #: "available" immediately, and the profile still has to be able to say why.
    last_outcome: Optional[str] = None
    last_outcome_at: Optional[datetime] = None
    #: True only while an accepted offer stands. Nothing but an explicit offer
    #: decision may change it — see `record_recruitment_event`.
    placement_locked: bool = False
    recruitment_history: List[Dict[str, Any]] = Field(default_factory=list)
    #: The gated steps after a candidate is mapped to a job order — resume,
    #: interview, selection, offer, visa, travel. Shape and rules live in
    #: `app.mapping_pipeline`; the history of every answer is appended to
    #: `recruitment_history` alongside the rest of the pipeline.
    mapping_pipeline: Optional[Dict[str, Any]] = None

    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

    @model_validator(mode="after")
    def _ensure_candidate_code(self) -> "CandidateRecord":
        # Old documents do not carry this field. Deriving it at the model edge
        # makes detail reads complete immediately; startup also persists the
        # same value so projected list reads and database searches have it.
        if not self.candidate_code:
            from app.core.crm_ids import candidate_code

            self.candidate_code = candidate_code(self.id)
        return self

    @model_validator(mode="after")
    def _check_source_rules(self) -> "CandidateRecord":
        """What each source must carry, enforced on the model itself.

        Here rather than in the route, because a record is built in three places
        — the Gmail pipeline, the intake service, and any future importer — and
        a rule that lives in one caller is a rule the other two can forget. The
        model is the one thing all of them go through.

        Email is unchanged and stays unchanged: a résumé and the message it
        arrived on are both mandatory, exactly as they were before WhatsApp
        existed. Nothing here relaxes that.

        WhatsApp has no email to point at, so `source_email` is not required.
        Whether a résumé is required is decided by `cv_required` — which the CV
        policy computes and the caller does not supply. That is the whole
        mechanism behind "the client cannot bypass the policy": by the time this
        runs, `cv_required` is the CRM's own answer, so a caller claiming no CV
        was needed is checked against a value it never got to influence.
        """
        if self.source == "email":
            if self.resume is None:
                raise ValueError("an email candidate must have a resume")
            if self.source_email is None:
                raise ValueError("an email candidate must have source_email")
            return self

        # Administrator-created records never invent an email source. Legacy
        # manual records remain readable; the current upload path requires the
        # document it was extracted from.
        # An agent's résumé goes through the same upload intake, so the same
        # rule applies: it always has the document it was read from.
        if self.source in ("manual", "upload", "agent"):
            if self.source_email is not None:
                raise ValueError("an administrator-uploaded candidate cannot have source_email")
            if self.source in ("upload", "agent") and self.resume is None:
                raise ValueError("an uploaded candidate must have a resume")
            return self

        # The website's form takes a resume when there is one and the typed
        # details when there is not, so neither a file nor an email is required.
        if self.source == "website":
            if self.source_email is not None:
                raise ValueError("a website candidate cannot have source_email")
            return self

        # WhatsApp. No source_email is expected, and inventing one would be a
        # lie on the record about where this person came from.
        #
        # The CV rule applies to a *finished* registration and not before. A
        # candidate who has answered four questions has not yet reached the one
        # that would have produced a CV, and refusing to file them for not
        # having sent it is not a policy, it is a race — they would exist in the
        # CRM only after they had already finished, which is precisely the
        # candidate nobody needed reminding about. The rule is unchanged for
        # everybody it was written for: the moment `registration.complete` is
        # true, or there is no registration state at all (every record written
        # before this existed), the requirement bites exactly as it did.
        if self.registration is not None and not self.registration.complete:
            return self

        if self.cv_required and self.resume is None:
            raise ValueError(
                "the CV policy requires a resume for this destination and job category"
            )
        return self

    def to_mongo(self) -> Dict[str, Any]:
        doc = self.model_dump(mode="python", exclude_none=True)
        doc["_id"] = doc.pop("id")
        return doc

    @classmethod
    def from_mongo(cls, doc: Dict[str, Any]) -> "CandidateRecord":
        doc = dict(doc)
        doc["id"] = doc.pop("_id")
        return cls.model_validate(doc)
