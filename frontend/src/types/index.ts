/**
 * Core type definitions for the Resume Automation & Sourcing Platform frontend.
 */

export interface WorkExperience {
  company?: string | null;
  designation?: string | null;
  start_date?: string | null;
  end_date?: string | null;
  location?: string | null;
  description?: string | null;
}

export interface Education {
  institution?: string | null;
  degree?: string | null;
  field_of_study?: string | null;
  start_date?: string | null;
  end_date?: string | null;
  grade?: string | null;
}

export interface Project {
  name?: string | null;
  description?: string | null;
  technologies?: string[];
  url?: string | null;
}

/**
 * One screening question, as it was asked and as it was answered.
 *
 * The wording travels with the answer rather than being resolved from the
 * job's current question list: an admin rewording a question must not rewrite
 * what a candidate was asked six weeks ago.
 */
export interface JobAnswer {
  question_id?: string | null;
  question?: string | null;
  answer?: string | null;
  /** "text" or "choice" — what they were offered, not what they said. */
  kind?: string | null;
  asked_at?: string | null;
}

export interface CandidateProfile {
  is_resume?: boolean;
  confidence: number;

  full_name?: string | null;
  email?: string | null;
  phone?: string | null;
  /** The full international number, where one is known. */
  phone_e164?: string | null;
  location?: string | null;
  city?: string | null;
  /** Where the candidate lives. Never where they want to work. */
  country?: string | null;

  /**
   * Where the candidate wants to work — one actual country, never a region.
   *
   * Set for WhatsApp candidates; absent for email ones, whose résumés say where
   * they have been rather than where they are headed. Kept strictly apart from
   * `country` above, so a recruiter filtering on residence does not get
   * Malaysia back for someone living in Tamil Nadu.
   */
  destination_country?: string | null;
  /**
   * Every country they would go to, in the order they ranked them.
   *
   * Filled when a recruiter captured more than one at candidate entry.
   * `destination_country` above is the first of these and remains the single
   * value every rule reads — the CV policy, the allocation balancer and the
   * job-order matcher each key on one country. This list exists so the other
   * choices survive the form.
   */
  destination_countries?: string[];
  /** What they want to do, in their own words. */
  job_preference?: string | null;
  /** The same, as a controlled value. This is what the CV policy reads. */
  job_category?: string | null;

  /** The `job_designations` row they picked — the join key. */
  job_id?: string | null;
  /**
   * That job's title, stored beside the id rather than looked up.
   *
   * A job retired or reworded months later still has to read as the job this
   * person applied for.
   */
  job_title?: string | null;
  /** The trade qualification behind the application — "ITI Electrician". */
  course_or_trade?: string | null;
  /**
   * A state, emirate or city inside the destination country.
   *
   * Sits below `destination_country` and never replaces it — the CV policy
   * reads the country and would not know what to do with "Kerala".
   */
  state_preference?: string | null;
  /**
   * When they can start, in their own words: "Immediately", "after 2 months".
   *
   * Free text on purpose. A date field would force a made-up date onto every
   * candidate who answered with a duration.
   */
  available_from?: string | null;
  /** What they said to the screening questions attached to that job. */
  job_answers?: JobAnswer[];

  skills?: string[];
  technical_skills?: string[];
  trade_skills?: string[];
  languages?: string[];

  /** Passport details, for overseas placement. Aadhaar and PAN are not stored. */
  passport_number?: string | null;
  passport_expiry?: string | null;

  work_experience?: WorkExperience[];
  education?: Education[];
  certifications?: string[];
  projects?: Project[];
  achievements?: string[];

  linkedin_url?: string | null;
  github_url?: string | null;
  portfolio_url?: string | null;

  current_company?: string | null;
  current_designation?: string | null;
  total_experience_years?: number | null;
  /**
   * Experience as a band ("1_3", "5_10") when that is how it was given.
   *
   * The WhatsApp bot offers ranges rather than a number, and turning "3_5" into
   * 4.0 would put a figure on the record the candidate never said. So the band
   * is kept as a band and `total_experience_years` stays null.
   */
  total_experience_band?: string | null;

  summary?: string | null;
  resume_summary?: string | null;
  additional_info?: Record<string, unknown>;
  raw_ocr?: Record<string, unknown> | null;
}

/**
 * Storage internals are marked optional because a list row does not carry them:
 * `GET /candidates` projects the document down to what a row displays, and only
 * `GET /candidates/{id}` returns the whole thing.
 */
export interface StoredResume {
  original_filename?: string;
  mime_type?: string;
  size?: number;
  sha256?: string;
  storage_backend?: string;
  storage_key?: string;
  extraction_method?: string;
  ocr_used?: boolean;
}

/**
 * What a document attached to a candidate is. `previous_cv` is never chosen
 * by hand — it is what a CV becomes when a newer one replaces it. Mirrors
 * `ATTACHMENT_KINDS` in app/core/models.py.
 */
export type AttachmentKind =
  | "certificate"
  | "experience_letter"
  | "passport"
  | "photo"
  | "visa"
  | "medical"
  | "offer_letter"
  | "other"
  | "previous_cv"
  | "website_resume";

/** A file a recruiter added to a candidate, or a CV that was replaced. */
export interface CandidateAttachment {
  id: string;
  kind: AttachmentKind;
  label?: string | null;
  original_filename: string;
  mime_type: string;
  size: number;
  sha256?: string;
  storage_backend?: string;
  storage_key?: string;
  uploaded_at: string;
  /** The uploader's user id. Absent on a replaced CV. */
  uploaded_by?: string | null;
  uploaded_by_name?: string | null;
}

