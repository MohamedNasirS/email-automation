/**
 * Typed client for the FastAPI resume-ingestion backend (app/api/routes.py).
 *
 * The production container uses Next.js standalone output. During local
 * development or Docker usage the frontend runs on :3000 and FastAPI on
 * :8000, so point NEXT_PUBLIC_API_BASE at the backend. A reverse-proxied
 * deployment can compile it as an empty string to keep API calls same-origin.
 */

export const API_BASE =
  process.env.NEXT_PUBLIC_API_BASE ??
  (typeof window !== "undefined" && (window.location.port === "3000" || window.location.hostname === "localhost")
    ? "http://127.0.0.1:8000"
    : "");

import { createDirectory, type DirectoryChanges, type DirectorySnapshot, type PartialListener } from "@/lib/candidateDirectory";
import type {
  WorkExperience,
  Education,
  Project,
  CandidateProfile,
  JobAnswer,
  StoredResume,
  SourceEmail,
  CandidateRecord,
  WebsiteApplication,
  AttachmentKind,
  CandidateAttachment,
  CandidateListResponse,
  AadhaarRecord,
  PassportRecord,
  IdentityDocuments,
  IdentityDocument,
  AnsweredQuestion,
  CandidateUploadResponse,
  PollAttachmentResult,
  PollMessageResult,
  PollSummary,
  AuthUser,
  SourcingClientRecord,
  DestinationGroup,
  JobOrderRecord,
  B2BEnquiryRecord,
  GeneralQueryRecord,
  GeneralQueryStatus,
  EvaluationStatus,
  StaffMember,
  StaffWorkloadRow,
  StaffWorkloadResponse,
  InterviewOutcome,
  InterviewStatus,
  MappedCandidateRow,
  MappedJobOrder,
  MappingStageEntry,
  MappingStageKey,
  MappingStagePayload,
  MappingStageState,
  MappingStageView,
  MappingView,
  MatchCategory,
  MatchDocumentsBand,
  MatchEligibility,
  MatchExplanation,
  MatchingState,
  MatchResultRow,
  MatchResultsPage,
  MatchReviewStatus,
  Office,
  OfferStatus,
  RecruitmentEvent,
  RecruitmentStatus,
  SlaAlert,
  RebalanceResult,
  RehomeResult,
  DeleteStaffResult,
  DemoAccount,
  NotificationRecord,
  WhatsAppChatResponse,
  JobOrderStaff,
} from "@/types";

export type {
  WorkExperience,
  Education,
  Project,
  CandidateProfile,
  JobAnswer,
  StoredResume,
  SourceEmail,
  CandidateRecord,
  WebsiteApplication,
  AttachmentKind,
  CandidateAttachment,
  CandidateListResponse,
  AadhaarRecord,
  PassportRecord,
  IdentityDocuments,
  IdentityDocument,
  AnsweredQuestion,
  CandidateUploadResponse,
  PollAttachmentResult,
  PollMessageResult,
  PollSummary,
  AuthUser,
  SourcingClientRecord,
  DestinationGroup,
  JobOrderRecord,
  B2BEnquiryRecord,
  GeneralQueryRecord,
  GeneralQueryStatus,
  EvaluationStatus,
  StaffMember,
  StaffWorkloadRow,
  StaffWorkloadResponse,
  SlaAlert,
  RecruitmentStatus,
  RecruitmentEvent,
  InterviewStatus,
  InterviewOutcome,
  OfferStatus,
  Office,
  MappedCandidateRow,
  MappedJobOrder,
  MappingStageEntry,
  MappingStageKey,
  MappingStagePayload,
  MappingStageState,
  MappingStageView,
  MappingView,
  MatchCategory,
  MatchDocumentsBand,
  MatchEligibility,
  MatchExplanation,
  MatchingState,
  MatchResultRow,
  MatchResultsPage,
  MatchReviewStatus,
  RebalanceResult,
  RehomeResult,
  DeleteStaffResult,
  DemoAccount,
  NotificationRecord,
  WhatsAppChatResponse,
};

export { EVALUATION_STATUSES } from "@/types";

/**
 * The accounts the login screen offers as quick-fill buttons.
 *
 * Unauthenticated, because it is read before anyone has signed in. Returns an
 * empty list when demo mode is off, which is how the buttons disappear in a
 * real deployment rather than filling credentials that no longer work.
 */
export async function fetchDemoAccounts(): Promise<DemoAccount[]> {
  try {
    const response = await fetch(`${API_BASE}/auth/demo-accounts`, { cache: "no-store" });
    if (!response.ok) return [];
    const body = (await response.json()) as { enabled: boolean; accounts: DemoAccount[] };
    return body.enabled ? body.accounts : [];
  } catch {
    // An unreachable API is reported by the login attempt itself; the buttons
    // simply do not appear.
    return [];
  }
}

export const REVIEW_CONFIDENCE_THRESHOLD = 0.85;

// --------------------------------------------------------------------------- //
//  Auth
// --------------------------------------------------------------------------- //
const TOKEN_KEY = "ats_token";

export function getToken(): string | null {
  if (typeof window === "undefined") return null;
  try {
    // sessionStorage first: a "don't remember me" login must win over a stale
    // localStorage token left by a previous session.
    return (
      window.sessionStorage.getItem(TOKEN_KEY) ??
      window.localStorage.getItem(TOKEN_KEY)
    );
  } catch {
    return null;
  }
}

/**
 * @param remember true  -> localStorage, survives closing the browser
 *                 false -> sessionStorage, cleared when the tab closes
 */
export function setToken(token: string | null, remember = true): void {
  if (typeof window === "undefined") return;
  try {
    // Always clear both, so a token never lingers in the store we aren't using.
    window.localStorage.removeItem(TOKEN_KEY);
    window.sessionStorage.removeItem(TOKEN_KEY);
    if (!token) return;
    (remember ? window.localStorage : window.sessionStorage).setItem(TOKEN_KEY, token);
  } catch {
    // Private browsing with storage disabled — the session just won't persist.
  }
}

/** Thrown when the API rejects the token, so callers can send the user back to login. */
export class UnauthorizedError extends Error {
  constructor(message = "Session expired") {
    super(message);
    this.name = "UnauthorizedError";
  }
}

/**
 * A refusal the API explained.
 *
 * Still an `Error` whose message is the sentence to show, so every existing
 * `catch` keeps working. `code` is for the few callers that act on *which*
 * refusal it was (the inbox offers "send anyway" on `someone_replied`), and
 * `data` is whatever else the API sent alongside the message.
 */
export class ApiError extends Error {
  status: number;
  code?: string;
  data?: Record<string, unknown>;

  constructor(message: string, status: number, code?: string, data?: Record<string, unknown>) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.data = data;
  }
}

export async function login(
  email: string,
  password: string,
  remember = true,
): Promise<{ token: string; user: AuthUser }> {
  const response = await fetch(`${API_BASE}/auth/login`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email, password }),
  });
  if (!response.ok) {
    let detail = "Invalid email or password";
    try {
      const body = await response.json();
      if (body?.detail) detail = String(body.detail);
    } catch {
      // keep the default
    }
    throw new Error(detail);
  }
  const data = await response.json();
  setToken(data.token, remember);
  return { token: data.token, user: data.user };
}

/** Validates a stored token on page load. */
export async function fetchMe(): Promise<AuthUser> {
  return (await request<{ user: AuthUser }>("/auth/me")).user;
}

export function saveProfilePhotoAPI(photo: string): Promise<{ user: AuthUser }> {
  return request<{ user: AuthUser }>("/auth/me/photo", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ photo }),
  });
}

export function logout(): void {
  setToken(null);
}

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const token = getToken();
  const headers = new Headers(init?.headers);
  if (token) headers.set("Authorization", `Bearer ${token}`);

  const response = await fetch(`${API_BASE}${path}`, { ...init, headers });
  if (response.status === 401) {
    // The token is gone or expired — drop it so the app returns to login
    // instead of retrying forever against a 401.
    setToken(null);
    throw new UnauthorizedError();
  }
  if (!response.ok) {
    let detail = `${response.status} ${response.statusText}`;
    let code: string | undefined;
    let data: Record<string, unknown> | undefined;
    try {
      const body = await response.json();
      if (Array.isArray(body?.detail)) {
        // FastAPI's own validation errors: a list of `{ loc, msg }`. Stringified
        // whole, they reached the toast as "[object Object]".
        detail = body.detail
          .map((item: { loc?: unknown[]; msg?: string }) => {
            const field = (item.loc ?? []).filter((part) => part !== "body").join(".");
            return field ? `${field}: ${item.msg ?? "invalid"}` : item.msg ?? "invalid";
          })
          .join("; ") || detail;
      } else if (body?.detail) {
        // Most routes send a string; a few send `{ message, ... }` so the
        // caller gets context too. Either way the toast shows words.
        detail = typeof body.detail === "object" && body.detail !== null && "message" in body.detail
          ? String(body.detail.message)
          : String(body.detail);
        if (typeof body.detail === "object" && body.detail !== null) {
          data = body.detail as Record<string, unknown>;
          if (typeof data.code === "string") code = data.code;
        }
      }
    } catch {
      // Non-JSON error body — keep the status line.
    }
    throw new ApiError(detail, response.status, code, data);
  }
  return (await response.json()) as T;
}

/**
 * A page of candidate list rows.
 *
 * These are projections, not whole records: the API leaves out the OCR payload
 * and anything else only a detail view reads. Use `getCandidate` before showing
 * or editing a full profile — saving a summary back would write away every
 * field it does not carry.
 */
export function listCandidates(limit = 200, skip = 0, withTotal = true, scope: "mine" | "all" = "mine", signal?: AbortSignal): Promise<CandidateListResponse> {
  const total = withTotal ? "" : "&with_total=false";
  return request<CandidateListResponse>(`/candidates?limit=${limit}&skip=${skip}&scope=${scope}${total}`, {
    cache: "no-store",
    signal,
  });
}

interface OverviewColumn<T> { values: T[]; index: number[] }
interface OverviewColumns {
  count: number;
  created_at: (string | null)[];
  columns: {
    status: OverviewColumn<string | null>;
    source: OverviewColumn<CandidateRecord["source"]>;
    evaluation_status: OverviewColumn<CandidateRecord["evaluation_status"]>;
    evaluated: OverviewColumn<boolean>;
    recruitment_status: OverviewColumn<CandidateRecord["recruitment_status"]>;
    placement_locked: OverviewColumn<boolean>;
    assigned: OverviewColumn<boolean>;
    assigned_staff_name: OverviewColumn<string | null>;
    destination: OverviewColumn<string | null>;
  };
}

/** One candidate as the Overview counts it: no name, no contact, not openable. */
export type OverviewRow = Pick<
  CandidateRecord,
  "status" | "source" | "evaluation_status" | "recruitment_status" | "placement_locked"
> & {
  created_at?: string | null;
  evaluated_at?: string | null;
  assigned_staff_id?: string | null;
  assigned_staff_name?: string | null;
  profile?: { destination_country?: string | null } | null;
  job?: { country?: { destination_country?: string | null } | null } | null;
};

/**
 * Everything the Overview counts, in a few dozen kilobytes.
 *
 * Rebuilt here into the fields it reads from the real list, so the same code
 * adds up both and the figures cannot move when the list arrives.
 */
