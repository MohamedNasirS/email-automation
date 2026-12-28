"use client";

import { useMemo, useState } from "react";
import {
  ArrowDown,
  ArrowUp,
  Briefcase,
  Check,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  Edit3,
  ExternalLink,
  FileSearch,
  LayoutGrid,
  Loader2,
  Plus,
  Rows3,
  Search,
  Trash2,
  UserCheck,
  Users,
  UsersRound,
  X,
  type LucideIcon,
} from "lucide-react";
import { formatInt, formatDateFull, initialsOf } from "@/lib/format";
import { agentSourceLabel, humanizeKey } from "@/lib/candidateProfile";
import { useRouteState } from "@/lib/route";
import { useReceivingBot } from "@/lib/whatsappLines";
import Select from "@/components/ui/Select";
import { useModalFocus } from "@/components/ui/useModalFocus";
import {
  assignCandidate,
  listCountriesAPI,
  listStaff,
  type CandidateRecord,
  type StaffMember,
} from "@/lib/api";

/** How each candidate desk is named in the staff picker. */
const DESK_LABELS: Record<string, string> = {
  singapore_malaysia: "Singapore/Malaysia desk",
  general: "Other-countries desk",
};

export type TalentFilter = "all" | "verified" | "pending" | "active";

/** One outlined mark per reading, in the same order the cards are laid out. */
const FILTER_ICONS: Record<TalentFilter, LucideIcon> = {
  all: Users,
  pending: FileSearch,
  active: Briefcase,
  verified: CheckCircle2,
};

interface CandidatesViewProps {
  /** How many there will be, while only the first of them have arrived. */
  loadingTotal?: number | null;
  candidates: CandidateRecord[];
  assignedOnly?: boolean;
  /** Restrict Assigned Candidates to the signed-in account, not any owner. */
  assignedToUserId?: string;
  /** Ownership changes require a separate action grant, not merely page access. */
  canReallocate?: boolean;
  onAddCandidate: () => void;
  onOpenCandidate: (candidate: CandidateRecord) => void;
  onEditCandidate: (candidate: CandidateRecord) => void;
  /** Shared profiles can be read while edits remain limited to their owner. */
  canEditCandidate?: (candidate: CandidateRecord) => boolean;
  onDeleteCandidate?: (candidateId: string) => void;
  onAssignmentChanged?: () => void;
  onToast?: (message: string, type?: "info" | "success" | "error") => void;
}

/** Confidence below this reads as "needs a human to look at it". */
const REVIEW_CONFIDENCE = 0.75;

const MAX_NAME_CHARS = 42;
const MAX_NAME_WORDS = 6;
const PLACEHOLDER_NAMES = new Set(["candidate profile", "unnamed", "n/a", "none"]);

function isUsableName(value: string): boolean {
  const trimmed = value.trim();
  if (!trimmed) return false;
  if (PLACEHOLDER_NAMES.has(trimmed.toLowerCase())) return false;
  if (trimmed.length > MAX_NAME_CHARS) return false;
  if (trimmed.split(/\s+/).length > MAX_NAME_WORDS) return false;
  if (/(?:[,;:!?]|\w{2,}\.)\s/.test(trimmed)) return false;
  return true;
}

function nameFromAddress(addr: string): string {
  const userPart = addr.split("@")[0].replace(/\d+/g, "");
  return userPart
    .replace(/[._-]+/g, " ")
    .trim()
    .replace(/\b\w/g, (l) => l.toUpperCase());
}

// The row readings below are exported so Mapped Candidates searches and filters
// its rows by exactly the same rules as this screen — one definition of a
// candidate's role, industry and experience band, not two that drift.
export function getDisplayName(candidate: CandidateRecord): string {
  const profile = candidate.profile ?? {};
  const parsed = profile.full_name ?? "";
  if (isUsableName(parsed)) return parsed.trim();

  const fromName = candidate.source_email?.from_name ?? "";
  if (isUsableName(fromName)) return fromName.trim();

  const addr = profile.email || candidate.source_email?.from_addr || "";
  const derived = addr ? nameFromAddress(addr) : "";
  return derived || "Candidate Profile";
}

export function getDesignation(candidate: CandidateRecord): string {
  const profile = candidate.profile ?? {};
  const exps = profile.work_experience ?? [];
  const job = candidate.job ?? null;
  const category = profile.job_category || job?.job_category || "";
  // A fresher registered through WhatsApp has no designation yet; the job they
  // applied for is the role a recruiter is looking for.
  return (
    profile.current_designation ||
    (exps[0]?.designation ?? "") ||
    profile.job_title ||
    job?.job_category_title ||
    (category ? humanizeKey(category) : "") ||
    profile.job_preference ||
    job?.job ||
    ""
  );
}

export function getIndustry(candidate: CandidateRecord): string {
  const profile = candidate.profile ?? {};
  const skills = profile.skills ?? [];
  const lowerSkills = skills.map((s) => s.toLowerCase()).join(" ");
  if (
    lowerSkills.includes("react") ||
    lowerSkills.includes("node") ||
    lowerSkills.includes("python") ||
    lowerSkills.includes("java") ||
    lowerSkills.includes("software")
  )
    return "IT / Software";
  if (
    lowerSkills.includes("nurse") ||
    lowerSkills.includes("doctor") ||
    lowerSkills.includes("medical") ||
    lowerSkills.includes("health")
  )
    return "Healthcare";
  if (lowerSkills.includes("finance") || lowerSkills.includes("accounting") || lowerSkills.includes("bank"))
    return "Finance";
  if (lowerSkills.includes("marketing") || lowerSkills.includes("seo") || lowerSkills.includes("content"))
    return "Marketing";
  if (lowerSkills.includes("design") || lowerSkills.includes("figma") || lowerSkills.includes("ux"))
    return "Design";
  const designation = getDesignation(candidate).toLowerCase();
  if (designation.includes("engineer") || designation.includes("developer") || designation.includes("software"))
    return "IT / Software";
  if (designation.includes("account") || designation.includes("finance") || designation.includes("audit"))
    return "Finance";
  if (designation.includes("design") || designation.includes("ui") || designation.includes("ux"))
    return "Design";
  return "General";
}