export interface SourceEmail {
  message_id?: string;
  thread_id?: string;
  from_addr?: string;
  from_name?: string | null;
  to_addr?: string | null;
  subject?: string;
  received_date?: string | null;
}

/**
 * One candidate, as either a list row or a full record.
 *
 * A row from `GET /candidates` is a projection: identity, status, and the
 * fields the directory shows. Everything else — education, projects, the OCR
 * payload — is absent until the record is read with `getCandidate`, so treat
 * anything outside the list projection as possibly missing, and never write a
 * list row back through `updateCandidateProfile`.
 */
/**
 * How far through the WhatsApp conversation a candidate got.
 *
 * Absent on every email candidate, and on WhatsApp candidates written before
 * registrations were delivered mid-conversation. Absent means finished — a
 * record that only ever existed once it was complete.
 *
 * `complete` is the field every reader should consult before treating a blank
 * as an answer. Without it, "no passport on file" reads as "this candidate has
 * no passport" when it means "we have not asked yet".
 */
export interface RegistrationState {
  complete: boolean;
  stage?: string | null;
  status?: string | null;
  application_id?: string | null;
  language?: string | null;
  consent_at?: string | null;
  started_at?: string | null;
  updated_at?: string | null;
  completed_at?: string | null;
  outstanding_documents?: string[];
}

/** One question the bot asked, and the answer it got. */
export interface AnsweredQuestion {
  id: string;
  question: string;
  answer: string;
  /** The candidate's own wording, where they typed rather than tapped. */
  raw?: string | null;
}

export interface JobSection {
  /** The job they want, in their own words. */
  job?: string | null;
  job_category?: string | null;
  job_category_title?: string | null;
  course_or_trade?: {
    education?: string | null;
    course?: string | null;
    primary_trade?: string | null;
    primary_trade_title?: string | null;
    trade_packs?: string[];
    questions?: AnsweredQuestion[];
  } | null;
  country?: {
    preference?: string | null;
    destination_country?: string | null;
    selected?: string[];
    selected_names?: string[];
    strictness?: string | null;
    /**
     * True when the candidate said they will only go to the countries they
     * listed. The one field here that constrains what may be done with them:
     * they must not be shortlisted outside that list without being asked.
     */
    strict?: boolean;
  } | null;
  questions?: AnsweredQuestion[];
  availability?: {
    band?: string | null;
    date?: string | null;
    note?: string | null;
  } | null;
}

/**
 * One identity document as `GET /candidates/{id}/identity` serves it.
 *
 * The number is present only for an administrator — the endpoint drops
 * `aadhaar_number`, `vid` and `raw_mrz` for everybody else and leaves the
 * masked form, which is what a recruiter needs: enough to recognise the card,
 * not enough to use it.
 */
export interface IdentityDocument {
  _id?: string;
  document_type?: string;
  name?: string | null;
  aadhaar_number?: string | null;
  masked_aadhaar_number?: string | null;
  aadhaar_number_valid?: boolean | null;
  date_of_birth?: string | null;
  year_of_birth?: string | number | null;
  gender?: string | null;
  mobile_number?: string | null;
  address?: string | null;
  care_of?: string | null;
  pincode?: string | null;
  document_side?: string | null;

  passport_number?: string | null;
  surname?: string | null;
  given_names?: string | null;
  nationality?: string | null;
  issuing_country?: string | null;
  sex?: string | null;
  expiry_date?: string | null;
  date_of_issue?: string | null;
  /** The passport's own integrity test. False means the OCR misread a character. */
  check_digits_valid?: boolean | null;
  /** "visual" when read off the printed page because no MRZ could be used. */
  mrz_source?: string | null;
  confidence?: number | null;

  source?: { filename?: string | null; message_id?: string | null };
  warnings?: string[];
  updated_at?: string | null;
}

/** Which Sourcing Hub agent sent a candidate's résumé — mirrors `AgentSubmission` in app/core/models.py. */
export interface AgentSubmission {
  agent_id: string;
  /** The agency name in the Sourcing Hub. */
  agent_name?: string | null;
  /** The person at the agency who sent it. */
  contact_name?: string | null;
  phone?: string | null;
  line_id?: string | null;
  received_at?: string | null;
}

/** One job application sent through the website — mirrors `WebsiteApplication` in app/core/models.py. */
export interface WebsiteApplication {
  application_id: string;
  form: string;
  submitted_at?: string | null;
  received_at?: string | null;
  job_id?: string | null;
  job_title?: string | null;
  job_country?: string | null;
  /** What they typed on the form. The profile holds what the resume says. */
  name?: string | null;
  email?: string | null;
  phone?: string | null;
  whatsapp?: string | null;
  city?: string | null;
  state?: string | null;
  country?: string | null;
  /** Asked by the longer form only. */
  details?: {
    experience_years?: string | null;
    current_employer?: string | null;
    linkedin?: string | null;
    education?: { degree?: string | null; institution?: string | null; year?: string | null }[];
    experience?: { title?: string | null; company?: string | null; years?: string | null }[];
  } | null;
  /** An address found on the resume that is not the one they typed. */
  resume_email?: string | null;
  resume_filename?: string | null;
  /** "read", "kept", "none", "missing", or why the file could not be used. */
  resume_outcome?: string | null;
}

