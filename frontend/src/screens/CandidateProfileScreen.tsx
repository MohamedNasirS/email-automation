"use client";

import React, { useEffect, useMemo, useState, type ReactNode } from "react";
import {
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  CheckCircle2,
  Download,
  Edit3,
  FolderGit2,
  History,
  IdCard,
  Link as LinkIcon,
  Loader2,
  Mail,
  MapPin,
  MessageSquareText,
  Phone,
  ShieldCheck,
  Plane,
  RotateCcw,
  Star,
  X,
} from "lucide-react";

import { useModalFocus } from "@/components/ui/useModalFocus";

import {
  agentSourceLabel,
  flattenExtras,
  formatExtraValue,
  highestQualificationOf,
  humanizeKey,
  industryOf,
  isBlankValue,
  toBullets,
  toEditableState,
} from "@/lib/candidateProfile";
import {
  type AnsweredQuestion,
  type IdentityDocument,
  getCandidateIdentity,
  getCandidateWhatsAppChat,
  identityFileUrl,
  resumeDownloadUrl,
  type AadhaarRecord,
  type CandidateRecord,
  type CandidateReadContext,
  type EvaluationStatus,
  type IdentityDocuments,
  type PassportRecord,
  type WebsiteApplication,
  type WhatsAppChatResponse,
} from "@/lib/api";
import { saveFile } from "@/lib/download";
import { useReceivingBot } from "@/lib/whatsappLines";
import { formatDateFull, initialsOf } from "@/lib/format";

/**
 * "Download scan" on one identity row.
 *
 * A profile can carry two passports and an Aadhaar, so each row gets its own
 * button bound to its own record id — the id is what decides which document
 * the API serves.
 *
 * Rendered only when the server said `file_available`. That flag is not a
 * cosmetic hint — an Aadhaar scan is refused outright to anyone who is not an
 * administrator, because the card is the number the row above it masks.
 */