export function getExperienceYears(candidate: CandidateRecord): number | null {
  const years = candidate.profile?.total_experience_years;
  return years === null || years === undefined ? null : years;
}

export function formatExperience(years: number | null): string {
  if (years === null) return "—";
  if (years <= 0) return "Fresher";
  if (years < 1) {
    const months = Math.max(1, Math.round(years * 12));
    return `${months} mo${months === 1 ? "" : "s"}`;
  }
  const whole = Math.floor(years);
  return `${whole} yr${whole === 1 ? "" : "s"}`;
}

function formatContact(raw: string): string {
  const value = raw.trim().replace(/\s+/g, " ");
  if (/^\d{10}$/.test(value)) return `${value.slice(0, 5)} ${value.slice(5)}`;
  return value;
}

export function getContact(candidate: CandidateRecord): string {
  return formatContact(candidate.profile?.phone || candidate.phone_key || "");
}

export function getEmail(candidate: CandidateRecord): string {
  return candidate.profile?.email || candidate.email_key || candidate.source_email?.from_addr || "";
}

export function getReference(candidate: CandidateRecord): string {
  return candidate.candidate_code || `CAN-${candidate.id.slice(-12).toUpperCase()}`;
}

function getSourceLine(candidate: CandidateRecord, receivingBot: (candidate: CandidateRecord) => string): string {
  const agent = agentSourceLabel(candidate);
  if (agent) return agent;
  if (candidate.source === "website") return "Website";
  if (candidate.source !== "whatsapp") return candidate.source === "upload" ? "Admin upload" : "Email";
  return receivingBot(candidate);
}

function getAdded(candidate: CandidateRecord): string {
  if (!candidate.created_at) return "—";
  const date = new Date(candidate.created_at);
  return Number.isNaN(date.getTime()) ? "—" : formatDateFull(date);
}

/** The staff remarks saved on the profile, or "" when nobody has written any. */
function getRemarks(candidate: CandidateRecord): string {
  return (candidate.evaluation_notes ?? "").trim();
}

/** About what three lines of the remarks column hold; past it a remark folds. */
const REMARK_PREVIEW_CHARS = 110;

/**
 * The staff remarks, readable from the list without opening the profile.
 *
 * A long remark shows its first three lines and a "Show more" that opens it in
 * place. The toggle stops the click, so it never opens the profile as well.
 */
function RemarksPreview({
  text,
  expanded,
  onToggle,
}: {
  text: string;
  expanded: boolean;
  onToggle: () => void;
}) {
  if (!text) return <span className="candidate-remarks is-empty">No remarks yet</span>;
  const long = text.length > REMARK_PREVIEW_CHARS || text.split("\n").length > 3;
  return (
    <span className="candidate-remarks">
      <span
        className={`candidate-remarks-text${expanded ? "" : " is-clamped"}`}
        title={expanded ? undefined : text}
      >
        {text}
      </span>
      {long && (
        <button
          type="button"
          className="candidate-remarks-toggle"
          aria-expanded={expanded}
          onClick={(event) => {
            event.stopPropagation();
            onToggle();
          }}
        >
          {expanded ? "Show less" : "Show more"}
        </button>
      )}
    </span>
  );
}

type StatusKey = "verified" | "review" | "active";

/**
 * The state, and the tone that carries it.
 *
 * Resolved in one place rather than at each of the three that draw it, so the
 * dot in a row, the dot on a card and the word beside either can never
 * disagree about what colour "verified" is.
 */
const STATUS_TONE: Record<StatusKey, string> = {
  verified: "ok",
  review: "warn",
  active: "info",
};

function getStatus(candidate: CandidateRecord): { key: StatusKey; label: string; tone: string } {
  if (candidate.status === "verified")
    return { key: "verified", label: "Verified", tone: STATUS_TONE.verified };
  if (candidate.nationality_check)
    return { key: "review", label: "Check nationality", tone: STATUS_TONE.review };
  if ((candidate.profile?.confidence ?? 1) < REVIEW_CONFIDENCE)
    return { key: "review", label: "Needs review", tone: STATUS_TONE.review };
  return { key: "active", label: "Ready to review", tone: STATUS_TONE.active };
}

const EMPTY_COPY: Record<TalentFilter, { title: string; sub: string }> = {
  all: {
    title: "No candidates yet",
    sub: "Run a Gmail sync and parsed résumés will appear here.",
  },
  verified: {
    title: "Nothing verified yet",
    sub: "Open a profile and mark it verified once you have checked it over.",
  },
  pending: {
    title: "Nothing waiting for review",
    sub: "Every parsed résumé scored above the confidence threshold.",
  },
  active: {
    title: "Nothing waiting to be checked",
    sub: "Every parsed résumé has either been verified or flagged for review.",
  },
};

const FILTERS: { id: TalentFilter; label: string }[] = [
  { id: "all", label: "All candidates" },
  { id: "pending", label: "Needs review" },
  { id: "active", label: "Ready to review" },
  { id: "verified", label: "Verified" },
];

type SortKey = "name" | "role" | "experience" | "status" | "added";
type SortDir = "asc" | "desc";