/** A number that reaches the candidate, and where it came from. */
export interface CandidateContact {
  value: string;
  key: string;
  sources: string[];
}

export interface CandidateRecord {
  id: string;
  /**
   * Set on list rows, which leave out `resume.storage_key`: whether a résumé
   * file is stored and can be downloaded.
   */
  resume_available?: boolean;
  /** Human-facing CRM identifier; the internal database key remains `id`. */
  candidate_code?: string;
  /**
   * Where this candidate came from. Absent on records written before the
   * WhatsApp integration, which are all email — read it as `"email"` when
   * missing rather than treating it as unknown.
   */
  source?: "email" | "whatsapp" | "manual" | "upload" | "agent" | "website";
  /** Set on a WhatsApp candidate who looks foreign: staff should check. */
  nationality_check?: { country: string; reasons?: string[] } | null;
  /** Every application this person sent through the website, oldest first. */
  website_applications?: WebsiteApplication[];
  contacts?: CandidateContact[];
  /** For `source: "agent"`: the Sourcing Hub agent who sent the résumé on WhatsApp. */
  submitted_by_agent?: AgentSubmission | null;
  /** Business WhatsApp line that received this candidate. */
  source_bot_number?: string | null;
  /** Meta's id for that line. Never shown: `useReceivingBot` turns it into a number and name. */
  source_bot_id?: string | null;
  profile: CandidateProfile;
  /**
   * Optional, because a candidate may genuinely have no CV.
   *
   * The WhatsApp bot only asks for one where the CV policy requires it, so a
   * general worker bound for Malaysia arrives with none — and that is a
   * complete record, not a broken one. Every reader must handle its absence:
   * no download button, and no invented filename standing in for a file that
   * does not exist.
   */
  resume?: StoredResume | null;
  /**
   * Certificates, letters, photos, and every CV a newer upload replaced.
   * Detail reads only — list rows leave it out.
   */
  attachments?: CandidateAttachment[];
  /**
   * Set on a save that succeeded with something worth saying — an email
   * address another candidate already holds, a CV that was already on file.
   */
  notice?: string;
  /** Absent for WhatsApp candidates — there is no email, and none is faked. */
  source_email?: SourceEmail | null;
  /** What the CV policy decided when this candidate registered. */
  cv_required?: boolean;
  cv_policy_version?: string | null;
  /** Stable WhatsApp conversation key when this record came from the bot. */
  idempotency_key?: string | null;
  email_key?: string | null;
  phone_key?: string | null;
  resume_hash?: string | null;
  status: string;
  duplicate_of?: string | null;
  raw_ocr?: Record<string, unknown> | null;
  created_at: string;
  updated_at: string;

  /**
   * When the résumé arrived and when the parser finished with it.
   *
   * Absent on records written before these were stored, which is why every
   * reader falls back to `created_at` rather than treating a missing value as
   * the epoch — an old profile would otherwise read as infinitely overdue.
   */
  ingested_at?: string | null;
  processed_at?: string | null;

  /** Which staff member owns this profile, and since when. */
  assigned_staff_id?: string | null;
  assigned_staff_name?: string | null;
  assigned_at?: string | null;
  latest_assignment_remark?: string | null;
  assignment_history?: Array<{
    from_staff_id?: string | null;
    from_staff_name?: string | null;
    to_staff_id?: string | null;
    to_staff_name?: string | null;
    by_user_id?: string | null;
    by_user_name?: string | null;
    remarks?: string;
    reason?: string;
    at: string;
  }>;

  /** Stamped once, on the owner's first open. Null means the SLA is running. */
  viewed_at?: string | null;
  evaluation_status?: EvaluationStatus | null;
  evaluation_score?: number | null;
  evaluation_notes?: string | null;
  evaluated_at?: string | null;
  /** Every verdict saved and review completed or reopened, oldest first. */
  evaluation_history?: Array<{
    at: string;
    action: "evaluated" | "completed" | "reopened" | string;
    status?: EvaluationStatus | null;
    score?: number | null;
    remarks?: string | null;
    by_user_id?: string | null;
    by_user_name?: string | null;
    by_role?: string | null;
  }>;

  /**
   * Where the candidate stands with the outside world.
   *
   * Deliberately four separate fields, mirroring the backend. `evaluation_status`
   * above is our own reviewer's verdict on the profile; these are facts about an
   * engagement with a company or associate. Merging them is what previously put
   * "selected" — a value `EvaluationStatus` does not define — into the verdict.
   */
  recruitment_status?: RecruitmentStatus | null;
  submission_target_type?: "company" | "associate" | null;
  submission_target_name?: string | null;
  submission_date?: string | null;
  job_order_id?: string | null;
  interview_status?: InterviewStatus | null;
  interview_at?: string | null;
  offer_status?: OfferStatus | null;
  /**
   * The last thing a company or associate said. Kept apart from
   * `recruitment_status` because a rejected candidate returns to "available"
   * immediately and the profile still has to show why.
   */
  last_outcome?: InterviewOutcome | null;
  last_outcome_at?: string | null;
  /** True only while an accepted offer stands. Blocks new job-order matching. */
  placement_locked?: boolean;
  recruitment_history?: RecruitmentEvent[];

  /** Which of our own offices is handling this candidate. */
  office_id?: string | null;
  office_name?: string | null;