function ScanDownload({
  candidateId,
  documentType,
  recordId,
  readContext,
}: {
  candidateId: string;
  documentType: "aadhaar" | "passport";
  recordId: string;
  readContext?: CandidateReadContext;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const click = async () => {
    setError(null);
    setBusy(true);
    try {
      await saveFile(
        identityFileUrl(candidateId, documentType, recordId, readContext),
        `${documentType}.pdf`,
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : `Could not download the ${documentType} scan.`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <span className="cprof-doc-action">
      <button type="button" className="cprof-doc-download" onClick={click} disabled={busy}>
        {busy ? <Loader2 size={13} className="icon-spin" /> : <Download size={13} />}
        {busy ? "Downloading…" : "Download scan"}
      </button>
      {/* Beside the button rather than at the top of the screen: the message is
          about this document, and a profile carrying three of them would
          otherwise say "the scan could not be downloaded" about no one in
          particular. */}
      {error && <span className="cprof-doc-download-error">{error}</span>}
    </span>
  );
}

/** What became of the resume sent with a website application, in plain words. */
function resumeOutcome(application: WebsiteApplication): string {
  switch (application.resume_outcome) {
    case "read":
      return "Read into this profile";
    case "kept":
      return "Kept with their documents";
    case "missing":
      return "The website no longer had the file";
    case "none":
    case undefined:
    case null:
      return "None sent";
    default:
      return "Kept with their documents; it could not be read";
  }
}

const CONTACT_SOURCES: Record<string, string> = {
  website: "typed on the website",
  whatsapp: "their WhatsApp",
  resume: "on their resume",
};

/** "Typed on the website, on their resume" */
function contactSource(sources: string[]): string {
  const text = sources.map((source) => CONTACT_SOURCES[source] ?? source).join(", ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/** The same number is written with and without a country code. */
const lastDigits = (value?: string | null) => (value ?? "").replace(/\D/g, "").slice(-10);

const joined = (parts: (string | null | undefined)[]) => parts.filter(Boolean).join(", ");

/** What the applicant typed on the form, as label and value. */
function typedDetails(application: WebsiteApplication): [string, string | null | undefined][] {
  const details = application.details ?? {};
  return [
    ["Name", application.name],
    ["Email", application.email],
    ["Phone", application.phone],
    ["WhatsApp", application.whatsapp],
    ["City", application.city],
    ["State", application.state],
    ["Country", application.country],
    ["Years of experience", details.experience_years],
    ["Current employer", details.current_employer],
    ["LinkedIn", details.linkedin],
    ...(details.education ?? []).map(
      (e): [string, string] => ["Education", joined([e.degree, e.institution, e.year])],
    ),
    ...(details.experience ?? []).map(
      (e): [string, string] => ["Work experience", joined([e.title, e.company, e.years])],
    ),
  ];
}

/**
 * Every job they applied for on the website, newest first, with what they typed.
 *
 * The profile above is what the resume says. The form can differ: a new number,
 * another address, a fuller name. A recruiter compares the two here.
 */
function WebsiteApplications({
  candidate,
  primaryPhone,
  primaryEmail,
}: {
  candidate: CandidateRecord;
  primaryPhone: string;
  primaryEmail: string;
}) {
  const applications = [...(candidate.website_applications ?? [])].reverse();
  if (applications.length === 0) return null;

  const shown = new Set([primaryPhone, ...applications.flatMap((a) => [a.phone, a.whatsapp])].map(lastDigits));
  const otherNumbers = (candidate.contacts ?? []).filter((contact) => !shown.has(lastDigits(contact.value)));
  const onProfile = (email?: string | null) =>
    (email ?? "").trim().toLowerCase() === primaryEmail.trim().toLowerCase();

  return (
    <section className="cprof-card">
      <h3 className="cprof-card-title">Website applications</h3>
      <div className="cprof-qa">
        {applications.map((application) => {
          const sent = application.submitted_at || application.received_at;
          const job = joined([application.job_title, application.job_country]);
          const typed = typedDetails(application).filter(([, value]) => !isBlankValue(value));
          return (
            <div key={application.application_id} className="cprof-qa-row">
              <p className="cprof-qa-answer cprof-web-job">{job || "No particular job"}</p>
              <div className="cprof-facts">
                <Fact label="Sent" value={sent ? formatDateFull(new Date(sent)) : null} />
                <Fact label="Resume" value={resumeOutcome(application)} />
                <Fact
                  label="Email on the resume"
                  value={onProfile(application.resume_email) ? null : application.resume_email}
                />
              </div>
              {typed.length > 0 && (
                <>
                  <p className="cprof-subhead">Details entered on the website</p>
                  <div className="cprof-facts">
                    {typed.map(([label, value], index) => (
                      <Fact key={`${label}-${index}`} label={label} value={value} />
                    ))}
                  </div>
                </>
              )}
            </div>
          );
        })}
      </div>
      {otherNumbers.length > 0 && (
        <>
          <p className="cprof-subhead">Other numbers</p>
          <div className="cprof-facts">
            {otherNumbers.map((contact) => (
              <Fact
                key={contact.key}
                label={contactSource(contact.sources)}
                value={contact.value}
              />
            ))}
          </div>
        </>
      )}
    </section>
  );
}

/** What a reviewer records against a profile. */
export interface Verdict {
  status: EvaluationStatus;
  score: number | null;
  /** Staff-authored remarks stored with the candidate's evaluation. */
  remarks: string | null;
}

/**
 * Turns this screen from a read-only profile into a review station.
 *
 * Passed only in the staff workspace. Its presence is the whole difference
 * between the two uses of this screen: with it, the verdict suite is live and
 * sits alongside the résumé; without it, the stored verdict is shown as a
 * read-only card and nothing on the screen can change the record.
 *
 * The evidence and the judgement have to be on one screen — that is the point.
 * A reviewer scrolling a résumé in one place and recording a decision in
 * another is being asked to hold the résumé in their head.
 */
export interface EvaluationSuite {
  saving: boolean;
  /** Staff can continue through their queue; admins save the current record only. */
  allowAdvance?: boolean;
  /** The next profile waiting for a verdict (unopened first), for the advance button. */
  nextName?: string | null;
  /** `complete` also marks the review completed once the verdict is saved. */
  onSave: (verdict: Verdict, advance: boolean, complete?: boolean) => void;
}

interface CandidateProfileScreenProps {
  candidate: CandidateRecord;
  verifying?: boolean;
  onBack?: () => void;
  backLabel?: string;
  readContext?: CandidateReadContext;
  /** Opens the separate edit screen; the profile itself remains read-only. */
  onEdit?: () => void;
  /** Return an admin-verified profile to the review queue. */
  onUnverify?: (candidateId: string) => void;
  /** Supplied to users who may add candidate remarks and record a verdict. */
  evaluation?: EvaluationSuite;
  /**
   * The recruitment pipeline panel, when this account can see it.
   *
   * Passed in already constructed rather than assembled here: the countries,
   * offices and staff roster it needs are page-level data, and this screen has
   * no business fetching them.
   */
  recruitment?: ReactNode;
  /**
   * The CV and attachments panel, built by the page for the same reason as
   * `recruitment`: who may upload is decided there, from the session.
   */
  documents?: ReactNode;
  /**
   * The "Call back" section (`CandidateCallback`): schedule, reschedule or close
   * a call back, and the calls logged with this candidate's number. Built by
   * the page, which knows who may change it.
   */
  callbackPanel?: ReactNode;
}

const STATUS_CHOICES: { value: EvaluationStatus; label: string }[] = [
  { value: "shortlisted", label: "Shortlisted" },
  { value: "interviewing", label: "Interviewing" },
  { value: "rejected", label: "Rejected" },
];

/**
 * Verdicts that are recorded but not offered as a button. "callback" is what the
 * phone records for a call nobody picked up; scheduling a call back from the
 * CRM is its own section of the profile now, not a verdict.
 */
const OTHER_VERDICT_LABELS: Record<string, string> = {
  callback: "No answer, call back",
};

/** "follow_up_needed" → "Follow up needed", for codes with no label of their own. */
function sentenceCase(code: string): string {
  const words = code.replace(/[_-]+/g, " ").trim().toLowerCase();
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : "";
}

/** A stored verdict status as the reviewer chose it, not as the database spells it. */
function verdictLabel(status?: string | null): string {
  if (!status || status === "pending") return "Pending";
  return (
    STATUS_CHOICES.find((choice) => choice.value === status)?.label
    ?? OTHER_VERDICT_LABELS[status]
    ?? sentenceCase(status)
  );
}

/**
 * One label/value pair, or nothing when the value is blank.
 *
 * "N/A" against six labels reads as six findings — the reader has to check each
 * one to learn the resume said nothing about any of them. Omitting the row says
 * the same thing at a glance. Both cells are direct children of `.cprof-facts`
 * so the grid keeps its columns.
 */
function Fact({ label, value }: { label: string; value?: string | null }) {
  if (isBlankValue(value)) return null;
  return (
    <>
      <div className="cprof-fact-label">{label}</div>
      <div className="cprof-fact-value">{(value ?? "").trim()}</div>
    </>
  );
}

/**
 * How long a passport has left, as a recruiter needs to hear it.
 *
 * Overseas placement turns on this: a passport that expires inside the
 * deployment window is a stopped application, and the number on the card does
 * not say that by itself. Returns null when the date is not one this can read —
 * MRZ dates arrive in more than one shape, and guessing at an unparseable one
 * would be worse than saying nothing.
 */
function expiryNotice(value?: string | null): { tone: "expired" | "soon"; text: string } | null {
  const text = (value ?? "").trim();
  if (!/^\d{4}-\d{2}-\d{2}$/.test(text)) return null;
  const expiry = new Date(`${text}T00:00:00`);
  if (Number.isNaN(expiry.getTime())) return null;

  const days = Math.round((expiry.getTime() - Date.now()) / 86_400_000);
  if (days < 0) return { tone: "expired", text: "Expired" };
  // Six months is the window most destinations require on arrival.
  if (days <= 180) return { tone: "soon", text: `Expires in ${days} day${days === 1 ? "" : "s"}` };
  return null;
}

/**
 * Printed-page fields the MRZ has already supplied. Shown once, from the MRZ,
 * which is the machine-read half of the page and the half with check digits
 * behind it.
 *
 * Compared after `mrzKey` normalises the name, because the two halves of the
 * response label the same field differently: the MRZ block uses `given_names`
 * and the printed-field list says "Given Names". Matching the raw strings let
 * every one of them through, so the card repeated the whole passport under
 * itself.
 */
const MRZ_FIELDS = new Set([
  "passport_number",
  "surname",
  "given_names",
  "name",
  "nationality",
  "issuing_country",
  "country",
  "date_of_birth",
  "sex",
  "gender",
  "expiry_date",
  "date_of_expiry",
  "date_of_issue",
  "personal_number",
  // Labels the printed-field list uses that the MRZ answers under another name.
  "document_type",
  "type",
]);

/** "Given Names" and "given_names" are the same field. */
function mrzKey(label: string): string {
  return label.trim().toLowerCase().replace(/[\s-]+/g, "_");
}

/** One scanned document, limited to candidate details staff can act on. */
function DocumentCard({
  title,
  icon,
  badges,
  action,
  children,
}: {
  title: string;
  icon: React.ReactNode;
  badges?: React.ReactNode;
  /** Sits at the far end of the heading. The download, where there is one. */
  action?: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <article className="cprof-doc">
      <div className="cprof-doc-head">
        <span className="cprof-doc-icon" aria-hidden="true">
          {icon}
        </span>
        <h4 className="cprof-doc-title">{title}</h4>
        {badges}
        {action}
      </div>

      <div className="cprof-facts">{children}</div>
    </article>
  );
}

function BulletText({ text }: { text: string }) {
  const lines = toBullets(text);
  if (lines.length === 0) return null;
  if (lines.length === 1) return <p className="cprof-prose">{lines[0]}</p>;
  return (
    <ul className="cprof-bullets">
      {lines.map((line, index) => (
        <li key={index}>{line}</li>
      ))}
    </ul>
  );
}

/**
 * A question and its answer, side by side.
 *
 * The question is shown, not assumed. Some of the bot's trade questions are
 * written for one candidate — for a job no standard pack covers — so their text
 * exists nowhere but on that record: "TIG, MIG" with no question above it is a
 * value nobody can interpret. Their own wording is kept underneath where they
 * typed rather than tapped, because a standardised answer loses the detail and
 * the detail is often the point.
 */
function QuestionList({ items }: { items: AnsweredQuestion[] }) {
  if (items.length === 0) return null;
  return (
    <div className="cprof-entries">
      {items.map((item) => (
        <article key={item.id} className="cprof-entry">
          <h4 className="cprof-entry-title">{item.question}</h4>
          <p className="cprof-prose">{item.answer}</p>
          {item.raw && item.raw.trim() && item.raw.trim() !== item.answer.trim() ? (
            <p className="cprof-entry-meta">In their words: “{item.raw.trim()}”</p>
          ) : null}
        </article>
      ))}
    </div>
  );
}

/**
 * One identity document, as much of it as the reader is allowed to see.
 *
 * The masked number is what is drawn wherever both exist. A recruiter has to
 * know *which* card is on file and that it reads correctly; the full number is
 * a different question with a different answer, and the endpoint only sends it
 * to an administrator — so when it is here at all, it is here deliberately.
 *
 * `check_digits_valid: false` and `aadhaar_number_valid: false` are surfaced
 * rather than hidden. They mean the OCR misread a character, which matters
 * precisely because the number is what somebody will key into a visa
 * application from this screen.
 */
function IdentityCard({ document }: { document: IdentityDocument }) {
  const aadhaar = document.document_type !== "passport";
  // A read off the printed page has no check digits. VeriIS reports them as
  // failed, and older records stored that, so it is told apart by its source.
  const printedPageRead = !aadhaar && document.mrz_source === "visual";
  const suspect = aadhaar
    ? document.aadhaar_number_valid === false
    : !printedPageRead && document.check_digits_valid === false;

  return (
    <article className="cprof-entry">
      <h4 className="cprof-entry-title">
        {aadhaar
          ? document.masked_aadhaar_number || document.aadhaar_number || "Aadhaar card"
          : document.passport_number || "Passport"}
        {document.document_side ? (
          <span className="cprof-entry-at"> · {document.document_side}</span>
        ) : null}
      </h4>

      <div className="cprof-facts">
        {aadhaar ? (
          <>
            <Fact label="Name" value={document.name} />
            <Fact label="Date of birth" value={document.date_of_birth} />
            <Fact label="Gender" value={document.gender} />
            <Fact label="Address" value={document.address} />
            <Fact label="Care of" value={document.care_of} />
            <Fact label="PIN code" value={document.pincode} />
            {/* Present only for an administrator. */}
            <Fact label="Number" value={document.aadhaar_number} />
          </>
        ) : (
          <>
            <Fact
              label="Name"
              value={[document.given_names, document.surname].filter(Boolean).join(" ")}
            />
            <Fact label="Date of birth" value={document.date_of_birth} />
            <Fact label="Nationality" value={document.nationality} />
            <Fact label="Issued" value={document.date_of_issue} />
            <Fact label="Expires" value={document.expiry_date} />
            <Fact label="Issuing country" value={document.issuing_country} />
          </>
        )}
        <Fact label="File" value={document.source?.filename} />
      </div>

      {suspect ? (
        <p className="cprof-entry-meta">
          The number failed its own check — the scan was probably misread. Confirm it against
          the document before using it.
        </p>
      ) : printedPageRead ? (
        <p className="cprof-entry-meta">
          Read from the printed page — the machine-readable lines could not be used, so the
          number has not been verified. Confirm it against the document before using it.
        </p>
      ) : null}
    </article>
  );
}

/**
 * The executive profile, read-only by construction.
 *
 * There is no editable state behind this screen — changing a candidate opens a
 * separate editor with a different job. That separation means this profile can
 * be read and scrolled without a stray click altering the record.
 */
export default function CandidateProfileScreen({
  candidate,
  verifying = false,
  onBack,
  backLabel = "Back to candidates",
  readContext,
  onEdit,
  onUnverify,
  evaluation,
  recruitment,
  documents,
  callbackPanel,
}: CandidateProfileScreenProps) {

  /**
   * The Aadhaar and passport scans, fetched separately because they are stored
   * separately — in their own collections, so the reads that build the
   * candidate list cannot serve a government identity number to a browser.
   *
   * The candidate id is held alongside the answer rather than cleared when the
   * candidate changes: a screen that blanks it on the way in renders one frame
   * of "no documents" for a candidate who has them, and one that does not
   * check whose answer this is renders the previous candidate's passport
   * against this one's name. Comparing ids covers both, and is the only thing
   * that does.
   */
  const [identityState, setIdentityState] = useState<{
    candidateId: string;
    documents: IdentityDocuments | null;
    error: string | null;
  } | null>(null);
  const [chatState, setChatState] = useState<{
    candidateId: string;
    chat: WhatsAppChatResponse | null;
    error: string | null;
  } | null>(null);
  const [activityModal, setActivityModal] = useState<"whatsapp" | "reallocation" | "logs" | null>(null);
  const activityDialogRef = useModalFocus<HTMLDivElement>(
    Boolean(activityModal),
    () => setActivityModal(null),
  );

  // The verdict controls, seeded from whatever is already on the record so
  // re-opening an evaluated profile shows the decision that was made rather
  // than an empty form.
  //
  // Seeded once, from the initial value, and that is sufficient: "Save & next"
  // swaps the candidate under this screen, and the caller keys it on the
  // candidate id so a different candidate is a different component instance.
  // Resetting these in an effect instead would render the previous reviewer's
  // notes for a frame before correcting itself.
  const [downloading, setDownloading] = useState(false);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  const [score, setScore] = useState(candidate.evaluation_score ?? 0);
  const [status, setStatus] = useState<EvaluationStatus>(
    candidate.evaluation_status && STATUS_CHOICES.some((choice) => choice.value === candidate.evaluation_status)
      ? candidate.evaluation_status
      : "shortlisted",
  );
  const [remarks, setRemarks] = useState(candidate.evaluation_notes ?? "");
  const hasRemarks = remarks.trim().length > 0;

  const profile = candidate.profile ?? {};
  const fromWhatsApp = candidate.source === "whatsapp" || Boolean(candidate.idempotency_key?.startsWith("whatsapp/"));
  const receivingBot = useReceivingBot();
  const view = useMemo(() => toEditableState(candidate.profile ?? {}, candidate), [candidate]);

  useEffect(() => {
    let cancelled = false;
    const candidateId = candidate.id;

    getCandidateIdentity(candidateId, readContext)
      .then((documents) => {
        if (!cancelled) setIdentityState({ candidateId, documents, error: null });
      })
      .catch((err) => {
        // A profile is still worth reading when the identity lookup fails, so
        // this reports rather than throws — the document sections simply say
        // they could not be loaded.
        if (!cancelled) {
          setIdentityState({
            candidateId,
            documents: null,
            error: err instanceof Error ? err.message : "Could not load identity documents.",
          });
        }
      });

    return () => {
      cancelled = true;
    };
  }, [candidate.id, readContext]);

  useEffect(() => {
    if (!fromWhatsApp || activityModal !== "whatsapp") return;
    let cancelled = false;
    const candidateId = candidate.id;
    getCandidateWhatsAppChat(candidateId, readContext)
      .then((chat) => {
        if (!cancelled) setChatState({ candidateId, chat, error: null });
      })
      .catch((err) => {
        if (!cancelled) {
          setChatState({
            candidateId,
            chat: null,
            error: err instanceof Error ? err.message : "Could not load the WhatsApp conversation.",
          });
        }
      });
    return () => {
      cancelled = true;
    };
  }, [activityModal, candidate.id, fromWhatsApp, readContext]);

  /** Only this candidate's answer counts; an older one is still in flight. */
  const identityFor = identityState?.candidateId === candidate.id ? identityState : null;
  const identityError = identityFor?.error ?? null;
  const chatFor = chatState?.candidateId === candidate.id ? chatState : null;

  const skills = useMemo(
    () =>
      view.skills
        .split(",")
        .map((skill) => skill.trim().replace(/\.$/, ""))
        .filter(Boolean),
    [view.skills],
  );

  const additionalEntries = useMemo(
    () =>
      flattenExtras((profile.additional_info ?? {}) as Record<string, unknown>, [
        // Skipped because they have dedicated rows of their own above.
        "industry",
        "highest_qualification",
        // Skipped for a different reason: which service read the file is our
        // plumbing, and this is the row that put "Extraction source: Veris ocr
        // api" on a recruiter's screen among the candidate's own details. It
        // is still stored — the upload gate refuses anything Veris did not
        // structure, and it reads this field to know.
        "extraction_source",
        // Internal CV/OCR bookkeeping. Older records may also contain these
        // human-readable duplicates of the experience fields shown above.
        "cv_filename",
        "cv_sha256",
        "cv_uploaded_at",
        "cv_extracted_at",
        "cv_needs_review",
        "total_experience_human",
        "indian_experience_human",
        "overseas_experience_human",
      ]),
    [profile.additional_info],
  );

  const industry = industryOf(profile);
  const highestQualification = highestQualificationOf(profile);

  // ---- what they applied for ---------------------------------------------- #
  // The job title as stored, falling back to the controlled category so a
  // record written before titles were kept still names the job. The category
  // then only earns its own row when it is saying something the title did not.
  const jobTitle = view.job_title || (view.job_category ? humanizeKey(view.job_category) : "");
  const jobCategory = view.job_title && view.job_category ? humanizeKey(view.job_category) : "";
  const tradeSkills = view.trade_skills
    .split(",")
    .map((skill) => skill.trim())
    .filter(Boolean);
  const jobAnswers = view.job_answers.filter((entry) => entry.question.trim() || entry.answer.trim());

  // The countries they would go to, first choice first. Shown as one row: a
  // candidate open to three Gulf states has one preference with three answers,
  // not three preferences.
  const destinationCountries = view.destination_countries.join(", ");

  const hasJobDetails = Boolean(
    jobTitle ||
      view.course_or_trade ||
      destinationCountries ||
      view.state_preference ||
      view.job_preference ||
      view.available_from ||
      tradeSkills.length > 0 ||
      jobAnswers.length > 0,
  );

  // ---- the scans ----------------------------------------------------------- #
  const passports: PassportRecord[] = identityFor?.documents?.passport ?? [];
  const aadhaars: AadhaarRecord[] = identityFor?.documents?.aadhaar ?? [];
  // A passport the résumé mentioned but no scan backs. Worth a row of its own —
  // "we have the number, we have not seen the document" is a different state
  // from either having the scan or having nothing.
  const statedPassport = Boolean(profile.passport_number || profile.passport_expiry);
  const hasPassportSection = passports.length > 0 || statedPassport;
  const hasAadhaarSection = aadhaars.length > 0;
  const isVerified = candidate.status === "verified";
  const ingestedOn = candidate.created_at ? formatDateFull(new Date(candidate.created_at)) : "—";

  /**
   * The Aadhaar and passport, fetched separately because they are stored
   * separately — see `fetchIdentityDocuments`. Empty until it answers, and
   * empty for good if there are none, which is most candidates.
   */
  // Reuse the identity request above. The old second request ran only for
  // WhatsApp candidates, hiding files added through manual candidate entry.
  const identityDocuments = useMemo(
    () => [
      ...(identityFor?.documents?.aadhaar ?? []),
      ...(identityFor?.documents?.passport ?? []),
    ],
    [identityFor],
  );

  const job = candidate.job ?? null;
  const registration = candidate.registration ?? null;

  /** Everything the job panel would draw, so an empty one is never drawn. */
  const hasJob = Boolean(
    job &&
      (job.job ||
        job.job_category ||
        job.availability?.band ||
        job.availability?.date ||
        job.country?.destination_country ||
        job.country?.preference ||
        (job.country?.selected?.length ?? 0) > 0 ||
        (job.questions?.length ?? 0) > 0 ||
        job.course_or_trade?.course ||
        job.course_or_trade?.primary_trade ||
        (job.course_or_trade?.questions?.length ?? 0) > 0),
  );

  const reviewing = Boolean(evaluation);
  // The stored verdict is worth showing on its own only when nothing on screen
  // can change it. In review mode the live suite is the verdict, and a card
  // repeating it above would be a second, stale copy of the same fields.
  const hasVerdict =
    !reviewing &&
    Boolean(candidate.evaluation_status || candidate.evaluation_notes || candidate.evaluation_score);

  /** Only sections that actually carry something are offered or drawn. */
  const sections = [
    { id: "callback", label: "Call back", present: Boolean(callbackPanel) },
    { id: "details", label: "Details", present: true },
    { id: "documents", label: "CV & attachments", present: Boolean(documents) },
    { id: "job", label: "Job & preferences", present: hasJobDetails },
    { id: "passport", label: "Passport", present: hasPassportSection },
    { id: "aadhaar", label: "Aadhaar", present: hasAadhaarSection },
    { id: "verdict", label: "Verdict & Evaluation", present: hasVerdict },
    { id: "job", label: "Job", present: hasJob && !hasJobDetails },
    {
      id: "identity",
      label: "Identity documents",
      present: Boolean(identityError) && identityDocuments.length > 0,
    },
    { id: "summary", label: "Summary", present: Boolean(view.summary.trim()) },
    { id: "experience", label: "Experience", present: view.work_experience.length > 0 },
    { id: "skills", label: "Skills", present: skills.length > 0 },
    { id: "projects", label: "Projects", present: view.projects.length > 0 },
    { id: "education", label: "Education", present: view.education.length > 0 },
    { id: "achievements", label: "Achievements", present: view.achievements.length > 0 },
    { id: "certifications", label: "Certifications", present: view.certifications.length > 0 },
    { id: "additional", label: "Additional", present: additionalEntries.length > 0 },
  ].filter((section) => section.present);

  /** Only one profile screen is ever mounted, so a fixed prefix is unique. */
  const sectionId = (id: string) => `cprof-section-${id}`;

  const jumpTo = (id: string) => {
    document.getElementById(sectionId(id))?.scrollIntoView({ behavior: "smooth", block: "start" });
  };

  const openRemarks = () => {
    document.getElementById("cprof-evaluation")?.scrollIntoView({
      behavior: "smooth",
      block: "center",
    });
    window.setTimeout(() => document.getElementById("cprof-eval-remarks")?.focus(), 350);
  };

  const handleDownload = async () => {
    setDownloadError(null);
    setDownloading(true);
    try {
      await saveFile(
        resumeDownloadUrl(candidate.id, readContext),
        candidate.resume?.original_filename || "resume.pdf",
      );
    } catch (err) {
      setDownloadError(err instanceof Error ? err.message : "Could not download the resume file.");
    } finally {
      setDownloading(false);
    }
  };

  const contactChips = [
    { icon: <Mail size={14} />, value: view.email },
    { icon: <Phone size={14} />, value: view.phone },
    { icon: <MapPin size={14} />, value: view.location },
    { icon: <LinkIcon size={14} />, value: view.linkedin },
    { icon: <FolderGit2 size={14} />, value: view.github },
  ].filter((chip) => !isBlankValue(chip.value));

  /**
   * Whether there is actually a file behind the download button.
   *
   * A WhatsApp candidate for a role the CV policy exempts has no résumé, and
   * that is a complete record rather than a broken one. Offering a download
   * that can only 404, and captioning the profile with a "resume.pdf" nobody
   * uploaded, both tell the recruiter something untrue.
   */
  const hasResume = Boolean(
    candidate.resume?.storage_key || candidate.resume?.original_filename,
  );
  const sourceLabel = agentSourceLabel(candidate) ?? (candidate.source === "upload"
    ? "Admin upload"
    : candidate.source === "website" ? "Website"
    : candidate.source === "manual" ? "Legacy manual entry" : fromWhatsApp ? "WhatsApp" : "Email");

  /** Where they are, and where they want to go — shown as two separate facts. */
  const originLine = [
    sourceLabel,
    candidate.profile?.country ? `from ${candidate.profile.country}` : null,
    // The primary country alone in this line. It is a one-line identity strip,
    // and the full preference list has its own row in the job panel below.
    candidate.profile?.destination_country
      ? `→ ${candidate.profile.destination_country}`
      : null,
  ]
    .filter(Boolean)
    .join(" · ");

  const submit = (advance: boolean, complete = false) =>
    evaluation?.onSave(
      { status, score: score > 0 ? score : null, remarks: remarks.trim() || null },
      advance,
      complete,
    );

  /** Newest first: the Logs dialog answers "what happened last?" before anything else. */
  const reviewLog = [...(candidate.evaluation_history ?? [])].reverse();

  return (
    <div className="cscreen" style={{ animation: "fadeIn 0.3s ease" }}>
      <div className="cscreen-topbar">
        {onBack && (
          <button type="button" className="jod-back" onClick={onBack} title={backLabel}>
            <ArrowLeft size={15} /> {backLabel}
          </button>
        )}

        <div className="cscreen-topbar-actions">
          {fromWhatsApp && (
            <button
              type="button"
              className="cscreen-btn"
              onClick={() => {
                setChatState(null);
                setActivityModal("whatsapp");
              }}
            >
              <MessageSquareText size={15} /> WhatsApp conversation
            </button>
          )}

          <button
            type="button"
            className="cscreen-btn"
            onClick={() => setActivityModal("reallocation")}
          >
            <History size={15} /> Reallocation history
          </button>

          {evaluation && (
            <button type="button" className="cscreen-btn is-primary" onClick={openRemarks}>
              <MessageSquareText size={15} />
              {candidate.evaluation_notes ? "Edit remarks" : "Add remarks"}
            </button>
          )}

          {onEdit && (
            <button type="button" className="cscreen-btn" onClick={onEdit}>
              <Edit3 size={15} /> Edit details
            </button>
          )}

          {/* Only offered when a file exists. See `hasResume`. */}
          {hasResume ? (
            <button
              type="button"
              className="cscreen-btn"
              onClick={handleDownload}
              disabled={downloading}
            >
              <Download size={15} /> {downloading ? "Downloading…" : "Download resume"}
            </button>
          ) : (
            <button type="button" className="cscreen-btn" disabled title="No résumé file was received for this candidate.">
              <Download size={15} /> No resume on file
            </button>
          )}

          {/* Completing a review lives in the verdict panel ("Save & complete").
              Only taking a completed review back stays up here, for admins. */}
          {isVerified && onUnverify && (
            <button
              type="button"
              className="cscreen-btn is-unverify"
              onClick={() => onUnverify(candidate.id)}
              disabled={verifying}
            >
              <RotateCcw size={15} />
              {verifying ? "Updating…" : "Unverify candidate"}
            </button>
          )}
        </div>
      </div>

      {downloadError && <div className="cscreen-error">Resume download failed — {downloadError}</div>}

      {/* Reported rather than swallowed, and reported once.
          A failed lookup and a candidate with no scans on file produce the same
          empty sections, and those are opposite facts: one means there is no
          passport, the other means nobody knows. Saying so here keeps the
          sections below driven purely by what was actually read. */}
      {identityError && (
        <div className="cscreen-error">
          Passport and Aadhaar scans could not be loaded — {identityError}
        </div>
      )}

      {candidate.nationality_check && !isVerified && (
        <div className="cscreen-error">
          Check nationality — this candidate may be from {candidate.nationality_check.country}
          {candidate.nationality_check.reasons?.length
            ? ` (${candidate.nationality_check.reasons.join("; ")})`
            : ""}
          . Verifying the profile clears this.
        </div>
      )}

      <header className="cprof-hero">
        <span className="cprof-monogram" aria-hidden="true">
          {initialsOf(view.full_name)}
        </span>

        <div className="cprof-hero-text">
          <div className="cprof-hero-line">
            <h2 className="cprof-name">{view.full_name}</h2>
            <span className="crm-record-id is-prominent">
              Candidate ID · {candidate.candidate_code || `CAN-${candidate.id.slice(-12).toUpperCase()}`}
            </span>
            <span className={`db-pill ${isVerified ? "is-verified" : "is-info"}`}>
              {isVerified ? "Verified" : "Active"}
            </span>
            {/* "Read-only" would be a lie next to a live verdict form. */}
            {!reviewing && <span className="cprof-readonly-tag">Read-only view</span>}
          </div>

          {!isBlankValue(view.designation) && <p className="cprof-role">{view.designation}</p>}

          {/*
            A CV-less candidate gets a description of what they are, not a
            filename standing in for a file that was never sent. "CV not
            required" is the actual state of the record and is what a recruiter
            needs to see before they go looking for a document.
          */}
          <p className="cprof-meta">
            {hasResume
              ? candidate.resume?.original_filename
              : candidate.cv_required
                ? "No CV on file — one is required"
                : "CV not required for this role"}
            {" · "}
            {originLine} · Ingested {ingestedOn}
          </p>

          {contactChips.length > 0 && (
            <div className="cprof-chips">
              {contactChips.map((chip) => (
                <span key={chip.value} className="cprof-chip">
                  {chip.icon}
                  {chip.value}
                </span>
              ))}
            </div>
          )}
        </div>
      </header>

      {sections.length > 1 && (
        <nav className="cprof-nav" aria-label="Jump to a section">
          {sections.map((section) => (
            <button key={section.id} type="button" className="cprof-nav-btn" onClick={() => jumpTo(section.id)}>
              {section.label}
            </button>
          ))}
        </nav>
      )}

      {/* In review mode the résumé and the verdict are two columns of one grid,
          and the verdict column sticks as the résumé scrolls — the decision has
          to stay reachable from wherever in the CV the reviewer forms it. The
          grid collapses to a single column on narrow screens, which puts the
          verdict at the bottom, directly after the evidence. */}
      <div className={reviewing ? "cprof-review" : "cprof-review is-plain"}>
        <div className="cprof-sections">
        {callbackPanel && <div id={sectionId("callback")}>{callbackPanel}</div>}
        {recruitment}
        <section className="cprof-card" id={sectionId("details")}>
          <h3 className="cprof-card-title">Candidate details</h3>
          <div className="cprof-facts">
            <Fact label="Name" value={view.full_name} />
            <Fact label="Designation" value={view.designation} />
            <Fact label="Industry" value={industry} />
            <Fact label="Highest qualification" value={highestQualification} />
            <Fact label="Total experience" value={view.experience ? `${view.experience} year(s)` : ""} />
            <Fact label="Languages" value={view.languages} />
            <Fact label="Email" value={view.email} />
            {/* "Received at (To email)" used to sit here, showing which of our
                own inboxes the CV landed in. That is our plumbing, not a fact
                about the candidate, and it read as one more contact address on
                a card that is otherwise all of theirs. It is still on the
                record — `source_email.to_addr` — for anyone tracing where a
                résumé came in. */}
            <Fact label="Phone" value={view.phone} />
            {fromWhatsApp && <Fact label="Received by bot" value={receivingBot(candidate)} />}
            <Fact label="LinkedIn" value={view.linkedin} />
            <Fact label="GitHub" value={view.github} />
            <Fact label="Address" value={view.location} />
          </div>
        </section>

        <WebsiteApplications candidate={candidate} primaryPhone={view.phone} primaryEmail={view.email} />

        {documents && <div id={sectionId("documents")}>{documents}</div>}

        {hasJobDetails && (
          <section className="cprof-card" id={sectionId("job")}>
            <h3 className="cprof-card-title">Job &amp; preferences</h3>
            <div className="cprof-facts">
              <Fact label="Job applied for" value={jobTitle} />
              <Fact label="Job category" value={jobCategory} />
              <Fact label="Course / trade" value={view.course_or_trade} />
              <Fact
                label={view.destination_countries.length > 1 ? "Country preference" : "Destination country"}
                value={destinationCountries}
              />
              <Fact label="State / district preference" value={view.state_preference} />
              <Fact label="Job preference" value={view.job_preference} />
              <Fact label="Available to join" value={view.available_from} />
            </div>

            {tradeSkills.length > 0 && (
              <>
                <p className="cprof-subhead">Trade skills</p>
                <div className="cprof-skills">
                  {tradeSkills.map((skill, index) => (
                    <span key={`${skill}-${index}`} className="cprof-skill">
                      {skill}
                    </span>
                  ))}
                </div>
              </>
            )}

            {/* Asked when they registered, and answered in their own words.
                The question is stored with the answer rather than looked up,
                so a question reworded since is not put in their mouth. */}
            {jobAnswers.length > 0 && (
              <>
                <p className="cprof-subhead">Screening questions</p>
                <div className="cprof-qa">
                  {jobAnswers.map((entry, index) => (
                    <div key={entry.question_id || index} className="cprof-qa-row">
                      <p className="cprof-qa-question">
                        {entry.question.trim() || `Question ${index + 1}`}
                      </p>
                      <p className="cprof-qa-answer">
                        {entry.answer.trim() || "No answer recorded"}
                      </p>
                    </div>
                  ))}
                </div>
              </>
            )}
          </section>
        )}

        {hasPassportSection && (
          <section className="cprof-card" id={sectionId("passport")}>
            <h3 className="cprof-card-title">Passport</h3>

            {passports.length > 0 && (
              <div className="cprof-docs">
                {passports.map((passport, index) => {
                  const expiry = expiryNotice(passport.expiry_date);
                  const printed = (passport.printed_fields ?? {}) as Record<string, unknown>;
                  return (
                    <DocumentCard
                      key={passport._id || index}
                      title={
                        [passport.given_names, passport.surname].filter(Boolean).join(" ") ||
                        `Passport ${index + 1}`
                      }
                      icon={<Plane size={15} />}
                      badges={
                        <>
                          {expiry && (
                            <span
                              className={`cprof-doc-badge ${
                                expiry.tone === "expired" ? "is-bad" : "is-warn"
                              }`}
                            >
                              <AlertTriangle size={13} /> {expiry.text}
                            </span>
                          )}
                        </>
                      }
                      action={
                        passport.file_available && passport._id ? (
                          <ScanDownload
                            candidateId={candidate.id}
                            documentType="passport"
                            recordId={passport._id}
                            readContext={readContext}
                          />
                        ) : (
                          <span className="cprof-doc-badge" title="The details were read, but no scan file is stored for this passport.">
                            Scan not on file
                          </span>
                        )
                      }
                    >
                      <Fact label="Passport number" value={passport.passport_number} />
                      <Fact label="Surname" value={passport.surname} />
                      <Fact label="Given names" value={passport.given_names} />
                      <Fact label="Nationality" value={passport.nationality} />
                      <Fact label="Issuing country" value={passport.issuing_country} />
                      <Fact label="Date of birth" value={passport.date_of_birth} />
                      <Fact label="Sex" value={passport.sex} />
                      <Fact label="Date of issue" value={passport.date_of_issue} />
                      <Fact label="Date of expiry" value={passport.expiry_date} />
                      <Fact label="Personal number" value={passport.personal_number} />
                      {/* Read off the printed data page rather than the MRZ,
                          which is where the place of issue lives and nowhere
                          else. Anything the MRZ already gave is dropped: the
                          two agree on most of the page, and a second "Passport
                          number" row reads as a second passport. */}
                      {Object.entries(printed)
                        .filter(([key]) => !MRZ_FIELDS.has(mrzKey(key)))
                        .map(([key, value]) => (
                          <Fact key={key} label={humanizeKey(key)} value={formatExtraValue(value)} />
                        ))}
                    </DocumentCard>
                  );
                })}
              </div>
            )}

            {/* What the application claimed, when no scan backs it. */}
            {statedPassport && (
              <>
                {passports.length > 0 && (
                  <p className="cprof-subhead">As stated on the application</p>
                )}
                <div className="cprof-facts">
                  <Fact label="Passport number" value={profile.passport_number} />
                  <Fact label="Passport expiry" value={profile.passport_expiry} />
                </div>
              </>
            )}

            {passports.length === 0 && (
              <p className="cprof-doc-note">
                No passport scan has been read — the number above is what the application stated.
              </p>
            )}
          </section>
        )}

        {hasAadhaarSection && (
          <section className="cprof-card" id={sectionId("aadhaar")}>
            <h3 className="cprof-card-title">Aadhaar</h3>
            <div className="cprof-docs">
              {aadhaars.map((aadhaar, index) => (
                <DocumentCard
                  key={aadhaar._id || index}
                  title={aadhaar.name || `Aadhaar card ${index + 1}`}
                  icon={<IdCard size={15} />}
                  badges={
                    <>
                      {aadhaar.document_side && (
                        <span className="cprof-doc-badge">
                          {humanizeKey(aadhaar.document_side)}
                        </span>
                      )}
                    </>
                  }
                  action={
                    aadhaar.file_available && aadhaar._id ? (
                      <ScanDownload
                        candidateId={candidate.id}
                        documentType="aadhaar"
                        recordId={aadhaar._id}
                        readContext={readContext}
                      />
                    ) : (
                      <span className="cprof-doc-badge" title="Aadhaar scans download for administrators, and only when a scan file is stored.">
                        Scan not available
                      </span>
                    )
                  }
                >
                  <Fact label="Name" value={aadhaar.name} />
                  {/* The full number reaches the browser for administrators
                      only; everyone else is served the masked one, and the
                      server is what decides which. */}
                  <Fact
                    label="Aadhaar number"
                    value={aadhaar.aadhaar_number || aadhaar.masked_aadhaar_number}
                  />
                  <Fact label="Date of birth" value={aadhaar.date_of_birth} />
                  <Fact
                    label="Year of birth"
                    value={aadhaar.year_of_birth ? String(aadhaar.year_of_birth) : ""}
                  />
                  <Fact label="Gender" value={aadhaar.gender} />
                  <Fact label="Mobile number" value={aadhaar.mobile_number} />
                  <Fact label="Care of" value={aadhaar.care_of} />
                  <Fact label="Address" value={aadhaar.address} />
                  <Fact label="Pincode" value={aadhaar.pincode} />
                  <Fact label="VID" value={aadhaar.vid} />
                  <Fact label="Enrolment ID" value={aadhaar.enrollment_id} />
                </DocumentCard>
              ))}
            </div>

            {/* Only when a number was actually read and withheld. A card the
                OCR could not read a number off is a different story, and
                telling that reader about masking explains nothing. */}
            {aadhaars.some((card) => !card.aadhaar_number && card.masked_aadhaar_number) && (
              <p className="cprof-doc-note">
                Aadhaar numbers are masked, and the scan is not offered — the card is the
                number. Only an administrator is served either.
              </p>
            )}
          </section>
        )}

        {hasVerdict && (
          <section className="cprof-card" id={sectionId("verdict")}>
            <h3 className="cprof-card-title">Staff Verdict & Evaluation</h3>
            <div className="cprof-facts">
              <Fact
                label="Verdict Status"
                value={verdictLabel(candidate.evaluation_status)}
              />
              {candidate.evaluation_score ? (
                <>
                  <div className="cprof-fact-label">Rating</div>
                  <div
                    className="cprof-fact-value"
                    style={{ display: "flex", alignItems: "center", gap: "4px", color: "var(--warning)" }}
                  >
                    {Array.from({ length: candidate.evaluation_score }).map((_, i) => (
                      <Star key={i} size={16} fill="currentColor" />
                    ))}
                    <span style={{ color: "var(--dash-ink)", fontSize: "0.85rem", marginLeft: "6px" }}>
                      ({candidate.evaluation_score} of 5)
                    </span>
                  </div>
                </>
              ) : null}
              {candidate.evaluated_at ? (
                <Fact label="Evaluated At" value={formatDateFull(new Date(candidate.evaluated_at))} />
              ) : null}
              {candidate.evaluation_notes ? (
                <React.Fragment>
                  <div className="cprof-fact-label">Staff Remarks</div>
                  <div className="cprof-fact-value is-multiline">{candidate.evaluation_notes}</div>
                </React.Fragment>
              ) : null}
            </div>
          </section>
        )}

        {hasJob && job && !hasJobDetails && (
          <section className="cprof-card" id={sectionId("job")}>
            <h3 className="cprof-card-title">Job</h3>

            <div className="cprof-facts">
              <Fact label="Job wanted" value={job.job} />
              <Fact label="Category" value={job.job_category_title || job.job_category} />
              <Fact
                label="Course / trade"
                value={
                  [job.course_or_trade?.course, job.course_or_trade?.primary_trade_title]
                    .filter(Boolean)
                    .join(" · ") || null
                }
              />
              <Fact label="Highest qualification" value={job.course_or_trade?.education} />
              <Fact
                label="Destination"
                value={job.country?.destination_country || job.country?.preference}
              />
              <Fact
                label="Countries chosen"
                value={
                  (job.country?.selected_names?.length
                    ? job.country.selected_names
                    : job.country?.selected ?? []
                  ).join(", ") || null
                }
              />
              {/* Spelled out rather than shown as a code, because it is the one
                  line on this panel that constrains what a recruiter may do:
                  a strict candidate must not be shortlisted outside their list
                  without being asked first. */}
              <Fact
                label="Country preference"
                value={
                  job.country?.strict
                    ? "Strict — do not shortlist outside the countries listed without asking"
                    : job.country?.strictness
                      ? "Open to other countries"
                      : null
                }
              />
              <Fact
                label="Can join"
                value={
                  [job.availability?.band, job.availability?.date]
                    .filter(Boolean)
                    .join(" · ") || job.availability?.note || null
                }
              />
            </div>

            {(job.course_or_trade?.questions?.length ?? 0) > 0 && (
              <>
                <h4 className="cprof-entry-title" style={{ marginTop: "1rem" }}>
                  About the course and trade
                </h4>
                <QuestionList items={job.course_or_trade!.questions!} />
              </>
            )}

            {(job.questions?.length ?? 0) > 0 && (
              <>
                <h4 className="cprof-entry-title" style={{ marginTop: "1rem" }}>
                  About the job
                </h4>
                <QuestionList items={job.questions!} />
              </>
            )}

            {/* Said once, at the foot of the panel it qualifies. A blank on a
                half-finished registration is a question nobody has asked yet,
                not an answer of "none". */}
            {registration && !registration.complete ? (
              <p className="cprof-entry-meta" style={{ marginTop: "1rem" }}>
                This registration is still in progress
                {registration.outstanding_documents?.length
                  ? ` — still to come: ${registration.outstanding_documents.join(", ")}`
                  : ""}
                . Anything blank here has not been asked yet.
              </p>
            ) : null}
          </section>
        )}

        {identityError && identityDocuments.length > 0 && (
          <section className="cprof-card" id={sectionId("identity")}>
            <h3 className="cprof-card-title">
              <ShieldCheck size={15} style={{ verticalAlign: "-2px", marginRight: "6px" }} />
              Identity documents
            </h3>
            <div className="cprof-entries">
              {identityDocuments.map((document, index) => (
                <IdentityCard key={document._id ?? index} document={document} />
              ))}
            </div>
          </section>
        )}

        {view.summary.trim() && (
          <section className="cprof-card" id={sectionId("summary")}>
            <h3 className="cprof-card-title">Summary</h3>
            <BulletText text={view.summary} />
          </section>
        )}

        {view.work_experience.length > 0 && (
          <section className="cprof-card" id={sectionId("experience")}>
            <h3 className="cprof-card-title">Experience</h3>
            <div className="cprof-entries">
              {view.work_experience.map((exp, index) => (
                <article key={index} className="cprof-entry">
                  <h4 className="cprof-entry-title">
                    {exp.designation || "Role not stated"}
                    {exp.company ? <span className="cprof-entry-at"> · {exp.company}</span> : null}
                  </h4>
                  {/* No dates means the extractor found none. "0 months" reads
                      as a measured duration; a blank row is honest. */}
                  {(exp.start_date || exp.end_date || exp.location) && (
                    <p className="cprof-entry-meta">
                      {[[exp.start_date, exp.end_date].filter(Boolean).join(" – "), exp.location]
                        .filter(Boolean)
                        .join(" · ")}
                    </p>
                  )}
                  {exp.description && <BulletText text={exp.description} />}
                </article>
              ))}
            </div>
          </section>
        )}

        {skills.length > 0 && (
          <section className="cprof-card" id={sectionId("skills")}>
            <h3 className="cprof-card-title">Skills</h3>
            <div className="cprof-skills">
              {skills.map((skill, index) => (
                <span key={`${skill}-${index}`} className="cprof-skill">
                  {skill}
                </span>
              ))}
            </div>
          </section>
        )}

        {view.projects.length > 0 && (
          <section className="cprof-card" id={sectionId("projects")}>
            <h3 className="cprof-card-title">Projects</h3>
            <div className="cprof-entries">
              {view.projects.map((project, index) => (
                <article key={index} className="cprof-entry">
                  <h4 className="cprof-entry-title">{project.name || `Project ${index + 1}`}</h4>
                  {project.technologies && <p className="cprof-entry-meta">{project.technologies}</p>}
                  {project.description && <BulletText text={project.description} />}
                </article>
              ))}
            </div>
          </section>
        )}

        {view.education.length > 0 && (
          <section className="cprof-card" id={sectionId("education")}>
            <h3 className="cprof-card-title">Education</h3>
            <div className="cprof-entries">
              {view.education.map((edu, index) => (
                <article key={index} className="cprof-entry">
                  <h4 className="cprof-entry-title">{edu.degree || "Qualification not stated"}</h4>
                  <p className="cprof-entry-meta">
                    {[
                      edu.institution,
                      [edu.start_date, edu.end_date].filter(Boolean).join(" – "),
                      edu.grade,
                    ]
                      .filter(Boolean)
                      .join(" · ")}
                  </p>
                </article>
              ))}
            </div>
          </section>
        )}

        {view.achievements.length > 0 && (
          <section className="cprof-card" id={sectionId("achievements")}>
            <h3 className="cprof-card-title">Achievements</h3>
            <ul className="cprof-bullets">
              {view.achievements.map((item, index) => (
                <li key={index}>{item}</li>
              ))}
            </ul>
          </section>
        )}

        {view.certifications.length > 0 && (
          <section className="cprof-card" id={sectionId("certifications")}>
            <h3 className="cprof-card-title">Certifications</h3>
            <ul className="cprof-bullets">
              {view.certifications.map((item, index) => (
                <li key={index}>{item}</li>
              ))}
            </ul>
          </section>
        )}

        {additionalEntries.length > 0 && (
          <section className="cprof-card" id={sectionId("additional")}>
            <h3 className="cprof-card-title">Additional information</h3>
            <div className="cprof-facts">
              {additionalEntries.map(([label, value]) => (
                <React.Fragment key={label}>
                  <div className="cprof-fact-label">{label}</div>
                  <div className="cprof-fact-value is-multiline">{value}</div>
                </React.Fragment>
              ))}
            </div>
          </section>
        )}
        </div>

        {evaluation && (
          <aside id="cprof-evaluation" className="cprof-verdict" aria-label="Candidate remarks and evaluation">
            <div className="cprof-verdict-inner">
              <h3 className="cprof-card-title">Your verdict</h3>
              <p className="cprof-verdict-sub">
                Remarks are compulsory before you can rate, choose an outcome, or complete this review.
              </p>

              <div className="eval-field">
                <label htmlFor="cprof-eval-remarks">
                  Candidate remarks <span aria-hidden="true">*</span>
                </label>
                <textarea
                  id="cprof-eval-remarks"
                  rows={5}
                  value={remarks}
                  onChange={(event) => setRemarks(event.target.value)}
                  placeholder="Add strengths, concerns, follow-up questions, or other remarks."
                  aria-describedby="cprof-eval-remarks-hint"
                  aria-required="true"
                  required
                />
                <p
                  id="cprof-eval-remarks-hint"
                  className={`eval-field-hint ${hasRemarks ? "is-ready" : "is-required"}`}
                >
                  {hasRemarks
                    ? "Save these remarks before completing the review."
                    : "Compulsory before you can rate or submit this review."}
                </p>
              </div>

              <div className="eval-stars">
                {[1, 2, 3, 4, 5].map((value) => (
                  <button
                    key={value}
                    type="button"
                    className={`eval-star ${score >= value ? "is-on" : ""}`}
                    // Clicking the star you are already on clears the rating,
                    // because there is otherwise no way back to "not rated".
                    onClick={() => setScore(score === value ? 0 : value)}
                    aria-label={`Rate ${value} star${value === 1 ? "" : "s"}`}
                    disabled={!hasRemarks || evaluation.saving}
                  >
                    <Star size={20} fill={score >= value ? "currentColor" : "none"} />
                  </button>
                ))}
                <span className="eval-score-label">{score > 0 ? `${score} of 5` : "No rating"}</span>
              </div>

              <div className="eval-choices" role="radiogroup" aria-label="Evaluation status">
                {STATUS_CHOICES.map((choice) => (
                  <button
                    key={choice.value}
                    type="button"
                    role="radio"
                    aria-checked={status === choice.value}
                    className={`eval-choice is-${choice.value} ${
                      status === choice.value ? "is-on" : ""
                    }`}
                    onClick={() => setStatus(choice.value)}
                    disabled={!hasRemarks || evaluation.saving}
                  >
                    {choice.label}
                  </button>
                ))}
              </div>

              {candidate.evaluation_status === "callback" && (
                <p className="eval-callback-hint">
                  <Phone size={13} aria-hidden="true" /> Last call went unanswered. The call back is in
                  the <button type="button" className="eval-callback-link" onClick={() => jumpTo("callback")}>Call back</button> section.
                </p>
              )}

              {candidate.evaluated_at && (
                <p className="cprof-verdict-stamp">
                  Last recorded {formatDateFull(new Date(candidate.evaluated_at))}.
                </p>
              )}

              <div className="eval-actions is-stacked">
                {evaluation.allowAdvance && (
                  <button
                    type="button"
                    className="db-btn is-primary"
                    onClick={() => submit(true)}
                    disabled={evaluation.saving || !hasRemarks}
                    title={
                      evaluation.nextName
                        ? `Save, then open ${evaluation.nextName}`
                        : "Save — nothing else in your queue is waiting for a verdict"
                    }
                  >
                    {evaluation.saving ? (
                      <Loader2 size={14} className="icon-spin" />
                    ) : (
                      <ArrowRight size={14} />
                    )}
                    {evaluation.nextName ? "Save & next" : "Save & finish"}
                  </button>
                )}
                <button
                  type="button"
                  className={`db-btn ${evaluation.allowAdvance ? "" : "is-primary"}`}
                  onClick={() => submit(false, true)}
                  disabled={evaluation.saving || !hasRemarks || isVerified}
                  title={
                    isVerified
                      ? "This review is already completed"
                      : "Save the verdict and mark this review completed"
                  }
                >
                  {evaluation.saving ? (
                    <Loader2 size={14} className="icon-spin" />
                  ) : (
                    <ShieldCheck size={14} />
                  )}
                  {isVerified ? "Review completed" : "Save & complete"}
                </button>
                <button
                  type="button"
                  className="db-btn"
                  onClick={() => submit(false)}
                  disabled={evaluation.saving || !hasRemarks}
                >
                  {evaluation.saving ? (
                    <Loader2 size={14} className="icon-spin" />
                  ) : (
                    <CheckCircle2 size={14} />
                  )}
                  Save verdict
                </button>
                <button
                  type="button"
                  className="db-btn is-quiet"
                  onClick={() => setActivityModal("logs")}
                  disabled={evaluation.saving}
                >
                  <History size={14} />
                  Logs
                  {reviewLog.length > 0 && <span className="eval-log-count">{reviewLog.length}</span>}
                </button>
              </div>
            </div>
          </aside>
        )}
      </div>

      {activityModal && (
        <div className="modal-overlay active" onClick={() => setActivityModal(null)}>
          <div
            ref={activityDialogRef}
            className="modal-container cprof-activity-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="candidate-activity-title"
            tabIndex={-1}
            onClick={(event) => event.stopPropagation()}
          >
            <div className="modal-header">
              <div>
                <h2 id="candidate-activity-title" className="modal-title">
                  {activityModal === "whatsapp"
                    ? "WhatsApp conversation"
                    : activityModal === "logs"
                      ? "Review logs"
                      : "Reallocation history"}
                </h2>
                <p className="modal-subtitle">
                  {activityModal === "whatsapp"
                    ? `Messages exchanged with ${view.full_name}.`
                    : activityModal === "logs"
                      ? `Who reviewed ${view.full_name}, the status they chose and their remarks.`
                    : `${candidate.assignment_history?.length ?? 0} staff ownership change${
                        candidate.assignment_history?.length === 1 ? "" : "s"
                      } recorded for ${view.full_name}.`}
                </p>
              </div>
              <button
                type="button"
                className="modal-close"
                aria-label={`Close ${
                  activityModal === "whatsapp"
                    ? "WhatsApp conversation"
                    : activityModal === "logs"
                      ? "review logs"
                      : "reallocation history"
                }`}
                onClick={() => setActivityModal(null)}
              >
                <X size={18} />
              </button>
            </div>

            <div className="modal-body">
              {activityModal === "logs" ? (
                reviewLog.length === 0 ? (
                  <div className="cprof-chat-state">
                    No verdicts have been recorded for this candidate yet.
                  </div>
                ) : (
                  <ol className="eval-log">
                    {reviewLog.map((entry, index) => (
                      <li key={`${entry.at}-${index}`} className={`eval-log-row is-${entry.action}`}>
                        <div className="eval-log-head">
                          <strong>{entry.by_user_name || "Unknown user"}</strong>
                          {entry.by_role && <span className="eval-log-role">{sentenceCase(entry.by_role)}</span>}
                          <span className="eval-log-action">
                            {entry.action === "completed"
                              ? "completed the review"
                              : entry.action === "reopened"
                                ? "reopened the review"
                                : "recorded a verdict"}
                          </span>
                          <time dateTime={entry.at}>
                            {entry.at ? formatDateFull(new Date(entry.at)) : ""}
                          </time>
                        </div>
                        {(entry.status || entry.score) && (
                          <div className="eval-log-verdict">
                            {entry.status && (
                              <span className={`eval-log-status is-${entry.status}`}>
                                {entry.status === "callback" && <Phone size={11} aria-hidden="true" />}
                                {verdictLabel(entry.status)}
                              </span>
                            )}
                            {entry.score ? (
                              <span className="eval-log-score">
                                <Star size={12} fill="currentColor" /> {entry.score} of 5
                              </span>
                            ) : null}
                          </div>
                        )}
                        {entry.remarks && <p className="eval-log-remarks">{entry.remarks}</p>}
                      </li>
                    ))}
                  </ol>
                )
              ) : activityModal === "whatsapp" ? (
                !chatFor ? (
                  <div className="cprof-chat-state" role="status">
                    <Loader2 size={16} className="icon-spin" /> Loading conversation…
                  </div>
                ) : chatFor.error ? (
                  <div className="cprof-chat-state is-error" role="alert">
                    <AlertTriangle size={16} /> {chatFor.error}
                  </div>
                ) : !chatFor.chat?.available || chatFor.chat.sessions.length === 0 ? (
                  <div className="cprof-chat-state">
                    No WhatsApp messages were found for this candidate.
                  </div>
                ) : (
                  <div className="cprof-chat-sessions">
                    {chatFor.chat.sessions.map((session, sessionIndex) => (
                      <div
                        className="cprof-chat-session"
                        key={session._id ?? `${session.startedAt}-${sessionIndex}`}
                      >
                        <div className="cprof-chat-session-label">
                          Conversation {sessionIndex + 1}
                          {session.startedAt
                            ? ` · ${formatDateFull(new Date(session.startedAt))}`
                            : ""}
                        </div>
                        <div className="cprof-chat-turns">
                          {session.turns.map((turn, turnIndex) => (
                            <article
                              className={`cprof-chat-turn is-${turn.direction}`}
                              key={turn.wamid ?? `${turn.at}-${turnIndex}`}
                            >
                              <span className="cprof-chat-speaker">
                                {turn.direction === "inbound" ? "Candidate" : "WhatsApp bot"}
                              </span>
                              <p>{turn.text || turn.filename || humanizeKey(turn.type)}</p>
                              <time dateTime={turn.at}>
                                {turn.at
                                  ? formatDateFull(new Date(turn.at))
                                  : "Time unavailable"}
                              </time>
                              {turn.error && (
                                <span className="cprof-chat-error">
                                  Delivery issue: {turn.error}
                                </span>
                              )}
                            </article>
                          ))}
                        </div>
                      </div>
                    ))}
                  </div>
                )
              ) : candidate.assignment_history?.length ? (
                <div className="cprof-facts">
                  {[...candidate.assignment_history].reverse().map((entry, index) => (
                    <React.Fragment key={`${entry.at}-${index}`}>
                      <div className="cprof-fact-label">
                        {entry.at ? formatDateFull(new Date(entry.at)) : "Reallocation"}
                      </div>
                      <div className="cprof-fact-value is-multiline">
                        <strong>
                          {entry.from_staff_name || "Unassigned"} → {entry.to_staff_name || "Staff"}
                        </strong>
                        {entry.by_user_name && <div>Reallocated by {entry.by_user_name}</div>}
                        <div>{entry.remarks || "No remark provided"}</div>
                      </div>
                    </React.Fragment>
                  ))}
                </div>
              ) : (
                <div className="cprof-chat-state">
                  No staff reallocations have been recorded.
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