export async function getOverviewRowsAPI(): Promise<OverviewRow[]> {
  const { count, created_at, columns } = await request<OverviewColumns>("/candidates/overview", { cache: "no-store" });
  const at = <T,>(column: OverviewColumn<T>, row: number) => column.values[column.index[row]];
  return Array.from({ length: count }, (_, row) => {
    const destination = at(columns.destination, row);
    return {
      created_at: created_at[row],
      status: at(columns.status, row) as CandidateRecord["status"],
      source: at(columns.source, row),
      evaluation_status: at(columns.evaluation_status, row),
      evaluated_at: at(columns.evaluated, row) ? created_at[row] ?? "yes" : null,
      recruitment_status: at(columns.recruitment_status, row),
      placement_locked: at(columns.placement_locked, row),
      assigned_staff_id: at(columns.assigned, row) ? "assigned" : null,
      assigned_staff_name: at(columns.assigned_staff_name, row),
      profile: { destination_country: destination },
    };
  });
}

/** Small requests a screen needs before it can show anything. */
const urgent = new Set<Promise<unknown>>();
/** Longest the bulk of the directory gives way for: one of them may be stuck. */
const URGENT_WAIT_MS = 4000;

/** Marks a request the bulk of the directory should let through first. */
export function beforeTheRest<T>(work: Promise<T>): Promise<T> {
  urgent.add(work);
  const settled = () => void urgent.delete(work);
  work.then(settled, settled);
  return work;
}

async function screenIsServed(): Promise<void> {
  if (urgent.size === 0) return;
  await Promise.race([
    Promise.allSettled([...urgent]),
    new Promise((resolve) => setTimeout(resolve, URGENT_WAIT_MS)),
  ]);
}

/**
 * The complete candidate directory: everything on the first call, then only
 * what changed. See `createDirectory`.
 */
const candidateDirectory = createDirectory({
  session: getToken,
  page: async (limit, skip, withTotal, signal) => {
    // The first page is what somebody is looking at. The rest is bulk, and on
    // a slow line it would crowd out the small answers the screen is waiting on.
    if (skip > 0) await screenIsServed();
    return listCandidates(limit, skip, withTotal, "all", signal);
  },
  changes: (since) =>
    request<DirectoryChanges>(`/candidates/changes?since=${encodeURIComponent(since)}`, { cache: "no-store" }),
});

/** `onPartial` hears the newest rows while a first load fetches the rest. */
export function listAllCandidates(onPartial?: PartialListener): Promise<DirectorySnapshot> {
  return candidateDirectory.load(onPartial);
}

/** Shared profile reads require the Job Orders page grant on the server. */
export type CandidateReadContext = "job-orders";

function candidateReadQuery(context?: CandidateReadContext, token?: string | null): string {
  const params = new URLSearchParams();
  if (context) params.set("context", context);
  if (token) params.set("token", token);
  const query = params.toString();
  return query ? `?${query}` : "";
}

/** The complete record for one candidate — every field, OCR payload included. */
export function getCandidate(candidateId: string, context?: CandidateReadContext): Promise<CandidateRecord> {
  return request<CandidateRecord>(`/candidates/${candidateId}${candidateReadQuery(context)}`, { cache: "no-store" });
}

/** The WhatsApp conversation stored by the separate automation service. */
export function getCandidateWhatsAppChat(candidateId: string, context?: CandidateReadContext): Promise<WhatsAppChatResponse> {
  return request<WhatsAppChatResponse>(`/candidates/${candidateId}/whatsapp-chat${candidateReadQuery(context)}`, {
    cache: "no-store",
  });
}

// --------------------------------------------------------------------------- //
//  Attendance
// --------------------------------------------------------------------------- //
export type AttendanceCode = "P" | "LT" | "EE" | "PP" | "OD" | "WFH" | "PL" | "UL" | "A" | "MP" | "WO" | "H";

export interface AttendanceDay {
  employee_id: string;
  date: string;
  status: AttendanceCode;
  check_in?: string | null;
  check_out?: string | null;
  shift_start?: string;
  shift_end?: string;
  late_minutes: number;
  early_minutes: number;
  paid_permission_minutes?: number;
  unpaid_minutes: number;
  provisional: boolean;
  /**
   * The coverage equation, computed once on the server:
   *
   *   uncovered = max(0, required - covered - approved_permission - grace)
   *
   * The browser displays these and never recomputes them. A second
   * implementation here is how the two would come to disagree.
   */
  required_shift_minutes?: number;
  actual_covered_minutes?: number;
  uncovered_minutes?: number;
  grace_minutes_applied?: number;
  approved_permission_minutes?: number;
  /** The monthly three-hour paid permission (approved late / early time). */
  permission_minutes_allowed?: number;
  permission_minutes_used?: number;
  permission_minutes_remaining?: number;
  /** The automatic 60-minute grace for late / early time without permission. */
  grace_minutes_allowed?: number;
  grace_minutes_used?: number;
  grace_minutes_remaining?: number;
  permission_occasions_used?: number;
  permission_warning?: boolean;
  permission_exhausted?: boolean;
  /** Set when a manager changed the day by hand. */
  status_overridden?: boolean;
  /** The finance manager's (or Super Admin's) edit that decided this day, if any. */
  correction?: {
    id: string;
    status: string;
    remarks: string;
    corrected_by: string;
    corrected_at: string;
  } | null;
}

export interface AttendanceMonth {
  employee_id: string;
  year: number;
  month: number;
  days: AttendanceDay[];
  totals: {
    paid_permission_minutes: number;
    approved_permission_minutes?: number;
    grace_minutes?: number;
    unpaid_minutes: number;
    permission_occasions: number;
    /** Paid permission a month: 180 min from November 2026. */
    permission_allowance_minutes?: number;
    grace_allowance_minutes?: number;
    /** Months before November 2026: one 60-minute balance, two occasions. */
    shared_allowance?: boolean;
    permission_occasion_limit?: number | null;
  };
  salary_preview?: { label: "PROVISIONAL"; attendance_lop: number };
}

export interface AttendancePermission extends ApprovalState {
  id: string;
  employee_id: string;
  attendance_date: string;
  /**
   * `early_check_in` is required before an employee may punch in ahead of their
   * shift — the backend refuses the punch without an approved one. It was
   * missing from this union, so the request could not be made from the app at
   * all and an early arrival simply failed.
   */
  kind:
    | "late"
    | "early_exit"
    | "early_check_in"
    | "official_duty"
    | "work_from_home"
    | "paid_leave"
    | "unpaid_leave"
    /** Rotational weekly off: this day off instead of Sunday, once approved. */
    | "weekly_off";
  requested_minutes: number;
  reason: string;
  /**
   * `awaiting_cover`: a leave day whose named cover has not accepted yet. It
   * reaches the manager (or, for a manager's leave, the super admin) only once
   * the cover accepts, and becomes `pending` then.
   */
  status: "awaiting_cover" | "pending" | "approved" | "rejected";
  created_at?: string;
  updated_at?: string;
  decision_reason?: string;
  decided_by?: string;
  decided_at?: string;
  /** Leave only: the colleague asked to do this person's work that day. */
  cover_employee_id?: string | null;
  cover_employee_name?: string | null;
  cover_status?: "requested" | "accepted" | "declined" | null;
  cover_note?: string | null;
  /** Set once the leave day's work has been handed to the cover. */
  cover_handover?: {
    status: "active" | "settled" | "skipped";
    handed_over?: number;
    completed?: number;
    returned?: number;
    reason?: string;
  } | null;
  /** Present on `/attendance/cover-requests`: who asked. */
  employee_name?: string;
}

/**
 * Where a request stands with its approvers (see `app/attendance/approvals.py`).
 *
 * Every request needs the manager stage. Paid leave, LOP and Extra OT also need
 * the finance stage; both must approve, in either order, and one rejection is
 * final. Present on list and decision responses.
 */
export type ApprovalStage = "manager" | "finance";

export interface ApprovalRecord {
  approved: boolean;
  by: string;
  by_name: string;
  reason: string;
  at: string;
}

export interface ApprovalState {
  approval_stages?: ApprovalStage[];
  approvals?: Partial<Record<ApprovalStage, ApprovalRecord>>;
  /** Stages still to approve while the request is pending. */
  awaiting_stages?: ApprovalStage[];
  /** Whether the signed-in user has a stage of this request left to decide. */
  can_decide?: boolean;
  employee_name?: string;
  employee_branch?: string;
}

export interface CoverColleague {
  id: string;
  name: string;
  branch: string;
}

/** Colleagues the signed-in user may ask to cover a leave day. */
export function fetchCoverColleagues(): Promise<{ items: CoverColleague[] }> {
  return request("/attendance/cover-colleagues", { cache: "no-store" });
}

/** Leave days colleagues have asked the signed-in user to cover. */
export function fetchCoverRequests(): Promise<{ items: AttendancePermission[]; count: number }> {
  return request("/attendance/cover-requests", { cache: "no-store" });
}

export function respondToCoverRequest(permissionId: string, accepted: boolean, note = "") {
  return request<{ status: string; permission: AttendancePermission }>(
    `/attendance/permissions/${permissionId}/cover-response`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ accepted, note }),
    },
  );
}

export function nominateLeaveCover(permissionId: string, coverEmployeeId: string) {
  return request<{ status: string; permission: AttendancePermission }>(
    `/attendance/permissions/${permissionId}/cover`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cover_employee_id: coverEmployeeId }),
    },
  );
}

const employeeQuery = (employeeId?: string) => employeeId ? `?employee_id=${encodeURIComponent(employeeId)}` : "";

/** Active employees visible to the signed-in attendance manager. */
export function fetchAttendanceEmployees(): Promise<{ count: number; items: StaffMember[] }> {
  return request("/attendance/employees", { cache: "no-store" });
}

export function fetchAttendanceDay(day: string, employeeId?: string): Promise<AttendanceDay> {
  return request(`/attendance/day/${day}${employeeQuery(employeeId)}`, { cache: "no-store" });
}

export function fetchAttendanceMonth(year: number, month: number, employeeId?: string): Promise<AttendanceMonth> {
  return request(`/attendance/month/${year}/${month}${employeeQuery(employeeId)}`, { cache: "no-store" });
}

/** What the self-service picker can choose. */
export type WeeklyOffDay = "sunday" | "friday";

/** Any day can be the weekly off through an approved rotational request. */
export type Weekday = "monday" | "tuesday" | "wednesday" | "thursday" | "friday" | "saturday" | "sunday";

/** One Monday-to-Sunday week and which of its days is the weekly off. */
export interface WeeklyOffWeek {
  week_start: string;
  friday: string;
  sunday: string;
  day: Weekday;
  /** The date of `day` in this week. */
  off_date?: string;
  /** A rotational weekly off the manager approved; the picker cannot change it. */
  approved?: boolean;
  /** Thursday 11:59 PM (office time): the last moment to change this week. */
  deadline: string;
  locked: boolean;
}

export function fetchAttendanceWeeklyOff(): Promise<{ employee_id: string; default: WeeklyOffDay; weeks: WeeklyOffWeek[] }> {
  return request("/attendance/weekly-off", { cache: "no-store" });
}

export function updateAttendanceWeeklyOff(weekStart: string, day: WeeklyOffDay): Promise<{ status: string; week: WeeklyOffWeek }> {
  return request("/attendance/weekly-off", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ week_start: weekStart, day }),
  });
}

export function recordAttendancePunch(action: "check_in" | "check_out", employeeId?: string) {
  return request<{ status: "recorded" | "duplicate"; event: { occurred_at: string }; attendance: AttendanceDay }>("/attendance/punch", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action, employee_id: employeeId, idempotency_key: crypto.randomUUID(), source: "web" }),
  });
}