  /**
   * The WhatsApp conversation's own two sections.
   *
   * `job` is what the agency decides on — what the candidate can do, where they
   * will go and whether that is negotiable, and when they can start. It is
   * separate from `profile` because a profile is what is true about a person
   * and this is what is true about their application.
   */
  registration?: RegistrationState | null;
  job?: JobSection | null;
}

/**
 * Where an identity document came from — which file, off which pages.
 *
 * A passport read out of page 54 of a 60-page application bundle is a different
 * claim from one that arrived as its own scan, and a documentation officer
 * checking a misread number needs to know which page to open.
 */
export interface IdentityDocumentSource {
  provider?: string;
  account_id?: string;
  message_id?: string;
  attachment_id?: string;
  filename?: string;
  sha256?: string;
  pages?: number[];
}

/**
 * The scan itself, where one is stored against the record.
 *
 * A document read out of an application bundle has no block of its own — the
 * pages in `source` are what it is, and the server cuts them out of the stored
 * bundle when somebody asks. A document that arrived as its own upload has
 * this. Either way the download is the same call; this only says what the file
 * will turn out to be called.
 *
 * No storage key. The server never sends one.
 */
export interface IdentityDocumentFile {
  filename?: string;
  mime_type?: string;
  size?: number;
  sha256?: string;
}

/**
 * One Aadhaar card as the OCR service read it.
 *
 * `aadhaar_number` and `vid` are served to administrators only — every other
 * caller gets `masked_aadhaar_number` and nothing else, so a recruiter's
 * browser never holds the full number. Treat both as possibly absent.
 */
export interface AadhaarRecord {
  _id?: string;
  document_type?: string;
  candidate_id?: string | null;
  name?: string | null;
  /** Administrators only. */
  aadhaar_number?: string | null;
  /** Always present — "XXXXXXXX9017". */
  masked_aadhaar_number?: string | null;
  /** The card's own checksum. False means the OCR misread a digit. */
  aadhaar_number_valid?: boolean | null;
  date_of_birth?: string | null;
  year_of_birth?: string | number | null;
  gender?: string | null;
  mobile_number?: string | null;
  address?: string | null;
  care_of?: string | null;
  pincode?: string | null;
  /** Administrators only. */
  vid?: string | null;
  enrollment_id?: string | null;
  document_side?: string | null;
  /**
   * Problems that want a human: a field the service could not read, a check
   * that did not pass. Safe to surface in warning styling — it no longer
   * carries the recovery log, which lives in `extraction_notes`.
   */
  warnings?: string[];
  /**
   * What the OCR service had to do to read the document, all of it successful
   * — a page straightened, an MRZ located, fields rescued by a second look.
   * Provenance, not a problem: never style this as a warning.
   */
  extraction_notes?: string[];
  source?: IdentityDocumentSource;
  /**
   * Whether there is a scan behind this row that this caller may download.
   *
   * Answered by the server, not guessed at here: it turns on facts the browser
   * does not have — whether a bundle is still in storage, and whether an
   * Aadhaar may be served to whoever is signed in. A button that can only 404
   * tells a recruiter something untrue.
   */
  file_available?: boolean;
  file?: IdentityDocumentFile;
  created_at?: string;
  updated_at?: string;
}

/** One passport as the OCR service read it, MRZ first. */
export interface PassportRecord {
  _id?: string;
  document_type?: string;
  candidate_id?: string | null;
  passport_number?: string | null;
  surname?: string | null;
  given_names?: string | null;
  nationality?: string | null;
  issuing_country?: string | null;
  date_of_birth?: string | null;
  sex?: string | null;
  expiry_date?: string | null;
  date_of_issue?: string | null;
  personal_number?: string | null;
  /**
   * The MRZ's own integrity test. False means a character was misread — worth
   * showing, never worth silently trusting.
   */
  check_digits_valid?: boolean | null;
  mrz_source?: string | null;
  /** Administrators only. */
  raw_mrz?: string | null;
  confidence?: number | null;
  /** Read off the printed page rather than the MRZ — carries place of issue. */
  printed_fields?: Record<string, unknown> | null;
  /**
   * Problems that want a human: a field the service could not read, a check
   * that did not pass. Safe to surface in warning styling — it no longer
   * carries the recovery log, which lives in `extraction_notes`.
   */
  warnings?: string[];
  /**
   * What the OCR service had to do to read the document, all of it successful
   * — a page straightened, an MRZ located, fields rescued by a second look.
   * Provenance, not a problem: never style this as a warning.
   */
  extraction_notes?: string[];
  source?: IdentityDocumentSource;
  /**
   * Whether there is a scan behind this row that this caller may download.
   *
   * Answered by the server, not guessed at here: it turns on facts the browser
   * does not have — whether a bundle is still in storage, and whether an
   * Aadhaar may be served to whoever is signed in. A button that can only 404
   * tells a recruiter something untrue.
   */
  file_available?: boolean;
  file?: IdentityDocumentFile;
  created_at?: string;
  updated_at?: string;
}

/** Everything `GET /candidates/{id}/identity` found for one candidate. */
export interface IdentityDocuments {
  candidate_id: string;
  aadhaar: AadhaarRecord[];
  passport: PassportRecord[];
}

/** Curated result returned after manual entry and any optional OCR. */
export interface CandidateUploadResponse {
  candidate: CandidateRecord;
  identity: {
    aadhaar: AadhaarRecord[];
    passport: PassportRecord[];
  };
  processed: Array<"resume" | "aadhaar" | "passport">;
  ocr_provider: "VeriIS" | "manual";
}