/**
 * Six facts and the row's controls.
 *
 * The old table ran to eight columns and said several things twice: a row
 * number beside a sortable list, an industry column reading "General" for most
 * of the pool, and a phone column beside an email already printed under the
 * name. What is left is what a recruiter scans down — who, what they do, how
 * long they have done it, how to reach them, when they arrived, where they
 * stand, and what staff wrote about them.
 */
const COLUMNS: { key: string; label: string; sort?: SortKey; align?: "num" }[] = [
  { key: "name", label: "Candidate", sort: "name" },
  { key: "role", label: "Role", sort: "role" },
  { key: "experience", label: "Experience", sort: "experience", align: "num" },
  { key: "contact", label: "Contact" },
  { key: "workflow", label: "Assignment & status", sort: "status" },
  { key: "remarks", label: "Remarks" },
  { key: "actions", label: "" },
];

/**
 * Every parsed profile, on one screen.
 *
 * Four readings across the top that are also the filter, then one panel
 * holding the profiles — as a table by default, as cards when the width is
 * better spent that way. The same register as the overview: white panels on
 * the light plane, rows as tinted bands, one accent, and the state carried by
 * a dot and a word rather than by a wash across the whole line.
 */
export default function CandidatesView({
  candidates: allCandidates,
  loadingTotal = null,
  assignedOnly = false,
  assignedToUserId,
  canReallocate = false,
  onAddCandidate,
  onOpenCandidate,
  onEditCandidate,
  canEditCandidate,
  onDeleteCandidate,
  onAssignmentChanged,
  onToast,
}: CandidatesViewProps) {
  const scope = assignedOnly ? "assigned" : "candidates";
  const receivingBot = useReceivingBot();
  const [query, setQuery] = useRouteState(`${scope}.query`, "");
  const [filter, setFilter] = useRouteState<TalentFilter>(`${scope}.filter`, "all");
  const [assignmentFilter, setAssignmentFilter] = useRouteState<"all" | "assigned" | "unassigned">(`${scope}.assignmentFilter`, "all");
  const [ownerFilter, setOwnerFilter] = useRouteState(`${scope}.ownerFilter`, "all");
  const [industryFilter, setIndustryFilter] = useRouteState(`${scope}.industryFilter`, "all");
  const [experienceFilter, setExperienceFilter] = useRouteState(`${scope}.experienceFilter`, "all");
  const [currentPage, setCurrentPage] = useRouteState(`${scope}.currentPage`, 1);
  const [pageSize, setPageSize] = useRouteState(`${scope}.pageSize`, 12);
  const [view, setView] = useRouteState<"table" | "cards">(`${scope}.view`, "table");
  const [deleteConfirm, setDeleteConfirm] = useState<string | null>(null);
  // Candidates whose long remarks are opened out in the list.
  const [openRemarks, setOpenRemarks] = useState<ReadonlySet<string>>(() => new Set());
  const toggleRemarks = (id: string) =>
    setOpenRemarks((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  const [assigning, setAssigning] = useState<CandidateRecord | null>(null);
  const [staff, setStaff] = useState<StaffMember[]>([]);
  const [selectedStaffId, setSelectedStaffId] = useState("");
  const [staffLoading, setStaffLoading] = useState(false);
  const [assignmentSaving, setAssignmentSaving] = useState(false);
  const [assignmentError, setAssignmentError] = useState("");
  const [assignmentRemarks, setAssignmentRemarks] = useState("");
  // Active destination countries, and the one chosen in the dialog. Changing
  // it is how a candidate is handed to someone on another country desk.
  const [countryOptions, setCountryOptions] = useState<string[]>([]);
  const [assignmentDestination, setAssignmentDestination] = useState("");
  const [sort, setSort] = useRouteState<{ key: SortKey; dir: SortDir }>(`${scope}.sort`, { key: "added", dir: "desc" });

  const assignmentDialogRef = useModalFocus<HTMLDivElement>(Boolean(assigning), () => {
    if (!assignmentSaving) setAssigning(null);
  });

  const scopedCandidates = useMemo(
    () => assignedOnly
      ? allCandidates.filter((candidate) => (
        assignedToUserId
          ? candidate.assigned_staff_id === assignedToUserId
          : Boolean(candidate.assigned_staff_id)
      ))
      : allCandidates,
    [allCandidates, assignedOnly, assignedToUserId],
  );

  const candidates = useMemo(() => {
    if (filter === "verified") return scopedCandidates.filter((c) => getStatus(c).key === "verified");
    if (filter === "pending") return scopedCandidates.filter((c) => getStatus(c).key === "review");
    if (filter === "active") return scopedCandidates.filter((c) => getStatus(c).key === "active");
    return scopedCandidates;
  }, [filter, scopedCandidates]);

  const filterCounts = useMemo(() => {
    const counts = { all: scopedCandidates.length, verified: 0, pending: 0, active: 0 };
    for (const candidate of scopedCandidates) {
      const key = getStatus(candidate).key;
      if (key === "verified") counts.verified += 1;
      else if (key === "review") counts.pending += 1;
      else counts.active += 1;
    }
    return counts;
  }, [scopedCandidates]);

  const industryOptions = useMemo(
    () => Array.from(new Set(scopedCandidates.map(getIndustry))).sort((a, b) => a.localeCompare(b)),
    [scopedCandidates],
  );

  const ownerOptions = useMemo(
    () => Array.from(new Set(scopedCandidates.map((candidate) => candidate.assigned_staff_name).filter(Boolean) as string[]))
      .sort((a, b) => a.localeCompare(b)),
    [scopedCandidates],
  );

  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return candidates.filter((c) => {
      if ((assignedOnly || assignmentFilter === "assigned") && !c.assigned_staff_id) return false;
      if (assignmentFilter === "unassigned" && c.assigned_staff_id) return false;
      if (ownerFilter !== "all" && c.assigned_staff_name !== ownerFilter) return false;
      if (industryFilter !== "all" && getIndustry(c) !== industryFilter) return false;

      const years = getExperienceYears(c) ?? 0;
      if (experienceFilter === "fresher" && years >= 1) return false;
      if (experienceFilter === "junior" && (years < 1 || years > 3)) return false;
      if (experienceFilter === "mid" && (years < 4 || years > 7)) return false;
      if (experienceFilter === "senior" && years < 8) return false;

      if (!needle) return true;
      const profile = c.profile ?? {};
      const haystack = [
        getDisplayName(c),
        getDesignation(c),
        getIndustry(c),
        profile.location ?? "",
        (profile.skills ?? []).join(" "),
        getContact(c),
        getEmail(c),
        ...(c.website_applications ?? []).flatMap((a) => [a.name, a.email, a.phone]),
        c.source_email?.to_addr ?? "",
        getReference(c),
      ]
        .join(" ")
        .toLowerCase();
      return haystack.includes(needle);
    });
  }, [assignedOnly, assignmentFilter, candidates, experienceFilter, industryFilter, ownerFilter, query]);

  const sorted = useMemo(() => {
    const factor = sort.dir === "asc" ? 1 : -1;
    return [...filtered].sort((a, b) => {
      switch (sort.key) {
        case "name":
          return factor * getDisplayName(a).localeCompare(getDisplayName(b));
        case "role":
          return factor * getDesignation(a).localeCompare(getDesignation(b));
        case "experience": {
          const ax = getExperienceYears(a);
          const bx = getExperienceYears(b);
          if (ax === null && bx === null) return 0;
          if (ax === null) return 1;
          if (bx === null) return -1;
          return factor * (ax - bx);
        }
        case "status": {
          const order = { review: 0, active: 1, verified: 2 };
          return factor * (order[getStatus(a).key] - order[getStatus(b).key]);
        }
        case "added":
        default: {
          const at = a.created_at ? new Date(a.created_at).getTime() : 0;
          const bt = b.created_at ? new Date(b.created_at).getTime() : 0;
          return factor * (at - bt);
        }
      }
    });
  }, [filtered, sort]);

  const pageCount = Math.max(1, Math.ceil(sorted.length / pageSize));
  const safePage = Math.min(currentPage, pageCount);
  const pageStart = (safePage - 1) * pageSize;
  const visibleCandidates = sorted.slice(pageStart, pageStart + pageSize);
  const activeOptionFilters = [
    !assignedOnly && assignmentFilter !== "all",
    ownerFilter !== "all",
    industryFilter !== "all",
    experienceFilter !== "all",
  ].filter(Boolean).length;

  /**
   * This month against last, per slice.
   *
   * Measured on `created_at`, so it answers "how many of these arrived
   * recently" rather than "how many exist" — the figure above it already
   * answers that. Null where last month was empty: a rise from nothing has no
   * percentage, and printing one would invent a baseline.
   */
  const filterTrends = useMemo(() => {
    const now = new Date();
    const thisMonth = new Date(now.getFullYear(), now.getMonth(), 1).getTime();
    const lastMonth = new Date(now.getFullYear(), now.getMonth() - 1, 1).getTime();

    const countIn = (rows: CandidateRecord[], from: number, to: number) =>
      rows.filter((row) => {
        const at = row.created_at ? new Date(row.created_at).getTime() : NaN;
        return !Number.isNaN(at) && at >= from && at < to;
      }).length;

    const out = {} as Record<TalentFilter, number | null>;
    for (const { id } of FILTERS) {
      // Measured on the whole pool, not on the current slice: the card for
      // "Verified" has to keep reading verified while "Needs review" is the
      // one selected, or the three cards you are not on go blank.
      const rows =
        id === "all"
          ? scopedCandidates
          : scopedCandidates.filter((row) => {
              const key = getStatus(row).key;
              if (id === "verified") return key === "verified";
              if (id === "pending") return key === "review";
              return key === "active";
            });
      const current = countIn(rows, thisMonth, now.getTime());
      const previous = countIn(rows, lastMonth, thisMonth);
      out[id] = previous > 0 ? ((current - previous) / previous) * 100 : null;
    }
    return out;
  }, [scopedCandidates]);

  const toggleSort = (key: SortKey) =>
    setSort((prev) =>
      prev.key === key ? { key, dir: prev.dir === "asc" ? "desc" : "asc" } : { key, dir: "asc" },
    );

  const openAssignment = async (candidate: CandidateRecord) => {
    setAssigning(candidate);
    setSelectedStaffId(candidate.assigned_staff_id ?? "");
    setAssignmentError("");
    setAssignmentRemarks("");
    setAssignmentDestination(candidate.profile?.destination_country?.trim() ?? "");
    setStaffLoading(true);
    // The country list is a convenience: if it will not load, the dialog still
    // assigns within the current desk, so its failure is not reported.
    void listCountriesAPI()
      .then(({ items }) =>
        setCountryOptions((items ?? []).filter((row) => row.active).map((row) => row.name)),
      )
      .catch(() => undefined);
    try {
      const response = await listStaff(false);
      setStaff((response.items ?? []).filter((member) => member.active));
    } catch (error) {
      setAssignmentError(error instanceof Error ? error.message : "Could not load staff accounts.");
    } finally {
      setStaffLoading(false);
    }
  };

  const currentDestination = assigning?.profile?.destination_country?.trim() ?? "";
  const destinationChanged =
    !!assignmentDestination.trim() &&
    assignmentDestination.trim().toLowerCase() !== currentDestination.toLowerCase();

  const saveAssignment = async () => {
    if (!assigning || !selectedStaffId) return;
    setAssignmentSaving(true);
    setAssignmentError("");
    try {
      const result = await assignCandidate(
        assigning.id,
        selectedStaffId,
        assignmentRemarks.trim(),
        destinationChanged ? assignmentDestination.trim() : null,
      );
      const owner = staff.find((member) => member.id === selectedStaffId);
      const ownerName = owner?.name || owner?.email || "staff";
      const name = getDisplayName(assigning);
      const moved = result.destination_changed ? ` moved to ${result.destination_country} and` : "";
      onToast?.(
        result.status === "unchanged" && result.destination_changed
          ? `${name}'s destination changed to ${result.destination_country}; still with ${ownerName}.`
          : result.status === "unchanged"
          ? `${name} is already assigned to ${ownerName}; no new WhatsApp notification was sent.`
          : result.whatsapp_notified === false
          ? `${name}${moved} assigned to ${ownerName}, but the WhatsApp bot did not accept the notification. Check WA_BOT_URL, WA_BOT_API_KEY, and the staff phone number.`
          : `${name}${moved} assigned to ${ownerName}. WhatsApp notification sent.`,
        (result.status === "unchanged" && !result.destination_changed) || result.whatsapp_notified === false
          ? "info"
          : "success",
      );
      setAssigning(null);
      onAssignmentChanged?.();
    } catch (error) {
      const message = error instanceof Error ? error.message : "Could not assign this candidate.";
      setAssignmentError(message);
      onToast?.(message, "error");
    } finally {
      setAssignmentSaving(false);
    }
  };

  /**
   * The controls a row carries.
   *
   * Opening the profile is the row itself, so there is no magnifier here
   * repeating the click the whole row already answers — that magnifier was the
   * fifth of five icons on every line, which is what made the actions column
   * read as a wall.
   */
  const rowActions = (candidate: CandidateRecord) => {
    const reviewed = candidate.status === "verified";
    const canEdit = canEditCandidate?.(candidate) ?? true;
    return (
      <>
        <button
          type="button"
          className={`ds-review-action ${reviewed ? "is-done" : ""}`}
          title={!canEdit ? "View this profile" : reviewed ? "Open the completed review" : "Review this candidate"}
          onClick={() => onOpenCandidate(candidate)}
        >
          {reviewed ? <CheckCircle2 size={14} /> : <FileSearch size={14} />}
          <span>{!canEdit ? "View profile" : reviewed ? "Reviewed" : "Review"}</span>
        </button>
        {canReallocate && (
          <button
            type="button"
            className="ds-review-action is-assign"
            title={`Assign ${getDisplayName(candidate)} to a staff member`}
            onClick={() => void openAssignment(candidate)}
          >
            <UserCheck size={14} />
            <span>Assign</span>
          </button>
        )}
        {canEdit && (
          <button
            type="button"
            className="ds-act"
            title="Edit this profile"
            onClick={() => onEditCandidate(candidate)}
          >
            <Edit3 size={15} />
          </button>
        )}
        {onDeleteCandidate && (
          <button
            type="button"
            className="ds-act is-danger"
            title="Delete this profile"
            onClick={() => setDeleteConfirm(candidate.id)}
          >
            <Trash2 size={15} />
          </button>
        )}
      </>
    );
  };

  /** The same two-button confirmation wherever a delete is asked for. */
  const confirmDelete = (candidateId: string) => (
    <div className="ds-confirm">
      <span>Delete?</span>
      <button
        type="button"
        className="ds-act is-danger is-solid"
        title="Yes, delete it"
        onClick={() => {
          onDeleteCandidate?.(candidateId);
          setDeleteConfirm(null);
        }}
      >
        <Check size={15} />
      </button>
      <button type="button" className="ds-act" title="Keep it" onClick={() => setDeleteConfirm(null)}>
        <X size={15} />
      </button>
    </div>
  );

  const activeLabel = FILTERS.find((f) => f.id === filter)?.label ?? "All candidates";

  return (
    <div className="ds-page">
      {/* ── Page head ─────────────────────────────────────────────────── */}
      <header className="ds-head">
        <div>
            <h1 className="ds-head-title">{assignedOnly ? "Assigned Candidates" : "Candidates"}</h1>
          <p className="ds-head-sub">
            {assignedOnly ? "Profiles assigned directly to your account" : "Every parsed profile, and where each one stands"}
          </p>
        </div>

        <div className="ds-head-actions">
          <button type="button" className="ds-ghost-btn" onClick={onAddCandidate}>
            <Plus size={15} /> Add candidate
          </button>
          <button type="button" className="ds-primary-btn">
            <ExternalLink size={15} /> Export CSV
          </button>
        </div>
      </header>

      {/* ── Four readings, which are also the filter ──────────────────── */}
      {/* The readings and the filter are the same control. Four cards above a
          row of four tabs would be the same four numbers twice, a click
          apart. */}
      <div className="ds-stats" role="tablist" aria-label="Filter candidates">
        {FILTERS.map(({ id, label }) => {
          const Icon = FILTER_ICONS[id];
          const trend = filterTrends[id];
          return (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={filter === id}
              className={`ds-stat ${filter === id ? "is-on" : ""}`}
              onClick={() => { setFilter(id); setCurrentPage(1); }}
            >
              <span className="ds-stat-top">
                <span className="ds-stat-label">{label}</span>
                <span className="ds-stat-icon" aria-hidden="true">
                  <Icon size={16} strokeWidth={2} />
                </span>
              </span>
              <span className="ds-stat-value">
                {loadingTotal === null ? formatInt(filterCounts[id]) : id === "all" ? formatInt(loadingTotal) : "…"}
              </span>
              <span className="ds-stat-foot">
                {loadingTotal !== null ? (
                  <em className="ds-stat-quiet">{id === "all" ? "On file" : "Counting…"}</em>
                ) : trend === null ? (
                  <em className="ds-stat-quiet">No arrivals this month</em>
                ) : (
                  <>
                    <em className={trend >= 0 ? "is-up" : "is-down"}>
                      {trend >= 0 ? "↑" : "↓"} {Math.abs(trend).toFixed(1)}%
                    </em>
                    since last month
                  </>
                )}
              </span>
            </button>
          );
        })}
      </div>

      {/* ── The profiles themselves ───────────────────────────────────── */}
      <section className="ds-panel">
        <div className="ds-panel-head is-split">
          <div>
            <h2 className="ds-panel-title">{activeLabel}</h2>
            <p className="ds-panel-sub" role="status" aria-live="polite">
              {loadingTotal === null
                ? `${formatInt(sorted.length)} matching of ${formatInt(candidates.length)} on file`
                : `${formatInt(allCandidates.length)} of ${formatInt(loadingTotal)} loaded, newest first. Loading the rest…`}
            </p>
          </div>

          <div className="ds-panel-tools">
            <label className="ds-search">
              <Search size={15} />
              <input
                type="search"
                value={query}
                placeholder="Search name, role, skills or email"
                onChange={(e) => { setQuery(e.target.value); setCurrentPage(1); }}
                aria-label="Search candidates"
              />
            </label>

            <div className="ds-seg is-quiet" role="group" aria-label="View">
              <button
                type="button"
                className={`ds-seg-btn is-icon ${view === "table" ? "is-on" : ""}`}
                onClick={() => setView("table")}
                title="Table view"
                aria-label="Table view"
              >
                <Rows3 size={15} />
              </button>
              <button
                type="button"
                className={`ds-seg-btn is-icon ${view === "cards" ? "is-on" : ""}`}
                onClick={() => setView("cards")}
                title="Card view"
                aria-label="Card view"
              >
                <LayoutGrid size={15} />
              </button>
            </div>
          </div>
        </div>

        <div className="ds-filterbar" aria-label="Candidate options">
          <span className="ds-filterbar-label">Filters{activeOptionFilters ? ` (${activeOptionFilters})` : ""}</span>
          {!assignedOnly && (
            <Select
              size="sm"
              value={assignmentFilter}
              options={[
                { value: "all", label: "Any assignment" },
                { value: "assigned", label: "Assigned" },
                { value: "unassigned", label: "Unassigned" },
              ]}
              onChange={(value) => { setAssignmentFilter(value as typeof assignmentFilter); setCurrentPage(1); }}
              ariaLabel="Assignment status"
            />
          )}
          <Select
            size="sm"
            value={industryFilter}
            options={[
              { value: "all", label: "All industries" },
              ...industryOptions.map((industry) => ({ value: industry, label: industry })),
            ]}
            onChange={(value) => { setIndustryFilter(value); setCurrentPage(1); }}
            ariaLabel="Candidate industry"
          />
          <Select
            size="sm"
            value={experienceFilter}
            options={[
              { value: "all", label: "Any experience" },
              { value: "fresher", label: "Fresher / under 1 year" },
              { value: "junior", label: "1–3 years" },
              { value: "mid", label: "4–7 years" },
              { value: "senior", label: "8+ years" },
            ]}
            onChange={(value) => { setExperienceFilter(value); setCurrentPage(1); }}
            ariaLabel="Candidate experience"
          />
          {!assignedOnly && ownerOptions.length > 0 && (
            <Select
              size="sm"
              value={ownerFilter}
              options={[
                { value: "all", label: "All owners" },
                ...ownerOptions.map((owner) => ({ value: owner, label: owner })),
              ]}
              onChange={(value) => { setOwnerFilter(value); setCurrentPage(1); }}
              ariaLabel="Candidate owner"
            />
          )}
          {activeOptionFilters > 0 && (
            <button
              type="button"
              className="ds-filter-clear"
              onClick={() => {
                setAssignmentFilter("all");
                setOwnerFilter("all");
                setIndustryFilter("all");
                setExperienceFilter("all");
                setCurrentPage(1);
              }}
            >
              <X size={13} /> Clear
            </button>
          )}
        </div>

        {sorted.length === 0 && loadingTotal !== null ? (
          <div className="ds-empty-state">
            <UsersRound size={30} />
            <h3>Still loading older candidates</h3>
            <p>Nothing among the newest ones matches. The rest will appear here in a moment.</p>
          </div>
        ) : sorted.length === 0 ? (
          <div className="ds-empty-state">
            <UsersRound size={30} />
            <h3>{query ? "Nothing matches that search" : assignedOnly && filter === "all" ? "No candidates assigned to you" : EMPTY_COPY[filter].title}</h3>
            <p>{query ? "No profile matches what you typed." : assignedOnly && filter === "all" ? "Candidates assigned to your account will appear here." : EMPTY_COPY[filter].sub}</p>
            {query && (
              <button type="button" className="ds-ghost-btn" onClick={() => setQuery("")}>
                Clear search
              </button>
            )}
          </div>
        ) : view === "cards" ? (
          <div className="ds-grid">
            {visibleCandidates.map((candidate) => {
              const displayName = getDisplayName(candidate);
              const status = getStatus(candidate);
              const email = getEmail(candidate);
              return (
                <article
                  key={candidate.id}
                  className="ds-mini"
                  onClick={() => onOpenCandidate(candidate)}
                >
                  <div className="ds-mini-head">
                    <span className="ds-who">
                      <span className="ds-avatar" aria-hidden="true">
                        {initialsOf(displayName)}
                      </span>
                      <span className="ds-who-text">
                        <strong title={displayName}>{displayName}</strong>
                        <small className="crm-record-id">Candidate ID · {getReference(candidate)}</small>
                        <small title={email}>{email || "No email on file"}</small>
                      </span>
                    </span>
                    <span className={`ds-status is-${status.tone}`}>
                      <i aria-hidden="true" />
                      {status.label}
                    </span>
                  </div>

                  <dl className="ds-mini-meta">
                    <div>
                      <dt>Role</dt>
                      <dd>{getDesignation(candidate) || "—"}</dd>
                    </div>
                    <div>
                      <dt>Industry</dt>
                      <dd>{getIndustry(candidate)}</dd>
                    </div>
                    <div>
                      <dt>Experience</dt>
                      <dd>{formatExperience(getExperienceYears(candidate))}</dd>
                    </div>
                    <div>
                      <dt>Contact</dt>
                      <dd>{getContact(candidate) || "—"}</dd>
                    </div>
                    <div>
                      <dt>Assigned to</dt>
                      <dd>{candidate.assigned_staff_name || "Unassigned"}</dd>
                    </div>
                    <div>
                      <dt>Source bot</dt>
                      <dd>{getSourceLine(candidate, receivingBot)}</dd>
                    </div>
                    <div className="ds-mini-remarks">
                      <dt>Remarks</dt>
                      <dd>
                        <RemarksPreview
                          text={getRemarks(candidate)}
                          expanded={openRemarks.has(candidate.id)}
                          onToggle={() => toggleRemarks(candidate.id)}
                        />
                      </dd>
                    </div>
                  </dl>

                  <div className="ds-mini-foot" onClick={(e) => e.stopPropagation()}>
                    <span className="ds-mini-when">Added {getAdded(candidate)}</span>
                    <div className="ds-acts">
                      {deleteConfirm === candidate.id
                        ? confirmDelete(candidate.id)
                        : rowActions(candidate)}
                    </div>
                  </div>
                </article>
              );
            })}
          </div>
        ) : (
          <div className="ds-table-wrap is-ruled candidate-register-wrap">
            <table className="ds-table is-ruled candidate-register-table">
              <thead>
                <tr>
                  {COLUMNS.map((col) => (
                    <th
                      key={col.key}
                      className={`${col.align === "num" ? "is-num " : ""}${!col.label ? "is-actions" : ""}`.trim() || undefined}
                      aria-label={col.label ? undefined : "Actions"}
                    >
                      {col.sort ? (
                        <button
                          type="button"
                          className={`ds-sort ${sort.key === col.sort ? "is-on" : ""}`}
                          onClick={() => toggleSort(col.sort!)}
                        >
                          {col.label}
                          {sort.key === col.sort &&
                            (sort.dir === "asc" ? <ArrowUp size={11} /> : <ArrowDown size={11} />)}
                        </button>
                      ) : (
                        col.label
                      )}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {visibleCandidates.map((candidate) => {
                  const displayName = getDisplayName(candidate);
                  const designation = getDesignation(candidate);
                  const contact = getContact(candidate);
                  const email = getEmail(candidate);
                  const status = getStatus(candidate);

                  return (
                    <tr className="is-clickable" key={candidate.id} onClick={() => onOpenCandidate(candidate)}>
                      <td data-label="Candidate">
                        <span className="ds-who">
                          <span className="ds-avatar" aria-hidden="true">
                            {initialsOf(displayName)}
                          </span>
                          <span className="ds-who-text">
                            <strong title={displayName}>{displayName}</strong>
                            <small className="crm-record-id">Candidate ID · {getReference(candidate)}</small>
                            <small>Added {getAdded(candidate)}</small>
                          </span>
                        </span>
                      </td>

                      {/* The role and the industry it sits in are one fact read
                          two ways, so they share a cell rather than take a
                          column each. */}
                      <td data-label="Role">
                        <span className="candidate-role-cell">
                          <span className="ds-cell-main" title={designation || undefined}>
                            {designation || "—"}
                          </span>
                          <span className="ds-cell-sub">{getIndustry(candidate)}</span>
                        </span>
                      </td>

                      <td className="is-num" data-label="Experience">
                        {formatExperience(getExperienceYears(candidate))}
                      </td>

                      <td data-label="Contact">
                        <span className="candidate-contact-cell">
                          <span className="ds-cell-main" title={contact || undefined}>{contact || "No phone"}</span>
                          <span className="ds-cell-sub" title={email}>{email || "No email on file"}</span>
                          <span className="ds-cell-sub">Source · {getSourceLine(candidate, receivingBot)}</span>
                        </span>
                      </td>

                      <td data-label="Assignment & status">
                        <span className="candidate-workflow-cell">
                          <span className={`ds-owner ${candidate.assigned_staff_id ? "" : "is-empty"}`}>
                            <UserCheck size={13} />
                            {candidate.assigned_staff_name || "Unassigned"}
                          </span>
                          <span className={`ds-status is-${status.tone}`}>
                            <i aria-hidden="true" />
                            {status.label}
                          </span>
                        </span>
                      </td>

                      <td className="candidate-remarks-cell" data-label="Remarks">
                        <RemarksPreview
                          text={getRemarks(candidate)}
                          expanded={openRemarks.has(candidate.id)}
                          onToggle={() => toggleRemarks(candidate.id)}
                        />
                      </td>

                      <td className="is-actions" data-label="Actions" onClick={(e) => e.stopPropagation()}>
                        <div className="ds-acts">
                          {deleteConfirm === candidate.id
                            ? confirmDelete(candidate.id)
                            : rowActions(candidate)}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}

        <div className="ds-panel-foot">
          <span>
            Showing <strong>{formatInt(sorted.length === 0 ? 0 : pageStart + 1)}–{formatInt(Math.min(pageStart + pageSize, sorted.length))}</strong> of{" "}
            <strong>{formatInt(sorted.length)}</strong> matching candidates
          </span>
          <div className="ds-pagination" aria-label="Candidate pages">
            <Select
              size="sm"
              value={String(pageSize)}
              options={[10, 12, 25, 50].map((size) => ({ value: String(size), label: `${size} / page` }))}
              onChange={(value) => { setPageSize(Number(value)); setCurrentPage(1); }}
              ariaLabel="Candidates per page"
            />
            <button type="button" onClick={() => setCurrentPage(Math.max(1, safePage - 1))} disabled={safePage === 1} aria-label="Previous page">
              <ChevronLeft size={15} />
            </button>
            <span>Page {safePage} of {pageCount}</span>
            <button type="button" onClick={() => setCurrentPage(Math.min(pageCount, safePage + 1))} disabled={safePage === pageCount} aria-label="Next page">
              <ChevronRight size={15} />
            </button>
          </div>
        </div>
      </section>

      {canReallocate && assigning && (
        <div className="cm-overlay active" onClick={() => !assignmentSaving && setAssigning(null)}>
          <div
            ref={assignmentDialogRef}
            className="cm-dialog candidate-assign-dialog"
            role="dialog"
            aria-modal="true"
            aria-labelledby="candidate-assign-title"
            tabIndex={-1}
            onClick={(event) => event.stopPropagation()}
          >
            <div className="modal-header">
              <div>
                <h2 id="candidate-assign-title" className="modal-title">Assign candidate</h2>
                <p className="modal-subtitle">Choose who will own and review this profile.</p>
              </div>
              <button
                type="button"
                className="modal-close"
                onClick={() => setAssigning(null)}
                disabled={assignmentSaving}
                aria-label="Close assignment dialog"
              >
                <X size={17} />
              </button>
            </div>

            <div className="modal-body candidate-assign-body">
              <div className="candidate-assign-person">
                <span className="ds-avatar" aria-hidden="true">{initialsOf(getDisplayName(assigning))}</span>
                <span>
                  <strong>{getDisplayName(assigning)}</strong>
                  <small>Current owner: {assigning.assigned_staff_name || "Unassigned"}</small>
                </span>
              </div>

              <div className="field-group">
                <label className="modal-label" htmlFor="candidate-owner">Assign to</label>
                {staffLoading ? (
                  <div className="candidate-assign-loading" role="status">
                    <Loader2 size={16} className="icon-spin" /> Loading staff…
                  </div>
                ) : (
                  <Select
                    id="candidate-owner"
                    value={selectedStaffId}
                    options={staff.map((member) => ({
                      value: member.id,
                      label: member.name || member.email,
                      hint: member.desk ? DESK_LABELS[member.desk] : undefined,
                    }))}
                    onChange={setSelectedStaffId}
                    placeholder="Select an active staff member"
                    ariaLabel="Assign to"
                  />
                )}
                <span className="modal-hint">
                  New candidates continue to be distributed automatically to the least-loaded active staff member.
                </span>
              </div>

              <div className="field-group">
                <label className="modal-label" htmlFor="candidate-destination">Destination country</label>
                <Select
                  id="candidate-destination"
                  value={assignmentDestination}
                  options={[
                    ...(currentDestination ? [] : [{ value: "", label: "Not set" }]),
                    // Keep the current value selectable even if it is not (or
                    // no longer) one of the active countries.
                    ...(currentDestination &&
                    !countryOptions.some((name) => name.toLowerCase() === currentDestination.toLowerCase())
                      ? [{ value: currentDestination, label: currentDestination }]
                      : []),
                    ...countryOptions.map((name) => ({ value: name, label: name })),
                  ]}
                  onChange={setAssignmentDestination}
                  placeholder="Not set"
                  ariaLabel="Destination country"
                  disabled={assignmentSaving}
                />
                <span className="modal-hint">
                  {destinationChanged
                    ? `Moves the candidate from ${currentDestination || "no destination"} to ${assignmentDestination}. The move is recorded with your remarks as the reason.`
                    : "Singapore/Malaysia candidates go to the Singapore/Malaysia desk, all others to the other-countries desk. Change this to hand the candidate to someone on another desk."}
                </span>
              </div>

              {assigning.latest_assignment_remark && (
                <p className="modal-hint">Last saved reassignment remark: {assigning.latest_assignment_remark}</p>
              )}
              <label className="field-group">
                <span className="modal-label">
                  {destinationChanged ? "Reason for the move (required)" : "Remarks (optional)"}
                </span>
                <textarea
                  className="modal-textarea"
                  maxLength={1000}
                  value={assignmentRemarks}
                  onChange={(event) => setAssignmentRemarks(event.target.value)}
                  placeholder={
                    destinationChanged
                      ? "e.g. Interested in Singapore only"
                      : "Why is this candidate being reassigned?"
                  }
                  disabled={assignmentSaving}
                />
              </label>

              {assignmentError && <div className="sh-form-error" role="alert">{assignmentError}</div>}
            </div>

            <div className="modal-footer">
              <button
                type="button"
                className="modal-cancel-btn"
                onClick={() => setAssigning(null)}
                disabled={assignmentSaving}
              >
                Cancel
              </button>
              <button
                type="button"
                className="db-btn is-primary"
                onClick={() => void saveAssignment()}
                disabled={
                  !selectedStaffId ||
                  (selectedStaffId === assigning.assigned_staff_id && !destinationChanged) ||
                  (destinationChanged && !assignmentRemarks.trim()) ||
                  staffLoading ||
                  assignmentSaving
                }
              >
                {assignmentSaving ? <Loader2 size={14} className="icon-spin" /> : <UserCheck size={14} />}
                {assignmentSaving ? "Assigning…" : "Assign candidate"}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