export function requestAttendancePermission(payload: {
  employee_id?: string;
  attendance_date: string;
  kind: AttendancePermission["kind"];
  requested_minutes: number;
  reason: string;
  cover_employee_id?: string;
}) {
  return request<{ status: string }>("/attendance/permissions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function fetchAttendancePermissions(
  year: number,
  month: number,
  employeeId?: string,
): Promise<{ items: AttendancePermission[]; count: number }> {
  const params = new URLSearchParams({ year: String(year), month: String(month) });
  if (employeeId) params.set("employee_id", employeeId);
  return request(`/attendance/permissions?${params.toString()}`, { cache: "no-store" });
}

export function decideAttendancePermission(
  permissionId: string,
  approved: boolean,
  reason: string,
): Promise<{ status: string; permission: AttendancePermission }> {
  return request(`/attendance/permissions/${permissionId}/decision`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ approved, reason }),
  });
}

// --------------------------------------------------------------------------- //
//  Extra OT
//
//  Staff -> manager and finance manager -> approval, and a manager's own
//  request goes to an administrator and the finance manager. Only approved
//  minutes reach payroll.
// --------------------------------------------------------------------------- //
export interface ExtraOtRequest extends ApprovalState {
  id: string;
  employee_id: string;
  attendance_date: string;
  requested_minutes: number;
  reason: string;
  status: "pending" | "approved" | "rejected";
  created_at?: string;
  updated_at?: string;
  decision_reason?: string;
  decided_by?: string;
  decided_at?: string;
}

export function requestExtraOt(payload: {
  employee_id?: string;
  attendance_date: string;
  requested_minutes: number;
  reason: string;
}): Promise<{ status: string; request: ExtraOtRequest }> {
  return request("/attendance/extra-ot", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function fetchExtraOtRequests(
  year: number,
  month: number,
  employeeId?: string,
): Promise<{ items: ExtraOtRequest[]; count: number }> {
  const params = new URLSearchParams({ year: String(year), month: String(month) });
  if (employeeId) params.set("employee_id", employeeId);
  return request(`/attendance/extra-ot?${params.toString()}`, { cache: "no-store" });
}

export function decideExtraOt(
  requestId: string,
  approved: boolean,
  reason: string,
): Promise<{ status: string; request: ExtraOtRequest }> {
  return request(`/attendance/extra-ot/${requestId}/decision`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ approved, reason }),
  });
}

// --------------------------------------------------------------------------- //
//  Duty planning
//
//  A duty plan rosters one date as a working day and is what makes a Sunday
//  count. Distinct from a rolling shift change, which sets the hours from a date
//  onwards and says nothing about which days are worked.
// --------------------------------------------------------------------------- //
export interface DutyPlan {
  id: string;
  employee_id: string;
  /** Stored as the assignment's effective date; a plan covers exactly one day. */
  effective_from: string;
  shift: { start: string; end: string; break_minutes: number };
  reason: string;
  kind: "planned_duty";
  assigned_by?: string;
  created_at?: string;
}