/** Mirrors EVALUATION_STATUSES in app/core/models.py. */
/**
 * Where a candidate is in the external pipeline. Mirrors `RECRUITMENT_STATUSES`
 * in `app/core/models.py`; the two must be changed together.
 */
export type RecruitmentStatus =
  | "available"
  | "submitted_to_company"
  | "submitted_to_associate"
  | "interviewing"
  | "interview_completed"
  | "selected"
  | "on_hold"
  | "offer_issued"
  | "offer_accepted";

export type InterviewStatus = "pending" | "scheduled" | "completed" | "unavailable";

export type OfferStatus = "issued" | "accepted" | "declined";

export type InterviewOutcome = "selected" | "on_hold" | "rejected" | "offer_declined";

/**
 * Mapped Candidates: the gated steps after a candidate is mapped to a job
 * order. Mirrors `STAGES` in `app/mapping_pipeline.py`; the two must be changed
 * together, and the backend is the authority on which step may be answered.
 */
export type MappingStageKey = "resume" | "interview" | "selection" | "offer" | "visa" | "travel";

/**
 * Where one step stands. `current` may already hold a partial answer — a resume
 * not submitted yet, a medically unfit result — that does not open the next.
 */
export type MappingStageState = "passed" | "skipped" | "current" | "failed" | "locked";

/** One recorded answer. Which fields are present depends on the step. */
export interface MappingStageEntry {
  answer?: string;
  skipped?: boolean;
  /** Read from the recruitment pipeline rather than answered on this screen. */
  derived?: boolean;
  notes?: string;
  at?: string;
  actor_id?: string;
  actor_name?: string;
  interview_at?: string | null;
  stamping?: "completed" | "pending";
  medical?: "fit" | "unfit" | "pending";
  travel_date?: string;
  travel_time?: string;
  flight_number?: string;
  airline?: string;
}

export interface MappingStageView {
  key: MappingStageKey;
  label: string;
  state: MappingStageState;
  entry: MappingStageEntry | null;
  /** Whether the gate is open for an answer. Role rules (skipping) are separate. */
  answerable: boolean;
}

export interface MappingView {
  job_order_id: string | null;
  status: "in_progress" | "completed" | "closed";
  /** The step being worked; null once completed or closed. */
  current_stage: MappingStageKey | null;
  closed: { stage: MappingStageKey; reason: string; at: string; by?: string | null } | null;
  stages: MappingStageView[];
}

/** The slice of a job order a mapped row carries — enough to name it. */
export interface MappedJobOrder {
  id: string;
  title?: string;
  client?: string;
  destinationCountry?: string;
  status?: string;
  designation?: string;
  headcount?: number;
  dueDate?: string;
  /** The order was deleted after the candidate was mapped to it. */
  missing?: boolean;
}

/** A candidate list row with the order it is mapped to and its steps. */
export interface MappedCandidateRow extends CandidateRecord {
  job_order: MappedJobOrder;
  mapping: MappingView;
}

/** The body of `POST /mapping/candidates/{id}/stages/{stage}`. */
export interface MappingStagePayload {
  skip?: boolean;
  answer?: string;
  notes?: string;
  interview_at?: string | null;
  stamping?: string;
  medical?: string;
  travel_date?: string;
  travel_time?: string;
  flight_number?: string;
  airline?: string;
}

/** One movement in the pipeline, appended and never rewritten. */
export interface RecruitmentEvent {
  type: "submitted" | "unsubmitted" | "interview" | "outcome" | "offer" | "mapping" | string;
  /** For `mapping` events: which step was answered or skipped. */
  stage?: MappingStageKey;
  at: string;
  actor_id?: string | null;
  actor_name?: string | null;
  status?: string | null;
  notes?: string | null;
  target_type?: "company" | "associate" | null;
  target_name?: string | null;
  job_order_id?: string | null;
  interview_at?: string | null;
  returned_to_pool?: boolean;
}

/** One of our own branches, as a managed row rather than a typed string. */
export interface Office {
  id: string;
  name: string;
  country?: string;
  active: boolean;
}

export type EvaluationStatus =
  | "pending"
  | "shortlisted"
  | "interviewing"
  | "rejected"
  | "on_hold"
  | "hired"
  /** Staff rang and the candidate did not pick up; due again after 24 hours. */
  | "callback";

export const EVALUATION_STATUSES: EvaluationStatus[] = [
  "pending",
  "shortlisted",
  "interviewing",
  "rejected",
  "on_hold",
  "hired",
  "callback",
];

/** One quick-fill button on the login screen. */
export interface DemoAccount {
  role: string;
  label: string;
  description: string;
  email: string;
  password: string;
}

export interface StaffMember {
  id: string;
  /** Human-facing roster identifier; separate from the account/database key. */
  staff_code?: string;
  email: string;
  name: string;
  role: string;
  /** Expertise terms the balancer matches against a candidate's skills. */
  keywords: string[];
  /** Free text, and optional — an account created before the field existed
      has none, and no format is imposed on the ones that do. */
  phone?: string;
  /** Payroll branch as typed in User Management; empty when none was. */
  branch?: string;
  /** The branch the account works from: typed branch, else its desk's. */
  effective_branch?: string;
  /** Candidate desk this account works: "singapore_malaysia" or "general". */
  desk?: string;
  active: boolean;
}