export function createDutyPlan(payload: {
  employee_id: string;
  attendance_date: string;
  shift: { start: string; end: string; break_minutes: number };
  reason: string;
}): Promise<{ status: string; duty_plan: DutyPlan }> {
  return request("/attendance/duty-plans", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function fetchDutyPlans(
  year: number,
  month: number,
  employeeId?: string,
): Promise<{ items: DutyPlan[]; count: number }> {
  const params = new URLSearchParams({ year: String(year), month: String(month) });
  if (employeeId) params.set("employee_id", employeeId);
  return request(`/attendance/duty-plans?${params.toString()}`, { cache: "no-store" });
}

export function deleteDutyPlan(planId: string): Promise<{ status: string; id: string }> {
  return request(`/attendance/duty-plans/${planId}`, { method: "DELETE" });
}

export interface PayrollRow {
  employee_id: string;
  name: string;
  branch: string;
  staff_code?: string;
  /** False for payroll-only staff (no CRM access): no attendance, no deductions. */
  attendance_tracked?: boolean;
  /** False for someone deactivated who is still owed this month's salary. */
  active?: boolean;
  monthly_salary: number;
  deduction: number;
  net_salary: number;
  approved_ot_minutes: number;
  /** Approved OT spent cancelling late / short time before anything is paid. */
  ot_offset_minutes: number;
  /** Approved OT left after the offset, paid as Extra OT. */
  paid_ot_minutes: number;
  extra_ot_amount: number;
  /** Approved reimbursements paid with this month's salary. */
  reimbursement_amount: number;
  /** Incentives entered when the payslip was issued. */
  incentive_amount: number;
  incentives: PayrollIncentive[];
  /** When the salary was paid; set before the payslip can be downloaded. */
  payment_date?: string | null;
  payslip_issued: boolean;
  /** What the payroll rules produce, before any admin override. */
  computed_payable: number;
  /** What is actually paid: the override when there is one. */
  total_payable: number;
  net_payable_overridden: boolean;
  override_remarks?: string | null;
  overridden_by_name?: string | null;
  present_days: number;
  absent_days: number;
  unpaid_minutes: number;
  unpaid_minutes_before_ot: number;
  late_unpaid_minutes: number;
  grace_minutes: number;
  /** Late / early time paid from the monthly three-hour permission. */
  permission_minutes?: number;
  /** 180 from November 2026; 0 for earlier months (one shared 60-minute grace). */
  permission_allowance_minutes?: number;
  grace_allowance_minutes?: number;
  paid_leave_days: number;
  calendar_days: number;
  required_working_days: number;
  daily_lop_rate: number;
  weekly_off_pattern: "sunday" | "alternate_friday";
  alternate_friday_parity: number;
  status: "draft" | "paid";
}

export interface PayrollMonth {
  year: number;
  month: number;
  basis: "required_working_days";
  grace_allowance_minutes: number;
  permission_allowance_minutes?: number;
  paid_leave_allowance_days: number;
  items: PayrollRow[];
  branch?: string | null;
  branches: string[];
  /** Whether this session may override net payable (administrators). */
  can_override: boolean;
  /** Payslips exist from the last day of the month onwards. */
  payslips_available: boolean;
}

export function fetchPayrollMonth(year: number, month: number, branch?: string): Promise<PayrollMonth> {
  const query = branch ? `?branch=${encodeURIComponent(branch)}` : "";
  return request(`/payroll/${year}/${month}${query}`, { cache: "no-store" });
}

export function updatePayrollPolicy(employeeId: string, payload: {
  monthly_salary: number;
}) {
  return request(`/payroll/employees/${employeeId}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function updatePayrollStatus(year: number, month: number, employeeId: string, paid: boolean) {
  return request(`/payroll/${year}/${month}/employees/${employeeId}/status`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ paid }),
  });
}

export function overrideNetPayable(
  year: number, month: number, employeeId: string, amount: number | null, remarks: string,
) {
  return request(`/payroll/${year}/${month}/employees/${employeeId}/net-payable`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ amount, remarks }),
  });
}

export interface NetPayableLog {
  id: string;
  employee_id: string;
  employee_name: string;
  computed_payable: number;
  previous_payable: number;
  new_payable: number;
  cleared: boolean;
  remarks: string;
  actor_name: string;
  actor_email: string;
  created_at: string;
}

export function fetchNetPayableLogs(year: number, month: number): Promise<{ items: NetPayableLog[] }> {
  return request(`/payroll/${year}/${month}/net-payable-logs`, { cache: "no-store" });
}

function withToken(path: string): string {
  const token = getToken();
  return `${API_BASE}${path}${token ? `?token=${encodeURIComponent(token)}` : ""}`;
}

export interface PayrollIncentive {
  id: string;
  employee_id: string;
  employee_name: string;
  year: number;
  month: number;
  amount: number;
  remarks: string;
  incentive_date: string;
  created_by_name?: string;
  created_at: string;
}

export function fetchIncentives(year: number, month: number): Promise<{ items: PayrollIncentive[]; can_manage: boolean }> {
  return request(`/payroll/${year}/${month}/incentives`, { cache: "no-store" });
}

export function addIncentive(year: number, month: number, payload: {
  employee_id: string;
  amount: number;
  remarks: string;
  incentive_date?: string;
}): Promise<{ status: string; incentive: PayrollIncentive }> {
  return request(`/payroll/${year}/${month}/incentives`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function deleteIncentive(year: number, month: number, incentiveId: string) {
  return request(`/payroll/${year}/${month}/incentives/${incentiveId}`, { method: "DELETE" });
}

export function savePayslipDetails(
  year: number, month: number, employeeId: string,
  details: { payment_date: string },
) {
  return request(`/payroll/${year}/${month}/employees/${employeeId}/payslip-details`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(details),
  });
}

export function payslipUrl(year: number, month: number, employeeId: string): string {
  return withToken(`/payroll/${year}/${month}/employees/${employeeId}/payslip`);
}

export interface Reimbursement {
  id: string;
  employee_id: string;
  employee_name: string;
  amount: number;
  description: string;
  expense_date: string;
  status: "pending" | "approved" | "rejected";
  attachment?: { filename: string; content_type: string; size: number } | null;
  decision_note?: string;
  decided_by_name?: string;
  payroll_year?: number;
  payroll_month?: number;
  created_at: string;
  decided_at?: string;
}

export function fetchReimbursements(): Promise<{ items: Reimbursement[]; can_decide: boolean }> {
  return request("/payroll/reimbursements", { cache: "no-store" });
}

export function submitReimbursement(payload: {
  amount: number;
  description: string;
  expense_date: string;
  attachment?: File | null;
}): Promise<{ status: string; reimbursement: Reimbursement }> {
  const body = new FormData();
  body.append("amount", String(payload.amount));
  body.append("description", payload.description);
  body.append("expense_date", payload.expense_date);
  if (payload.attachment) body.append("attachment", payload.attachment);
  return request("/payroll/reimbursements", { method: "POST", body });
}

export function decideReimbursement(id: string, approved: boolean, note: string) {
  return request(`/payroll/reimbursements/${id}/decision`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ approved, note }),
  });
}

export function reimbursementAttachmentUrl(id: string): string {
  return withToken(`/payroll/reimbursements/${id}/attachment`);
}

// ---- Branches --------------------------------------------------------------- //
export function fetchBranches(): Promise<{ items: string[] }> {
  return request("/branches", { cache: "no-store" });
}

export interface WhatsAppLine {
  /** Meta's id for the line, as a candidate's `source_bot_id` has it. */
  id: string;
  phone: string;
  name: string;
}

export function fetchWhatsAppLines(): Promise<{ items: WhatsAppLine[] }> {
  return request("/whatsapp-lines", { cache: "no-store" });
}

export function createBranch(name: string): Promise<{ status: string; name: string; items: string[] }> {
  return request("/branches", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name }),
  });
}

export function deleteBranch(name: string): Promise<{ status: string; items: string[] }> {
  return request(`/branches/${encodeURIComponent(name)}`, { method: "DELETE" });
}

// ---- Government holidays ---------------------------------------------------- //
/** A date declared a holiday for every employee: no attendance owed, no payroll change. */
export interface GovernmentHoliday {
  id: string;
  /** YYYY-MM-DD */
  date: string;
  name: string;
}

/** One row of the circulated 2026 list, built into the backend. */
export interface BuiltinHoliday {
  date: string;
  name: string;
  /** False for dates before October 2026, which were settled by hand. */
  applied: boolean;
}

export function fetchHolidays(): Promise<{ items: GovernmentHoliday[]; builtin: BuiltinHoliday[] }> {
  return request("/holidays", { cache: "no-store" });
}

export function createHoliday(
  date: string,
  name: string,
): Promise<{ status: string; holiday: GovernmentHoliday; items: GovernmentHoliday[] }> {
  return request("/holidays", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ date, name }),
  });
}

export function deleteHoliday(id: string): Promise<{ status: string; items: GovernmentHoliday[] }> {
  return request(`/holidays/${encodeURIComponent(id)}`, { method: "DELETE" });
}

// ---- Work timing ------------------------------------------------------------ //
export interface WorkShift {
  start: string;
  end: string;
  break_minutes: number;
}

export interface WorkTiming {
  employee_id: string;
  current: WorkShift;
  history: { id: string; effective_from: string; shift: WorkShift; reason: string }[];
}

export function fetchWorkTiming(employeeId: string): Promise<WorkTiming> {
  return request(`/attendance/shifts/${employeeId}`, { cache: "no-store" });
}

export function assignWorkTiming(payload: {
  employee_id: string;
  effective_from: string;
  shift: WorkShift;
  reason: string;
}) {
  return request("/attendance/shifts", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...payload, kind: "recurring" }),
  });
}

export function setAttendanceLeave(payload: {
  employee_id: string;
  attendance_date: string;
  status: "PL" | "UL" | "H";
  reason: string;
}): Promise<{ status: string; calendar_day: { status: "PL" | "UL" | "H"; converted_from_paid_leave?: boolean } }> {
  return request("/attendance/calendar", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

/**
 * What a finance manager's edit sets a day to. Present, work from home and
 * official duty pay the full day; a weekly off owes nothing; absent deducts it; `calculated` works the
 * day out from the check-in and check-out, so late or early time still counts.
 */
export type AttendanceCorrectionStatus = "P" | "WFH" | "OD" | "WO" | "A" | "calculated";

/** A finance manager's (or Super Admin's) edit of one employee's day. Times are HH:mm office time. */
export function correctAttendance(payload: {
  employee_id: string;
  attendance_date: string;
  status: AttendanceCorrectionStatus;
  check_in?: string | null;
  check_out?: string | null;
  remarks: string;
}): Promise<{ status: string; attendance: AttendanceDay }> {
  return request("/attendance/corrections", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

/** One manual change to attendance: a correction or an older label-only status override. */
export interface AttendanceChangeRecord {
  id: string;
  kind: "correction" | "status_override";
  employee_id: string;
  employee_name: string;
  attendance_date: string;
  status: string | null;
  previous_status: string | null;
  check_in: string | null;
  check_out: string | null;
  previous_check_in: string | null;
  previous_check_out: string | null;
  remarks: string;
  changed_by: string;
  changed_at: string | null;
}

export function fetchAttendanceChanges(employeeId?: string): Promise<{ items: AttendanceChangeRecord[] }> {
  const query = employeeId ? `?employee_id=${encodeURIComponent(employeeId)}` : "";
  return request(`/attendance/corrections${query}`, { cache: "no-store" });
}

/** Fetch the separately stored Aadhaar and passport records for one candidate. */
export function getCandidateIdentity(candidateId: string, context?: CandidateReadContext): Promise<IdentityDocuments> {
  return request<IdentityDocuments>(`/candidates/${candidateId}/identity${candidateReadQuery(context)}`, {
    cache: "no-store",
  });
}

/** Backward-compatible identity lookup used by older profile views. */
export async function fetchIdentityDocuments(candidateId: string): Promise<IdentityDocuments> {
  try {
    return await getCandidateIdentity(candidateId);
  } catch {
    return { candidate_id: candidateId, aadhaar: [], passport: [] };
  }
}

/** Runs the poll inline; the request is held open for the whole batch. */
export function triggerPoll(): Promise<PollSummary> {
  return request<PollSummary>("/ingest/poll", { method: "POST" });
}

interface QueuedPoll {
  task_id: string;
  state: string;
  /**
   * Present only when there was no worker to queue on, in which case the API
   * ran the cycle inside the request and this is its summary — there is no
   * task to wait for. Without reading it, a client sees a 200 with no task id
   * and asks after `/ingest/tasks/undefined` until it times out.
   */
  result?: PollSummary;
}

interface PollTaskStatus {
  task_id: string;
  state: string;
  ready: boolean;
  result?: PollSummary;
  error?: string;
}

/**
 * How long to wait for a queued cycle before giving up on it.
 *
 * Generous because a sync now drains the mailbox rather than taking one batch
 * off the top: a backlog that used to need eight presses of Sync is one press
 * that runs eight times as long. Ten minutes was comfortable for a single
 * batch and is not for a drain, and timing out here does not stop the run —
 * it only stops this page watching it, which reads to the user as a failure
 * that did not happen.
 */
const POLL_TIMEOUT_MS = 45 * 60 * 1000;
/**
 * Status checks back off as the run goes on. A cycle with two emails in it
 * finishes in seconds, so the first checks are quick; one grinding through a
 * mailbox of scans takes minutes, and asking after it every two seconds for
 * that whole time was hundreds of pointless requests against Uvicorn — each one
 * a Redis round trip to the result backend — while the worker was busy.
 */
const POLL_FIRST_INTERVAL_MS = 1000;
const POLL_MAX_INTERVAL_MS = 15000;
const POLL_BACKOFF_FACTOR = 1.5;
/** Consecutive status-check failures tolerated before calling the run lost. */
const POLL_MAX_CONSECUTIVE_ERRORS = 5;

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * Run a Gmail poll, off the request path when that is possible.
 *
 * With a Celery worker up, the cycle is queued and this polls for its result,
 * so no single HTTP request is held open through OCR and the LLM. With no
 * worker, it falls back to the inline endpoint — the app works either way, and
 * running a worker is an optimisation rather than a deployment requirement.
 */
export async function runPollCycle(): Promise<PollSummary> {
  let queued: QueuedPoll;
  try {
    queued = await request<QueuedPoll>("/ingest/poll/async", { method: "POST" });
  } catch (err) {
    // A dead session must still send the user to login, not silently retry
    // against an endpoint that will reject them the same way.
    if (err instanceof UnauthorizedError) throw err;
    return triggerPoll();
  }

  // No worker was running, so the API polled inline and this is the finished
  // batch. Nothing to wait for — and nothing to re-run: asking for another
  // cycle here would put every message through OCR a second time.
  if (queued.result) return queued.result;
  if (!queued.task_id) return triggerPoll();

  const deadline = Date.now() + POLL_TIMEOUT_MS;
  let consecutiveErrors = 0;
  let interval = POLL_FIRST_INTERVAL_MS;

  for (;;) {
    await sleep(interval);
    interval = Math.min(Math.round(interval * POLL_BACKOFF_FACTOR), POLL_MAX_INTERVAL_MS);

    let status: PollTaskStatus;
    try {
      status = await request<PollTaskStatus>(`/ingest/tasks/${queued.task_id}`, {
        cache: "no-store",
      });
      consecutiveErrors = 0;
    } catch (err) {
      if (err instanceof UnauthorizedError) throw err;
      // The batch is running on a worker, not in this request. A blip while
      // asking after it says nothing about whether it is still going, so keep
      // asking rather than reporting a failure that did not happen.
      consecutiveErrors += 1;
      if (consecutiveErrors >= POLL_MAX_CONSECUTIVE_ERRORS) {
        throw new Error(
          "Lost contact with the API while the poll was running. It may still " +
            "finish in the background — refresh to see what was ingested.",
        );
      }
      continue;
    }

    if (status.state === "FAILURE") {
      console.warn("Async worker task failed, falling back to inline poll:", status.error);
      return triggerPoll();
    }
    if (status.state === "SUCCESS" && status.result) {
      return status.result;
    }
    if (Date.now() > deadline) {
      throw new Error(
        "The poll is still running after 10 minutes. It will finish in the background — " +
          "refresh to see the candidates it ingested.",
      );
    }
  }
}

export function updateCandidateProfile(
  candidateId: string,
  profile: CandidateProfile,
): Promise<CandidateRecord> {
  return request<CandidateRecord>(`/candidates/${candidateId}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(profile),
  });
}

/** Create a candidate manually, optionally enriching the profile from documents. */
export function uploadCandidateDocuments(files: {
  resume?: File | null;
  aadhaar?: File[];
  passport?: File[];
  full_name?: string;
  email?: string;
  phone?: string;
  job_id?: string;
  destination_countries?: string[];
}): Promise<CandidateUploadResponse> {
  const body = new FormData();
  if (files.resume) body.append("resume", files.resume);
  files.aadhaar?.forEach((file) => body.append("aadhaar", file));
  files.passport?.forEach((file) => body.append("passport", file));
  if (files.full_name) body.append("full_name", files.full_name);
  if (files.email) body.append("email", files.email);
  if (files.phone) body.append("phone", files.phone);
  if (files.job_id) body.append("job_id", files.job_id);
  // Repeated rather than joined: the backend reads `destination_country` as a
  // list, and a comma-joined string would be one unmatchable country name the
  // moment a country has a comma in it.
  files.destination_countries?.forEach((country) => {
    if (country) body.append("destination_country", country);
  });
  return request<CandidateUploadResponse>("/candidates/upload", {
    method: "POST",
    body,
  });
}

export function verifyCandidate(candidateId: string): Promise<CandidateRecord> {
  return request<CandidateRecord>(`/candidates/${candidateId}/verify`, { method: "POST" });
}

export function unverifyCandidate(candidateId: string): Promise<CandidateRecord> {
  return request<CandidateRecord>(`/candidates/${candidateId}/unverify`, { method: "POST" });
}

export function deleteCandidateAPI(candidateId: string): Promise<{ status: string; message: string }> {
  return request<{ status: string; message: string }>(`/api/v1/candidates/${candidateId}`, {
    method: "DELETE",
  });
}

export function resumeDownloadUrl(candidateId: string, context?: CandidateReadContext): string {
  const query = candidateReadQuery(context, getToken());
  return `${API_BASE}/candidates/${candidateId}/resume${query}`;
}

/**
 * Upload a newer CV. The one it replaces stays on the record as a
 * `previous_cv` attachment; nothing is deleted.
 */
export function replaceCandidateResume(candidateId: string, file: File): Promise<CandidateRecord> {
  const body = new FormData();
  body.append("file", file);
  return request<CandidateRecord>(`/candidates/${candidateId}/resume`, { method: "PUT", body });
}

export function addCandidateAttachment(
  candidateId: string,
  file: File,
  kind: AttachmentKind,
  label: string,
): Promise<CandidateRecord> {
  const body = new FormData();
  body.append("file", file);
  body.append("kind", kind);
  body.append("label", label);
  return request<CandidateRecord>(`/candidates/${candidateId}/attachments`, { method: "POST", body });
}

export function deleteCandidateAttachment(candidateId: string, attachmentId: string): Promise<CandidateRecord> {
  return request<CandidateRecord>(`/candidates/${candidateId}/attachments/${attachmentId}`, {
    method: "DELETE",
  });
}

/** Token in the query, as `resumeDownloadUrl` — see `saveFile` for why. */
export function attachmentDownloadUrl(
  candidateId: string,
  attachmentId: string,
  context?: CandidateReadContext,
): string {
  const query = candidateReadQuery(context, getToken());
  return `${API_BASE}/candidates/${candidateId}/attachments/${attachmentId}${query}`;
}

/**
 * The Aadhaar or passport scan behind one identity row.
 *
 * The record id is scoped to the candidate id server-side, so this is not a
 * second way to reach a document — holding a record id is not authorisation.
 * An Aadhaar is refused with a 403 to anyone who is not an administrator, for
 * the same reason its number is masked: the card is the number. Ask
 * `file_available` on the record before offering the link.
 */
export function identityFileUrl(
  candidateId: string,
  documentType: "aadhaar" | "passport",
  recordId: string,
  context?: CandidateReadContext,
): string {
  const query = candidateReadQuery(context, getToken());
  return (
    `${API_BASE}/candidates/${candidateId}/identity/` +
    `${documentType}/${encodeURIComponent(recordId)}/file${query}`
  );
}

// ---- System / ingestion configuration ----
export interface IngestRules {
  provider: string;
  mailbox: {
    account: string;
    configured: boolean;
    accounts?: Array<{
      address: string;
      provider: string;
      configured: boolean;
    }>;
    inbox_folder: string;
    processed_folder: string;
    deleted_folder: string;
    gmail_query: string;
  };
  gates: {
    detector_min_score: number;
    inspect_all_documents: boolean;
    min_image_attachment_bytes: number;
    min_ingest_confidence: number;
  };
  attachments: { accepted_extensions: string[] };
  ignored_senders: string[];
  ocr: {
    provider: string;
    min_text_chars: number;
    dpi: number;
    chunk_pages: number;
    max_pages: number;
    give_up_pages: number;
    languages: string;
    provider_configured: boolean;
  };
  extraction: { model: string; configured: boolean };
  auto_reply: { enabled: boolean };
}

/** The rules the pipeline actually applies — read-only, no credentials in it. */
export function fetchIngestRules(): Promise<IngestRules> {
  return request<IngestRules>("/ingest/rules", { cache: "no-store" });
}

export function fetchWorkerStatus(): Promise<{ available: boolean }> {
  return request<{ available: boolean }>("/ingest/workers", { cache: "no-store" });
}

/** Unauthenticated liveness probe — used by Settings to report API reachability. */
export async function fetchHealth(): Promise<{ status: string; candidates: number }> {
  const response = await fetch(`${API_BASE}/health`, { cache: "no-store" });
  if (!response.ok) throw new Error(`API replied ${response.status}`);
  return (await response.json()) as { status: string; candidates: number };
}

// --------------------------------------------------------------------------- //
//  Staff administration (requires the Staff page permission)
// --------------------------------------------------------------------------- //
export function listStaff(includeInactive = true): Promise<{ count: number; items: StaffMember[] }> {
  return request<{ count: number; items: StaffMember[] }>(
    `/staff?include_inactive=${includeInactive}`,
    { cache: "no-store" },
  );
}

/** The workload matrix: one row per staff member, with evaluated/assigned progress. */
export function fetchStaffWorkload(): Promise<StaffWorkloadResponse> {
  return request<StaffWorkloadResponse>("/staff/workload", { cache: "no-store" });
}

/**
 * Add a staff account to the roster.
 *
 * Creates and nothing else — existing allocations are left exactly where they
 * are. The new account fills up through the normal least-loaded rule as
 * résumés arrive; moving the pile that is already there is `rebalanceCandidates`,
 * which the admin triggers deliberately.
 */
export function createStaff(payload: {
  email: string;
  password: string;
  name?: string;
  keywords?: string[];
  phone?: string;
}): Promise<{ staff: StaffMember }> {
  return request<{ staff: StaffMember }>("/staff", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function updateStaff(
  staffId: string,
  payload: {
    email?: string;
    name?: string;
    keywords?: string[];
    active?: boolean;
    password?: string;
    phone?: string;
  },
): Promise<{ staff: StaffMember }> {
  return request<{ staff: StaffMember }>(`/staff/${staffId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

/**
 * Delete a staff account and deal with the queue it was holding.
 *
 * Redistribution defaults on for a reason: the deleted account's candidates
 * otherwise point at a user that no longer exists, which makes them invisible
 * to every staff dashboard and accountable to nobody.
 *
 * The reply says what happened to each half — `reallocated` unviewed profiles
 * went straight to the least-loaded staff, `orphaned` reviewed ones kept their
 * verdict and are waiting on `rehomeOrphans`.
 */
export function deleteStaff(staffId: string, rebalance = true): Promise<DeleteStaffResult> {
  return request<DeleteStaffResult>(`/staff/${staffId}?rebalance=${rebalance}`, {
    method: "DELETE",
  });
}

// --------------------------------------------------------------------------- //
//  Allocation
// --------------------------------------------------------------------------- //
export interface AssignCandidateResult {
  status: string;
  whatsapp_notified?: boolean;
  /** Present when the destination country was changed in the same step. */
  destination_country?: string;
  destination_changed?: boolean;
}

/**
 * Move one profile to a named staff member.
 *
 * Passing `destinationCountry` (different from the current one) also moves the
 * candidate's destination, through the same audited route as a cross-desk
 * reassignment — the way to hand someone to a staff member on another desk.
 * `remarks` is then required, as the reason for the move.
 */
export function assignCandidate(
  candidateId: string,
  staffId: string,
  remarks = "",
  destinationCountry?: string | null,
): Promise<AssignCandidateResult> {
  return request<AssignCandidateResult>(`/candidates/${candidateId}/assign`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      staff_id: staffId,
      remarks,
      ...(destinationCountry ? { destination_country: destinationCountry } : {}),
    }),
  });
}

/**
 * Let the balancer place one profile: it goes to whoever is holding the fewest.
 *
 * The same call ingestion makes, so a profile placed from the console lands
 * exactly where an automatically-allocated one would have. `reason` is
 * "workload", or "no_staff" when there is no active account to place it with.
 */
export function autoAssignCandidate(candidateId: string): Promise<{
  candidate_id: string;
  assigned_staff_id: string | null;
  assigned_staff_name: string | null;
  reason: string;
}> {
  return request(`/candidates/${candidateId}/auto-assign`, { method: "POST" });
}

/**
 * Level the whole collection across the active roster.
 *
 * Profiles that have already been viewed or evaluated stay where they are, so
 * this is safe to run on a working system — it moves untouched work only.
 */
export function rebalanceCandidates(): Promise<RebalanceResult> {
  return request<RebalanceResult>("/candidates/rebalance", { method: "POST" });
}

/**
 * Hand every profile stranded on a deleted account to somebody who exists.
 *
 * The one thing a rebalance cannot do. An orphan is orphaned precisely because
 * it had already been reviewed, and a rebalance is defined by leaving reviewed
 * profiles alone — so calling `rebalanceCandidates` on a pile of orphans moves
 * none of them and the console's warning never clears. This re-homes them with
 * their verdict, score, notes and first-open timestamp intact.
 */
export function rehomeOrphans(): Promise<RehomeResult> {
  return request<RehomeResult>("/candidates/rehome-orphans", { method: "POST" });
}

// --------------------------------------------------------------------------- //
//  Evaluation (staff workspace)
// --------------------------------------------------------------------------- //
/** Stamp first view. Idempotent — re-opening a profile does not move the clock. */
export function markCandidateViewed(
  candidateId: string,
): Promise<{ status: string; first_view: boolean }> {
  return request<{ status: string; first_view: boolean }>(`/candidates/${candidateId}/view`, {
    method: "POST",
  });
}

export function evaluateCandidate(
  candidateId: string,
  payload: { status: EvaluationStatus; score?: number | null; notes?: string | null },
): Promise<CandidateRecord> {
  return request<CandidateRecord>(`/candidates/${candidateId}/evaluate`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

/**
 * Server settings the interface has to agree with.
 *
 * Chiefly the SLA threshold, which drives every countdown in the staff queue —
 * assuming 10 hours in the browser would start lying the moment it is changed.
 */
export function fetchUiConfig(): Promise<{
  sla_threshold_hours: number;
  auto_assign_enabled: boolean;
}> {
  return request("/config", { cache: "no-store" });
}

// --------------------------------------------------------------------------- //
//  Notifications
// --------------------------------------------------------------------------- //
/**
 * The signed-in user's own feed.
 *
 * Scoped server-side by the token, so there is no user id to pass and no way to
 * ask for someone else's. The socket delivers the same events live; this is
 * what makes them survive being offline when one fired.
 */
export function fetchNotifications(
  limit = 30,
): Promise<{ items: NotificationRecord[]; unread: number }> {
  return request(`/notifications?limit=${limit}`, { cache: "no-store" });
}

/** A candidate marked "callback" whose 24-hour wait is over. */
export interface DueCallback {
  candidate_id: string;
  candidate_name: string;
  phone?: string | null;
  remarks?: string | null;
  callback_marked_at?: string | null;
  /** The call-back time picked on the recruiter's phone, when one was; `due_at` follows it. */
  callback_at?: string | null;
  due_at?: string | null;
  assigned_staff_name?: string | null;
}

/** Callbacks that are due now — the signed-in staff member's own, or all for admins. */
export function fetchDueCallbacks(): Promise<{ items: DueCallback[]; count: number }> {
  return request(`/callbacks/due`, { cache: "no-store" });
}

/** Mark specific rows read, or the whole feed with `{ all: true }`. */
export function markNotificationsRead(
  payload: { ids?: string[]; all?: boolean },
): Promise<{ updated: number; unread: number }> {
  return request("/notifications/read", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ids: payload.ids ?? [], all: payload.all ?? false }),
  });
}

// --------------------------------------------------------------------------- //
//  SLA
// --------------------------------------------------------------------------- //
// --------------------------------------------------------------------------- //
//  Recruitment pipeline
//
//    Job order match -> shortlisted -> review -> submit -> interview
//      -> outcome -> offer -> placement
//
//  Four statuses describe a candidate and they stay apart: `evaluation_status`
//  is our reviewer's verdict, `recruitment_status` is where they stand with the
//  outside world, `interview_status` and `offer_status` are facts about one
//  engagement.
// --------------------------------------------------------------------------- //
export function submitCandidate(
  candidateId: string,
  payload: {
    target_type: "company" | "associate";
    target_name: string;
    job_order_id?: string | null;
    notes?: string;
  },
): Promise<CandidateRecord> {
  return request<CandidateRecord>(`/candidates/${candidateId}/submit`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

/** Take back a submission made against a job order, returning the candidate to the pool. */
export function unsubmitCandidate(
  candidateId: string,
  payload: { job_order_id: string; notes?: string },
): Promise<CandidateRecord> {
  return request<CandidateRecord>(`/candidates/${candidateId}/unsubmit`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function updateCandidateInterview(
  candidateId: string,
  payload: { status: InterviewStatus; interview_at?: string | null; notes: string },
): Promise<CandidateRecord> {
  return request<CandidateRecord>(`/candidates/${candidateId}/interview`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function updateCandidateOutcome(
  candidateId: string,
  payload: { status: InterviewOutcome; notes: string },
): Promise<CandidateRecord> {
  return request<CandidateRecord>(`/candidates/${candidateId}/outcome`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function updateCandidateOffer(
  candidateId: string,
  payload: { status: OfferStatus; notes: string },
): Promise<CandidateRecord> {
  return request<CandidateRecord>(`/candidates/${candidateId}/offer`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

// --------------------------------------------------------------------------- //
//  Mapped Candidates
//
//    resume -> interview -> selection -> offer -> visa -> travel
//
//  The backend scopes the list to the caller (staff see their own allocated
//  candidates) and refuses any step whose turn has not come.
// --------------------------------------------------------------------------- //
export function listMappedCandidates(): Promise<{ total: number; count: number; items: MappedCandidateRow[] }> {
  return request("/mapping/candidates", { cache: "no-store" });
}

/** Answer or skip one step; resolves to the candidate's refreshed row. */
export function recordMappingStage(
  candidateId: string,
  stage: MappingStageKey,
  payload: MappingStagePayload,
): Promise<MappedCandidateRow> {
  return request<MappedCandidateRow>(
    `/mapping/candidates/${encodeURIComponent(candidateId)}/stages/${stage}`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  );
}

// --------------------------------------------------------------------------- //
//  Candidate matching
//
//  Ranked by the server on request, from the live candidate records. Nothing
//  is started or polled: each call returns the ranking as it stands.
// --------------------------------------------------------------------------- //
const matchingBase = (orderId: string) => `/job-orders/${encodeURIComponent(orderId)}/matching`;

/** `fresh` re-reads the candidate pool now instead of reusing the last minute's read. */
export function fetchMatchingState(orderId: string, options: { fresh?: boolean } = {}): Promise<MatchingState> {
  return request(`${matchingBase(orderId)}${options.fresh ? "?fresh=true" : ""}`, { cache: "no-store" });
}

export interface MatchResultFilters {
  category?: MatchCategory;
  eligibility?: MatchEligibility;
  documents?: MatchDocumentsBand;
  review?: MatchReviewStatus;
  skill?: string;
  min_experience?: number;
  page?: number;
  page_size?: number;
}

export function fetchMatchResults(orderId: string, filters: MatchResultFilters = {}): Promise<MatchResultsPage> {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(filters)) {
    if (value !== undefined && value !== null && value !== "") params.set(key, String(value));
  }
  const query = params.toString();
  return request(`${matchingBase(orderId)}/results${query ? `?${query}` : ""}`, { cache: "no-store" });
}

export function fetchMatchExplanation(orderId: string, candidateId: string): Promise<MatchExplanation> {
  return request(`${matchingBase(orderId)}/results/${encodeURIComponent(candidateId)}`, { cache: "no-store" });
}

export function reviewMatch(
  orderId: string,
  candidateId: string,
  status: MatchReviewStatus,
  note = "",
): Promise<{ status: MatchReviewStatus; note: string; by_name: string | null; at: string }> {
  return request(`${matchingBase(orderId)}/results/${encodeURIComponent(candidateId)}/review`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ status, note }),
  });
}

// --------------------------------------------------------------------------- //
//  Cross-country / office reassignment
// --------------------------------------------------------------------------- //
export function fetchOffices(activeOnly = true): Promise<{ items: Office[]; count: number }> {
  return request(`/offices?active_only=${activeOnly}`, { cache: "no-store" });
}

export interface ReassignmentResult {
  status: string;
  candidate_id: string;
  reassignment: {
    from_country?: string | null;
    to_country: string;
    from_office_name?: string | null;
    to_office_name?: string | null;
    from_desk: string;
    to_desk: string;
    from_staff_name?: string | null;
    to_staff_name?: string | null;
    desk_changed: boolean;
    desk_override: boolean;
    /** True when the destination picked the new owner rather than the actor. */
    auto_routed: boolean;
    reason: string;
    at: string;
  };
  candidate: CandidateRecord;
}

/**
 * Move a candidate between countries, offices and desks deliberately.
 *
 * Ordinary allocation still refuses a cross-desk placement; this is the
 * supported way through, and it demands a reason and records both sides.
 */
export function reassignCandidate(
  candidateId: string,
  payload: {
    destination_country: string;
    office_id?: string | null;
    /**
     * Leave unset to route the candidate to the desk that handles the new
     * destination, giving them to whoever there is holding the fewest.
     */
    staff_id?: string | null;
    /** Move the destination but leave ownership exactly as it is. */
    keep_current_owner?: boolean;
    reason: string;
  },
): Promise<ReassignmentResult> {
  return request<ReassignmentResult>(`/candidates/${candidateId}/reassign`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

/**
 * The signed-in person's own overdue profiles, from the server's sweep.
 *
 * The same calculation the admin console runs, narrowed to one queue, so staff
 * and their manager see the same list rather than two numbers produced by
 * different code.
 */
export function fetchMySlaBreaches(): Promise<{
  count: number;
  items: SlaAlert[];
  threshold_hours: number;
}> {
  return request("/sla/mine", { cache: "no-store" });
}

export function fetchSlaAlerts(
  status: "active" | "resolved" | "all" = "active",
): Promise<{ count: number; items: SlaAlert[]; threshold_hours: number }> {
  return request(`/sla/alerts?status=${status}`, { cache: "no-store" });
}

/** Live breach list, computed now rather than read from the audit log. */
export function fetchSlaBreaches(): Promise<{
  count: number;
  items: SlaAlert[];
  threshold_hours: number;
}> {
  return request("/sla/breaches", { cache: "no-store" });
}

/** Run the sweep immediately instead of waiting for the beat timer. */
export function runSlaScan(): Promise<{ in_breach: number; new_alerts: number; resolved: number }> {
  return request("/sla/scan", { method: "POST" });
}

// ---- Sourcing Clients DB API ----
export function listSourcingClientsAPI(): Promise<{
  items: SourcingClientRecord[];
  /** The agent form's destination choices; absent from an older backend. */
  destination_groups?: DestinationGroup[];
}> {
  return request<{ items: SourcingClientRecord[]; destination_groups?: DestinationGroup[] }>(
    "/sourcing-clients",
  );
}

export function createSourcingClientAPI(
  record: SourcingClientRecord,
): Promise<{ status: string; record: SourcingClientRecord }> {
  return request<{ status: string; record: SourcingClientRecord }>("/sourcing-clients", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(record),
  });
}

export function deleteSourcingClientAPI(clientId: string): Promise<{ status: string }> {
  return request<{ status: string }>(`/sourcing-clients/${clientId}`, { method: "DELETE" });
}

/**
 * Assign agents to the staff members who handle them, several at once. Only
 * `handlingStaff` changes on each agent; the server looks each staff member up
 * by id. Returns the agents as saved, and the ids it left alone (not agents).
 */
export function assignAgentsHandlingStaffAPI(
  assignments: { agent_id: string; staff_id: string }[],
): Promise<{ updated: SourcingClientRecord[]; skipped: string[] }> {
  return request<{ updated: SourcingClientRecord[]; skipped: string[] }>("/sourcing-clients/handling-staff", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ assignments }),
  });
}

// ---- Job Orders DB API ----
export function listJobOrdersAPI(): Promise<{ items: JobOrderRecord[] }> {
  return request<{ items: JobOrderRecord[] }>("/job-orders");
}

/**
 * The cross-staff candidate pool used to fill job orders.
 *
 * This is deliberately separate from the normal candidate list: a staff
 * member's assigned review queue remains private, while a user granted Job
 * Orders may consider candidates owned by any reviewer.
 */
const jobOrderPool = createDirectory({
  session: getToken,
  page: (limit, skip, _withTotal, signal) =>
    request<CandidateListResponse>(`/job-orders/candidate-pool?limit=${limit}&skip=${skip}`, { cache: "no-store", signal }),
  changes: (since) =>
    request<DirectoryChanges>(`/job-orders/candidate-pool/changes?since=${encodeURIComponent(since)}`, { cache: "no-store" }),
});

export function listJobOrderCandidatesAPI(): Promise<DirectorySnapshot> {
  return jobOrderPool.load();
}

export function createJobOrderAPI(
  record: JobOrderRecord,
): Promise<{ status: string; record: JobOrderRecord }> {
  return request<{ status: string; record: JobOrderRecord }>("/job-orders", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(record),
  });
}

export function updateJobOrderAPI(
  orderId: string,
  record: JobOrderRecord,
): Promise<{ status: string; record: JobOrderRecord }> {
  return request<{ status: string; record: JobOrderRecord }>(`/job-orders/${orderId}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(record),
  });
}

export function deleteJobOrderAPI(orderId: string): Promise<{ status: string }> {
  return request<{ status: string }>(`/job-orders/${orderId}`, { method: "DELETE" });
}

// ---- Job orders on the public website ---- //

/** Store a poster for a job order's website card. Returns the path to save on the order. */
export function uploadJobOrderPosterAPI(file: File): Promise<{ url: string }> {
  const body = new FormData();
  body.append("file", file);
  return request<{ url: string }>("/job-orders/posters", { method: "POST", body });
}

/** Who a job order can be assigned to: active staff and managers, with their phone. */
/** The staff members an agent can be handled by: active staff and managers who use the CRM. */
export function listJobOrderAssigneesAPI(): Promise<{ items: (JobOrderStaff & { role: string })[] }> {
  return request<{ items: (JobOrderStaff & { role: string })[] }>("/job-orders/assignees");
}

/** A poster path as an address this browser can load. */
export function jobPosterSrc(url?: string): string {
  if (!url) return "";
  return url.startsWith("/") ? `${API_BASE}${url}` : url;
}

// ---- B2B Enquiries -------------------------------------------------------- //
//
// Manpower requirements raised by agents. The WhatsApp bot writes them through
// its own service-key endpoint (`POST /b2b-enquiries`), which is not reachable
// from here and is not meant to be. Everything below uses the signed-in
// recruiter's session and requires the B2B Enquiries page grant.

export interface EnquiryListResponse {
  items: B2BEnquiryRecord[];
  /** Per-state totals over the whole collection, not over `items`. A filtered
   *  list must not make the other tabs read zero. */
  counts: Record<string, number>;
  statuses: string[];
  /** "mine": a staff member without the page, shown the website requests assigned to them. */
  scope?: "mine" | "all";
}

/** Who a website request can be given to. Admins and managers only. */
export function listB2BAssigneesAPI(): Promise<{ items: { id: string; name: string }[] }> {
  return request("/b2b-enquiries/assignees");
}

export function assignB2BEnquiryAPI(
  enquiryId: string,
  staffId: string,
): Promise<{ status: string; enquiry: B2BEnquiryRecord }> {
  return request(`/b2b-enquiries/${enquiryId}/assign`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ staff_id: staffId }),
  });
}