/** One row of the admin's workload matrix. */
export interface StaffWorkloadRow extends StaffMember {
  assigned: number;
  evaluated: number;
  unviewed: number;
  pending: number;
  /** Percentage, precomputed server-side so the bar cannot divide by zero. */
  progress: number;
}

export interface StaffWorkloadResponse {
  /** Staff and manager rows, including deactivated accounts with retained work. */
  items: StaffWorkloadRow[];
  /**
   * Every staff or manager account id on the roster, deactivated included.
   * The server uses this same list to distinguish retained ownership from a
   * genuinely deleted owner when calculating `totals.orphaned`.
   */
  roster_ids?: string[];
  totals: {
    staff: number;
    assigned: number;
    evaluated: number;
    unassigned: number;
    /** Profiles still pointing at a deleted account — only a rebalance clears these. */
    orphaned: number;
  };
}

/**
 * One row of the bell's feed.
 *
 * Stored server-side rather than derived from the socket, so it is still there
 * after a logout, a restart, or an allocation that happened while nobody was
 * looking — which is most of them.
 */
export interface NotificationRecord {
  id: string;
  type: "candidate_assigned" | "candidate_ingested" | "sla_alert" | string;
  title: string;
  message: string;
  candidate_id?: string | null;
  candidate_name?: string | null;
  created_at?: string;
  read: boolean;
}

export interface SlaAlert {
  id?: string;
  candidate_id: string;
  candidate_name?: string;
  full_name?: string;
  assigned_staff_id?: string | null;
  assigned_staff_name?: string | null;
  assigned_at?: string | null;
  hours_overdue: number;
  /** Which half of the SLA failed. */
  reason?: "unviewed" | "unevaluated";
  status?: "active" | "resolved";
  created_at?: string;
}

export interface RebalanceResult {
  status: string;
  moved: number;
  unchanged: number;
  locked: number;
  total?: number;
  staff_counts: Record<string, { name: string; assigned: number }>;
}

/**
 * What re-homing stranded profiles did.
 *
 * Distinct from a rebalance because it is the only thing that can clear an
 * orphan: every orphan carries a verdict, and a rebalance is defined by
 * refusing to move profiles that do.
 */
export interface RehomeResult {
  status: string;
  rehomed: number;
  remaining: number;
  detail?: string;
}

/** What deleting a staff account did with the queue it was holding. */
export interface DeleteStaffResult {
  status: string;
  id: string;
  /** Unviewed profiles handed straight to the least-loaded remaining staff. */
  reallocated: number;
  /** Reviewed ones left pointing at the deleted account, awaiting a re-home. */
  orphaned: number;
}

export interface CandidateListResponse {
  total: number;
  count: number;
  items: CandidateRecord[];
  /** On the first page of a whole list: where to ask for changes from. */
  cursor?: string | null;
}

export interface PollAttachmentResult {
  filename: string;
  status: string;
  candidate_id?: string | null;
  detail?: string | null;
}

export interface PollMessageResult {
  message_id: string;
  status: string;
  reason?: string | null;
  attachments: PollAttachmentResult[];
}

export interface PollSummary {
  fetched: number;
  processed: number;
  skipped: number;
  /** Emails belonging to a candidate the user deleted — deliberately not re-ingested. */
  suppressed?: number;
  errors: number;
  ingested_candidates: number;
  results?: PollMessageResult[];
  skipped_reason?: string;
}

export interface AuthUser {
  id: string;
  /** Present for staff accounts. */
  staff_code?: string | null;
  email: string;
  name: string;
  role: string;
  profile_photo?: string | null;
  /** Personal mobile number recorded on this account, when configured. */
  phone?: string;
  /**
   * The pages this account may reach: its role's floor plus whatever an admin
   * granted it. Computed by the API so the browser never has to reimplement the
   * role rules to draw a menu.
   *
   * Optional because a session issued before permissions existed has no such
   * list, and the rail falls back to the per-item roles in that case.
   */
  pages?: string[];
  /** Only the granted half, for the permission screen's checkboxes. */
  page_grants?: string[];
  /** High-impact actions granted separately from navigation access. */
  action_grants?: string[];
  /** Effective high-impact actions, including role defaults. */
  actions?: string[];
}

export interface WhatsAppChatTurn {
  direction: "inbound" | "outbound";
  wamid?: string;
  type: "text" | "image" | "document" | "audio" | "video" | "template" | "interactive" | "other";
  text?: string;
  replyId?: string;
  filename?: string;
  mimeType?: string;
  step?: string;
  shadowed?: boolean;
  error?: string;
  at: string;
}

export interface WhatsAppChatSession {
  _id?: string;
  open?: true;
  startedAt: string;
  lastAt: string;
  endedAt?: string;
  turnCount: number;
  turns: WhatsAppChatTurn[];
}

export interface WhatsAppChatResponse {
  available: boolean;
  reason?: "not_whatsapp" | "not_found";
  wa_id?: string;
  sessions: WhatsAppChatSession[];
}

/** Who a sourcing relationship is with. */
export type SourcingType = "agent" | "association" | "client";

/** One person the agency can contact at a sourcing partner. */
export interface SourcingContact {
  name: string;
  phone: string;
  email: string;
}

/**
 * One party in the sourcing network, as it round-trips through the API.
 *
 * Same story as `JobOrderRecord`: `POST /sourcing-clients` stores what it is
 * given, so the screen's shape is the contract. The snake-case interface that
 * used to stand here described a record the app has never written.
 */
/** One choice in an agent's "Job destination countries", and the countries it covers. */
export interface DestinationGroup {
  name: string;
  countries: string[];
}

export interface SourcingClientRecord {
  id: string;
  name: string;
  type: SourcingType;
  contact: string;
  phone: string;
  email: string;
  date: string;
  status: "ACTIVE" | "PENDING" | "INACTIVE";
  industryOrCategory?: string;
  regNo?: string;
  address?: string;
  country?: string;
  /**
   * Agents only: the destinations they recruit for — the groups in
   * `DestinationGroup` ("Singapore", "Malaysia", "Mauritius", "GCC countries",
   * "Europe").
   * A group covers every country in it. A new job order is sent on WhatsApp
   * only to agents who cover its destination country (or list "Any country");
   * an agent with none listed is sent nothing. Agents saved before the groups
   * may still hold single countries, which match exactly.
   */
  destinationCountries?: string[];
  /**
   * Agents only: the staff member who handles this agent. Required on a new
   * agent. Their name and number are the contact on every job order sent to
   * the agent on WhatsApp, and the bot points the agent to them.
   */
  handlingStaff?: StaffContact;
  /**
   * All known contacts, with the primary contact first. The three top-level
   * contact fields above mirror that first entry for older API consumers.
   */
  contacts?: SourcingContact[];
}

/**
 * A manpower requirement raised by an agent, as `GET /b2b-enquiries` returns it.
 *
 * Snake-case throughout because that is what the API sends; nothing is mapped
 * on the way in. The fields are optional-by-omission rather than by design —
 * the backend writes every one of them on every insert, and they are marked
 * optional here only so a record stored by an earlier build still type-checks.
 */
export interface B2BEnquiryRecord {
  id: string;
  source: "whatsapp" | "manual" | "website" | string;
  status: "new" | "reviewing" | "converted" | "closed" | string;

  /** Who raised it. */
  party_type: "agent" | "association" | "client" | "unspecified" | string;
  company_name?: string;
  contact_name: string;
  phone?: string;
  phone_e164?: string;
  email?: string;
  country?: string;
  city?: string;

  /** What they asked for. `requirement` is their own words and is the field a
   *  recruiter reads first; everything below it is what the bot managed to
   *  pull out of the conversation. */
  requirement?: string;
  job_title?: string;
  job_id?: string;
  /** Absent rather than 0 when they did not give a number — see the backend's
   *  `_coerce_headcount`, which refuses to invent one. */
  headcount?: number | null;
  destination_country?: string;
  salary_budget?: string;
  experience_required?: string;
  skills?: string[];
  needed_by?: string;
  notes?: string;

  /** The files the WhatsApp bot collected, by kind: `company_certificate`,
   *  `aadhaar_front`, `aadhaar_back`, `id_proof`. Absent on older records. */
  documents?: Record<string, { filename?: string; mime_type?: string; size?: number; received_at?: string }>;

  /** The Sourcing Hub record this sender was matched to, when they are already
   *  on file. Advisory — a display label, never an account link. */
  sourcing_client_id?: string | null;
  sourcing_client_name?: string;
  wa_user_id?: string;

  /** Who has to deal with it. Requests from the website only; the others have no owner. */
  assigned_staff_id?: string | null;
  assigned_staff_name?: string | null;
  assigned_at?: string | null;

  /** What the agency did about it. */
  converted_job_order_id?: string | null;
  handled_by?: string;
  handled_at?: string | null;
  received_at?: string;
  updated_at?: string;
}

export type GeneralQueryStatus = "new" | "in_progress" | "closed";

/** A question sent through the website, as `GET /general-queries` returns it. */
export interface GeneralQueryRecord {
  id: string;
  status: GeneralQueryStatus;
  type: "general" | "employer_partnerships" | "job_seeker" | "visa" | string;
  /** Text fields are "" when the visitor was not asked or did not say. */
  name: string;
  email: string;
  phone: string;
  whatsapp: string;
  city: string;
  state: string;
  country: string;
  message: string;
  looking_for: string;
  assigned_staff_id: string | null;
  assigned_staff_name: string | null;
  remarks: { id: string; text: string; author_name: string; created_at: string }[];
  received_at: string;
}

/**
 * A vacancy the agency is working, exactly as it round-trips through the API.
 *
 * `POST /job-orders` stores the object it is given and returns it unchanged, so
 * this shape is the contract — there is no server-side model to disagree with.
 * It lived in `screens/JobOrders.tsx` while a *different*, unused definition sat
 * here claiming snake-case fields the app never wrote; the two could not both
 * be right, and the one the screens actually use is this one.
 */
export interface JobOrderRecord {
  id: string;
  title: string;
  client: string;
  /** Country where the people hired for this requisition will work. */
  destinationCountry?: string;
  headcount: number;
  salary: string;
  skills: string[];
  description?: string;
  dueDate: string;
  status: "OPEN" | "IN PROGRESS" | "FILLED" | "CLOSED";
  minExperience?: string;
  minAge?: number;
  maxAge?: number;
  industry?: string;
  designation?: string;
  fulfilledCount?: number;
  shortlistedCandidateIds?: string[];
  rejectedCandidateIds?: string[];
  /** Shortlisted candidates already submitted to this order's client. */
  submittedCandidateIds?: string[];
  /**
   * The job poster: `/public/job-posters/…` from `uploadJobOrderPosterAPI`, or
   * an absolute URL. Required on a new order — agents get it on WhatsApp, and
   * it is the website card's picture. Older orders kept it in `website.posterUrl`.
   */
  posterUrl?: string;
  /**
   * Legacy: who an order was assigned to before staff moved to agents. New
   * orders have none; each agent's own staff member (`handlingStaff` on their
   * Sourcing Hub record) is the contact on the WhatsApp message instead.
   */
  assignedStaff?: JobOrderStaff;
  /** How the order appears on the website's Current Jobs page. */
  website?: JobOrderWebsite;
  /** Who may apply, the process, the money, and the paperwork — see `JobOrderTerms`. */
  terms?: JobOrderTerms;
  /** "Don't send to agents" was ticked: no agent is messaged about this order. */
  skipAgents?: boolean;
}