export function listB2BEnquiriesAPI(status?: string): Promise<EnquiryListResponse> {
  const query = status ? `?status=${encodeURIComponent(status)}` : "";
  return request<EnquiryListResponse>(`/b2b-enquiries${query}`, { cache: "no-store" });
}

/** Log an enquiry that came in by phone or email rather than through the bot. */
export function createB2BEnquiryAPI(
  record: Partial<B2BEnquiryRecord>,
): Promise<{ status: string; enquiry: B2BEnquiryRecord }> {
  return request<{ status: string; enquiry: B2BEnquiryRecord }>("/b2b-enquiries/manual", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(record),
  });
}

/**
 * Partial update. Only the fields sent are touched, so moving an enquiry to
 * `reviewing` cannot blank the requirement text by omitting it.
 *
 * `converted` is refused by the API: it means a job order exists, and the only
 * way to make that true is `convertB2BEnquiryAPI`, which writes both at once.
 */
export function updateB2BEnquiryAPI(
  enquiryId: string,
  changes: Partial<B2BEnquiryRecord>,
): Promise<{ status: string; enquiry: B2BEnquiryRecord }> {
  return request<{ status: string; enquiry: B2BEnquiryRecord }>(`/b2b-enquiries/${enquiryId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(changes),
  });
}

export interface ConvertEnquiryPayload {
  title: string;
  client: string;
  headcount: number;
  salary?: string;
  skills?: string[];
  description?: string;
  due_date?: string;
  industry?: string;
  designation?: string;
  destination_country?: string;
  skip_agents?: boolean;
}

/** Raise the job order this enquiry asked for, and stamp the enquiry with it. */
export function convertB2BEnquiryAPI(
  enquiryId: string,
  payload: ConvertEnquiryPayload,
): Promise<{ status: string; job_order: JobOrderRecord; enquiry: B2BEnquiryRecord }> {
  return request(`/b2b-enquiries/${enquiryId}/convert`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

/** One file of an enquiry. Identity cards answer 403 to anyone but an administrator. */
export function b2bDocumentUrl(enquiryId: string, kind: string): string {
  const query = candidateReadQuery(undefined, getToken());
  return `${API_BASE}/b2b-enquiries/${enquiryId}/documents/${kind}/file${query}`;
}

export function deleteB2BEnquiryAPI(enquiryId: string): Promise<{ status: string }> {
  return request<{ status: string }>(`/b2b-enquiries/${enquiryId}`, { method: "DELETE" });
}

// ---- General Queries ------------------------------------------------------ //
//
// Questions sent through the website. They arrive by themselves, each with an
// owner; a staff member is answered with their own and nobody else's.

export interface GeneralQueryListResponse {
  items: GeneralQueryRecord[];
  counts: Record<GeneralQueryStatus, number>;
  scope: "mine" | "all";
}

export function listGeneralQueriesAPI(limit: number): Promise<GeneralQueryListResponse> {
  return request<GeneralQueryListResponse>(`/general-queries?limit=${limit}`, { cache: "no-store" });
}

/** Who a query can be given to. Admins and managers only. */
export function listGeneralQueryAssigneesAPI(): Promise<{ items: { id: string; name: string }[] }> {
  return request("/general-queries/assignees");
}

function changeGeneralQuery(path: string, method: string, body: object): Promise<GeneralQueryRecord> {
  return request<GeneralQueryRecord>(`/general-queries/${path}`, {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export const updateGeneralQueryAPI = (id: string, status: GeneralQueryStatus) =>
  changeGeneralQuery(id, "PATCH", { status });

export const addGeneralQueryRemarkAPI = (id: string, text: string) =>
  changeGeneralQuery(`${id}/remarks`, "POST", { text });

export const assignGeneralQueryAPI = (id: string, staffId: string) =>
  changeGeneralQuery(`${id}/assign`, "POST", { staff_id: staffId });

export function deleteGeneralQueryAPI(id: string): Promise<{ status: string }> {
  return request<{ status: string }>(`/general-queries/${id}`, { method: "DELETE" });
}



// ---- Data Management: job designations, countries, job questions ---------- //
//
// The jobs the agency recruits for and the countries it sends people to, as
// rows an admin edits. Two consumers read them: the CV policy, which resolves
// `destination_country + job_id` against the rules stored on a job, and the
// WhatsApp bot, which draws its questions from the same table. Adding a job
// here is what puts it in front of candidates.

export interface JobDesignation {
  /** Stable, derived from the title once, and never changed afterwards — the
   *  CV rules and every candidate on file point at it. */
  id: string;
  title: string;
  active: boolean;
  /** Whether the bot offers it. WhatsApp shows nine plus "Other". */
  bot_visible: boolean;
  bot_order: number;
  /** The rule when no country says otherwise. */
  cv_required_default: boolean;
  /** `{ malaysia: false }` — the exceptions, keyed on the lowercased country. */
  cv_overrides: Record<string, boolean>;
  created_at?: string;
  updated_at?: string;
  created_by?: string | null;
}

/**
 * One outstanding callback, as the Tasks screen reads it.
 *
 * `state` is computed by the API against its own clock rather than in the
 * browser: a laptop with the wrong time must not be able to decide that
 * somebody's follow-up is on schedule.
 */
export interface CallbackTask {
  candidate_id: string;
  candidate_code: string;
  candidate_name: string;
  phone: string;
  email: string;
  job_title: string;
  destination_country: string;
  /** What the reviewer wrote when they marked the callback. */
  remarks: string;
  score: number | null;
  marked_at: string | null;
  /** The call-back time picked on the recruiter's phone or in the CRM, when one was. */
  callback_at?: string | null;
  /** What the person who scheduled the call back noted for it. */
  callback_note?: string;
  callback_set_by_name?: string;
  callback_set_at?: string | null;
  /** "callback" when the task is a no-answer verdict, not a time somebody picked. */
  evaluation_status?: string;
  /** The phone's time when set, else 24 hours after the verdict. */
  due_at: string | null;
  /** A day after `due_at`. */
  overdue_at: string | null;
  state: "scheduled" | "due" | "overdue";
  /** Hours since the callback was marked; null when the verdict has no clock. */
  age_hours: number | null;
  staff_id: string;
  staff_name: string;
}

export interface CallbackTasksResponse {
  items: CallbackTask[];
  counts: { total: number; overdue: number; due: number; scheduled: number };
  due_after_hours: number;
  overdue_after_hours: number;
  /** "own" for a staff member's desk, "all" for an admin's view of everyone. */
  scope: "own" | "all";
}

/** Every callback outstanding in the caller's scope. */
export function listTasksAPI(): Promise<CallbackTasksResponse> {
  return request<CallbackTasksResponse>("/tasks");
}

/* ------------------------------------------------------------------------ */
/*  Call backs on one candidate, and the calls made to them                  */
/* ------------------------------------------------------------------------ */

/** Why a call did or did not connect. Shared by the profile and Call Tracking. */
/** `talked_later`: did not connect at first, then someone on the team talked to that number. */
export type CallStatus = "picked" | "talked_later" | "not_answered" | "missed" | "declined";
export type CallDirection = "outgoing" | "incoming" | "missed" | "rejected" | "unknown";

export interface CallbackHistoryEntry {
  action: "scheduled" | "done";
  at: string | null;
  by: string | null;
  by_name: string;
  callback_at: string | null;
  note: string;
}

export interface CandidateCall {
  id: string;
  started_at: string | null;
  direction: CallDirection;
  status: CallStatus;
  status_label: string;
  duration_sec: number;
  user_id: string | null;
  user_name: string;
  outcome: string | null;
  outcome_label: string | null;
  notes: string | null;
  has_recording: boolean;
}

export interface CandidateCallsResponse {
  /** The open call back, or null when none is owed. */
  callback: CallbackTask | null;
  history: CallbackHistoryEntry[];
  calls: CandidateCall[];
  /** How many phone numbers the candidate has on file to match calls against. */
  numbers: number;
}

export function getCandidateCallsAPI(candidateId: string): Promise<CandidateCallsResponse> {
  return request<CandidateCallsResponse>(`/candidates/${encodeURIComponent(candidateId)}/calls`, { cache: "no-store" });
}

/** Set or move the time to ring a candidate again. `callbackAt` is an ISO instant with its offset. */
export function scheduleCallbackAPI(
  candidateId: string, callbackAt: string, note = "",
): Promise<Omit<CandidateCallsResponse, "calls" | "numbers">> {
  return request(`/candidates/${encodeURIComponent(candidateId)}/callback`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ callback_at: callbackAt, note }),
  });
}

/** The candidate was called back: close the call back. */
export function completeCallbackAPI(
  candidateId: string, note = "",
): Promise<Omit<CandidateCallsResponse, "calls" | "numbers">> {
  return request(`/candidates/${encodeURIComponent(candidateId)}/callback/done`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ note }),
  });
}

/** A call's recording, playable straight from an <audio> element. */
export function callRecordingUrl(callId: string): string {
  const token = getToken();
  return `${API_BASE}/api/mobile/calls/${encodeURIComponent(callId)}/recording${token ? `?token=${encodeURIComponent(token)}` : ""}`;
}

/* ------------------------------------------------------------------------ */
/*  Call Tracking (Super Admin)                                              */
/* ------------------------------------------------------------------------ */

export interface CallFigures {
  calls: number;
  picked: number;
  /** Did not connect at first, then talked to: counted here and no longer as not picked. */
  talked_later: number;
  not_picked: number;
  not_answered: number;
  /** Incoming, unanswered, and nobody has talked to that number since. */
  missed: number;
  declined: number;
  outgoing: number;
  /** Each way's calls = picked + talked later + not picked, as for all calls. */
  outgoing_picked: number;
  outgoing_talked_later: number;
  outgoing_not_picked: number;
  incoming: number;
  incoming_picked: number;
  incoming_talked_later: number;
  incoming_not_picked: number;
  /** picked / calls, 0..1; null with no calls. */
  pickup_rate: number | null;
  talk_sec: number;
  avg_talk_sec: number | null;
  longest_sec: number;
  recordings: number;
  with_outcome: number;
}

export interface MissedFigures {
  /** Minutes from a call that did not connect to the conversation that settled it, on average. */
  avg_return_min: number | null;
}

export interface CallSeriesSlot {
  key: string;
  label: string;
  weekday?: string;
  start: string;
  calls: number;
  picked: number;
  talked_later: number;
  not_picked: number;
}

export interface CallStaffRow extends CallFigures, MissedFigures {
  user_id: string;
  name: string;
  email: string;
  role: string;
  branch: string;
  active: boolean;
  device_status: "approved" | "revoked" | "unlinked";
  device_last_seen_at: string | null;
  last_call_at: string | null;
  callbacks_overdue: number;
  outcomes_logged: number;
  outcomes_expected: number;
  /** Calls per chart slot, aligned with `series`. */
  trend: number[];
}

export interface CallCandidateRef {
  id: string;
  name: string;
  code: string;
}

export interface WaitingMissedCall {
  id: string;
  missed_at: string | null;
  phone_number: string;
  contact_name: string | null;
  candidate: CallCandidateRef | null;
  user_id: string;
  user_name: string;
}

export interface CallAnalytics {
  range: {
    from: string;
    to: string;
    days: number;
    granularity: "hour" | "day" | "week";
    previous_from: string;
    previous_to: string;
  };
  user_id: string | null;
  totals: CallFigures & MissedFigures;
  previous: CallFigures;
  series: CallSeriesSlot[];
  heatmap: { weekday: number; hour: number; calls: number; picked: number }[];
  outcomes: { key: string; label: string; count: number }[];
  staff: CallStaffRow[];
  waiting: WaitingMissedCall[];
  phones: { linked: number; people: number };
}

export interface CallLogRow {
  id: string;
  started_at: string | null;
  user_id: string;
  user_name: string;
  direction: CallDirection;
  phone_number: string;
  contact_name: string | null;
  candidate: CallCandidateRef | null;
  duration_sec: number;
  status: CallStatus;
  /** When the team first talked to this number after a call that did not connect. */
  talked_later_at: string | null;
  outcome: string | null;
  outcome_label: string | null;
  notes: string | null;
  has_recording: boolean;
}

/** Every call in the log with one phone number, as one row. A hidden number's calls each stand alone. */
export interface CallLogPerson {
  key: string;
  count: number;
  outgoing: number;
  incoming: number;
  statuses: Partial<Record<CallStatus, number>>;
  talk_sec: number;
  recordings: number;
  /** Who on the team was on these calls, the latest first. */
  staff: { user_id: string; name: string }[];
  contact_name: string | null;
  /** The latest outcome and the latest note among the calls. */
  outcome: string | null;
  outcome_label: string | null;
  notes: string | null;
  /** Newest first. Stops at 100; the figures above count every call. */
  calls: CallLogRow[];
}

/** `total` counts people, `calls` the calls behind them. */
export interface CallLogPeople {
  total: number;
  calls: number;
  items: CallLogPerson[];
}

export interface CallLogFilters {
  date_from: string;
  date_to: string;
  user_id?: string;
  status?: "picked" | "not_picked" | CallStatus;
  direction?: "outgoing" | "incoming";
  outcome?: string;
  q?: string;
}

function callQuery(params: Record<string, string | number | undefined>): string {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== "") query.set(key, String(value));
  }
  return query.toString();
}

export function getCallAnalyticsAPI(params: { date_from: string; date_to: string; user_id?: string }): Promise<CallAnalytics> {
  return request<CallAnalytics>(`/api/calls/analytics?${callQuery(params)}`, { cache: "no-store" });
}

export function getCallLogPeopleAPI(filters: CallLogFilters, limit: number, skip: number): Promise<CallLogPeople> {
  return request(`/api/calls/log/people?${callQuery({ ...filters, limit, skip })}`, { cache: "no-store" });
}

/** The filtered call log as a CSV download link. */
export function callLogCsvUrl(filters: CallLogFilters): string {
  return `${API_BASE}/api/calls/log.csv?${callQuery({ ...filters, token: getToken() ?? undefined })}`;
}

/** Everyone's calls in the range on one page, as a PDF link. */
export function callReportPdfUrl(range: { date_from: string; date_to: string }): string {
  return `${API_BASE}/api/calls/report.pdf?${callQuery({ ...range, token: getToken() ?? undefined })}`;
}

export interface CallReportRecipient {
  name: string;
  /** The number on their account, as typed there. Blank when there is none. */
  phone: string;
}

/** Whose WhatsApp the staff call report goes to; null when no administrator has that name. */
export function getCallReportRecipientAPI(): Promise<{ recipient: CallReportRecipient | null }> {
  return request("/api/calls/report/recipient", { cache: "no-store" });
}

export function sendCallReportAPI(range: { date_from: string; date_to: string }): Promise<{ to: CallReportRecipient }> {
  return request("/api/calls/report/send", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(range),
  });
}

/** A one-time QR code that signs the PlaceDesk Calls app in as the current user. */
export interface PhonePairing {
  pairing_id: string;
  qr_payload: string;
  /** SVG data URI, ready for an <img>. */
  qr_svg: string;
  expires_at: string;
  ttl_seconds: number;
}

export type PhonePairingStatus =
  | { status: "pending"; expires_at: string }
  | { status: "linked"; device_name: string; linked_at: string }
  | { status: "expired" };

/** A phone signed in to the CRM (by QR or password). */
export interface LinkedPhone {
  id: string;
  user_id: string;
  device_name: string;
  app_version: string;
  last_seen_at: string | null;
  revoked: boolean;
}

export function createPhonePairing(): Promise<PhonePairing> {
  return request<PhonePairing>("/api/mobile/pairing", { method: "POST" });
}

export function getPhonePairing(pairingId: string): Promise<PhonePairingStatus> {
  return request<PhonePairingStatus>(`/api/mobile/pairing/${encodeURIComponent(pairingId)}`, { cache: "no-store" });
}

/** Phones the caller may see: an administrator gets everyone's, so filter by user_id for "mine". */
export function listLinkedPhones(): Promise<{ items: LinkedPhone[] }> {
  return request<{ items: LinkedPhone[] }>("/api/mobile/devices", { cache: "no-store" });
}

export function signOutPhone(deviceId: string): Promise<{ status: string }> {
  return request<{ status: string }>(`/api/mobile/devices/${encodeURIComponent(deviceId)}`, { method: "DELETE" });
}

/**
 * The PlaceDesk Calls app the CRM hands out: an admin uploads each release, and
 * the QR opens an install page phones download it from without signing in.
 */
export interface PhoneAppInfo {
  available: boolean;
  /** The install page the QR opens; empty when the CRM could not tell its own address. */
  page_url: string;
  /** SVG data URI of a QR for page_url, ready for an <img>. */
  qr_svg: string | null;
  version?: string;
  version_code?: number;
  file_name?: string;
  size?: number;
  sha256?: string;
  uploaded_at?: string;
  uploaded_by?: string;
}

export function getPhoneAppInfo(): Promise<PhoneAppInfo> {
  return request<PhoneAppInfo>("/api/mobile/app/info", { cache: "no-store" });
}

/** A code a phone's camera reads to dial a number: a Call button pressed on a computer (components/CallLink.tsx). */
export interface DialCode {
  /** What the phone dials, as a tel: URI. */
  tel: string;
  /** SVG data URI of the code, ready for an <img>; null when the CRM cannot draw codes. */
  qr_svg: string | null;
}

export function getDialCode(number: string): Promise<DialCode> {
  return request<DialCode>(`/api/mobile/dial-code?number=${encodeURIComponent(number)}`);
}

/** Administrators only. The CRM reads the version out of the APK and refuses an older one. */
export function uploadPhoneApp(file: File): Promise<PhoneAppInfo> {
  const body = new FormData();
  body.append("file", file);
  return request<PhoneAppInfo>("/api/mobile/app", { method: "POST", body });
}

export interface CountryRow {
  id: string;
  name: string;
  active: boolean;
  bot_visible: boolean;
  bot_order: number;
}

export interface JobQuestion {
  id: string;
  job_id: string;
  text: string;
  kind: "text" | "choice";
  choices: string[];
  required: boolean;
  order: number;
  active: boolean;
}

export interface BotSuppressionNumber {
  id: string;
  phone: string;
  label: string;
  created_by?: string | null;
  created_at?: string;
}

/** A sender whose mail stays in the inbox: one address, or `@company.com` for a whole domain. */
export interface EmailSuppression {
  id: string;
  sender: string;
  label: string;
  created_by?: string | null;
  created_at?: string;
}

/** One row of "what does this job actually resolve to, per destination". */
export interface CvMatrixRow {
  country: string;
  cv_required: boolean;
  /** Which rule answered — the override, or the job's default. */
  reason: string;
  is_override: boolean;
}

export function listJobDesignationsAPI(): Promise<{ items: JobDesignation[] }> {
  return request<{ items: JobDesignation[] }>("/job-designations");
}

export function saveJobDesignationAPI(
  job: Partial<JobDesignation> & { title: string },
): Promise<{ status: string; item: JobDesignation }> {
  return request<{ status: string; item: JobDesignation }>("/job-designations", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(job),
  });
}

export function retireJobDesignationAPI(jobId: string): Promise<{ status: string }> {
  return request<{ status: string }>(`/job-designations/${jobId}`, { method: "DELETE" });
}

export function jobCvMatrixAPI(
  jobId: string,
): Promise<{ job: JobDesignation; matrix: CvMatrixRow[] }> {
  return request<{ job: JobDesignation; matrix: CvMatrixRow[] }>(
    `/job-designations/${jobId}/cv-matrix`,
  );
}

export function listCountriesAPI(): Promise<{ items: CountryRow[] }> {
  return request<{ items: CountryRow[] }>("/countries");
}

export function saveCountryAPI(
  country: Partial<CountryRow> & { name: string },
): Promise<{ status: string; item: CountryRow }> {
  return request<{ status: string; item: CountryRow }>("/countries", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(country),
  });
}

export function retireCountryAPI(countryId: string): Promise<{ status: string }> {
  return request<{ status: string }>(`/countries/${countryId}`, { method: "DELETE" });
}

export function listJobQuestionsAPI(jobId?: string): Promise<{ items: JobQuestion[] }> {
  const query = jobId ? `?job_id=${encodeURIComponent(jobId)}` : "";
  return request<{ items: JobQuestion[] }>(`/job-questions${query}`);
}

export function saveJobQuestionAPI(
  question: Partial<JobQuestion> & { job_id: string; text: string },
): Promise<{ status: string; item: JobQuestion }> {
  return request<{ status: string; item: JobQuestion }>("/job-questions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(question),
  });
}

export function deleteJobQuestionAPI(questionId: string): Promise<{ status: string }> {
  return request<{ status: string }>(`/job-questions/${questionId}`, { method: "DELETE" });
}

export function listBotSuppressionNumbersAPI(): Promise<{ items: BotSuppressionNumber[] }> {
  return request<{ items: BotSuppressionNumber[] }>("/bot-suppression-numbers");
}

export function addBotSuppressionNumberAPI(
  phone: string,
  label = "",
): Promise<{ status: string; item: BotSuppressionNumber }> {
  return request<{ status: string; item: BotSuppressionNumber }>("/bot-suppression-numbers", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ phone, label }),
  });
}

export function deleteBotSuppressionNumberAPI(numberId: string): Promise<{ status: string }> {
  return request<{ status: string }>(`/bot-suppression-numbers/${numberId}`, {
    method: "DELETE",
  });
}

export function listEmailSuppressionsAPI(): Promise<{ items: EmailSuppression[] }> {
  return request("/email-suppressions", { cache: "no-store" });
}

export function addEmailSuppressionAPI(sender: string, label = ""): Promise<{ item: EmailSuppression }> {
  return request("/email-suppressions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ sender, label }),
  });
}

export function deleteEmailSuppressionAPI(id: string): Promise<{ status: string }> {
  return request(`/email-suppressions/${id}`, { method: "DELETE" });
}

// ---- User management ------------------------------------------------------ //
//
// Accounts, and which pages each one reaches. A checked grant exposes the page
// and its API; an unchecked page is absent. Candidate record isolation remains
// separate, so staff still see only profiles allocated to them.

export interface ManagedUser {
  id: string;
  /** Present for staff accounts; admins do not belong to the staff roster. */
  staff_code?: string | null;
  email: string;
  name: string;
  role: string;
  profile_photo?: string | null;
  active: boolean;
  keywords: string[];
  /** Mobile number, free text. Empty when nobody has recorded one. */
  phone?: string;
  /** Payroll branch. Empty means unassigned, which is valid and displayed. */
  branch?: string;
  /**
   * The branch the account actually works from: the typed branch, else the
   * desk's (Royapettah for Singapore/Malaysia, Mount Road otherwise). Empty
   * only for an administrator with no branch typed in.
   */
  effective_branch?: string;
  created_at: string | null;
  /** The extra pages an admin ticked. */
  page_grants: string[];
  /** High-impact actions explicitly granted by an administrator. */
  action_grants: string[];
  /** What the rail actually shows: the role's floor plus the grants. */
  pages: string[];
  /** Effective high-impact actions, including administrator defaults. */
  actions: string[];
  /** False for an employee on attendance and payroll who never signs in. */
  crm_access?: boolean;
}

export function listUsersAPI(): Promise<{ items: ManagedUser[]; pages: string[]; actions: string[]; branches: string[] }> {
  return request<{ items: ManagedUser[]; pages: string[]; actions: string[]; branches: string[] }>("/users");
}

export function createUserAPI(payload: {
  email: string;
  password: string;
  name?: string;
  role?: string;
  page_grants?: string[];
  action_grants?: string[];
  keywords?: string[];
  phone?: string;
  /** Which branch this employee is payrolled at. Drives the payroll filter. */
  branch?: string;
  /** False: on attendance and payroll only; email and password optional. */
  crm_access?: boolean;
}): Promise<{ status: string; user: ManagedUser }> {
  return request<{ status: string; user: ManagedUser }>("/users", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function updateUserAPI(
  userId: string,
  patch: {
    email?: string;
    name?: string;
    role?: string;
    active?: boolean;
    password?: string;
    page_grants?: string[];
    action_grants?: string[];
    keywords?: string[];
    phone?: string;
    branch?: string;
    crm_access?: boolean;
  },
): Promise<{ status: string; user: ManagedUser }> {
  return request<{ status: string; user: ManagedUser }>(`/users/${userId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
}

export function deleteUserAPI(userId: string): Promise<{
  status: string;
  id: string;
  reallocated: number;
  orphaned: number;
}> {
  return request(`/users/${userId}`, { method: "DELETE" });
}


/** Card/badge theme derived from status + parser confidence. */
export function candidateTheme(candidate: CandidateRecord): {
  cardClass: string;
  badgeClass: string;
} {
  if (candidate.status === "verified") {
    return { cardClass: "verified-theme", badgeClass: "badge-verified" };
  }
  if ((candidate.profile?.confidence ?? 1) < REVIEW_CONFIDENCE_THRESHOLD) {
    return { cardClass: "pending-theme", badgeClass: "badge-review" };
  }
  return { cardClass: "active-theme", badgeClass: "badge-active" };
}