export type JobOrderStatus = JobOrderRecord["status"];

/**
 * A staff member as the staff dropdowns offer them (`GET /job-orders/assignees`).
 * The name and phone are kept on the record as they were when assigned, so it
 * still says who had it if the account later changes or goes.
 */
export interface StaffContact {
  id: string;
  name: string;
  phone: string;
}

/** The older name, from when job orders had a staff member. */
export type JobOrderStaff = StaffContact;

export type JobOrderGender = "Male & Female" | "Male" | "Female";

/**
 * The terms an order is offered on, as recruiters post it to agents ("Male &
 * Female, process time 6-8 months, Ref B2B 4.9 with Ticket").
 *
 * Sent to agents with the WhatsApp broadcast (`app/agent_whatsapp.py`). None of
 * it goes on the public website: the B2B rate is for agents.
 */
export interface JobOrderTerms {
  gender?: JobOrderGender;
  /** Selection to deployment, e.g. "6-8 months". */
  processTime?: string;
  /** The rate quoted to B2B agents, e.g. "4.9 with Ticket". */
  b2bRate?: string;
}

/**
 * The public card for a job order on adiragroups.com — see `app/website_jobs.py`.
 *
 * Only what is here, plus the title, destination, salary and experience, goes
 * public. The client and the remarks (which go to agents) never do.
 */
export interface JobOrderWebsite {
  /** `true` lists the order on the website while it is open. Anything else keeps it off. */
  show?: boolean;
  /** Where older orders kept the poster; it is now `JobOrderRecord.posterUrl`. Read only. */
  posterUrl?: string;
  city?: string;
  /** The tag on the card ("Piping"). Falls back to the industry. */
  category?: string;
  jobType?: JobOrderWebsiteType;
  /** Public text for the card. The order's `description` is the remarks agents get, never shown here. */
  description?: string;
}

export type JobOrderWebsiteType = "Full time" | "Contract" | "Part time" | "Remote";

// --------------------------------------------------------------------------- //
//  Candidate matching — mirrors app/matching/api.py
//
//  Computed by the server from the live records: no model, nothing to start,
//  nothing to wait for. `score` is a matching score, 0-100: how well the
//  evidence on file meets the order. It is never a probability of being hired,
//  and the screens must not present it as one.
// --------------------------------------------------------------------------- //
/** `not_a_fit`: the order names a trade and the record shows a different one. Sorted last. */
export type MatchCategory = "strong_match" | "potential_match" | "manual_review" | "low_match" | "ineligible" | "not_a_fit";
export type MatchEligibility = "met" | "not_met" | "unverified" | "no_mandatory";
export type MatchReviewStatus = "pending" | "shortlisted" | "rejected" | "manual_review";
export type MatchDocumentsBand = "ready" | "partial" | "not_ready";

export interface MatchRequirementSpec {
  key: string;
  label: string;
  kind: "mandatory" | "preferred";
  value: string;
  source: string;
}

export interface MatchingState {
  active: boolean;
  inactive_reason: string | null;
  spec: { required_skills: string[]; requirements: MatchRequirementSpec[]; [key: string]: unknown };
  /** Everyone not yet submitted, as ranked for this order. */
  pool: number;
  counts: Record<MatchCategory, number>;
  category_labels: Record<MatchCategory, string>;
}

export interface MatchResultRow {
  candidate_id: string;
  candidate_code: string | null;
  name: string;
  designation: string;
  experience_years: number | null;
  experience_band: string;
  score: number;
  category: MatchCategory;
  category_label: string;
  matched_skills: string[];
  /** Half credit: some of the skill's words, or its trade, are on record. */
  related_skills: string[];
  skills_without_evidence: string[];
  unverified_requirements: string[];
  failed_requirements: string[];
  eligibility: MatchEligibility;
  documents: { band: MatchDocumentsBand; value: number; label: string };
  review: { status: MatchReviewStatus; note: string; by_name: string | null; at: string | null };
}

export interface MatchResultsPage {
  total: number;
  unfiltered_total: number;
  page: number;
  page_size: number;
  items: MatchResultRow[];
}

export interface MatchComponent {
  key: string;
  weight: number;
  value: number | null;
  applicable: boolean;
  unknown: boolean;
  /** What the record showed, in a sentence. */
  detail: string;
}

export interface MatchExplanation extends MatchResultRow {
  score_label: string;
  components: MatchComponent[];
  requirements: { key: string; label: string; status: "satisfied" | "not_satisfied" | "unknown"; source: string; detail: string }[];
  reasons: string[];
  evidence: { requirement: string; field: string; excerpt: string }[];
  spec_requirements: MatchRequirementSpec[];
  scoring_version: string;
  review_history: { status: MatchReviewStatus; note: string; by_name: string | null; at: string }[];
}
