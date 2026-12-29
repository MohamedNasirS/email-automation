"use client";

import React, { useCallback, useState, useEffect, useMemo } from "react";
import {
  Plus,
  Search,
  Building2,
  Users,
  Calendar,
  X,
  Trash2,
  MoreVertical,
  Briefcase,
  ArrowLeft,
  Pencil,
  CheckCircle,
  Check,
  Target,
  AlertTriangle,
  RotateCcw,
  UserCheck,
  Mail,
  SlidersHorizontal,
  ArrowUpDown,
  ChevronDown,
  Clock,
  Loader2,
  Phone,
  MapPin,
  Inbox,
  Sparkles,
  Share2,
  Info,
  Send,
} from "lucide-react";

import CallLink from "@/components/CallLink";
import CandidateMatchPanel from "@/components/matching/CandidateMatchPanel";
import JobOrderTermsFields, { JobOrderTermsSpecs, cleanTerms, termsDraft, type TermsDraft } from "@/components/jobOrders/JobOrderTermsFields";
import WebsiteListingFields, { cleanWebsite, websiteDefaults } from "@/components/jobOrders/WebsiteListingFields";
import JobPosterField from "@/components/jobOrders/JobPosterField";
import SkipAgentsField from "@/components/jobOrders/SkipAgentsField";
import DatePicker from "@/components/ui/DatePicker";
import Select from "@/components/ui/Select";
import StatTile, { type StatTone } from "@/components/ui/StatTile";
import { useModalFocus } from "@/components/ui/useModalFocus";
import type { LogEntry } from "@/components/dashboard/ActivityLog";
import { candidateNameOf, formatDateFull, formatInt, initialsOf } from "@/lib/format";
import {
  listJobOrderCandidatesAPI,
  listJobOrdersAPI,
  createJobOrderAPI,
  updateJobOrderAPI,
  deleteJobOrderAPI,
  listSourcingClientsAPI,
  listCountriesAPI,
  submitCandidate,
  unsubmitCandidate,
  type CandidateRecord,
} from "@/lib/api";
import { CACHE_KEYS, readCache, writeCache } from "@/lib/localCache";
import { useResetOn, useRouteParam, useRouteState } from "@/lib/route";

// Defined in `@/types` so `lib/api` and `SourcingHub` share one definition of
// what a job order is; re-exported here because both already import it by this
// path.
import type { JobOrderRecord, JobOrderStatus, JobOrderWebsite } from "@/types";

export type { JobOrderRecord, JobOrderStatus };

const DEFAULT_JOB_ORDERS: JobOrderRecord[] = [];
const EMPTY_CANDIDATES: CandidateRecord[] = [];

const EXPERIENCE_OPTIONS = [
  "Freshers (0 yrs)", "1-2 Years", "3-5 Years", "5-8 Years", "8+ Years",
].map((value) => ({ value, label: value }));

const INDUSTRY_OPTIONS = [
  "IT Services & Consulting", "Software & Technology", "Logistics & Transport",
  "Healthcare", "Finance & Banking", "Manufacturing", "Automotive", "Oil & Gas", "Construction",
].map((value) => ({ value, label: value }));

const STATUS_TONE: Record<JobOrderStatus, StatTone> = {
  OPEN: "blue",
  "IN PROGRESS": "blue",
  FILLED: "green",
  CLOSED: "slate",
};

function scoreTone(score: number): StatTone {
  if (score >= 90) return "green";
  if (score >= 65) return "blue";
  if (score >= 35) return "slate";
  return "red";
}

export function deriveStatus(order: JobOrderRecord): JobOrderStatus {
  if (order.status === "CLOSED") return "CLOSED";
  const filled = (order.submittedCandidateIds || []).length;
  const required = order.headcount || 1;
  if (filled >= required) return "FILLED";
  if (filled > 0) return "IN PROGRESS";
  return "OPEN";
}

function parseDueDate(dueDate?: string): Date | null {
  if (!dueDate) return null;

  const iso = dueDate.match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (iso) return new Date(Number(iso[1]), Number(iso[2]) - 1, Number(iso[3]));

  const slash = dueDate.match(/^(\d{1,2})\/(\d{1,2})\/(\d{4})$/);
  if (slash) return new Date(Number(slash[3]), Number(slash[1]) - 1, Number(slash[2]));

  const fallback = new Date(dueDate);
  return Number.isNaN(fallback.getTime()) ? null : fallback;
}

function toDateInputValue(dueDate?: string): string {
  const parsed = parseDueDate(dueDate);
  if (!parsed) return "";
  const month = String(parsed.getMonth() + 1).padStart(2, "0");
  const day = String(parsed.getDate()).padStart(2, "0");
  return `${parsed.getFullYear()}-${month}-${day}`;
}

export interface DueMeta {
  label: string;
  color: string;
  bg: string;
  border: string;
  overdue: boolean;
  days: number | null;
}

function getDueMeta(dueDate?: string): DueMeta {
  const neutral = { color: "var(--text-muted)", bg: "var(--tint-1)", border: "var(--border-blue-faint)", overdue: false, days: null };
  if (!dueDate) return { label: "No due date", ...neutral };

  const parsed = parseDueDate(dueDate);
  if (!parsed) return { label: dueDate, ...neutral };

  const today = new Date();
  today.setHours(0, 0, 0, 0);
  parsed.setHours(0, 0, 0, 0);
  const days = Math.round((parsed.getTime() - today.getTime()) / 86400000);

  const urgent = { color: "var(--rose-ink)", bg: "var(--rose-fill)", border: "var(--rose-edge)" };
  if (days < 0) return { label: `Overdue by ${Math.abs(days)} day${Math.abs(days) === 1 ? "" : "s"}`, ...urgent, overdue: true, days };
  if (days === 0) return { label: "Due today", ...urgent, overdue: true, days };
  if (days <= 7) return { label: `${days} day${days === 1 ? "" : "s"} left`, color: "var(--warning-ink)", bg: "var(--warning-fill)", border: "var(--warning-edge)", overdue: false, days };
  return { label: `${days} days left`, color: "#15803d", bg: "var(--success-fill)", border: "var(--success-edge)", overdue: false, days };
}

function formatDueDate(dueDate?: string): string {
  const parsed = parseDueDate(dueDate);
  if (!parsed) return dueDate || "—";
  return formatDateFull(parsed);
}

function defaultDueDate(): string {
  const d = new Date();
  d.setDate(d.getDate() + 30);
  return toDateInputValue(`${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`);
}

function formatSalary(raw?: string): string {
  const value = (raw ?? "").trim();
  if (!value) return "—";
  if (!/^\d+$/.test(value)) return value;

  const last3 = value.slice(-3);
  const rest = value.slice(0, -3);
  return rest ? `${rest.replace(/\B(?=(\d{2})+(?!\d))/g, ",")},${last3}` : last3;
}

function parseMinExperienceYears(expStr?: string): number {
  if (!expStr) return 0;
  const lower = expStr.toLowerCase();
  if (lower.includes("fresher") || lower.includes("any") || lower.includes("0")) return 0;
  const match = expStr.match(/\d+/);
  return match ? parseInt(match[0], 10) : 0;
}

export interface MatchResult {
  candidate: CandidateRecord;
  matchScore: number;
  matchedSkills: string[];
  missingSkills: string[];
  skillScore: number;
  expScore: number;
  roleScore: number;
  expMatched: boolean;
  expStatusText: string;
  roleMatched: boolean;
  roleStatusText: string;
  summary: string;
  /** Submitted to this order's client: the candidate is mapped to this order. */
  isSubmitted: boolean;
  /** The other job order this candidate is mapped to, which blocks submitting here. */
  submittedElsewhere: string | null;
}

/** Related terms recruiters commonly use for the same capability. Matching is
 * still evidence-based: an alias has to occur in the profile, résumé summary,
 * or work history; this only removes vocabulary differences such as
 * "ReactJS" versus "React" and "Amazon Web Services" versus "AWS". */
const SKILL_CONCEPTS = [
  ["javascript", "js", "ecmascript", "typescript", "ts"],
  ["react", "reactjs", "react.js", "nextjs", "next.js"],
  ["node", "nodejs", "node.js", "express", "expressjs"],
  ["python", "django", "flask", "fastapi"],
  ["java", "spring", "springboot", "spring boot"],
  ["dotnet", ".net", "c#", "csharp", "asp.net"],
  ["aws", "amazon web services"],
  ["azure", "microsoft azure"],
  ["gcp", "google cloud platform"],
  ["sql", "mysql", "postgresql", "postgres", "mssql", "oracle database"],
  ["nosql", "mongodb", "dynamodb", "cassandra"],
  ["devops", "ci/cd", "continuous integration", "docker", "kubernetes"],
  ["ui", "user interface", "frontend", "front end"],
  ["ux", "user experience", "product design"],
  ["accounting", "bookkeeping", "accounts", "general ledger"],
  ["recruitment", "talent acquisition", "staffing", "sourcing"],
  ["welding", "welder", "mig", "tig", "arc welding"],
  ["electrical", "electrician", "wiring", "electrical maintenance"],
];

const ROLE_CONCEPTS = [
  ["software engineer", "software developer", "application developer", "frontend developer", "backend developer", "full stack developer", "fullstack developer"],
  ["frontend", "front end", "ui developer", "web developer", "react developer"],
  ["backend", "back end", "api developer", "server side", "server-side"],
  ["fullstack", "full stack", "full-stack"],
  ["accountant", "accounting", "finance executive", "accounts executive", "auditor"],
  ["recruiter", "recruitment", "talent acquisition", "talent sourcer"],
  ["welder", "welding", "fabricator"],
  ["electrician", "electrical technician", "electrical engineer"],
  ["nurse", "nursing", "registered nurse", "staff nurse"],
  ["sales", "business development", "account executive"],
];

function normaliseMatchText(value: string): string {
  return ` ${value.toLowerCase().replace(/[^a-z0-9+#.]+/g, " ").replace(/\s+/g, " ").trim()} `;
}

/**
 * Normalised forms of the short strings the matcher compares against — skills,
 * concept aliases, role tokens. There are a few dozen distinct ones and they
 * are asked for hundreds of thousands of times, once per candidate per order.
 */
const TERM_CACHE = new Map<string, string>();

function normalisedTerm(term: string): string {
  let cached = TERM_CACHE.get(term);
  if (cached === undefined) {
    cached = normaliseMatchText(term);
    TERM_CACHE.set(term, cached);
  }
  return cached;
}

function containsTerm(text: string, term: string): boolean {
  return text.includes(normalisedTerm(term));
}

/** Per concept table, the aliases already worked out for a given term. */
const CONCEPT_CACHE = new WeakMap<string[][], Map<string, string[]>>();

function conceptTerms(term: string, concepts: string[][]): string[] {
  let table = CONCEPT_CACHE.get(concepts);
  if (!table) {
    table = new Map();
    CONCEPT_CACHE.set(concepts, table);
  }
  const cached = table.get(term);
  if (cached) return cached;

  const normalised = normalisedTerm(term).trim();
  const found =
    concepts.find((group) => group.some((alias) => normalisedTerm(alias).trim() === normalised)) ?? [term];
  table.set(term, found);
  return found;
}

/* Allocated once, not once per scored candidate. */
const ROLE_STOP_WORDS = new Set([
  "and", "for", "the", "in", "with", "or", "of", "a", "an", "at", "to",
  "senior", "junior", "lead", "intern", "developer", "engineer", "technician",
  "executive", "manager", "specialist", "officer", "assistant",
]);

/** What scoring reads off a candidate, which does not change with the order. */
interface CandidateEvidence {
  skillEvidence: string;
  roleEvidence: string;
  years: number;
}

/* Keyed by the record itself: a refresh replaces the objects, so a stale entry
   cannot outlive the data it was derived from. */
const EVIDENCE_CACHE = new WeakMap<CandidateRecord, CandidateEvidence>();

function evidenceOf(candidate: CandidateRecord): CandidateEvidence {
  const cached = EVIDENCE_CACHE.get(candidate);
  if (cached) return cached;

  const profile = candidate.profile || {};
  const candSkills = [
    ...(profile.skills || []),
    ...(profile.technical_skills || []),
    ...(profile.languages || []),
  ];
  const candSummary = profile.resume_summary || "";
  const role = profile.current_designation || "";
  const workExpText = (profile.work_experience || [])
    .map((w) => `${w.designation || ""} ${w.company || ""} ${w.description || ""}`)
    .join(" ");
  const roleLower = role.toLowerCase();

  const evidence: CandidateEvidence = {
    skillEvidence: normaliseMatchText(`${candSkills.join(" ")} ${candSummary} ${workExpText}`),
    roleEvidence: normaliseMatchText(`${role} ${workExpText} ${candSummary}`),
    years:
      profile.total_experience_years ??
      (roleLower.includes("intern") || roleLower.includes("fresher") ? 0 : 1),
  };
  EVIDENCE_CACHE.set(candidate, evidence);
  return evidence;
}

/** What scoring reads off an order, which does not change with the candidate. */
interface OrderCriteria {
  reqSkills: string[];
  skillAliases: string[][];
  targetRole: string;
  roleTokens: string[];
  roleConcept: string[] | undefined;
  reqExpYears: number;
}

const CRITERIA_CACHE = new WeakMap<JobOrderRecord, OrderCriteria>();

function criteriaOf(order: JobOrderRecord): OrderCriteria {
  const cached = CRITERIA_CACHE.get(order);
  if (cached) return cached;

  const reqSkills = order.skills || [];
  const targetRole = order.designation || order.title || "";
  const normalisedRole = normalisedTerm(targetRole);
  const criteria: OrderCriteria = {
    reqSkills,
    skillAliases: reqSkills.map((skill) => conceptTerms(skill, SKILL_CONCEPTS)),
    targetRole,
    roleTokens: normalisedRole
      .trim()
      .split(" ")
      .filter((token) => token.length > 2 && !ROLE_STOP_WORDS.has(token)),
    roleConcept: ROLE_CONCEPTS.find((group) => group.some((alias) => normalisedRole.includes(normalisedTerm(alias)))),
    reqExpYears: parseMinExperienceYears(order.minExperience),
  };
  CRITERIA_CACHE.set(order, criteria);
  return criteria;
}

/**
 * The job order a candidate is currently submitted against, if any. Mirrors
 * the backend rule: a `job_order_id` counts while the candidate is out with the
 * client, and stops counting once they are back in the pool.
 */
function mappedOrderOf(candidate: CandidateRecord): string | null {
  if (!candidate.job_order_id) return null;
  if (!candidate.recruitment_status || candidate.recruitment_status === "available") return null;
  return candidate.job_order_id;
}

export function calculateCandidateMatch(
  order: JobOrderRecord,
  candidate: CandidateRecord,
): MatchResult {
  const { skillEvidence: candidateSkillEvidence, roleEvidence: candidateRoleEvidence,
          years: candExpYears } = evidenceOf(candidate);
  const { reqSkills, skillAliases, targetRole, roleTokens,
          roleConcept: targetRoleConcept, reqExpYears } = criteriaOf(order);

  const matchedSkills: string[] = [];
  const missingSkills: string[] = [];

  reqSkills.forEach((skill, index) => {
    const isMatched = skillAliases[index].some((alias) => containsTerm(candidateSkillEvidence, alias));

    if (isMatched) {
      matchedSkills.push(skill);
    } else {
      missingSkills.push(skill);
    }
  });

  const skillRatio = reqSkills.length > 0 ? matchedSkills.length / reqSkills.length : 1;
  const skillScore = Math.round(skillRatio * 45);

  const directRoleHits = roleTokens.filter((token) => containsTerm(candidateRoleEvidence, token));
  const contextualRoleMatch = Boolean(targetRoleConcept?.some((alias) => containsTerm(candidateRoleEvidence, alias)));
  const roleMatched = !targetRole || contextualRoleMatch || (roleTokens.length > 0 && directRoleHits.length / roleTokens.length >= 0.5);
  const roleScore = roleMatched
    ? Math.round(Math.max(0.6, roleTokens.length ? directRoleHits.length / roleTokens.length : 1) * 35)
    : 0;
  const roleStatusText = roleMatched ? (contextualRoleMatch ? "Role Match: Context aligned" : "Role Match: Aligned") : "Role Mismatch";

  // Experience is deliberately downstream of relevance. A ten-year candidate
  // in an unrelated occupation is not a partial match for this role.
  const skillsMatched = reqSkills.length === 0 || matchedSkills.length > 0;
  const eligibleForExperience = roleMatched && skillsMatched;

  let expScore = 0;
  let expMatched = false;
  let expStatusText = eligibleForExperience ? "Experience not evaluated" : "Not scored — role/skills mismatch";

  if (eligibleForExperience && reqExpYears > 0) {
    if (candExpYears >= reqExpYears) {
      expScore = 20;
      expMatched = true;
      expStatusText = `Met Min Exp (${candExpYears} yrs)`;
    } else {
      expScore = Math.round(Math.max(0, (candExpYears / reqExpYears) * 16));
      expMatched = false;
      expStatusText = `Exp Gap (${candExpYears}/${reqExpYears} yrs)`;
    }
  } else if (eligibleForExperience) {
    if (candExpYears > 12) {
      expScore = 12;
      expMatched = false;
      expStatusText = `Overqualified (${candExpYears} yrs exp)`;
    } else {
      expScore = 20;
      expMatched = true;
      expStatusText = "Fresher Suitable";
    }
  }

  let finalScore = eligibleForExperience ? Math.round(skillScore + expScore + roleScore) : 0;

  if (matchedSkills.length === reqSkills.length && expMatched && roleMatched && finalScore >= 95) {
    finalScore = 100;
  } else {
    finalScore = eligibleForExperience ? Math.min(98, Math.max(10, finalScore)) : 0;
  }

  let summary = "";
  if (!roleMatched) {
    summary = "Not eligible: the candidate’s role history is not relevant to this job order. Experience was not scored.";
  } else if (!skillsMatched) {
    summary = `Not eligible: none of the required skills (${missingSkills.join(", ") || "not specified"}) appear in the candidate’s profile or work context. Experience was not scored.`;
  } else if (finalScore >= 90) {
    summary = `Exceptional fit. Matched ${matchedSkills.length}/${reqSkills.length} required skills with an aligned designation and experience band.`;
  } else if (finalScore >= 65) {
    summary = `Strong potential. Matched ${matchedSkills.length}/${reqSkills.length} skills with minor experience or role variance.`;
  } else if (finalScore >= 40) {
    summary = `Partial match. Some overlapping experience (${matchedSkills.join(", ") || "General"}), but missing key required skills.`;
  } else {
    summary = `Low compatibility (${finalScore}%). Missing key skills (${missingSkills.join(", ") || "None"}) and designation differs from requirement.`;
  }

  return {
    candidate,
    matchScore: finalScore,
    matchedSkills,
    missingSkills,
    skillScore,
    expScore,
    roleScore,
    expMatched,
    expStatusText,
    roleMatched,
    roleStatusText,
    summary,
    isSubmitted: mappedOrderOf(candidate) === order.id,
    submittedElsewhere: (() => {
      const mapped = mappedOrderOf(candidate);
      return mapped && mapped !== order.id ? mapped : null;
    })(),
  };
}

function FulfilmentRing({ filled, headcount }: { filled: number; headcount: number }) {
  const pct = Math.min(100, Math.round((filled / (headcount || 1)) * 100));
  const radius = 20;
  const circumference = 2 * Math.PI * radius;
  const offset = circumference - (pct / 100) * circumference;

  return (
    <div className="jo-ring" title={`${filled} of ${headcount} filled`}>
      <svg width="52" height="52" viewBox="0 0 52 52" aria-hidden="true">
        <circle cx="26" cy="26" r={radius} fill="none" stroke="var(--dash-track)" strokeWidth="4.5" />
        <circle
          cx="26"
          cy="26"
          r={radius}
          fill="none"
          stroke="var(--tone)"
          strokeWidth="4.5"
          strokeDasharray={circumference}
          strokeDashoffset={offset}
          strokeLinecap="round"
          transform="rotate(-90 26 26)"
          style={{ transition: "stroke-dashoffset 0.6s cubic-bezier(0.16, 1, 0.3, 1)" }}
        />
      </svg>
      <span className="jo-ring-value">{pct}%</span>
    </div>
  );
}

function ScoreRadialGauge({ score, state }: { score: number; state: "open" | "on" | "off" }) {
  const radius = 22;
  const circumference = 2 * Math.PI * radius;
  const offset = circumference - (score / 100) * circumference;
  const stroke = state === "on" ? "#047857" : state === "off" ? "var(--border-blue-strong)" : "var(--primary)";

  return (
    <div className="mc-gauge">
      <svg width="48" height="48" viewBox="0 0 56 56" aria-hidden="true">
        <circle cx="28" cy="28" r={radius} fill="none" stroke="var(--dash-track)" strokeWidth="4.5" />
        <circle
          cx="28"
          cy="28"
          r={radius}
          fill="none"
          stroke={stroke}
          strokeWidth="4.5"
          strokeDasharray={circumference}
          strokeDashoffset={offset}
          strokeLinecap="round"
          transform="rotate(-90 28 28)"
          style={{ transition: "stroke-dashoffset 0.6s ease" }}
        />
      </svg>
      <span className="mc-gauge-value">{score}%</span>
    </div>
  );
}



interface JobOrdersProps {
  candidates?: CandidateRecord[];
  /** Re-read matches after a profile or recruitment transition changes. */
  refreshKey?: number;
  onActivity?: (message: string, type?: LogEntry["type"]) => void;
  /**
   * Open a matched candidate's own screen.
   *
   * The workspace opens a shared, Job Orders-authorized profile and keeps
   * this order mounted for the return trip. Preview harnesses may omit it;
   * their match cards then draw the name as plain text.
   */
  onOpenCandidate?: (candidate: CandidateRecord) => void;
}

export default function JobOrders({
  candidates: initialCandidates = EMPTY_CANDIDATES,
  refreshKey = 0,
  onActivity,
  onOpenCandidate,
}: JobOrdersProps) {
  const activity = useCallback(
    (message: string, type: LogEntry["type"] = "info") => onActivity?.(message, type),
    [onActivity],
  );

  const [searchQuery, setSearchQuery] = useRouteState("jobs.searchQuery", "");
  const [orders, setOrders] = useState<JobOrderRecord[]>(DEFAULT_JOB_ORDERS);
  const [statusFilter, setStatusFilter] = useRouteState<"ALL" | "OVERDUE" | JobOrderStatus>("jobs.statusFilter", "ALL");
  const [orderClientFilter, setOrderClientFilter] = useRouteState("jobs.orderClientFilter", "ALL");
  const [orderCountryFilter, setOrderCountryFilter] = useRouteState("jobs.orderCountryFilter", "ALL");
  const [ordersLoading, setOrdersLoading] = useState(true);
  const [fetchingCandidates, setFetchingCandidates] = useState(true);

  const filteredOrders = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return orders.filter((ord) => {
      const ordStatus = deriveStatus(ord);
      if (statusFilter === "OVERDUE") {
        if (ordStatus === "CLOSED" || !getDueMeta(ord.dueDate).overdue) return false;
      } else if (statusFilter !== "ALL" && ordStatus !== statusFilter) {
        return false;
      }
      if (orderClientFilter !== "ALL" && ord.client !== orderClientFilter) return false;
      if (orderCountryFilter !== "ALL" && (ord.destinationCountry || "") !== orderCountryFilter) return false;
      if (!q) return true;
      return (
        ord.title.toLowerCase().includes(q) ||
        ord.client.toLowerCase().includes(q) ||
        (ord.destinationCountry || "").toLowerCase().includes(q) ||
        ord.id.toLowerCase().includes(q) ||
        (ord.skills || []).some((s) => s.toLowerCase().includes(q))
      );
    });
  }, [orderClientFilter, orderCountryFilter, orders, searchQuery, statusFilter]);

  const orderFilterClients = useMemo(
    () => Array.from(new Set(orders.map((order) => order.client).filter(Boolean))).sort((a, b) => a.localeCompare(b)),
    [orders],
  );
  const orderFilterCountries = useMemo(
    () => Array.from(new Set(orders.map((order) => order.destinationCountry).filter(Boolean) as string[]))
      .sort((a, b) => a.localeCompare(b)),
    [orders],
  );

  // Read from the list by id, so an edit to the list is an edit to the open order.
  const [orderId, setOrderId] = useRouteParam("order");
  const selectedOrder = useMemo(() => orders.find((order) => order.id === orderId) ?? null, [orderId, orders]);

  const [fetchedCandidates, setFetchedCandidates] = useState<CandidateRecord[]>([]);
  const dbCandidates = fetchingCandidates ? initialCandidates : fetchedCandidates;
  const candidatesLoading = fetchingCandidates && initialCandidates.length === 0;

  const [clientOptions, setClientOptions] = useState<string[]>([]);
  // Client name -> sourcing type, so a submission is recorded against an
  // associate or a company correctly.
  const [clientTypes, setClientTypes] = useState<Record<string, string>>({});
  const [registerCountries, setRegisterCountries] = useState<string[]>([]);
  // Every country the Sourcing Hub's agent destination groups cover (Singapore,
  // Malaysia, Mauritius, the GCC states, Europe), so an order can go to any
  // country an agent can be chosen for, not only the ones in the register.
  const [groupCountries, setGroupCountries] = useState<string[]>([]);
  // The register first, in its own order (the usual destinations stay on top),
  // then the rest of the group countries alphabetically. Case-insensitive
  // de-duplication keeps the register's spelling.
  const countryOptions = useMemo(() => {
    const seen = new Set<string>();
    const out: string[] = [];
    const add = (name: string) => {
      const key = name.trim().toLowerCase();
      if (!key || seen.has(key)) return;
      seen.add(key);
      out.push(name.trim());
    };
    registerCountries.forEach(add);
    [...groupCountries].sort((a, b) => a.localeCompare(b)).forEach(add);
    return out;
  }, [registerCountries, groupCountries]);

  // Modals state
  const [isCreateModalOpen, setIsCreateModalOpen] = useState(false);
  const [isEditModalOpen, setIsEditModalOpen] = useState(false);
  const [editingOrder, setEditingOrder] = useState<JobOrderRecord | null>(null);
  const [activeMenuId, setActiveMenuId] = useState<string | null>(null);

  const [copiedSummary, setCopiedSummary] = useState(false);

  // Candidate matching filter + sort state
  const [matchFilter, setMatchFilter] = useRouteState<"ALL" | "TOP" | "SUBMITTED" | "ROLE">("jobs.matchFilter", "ALL");
  const [submittingId, setSubmittingId] = useState<string | null>(null);
  // Submitting and unsubmitting both ask first.
  const [confirmSubmission, setConfirmSubmission] = useState<{
    mode: "submit" | "unsubmit";
    orderId: string;
    candidateId: string;
  } | null>(null);
  const [matchSort, setMatchSort] = useRouteState<"SCORE" | "EXP" | "NAME">("jobs.matchSort", "SCORE");
  const [showWeakMatches, setShowWeakMatches] = useRouteState("jobs.showWeakMatches", false);

  const [skillFilter, setSkillFilter] = useRouteState<string[]>("jobs.skillFilter", []);
  const [skillMode, setSkillMode] = useRouteState<"ANY" | "ALL">("jobs.skillMode", "ANY");
  const [skillMenuOpen, setSkillMenuOpen] = useState(false);

  // Back and Forward change the open order underneath whatever is open over it.
  useResetOn(orderId, () => {
    setIsEditModalOpen(false);
    setEditingOrder(null);
    setConfirmSubmission(null);
    setSkillMenuOpen(false);
  });

  // Form state
  const [selectedClient, setSelectedClient] = useState("");
  const [destinationCountry, setDestinationCountry] = useState("");
  const [designationRole, setDesignationRole] = useState("");
  const [minExperience, setMinExperience] = useState("");
  const [minAge, setMinAge] = useState("");
  const [maxAge, setMaxAge] = useState("");
  const [industry, setIndustry] = useState("");
  const [requiredSkills, setRequiredSkills] = useState("");
  const [salaryRange, setSalaryRange] = useState("");
  const [internalNotes, setInternalNotes] = useState("");
  const [newHeadcount, setNewHeadcount] = useState("1");
  const [newDueDate, setNewDueDate] = useState("");

  const [editTitle, setEditTitle] = useState("");
  const [editHeadcount, setEditHeadcount] = useState("1");
  const [editDueDate, setEditDueDate] = useState("");
  const [editIndustry, setEditIndustry] = useState("");
  const [editDestinationCountry, setEditDestinationCountry] = useState("");
  const [editDesignation, setEditDesignation] = useState("");
  const [editMinExperience, setEditMinExperience] = useState("");
  const [editMinAge, setEditMinAge] = useState("");
  const [editMaxAge, setEditMaxAge] = useState("");
  const [editSalary, setEditSalary] = useState("");
  const [editSkills, setEditSkills] = useState("");
  const [editRemarks, setEditRemarks] = useState("");

  // The order's card on the website's Current Jobs page.
  const [newWebsite, setNewWebsite] = useState<JobOrderWebsite>(websiteDefaults);
  const [editWebsite, setEditWebsite] = useState<JobOrderWebsite>(websiteDefaults);
  const [posterUploading, setPosterUploading] = useState(false);

  // The poster (agents' WhatsApp picture and the website card), required on a
  // new order. Whom agents contact is not the order's: each agent has their
  // own handling staff member in the Sourcing Hub.
  const [newPoster, setNewPoster] = useState<string | undefined>(undefined);
  const [editPoster, setEditPoster] = useState<string | undefined>(undefined);
  const [newSkipAgents, setNewSkipAgents] = useState(false);

  // Gender, process time and B2B rate.
  const [newTerms, setNewTerms] = useState<TermsDraft>(() => termsDraft());
  const [editTerms, setEditTerms] = useState<TermsDraft>(() => termsDraft());

  useEffect(() => {
    let active = true;
    listJobOrdersAPI()
      .then((res) => {
        if (!active) return;
        const items = (res.items ?? []) as JobOrderRecord[];
        setOrders(items);
        writeCache(CACHE_KEYS.jobOrders, items);
      })
      .catch(() => {
        const cached = readCache<JobOrderRecord>(CACHE_KEYS.jobOrders);
        if (active && cached) setOrders(cached);
      })
      .finally(() => {
        if (active) setOrdersLoading(false);
      });

    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    let active = true;
    listJobOrderCandidatesAPI()
      .then((res) => {
        if (active) setFetchedCandidates(res.items);
      })
      .catch(() => {
        // The parent list is still useful to an administrator during a brief
        // API failure, even though a staff member may only have their queue.
        if (active) setFetchedCandidates(initialCandidates);
      })
      .finally(() => {
        if (active) setFetchingCandidates(false);
      });

    return () => {
      active = false;
    };
  }, [initialCandidates, refreshKey]);

  useEffect(() => {
    let active = true;
    listCountriesAPI()
      .then((res) => {
        if (!active) return;
        setRegisterCountries(
          (res.items ?? []).filter((country) => country.active).map((country) => country.name),
        );
      })
      .catch(() => {
        if (active) setRegisterCountries([]);
      });
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    const namesOf = (records: { name?: string; type?: string }[]) =>
      Array.from(new Set(records.map((r) => r.name).filter(Boolean) as string[]));

    let active = true;
    listSourcingClientsAPI()
      .then((res) => {
        // Agents introduce candidates; they are not the hiring party on a job
        // order. Associations and clients are both valid requisition owners.
        const eligible = (res.items ?? []).filter((record) => record.type !== "agent");
        if (active) {
          setClientOptions(namesOf(eligible));
          setClientTypes(Object.fromEntries(eligible.map((record) => [record.name, record.type])));
          if (res.destination_groups?.length) {
            setGroupCountries(res.destination_groups.flatMap((group) => group.countries ?? []));
          }
        }
      })
      .catch(() => {
        const cached = readCache<{ name?: string; type?: string }>(CACHE_KEYS.sourcingClients);
        const eligible = (cached ?? []).filter((record) => record.type !== "agent");
        if (active) setClientOptions(namesOf(eligible));
      });

    return () => {
      active = false;
    };
  }, [isCreateModalOpen, isEditModalOpen]);

  const saveOrdersToStorage = (updated: JobOrderRecord[]) => {
    setOrders(updated);
    writeCache(CACHE_KEYS.jobOrders, updated);
  };

  useEffect(() => {
    const handleOpenModal = () => setIsCreateModalOpen(true);
    window.addEventListener("open-new-order-modal", handleOpenModal);
    return () => window.removeEventListener("open-new-order-modal", handleOpenModal);
  }, []);

  useEffect(() => {
    if (!activeMenuId) return;
    const closeMenu = () => setActiveMenuId(null);
    window.addEventListener("click", closeMenu);
    return () => window.removeEventListener("click", closeMenu);
  }, [activeMenuId]);

  useEffect(() => {
    if (!skillMenuOpen) return;
    const close = () => setSkillMenuOpen(false);
    const onEsc = (e: KeyboardEvent) => {
      if (e.key === "Escape") setSkillMenuOpen(false);
    };
    window.addEventListener("click", close);
    window.addEventListener("keydown", onEsc);
    return () => {
      window.removeEventListener("click", close);
      window.removeEventListener("keydown", onEsc);
    };
  }, [skillMenuOpen]);

  const openEditModal = (item: JobOrderRecord) => {
    setEditingOrder(item);
    setEditTitle(item.title);
    setEditHeadcount(String(item.headcount));
    setEditDueDate(toDateInputValue(item.dueDate));
    setEditIndustry(item.industry || "");
    setEditDestinationCountry(item.destinationCountry || "");
    setEditDesignation(item.designation || item.title);
    setEditMinExperience(item.minExperience || "");
    setEditMinAge(item.minAge == null ? "" : String(item.minAge));
    setEditMaxAge(item.maxAge == null ? "" : String(item.maxAge));
    setEditSalary(item.salary);
    setEditSkills(item.skills.join(", "));
    setEditRemarks(item.description || "");
    // An order saved before it had a website block was never published; editing
    // it for another reason must not put it on the website unasked.
    setEditWebsite(websiteDefaults(item.website ?? { show: false }));
    setEditTerms(termsDraft(item.terms));
    // Older orders kept the poster in the website block; saving moves it up.
    setEditPoster(item.posterUrl || item.website?.posterUrl || undefined);
    setIsEditModalOpen(true);
  };

  const closeEditModal = () => {
    setIsEditModalOpen(false);
    setEditingOrder(null);
  };
  const editDialogRef = useModalFocus<HTMLDivElement>(isEditModalOpen, closeEditModal);
  const createDialogRef = useModalFocus<HTMLDivElement>(isCreateModalOpen, () => setIsCreateModalOpen(false));
  const confirmDialogRef = useModalFocus<HTMLDivElement>(confirmSubmission !== null, () => setConfirmSubmission(null));

  const handleUpdateOrder = (e: React.FormEvent) => {
    e.preventDefault();
    const target = editingOrder || selectedOrder;
    if (!target) return;

    const parsedSkills = editSkills
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);

    const draft: JobOrderRecord = {
      ...target,
      title: editTitle,
      headcount: Math.max(1, parseInt(editHeadcount, 10) || 1),
      dueDate: editDueDate || defaultDueDate(),
      industry: editIndustry || "General",
      destinationCountry: editDestinationCountry || undefined,
      designation: editDesignation || editTitle,
      minExperience: editMinExperience || "Any",
      minAge: editMinAge ? Math.max(18, parseInt(editMinAge, 10) || 18) : undefined,
      maxAge: editMaxAge ? Math.min(99, parseInt(editMaxAge, 10) || 99) : undefined,
      salary: editSalary || "Not disclosed",
      skills: parsedSkills.length > 0 ? parsedSkills : ["General"],
      description: editRemarks,
      website: cleanWebsite(editWebsite),
      terms: cleanTerms(editTerms),
      posterUrl: editPoster,
    };
    const updated: JobOrderRecord = { ...draft, status: deriveStatus(draft) };

    activity(`Updated job order: ${updated.title} (${updated.client}).`, "success");
    updateJobOrderAPI(updated.id, updated).catch(() => {});
    const newOrders = orders.map((ord) => (ord.id === updated.id ? updated : ord));
    saveOrdersToStorage(newOrders);
    closeEditModal();
  };

  const handleExtendDueDate = (item: JobOrderRecord, days: number) => {
    const parsed = parseDueDate(item.dueDate);
    const today = new Date();
    today.setHours(0, 0, 0, 0);

    const base = parsed && parsed.getTime() > today.getTime() ? parsed : today;
    base.setDate(base.getDate() + days);

    const nextDue = `${base.getFullYear()}-${String(base.getMonth() + 1).padStart(2, "0")}-${String(base.getDate()).padStart(2, "0")}`;
    const updated: JobOrderRecord = { ...item, dueDate: nextDue };

    activity(`Extended deadline on ${item.title} (${item.client}) by ${days} days.`, "info");
    updateJobOrderAPI(updated.id, updated).catch(() => {});
    const newOrders = orders.map((ord) => (ord.id === updated.id ? updated : ord));
    saveOrdersToStorage(newOrders);
  };

  const handleToggleCloseOrder = (item: JobOrderRecord) => {
    const newStatus: JobOrderStatus =
      item.status === "CLOSED" ? deriveStatus({ ...item, status: "OPEN" }) : "CLOSED";
    const updated: JobOrderRecord = { ...item, status: newStatus };
    activity(
      newStatus === "CLOSED"
        ? `Closed job order: ${item.title} (${item.client}).`
        : `Reopened job order: ${item.title} (${item.client}).`,
      newStatus === "CLOSED" ? "warn" : "success",
    );
    updateJobOrderAPI(updated.id, updated).catch(() => {});
    const newOrders = orders.map((ord) => (ord.id === updated.id ? updated : ord));
    saveOrdersToStorage(newOrders);
  };

  const candidateLabel = (candidateId: string) =>
    candidateNameOf(dbCandidates.find((c) => c.id === candidateId));

  /** Record the order's submitted list, and its fill count, after a change. */
  const saveSubmitted = (order: JobOrderRecord, submittedIds: string[]) => {
    const draft: JobOrderRecord = {
      ...order,
      submittedCandidateIds: submittedIds,
      fulfilledCount: submittedIds.length,
    };
    const updatedOrder: JobOrderRecord = { ...draft, status: deriveStatus(draft) };
    updateJobOrderAPI(order.id, updatedOrder).catch(() => {});
    saveOrdersToStorage(orders.map((ord) => (ord.id === order.id ? updatedOrder : ord)));
  };

  const mergeCandidate = (candidateId: string, fresh: CandidateRecord) => {
    setFetchedCandidates((list) => list.map((c) => (c.id === candidateId ? { ...c, ...fresh } : c)));
  };

  /**
   * Submit a candidate to the order's client. The candidate record is stamped
   * with this order's id (`POST /candidates/{id}/submit`), which maps them to
   * the order; the backend refuses a candidate already mapped to another one.
   */
  const handleSubmitToClient = async (orderId: string, candidateId: string) => {
    const currentOrder = orders.find((o) => o.id === orderId);
    if (!currentOrder || submittingId) return;
    const who = candidateLabel(candidateId);
    setSubmittingId(candidateId);
    try {
      const updated = await submitCandidate(candidateId, {
        target_type: clientTypes[currentOrder.client] === "association" ? "associate" : "company",
        target_name: currentOrder.client,
        job_order_id: currentOrder.id,
        notes: `Submitted for ${currentOrder.title} (${currentOrder.id}).`,
      });
      mergeCandidate(candidateId, updated);
      const submitted = currentOrder.submittedCandidateIds || [];
      saveSubmitted(currentOrder, submitted.includes(candidateId) ? submitted : [...submitted, candidateId]);
      activity(`Submitted ${who} to ${currentOrder.client} for ${currentOrder.title}.`, "success");
    } catch (err) {
      activity(
        `Could not submit ${who} to ${currentOrder.client}: ${err instanceof Error ? err.message : "unknown error"}`,
        "error",
      );
    } finally {
      setSubmittingId(null);
    }
  };

  /** Take a submission back: the candidate is released from this order. */
  const handleUnsubmit = async (orderId: string, candidateId: string) => {
    const currentOrder = orders.find((o) => o.id === orderId);
    if (!currentOrder || submittingId) return;
    const who = candidateLabel(candidateId);
    setSubmittingId(candidateId);
    try {
      const updated = await unsubmitCandidate(candidateId, {
        job_order_id: currentOrder.id,
        notes: `Unsubmitted from ${currentOrder.title} (${currentOrder.id}).`,
      });
      mergeCandidate(candidateId, updated);
      saveSubmitted(currentOrder, (currentOrder.submittedCandidateIds || []).filter((id) => id !== candidateId));
      activity(`Unsubmitted ${who} from ${currentOrder.title} (${currentOrder.client}).`, "warn");
    } catch (err) {
      activity(
        `Could not unsubmit ${who}: ${err instanceof Error ? err.message : "unknown error"}`,
        "error",
      );
    } finally {
      setSubmittingId(null);
    }
  };

  const runConfirmedSubmission = () => {
    if (!confirmSubmission) return;
    const { mode, orderId, candidateId } = confirmSubmission;
    setConfirmSubmission(null);
    void (mode === "submit" ? handleSubmitToClient(orderId, candidateId) : handleUnsubmit(orderId, candidateId));
  };

  // What the New job order dialog still needs, named beside its disabled button.
  const createMissing = [
    !selectedClient && "client",
    !designationRole.trim() && "role",
    !destinationCountry && "destination country",
    !newPoster && "job poster",
  ].filter((item): item is string => Boolean(item));

  const handleCreateOrder = (e: React.FormEvent) => {
    e.preventDefault();
    if (!designationRole.trim() || !selectedClient || !destinationCountry || !newPoster) return;

    const uniqueNum = Math.floor(100 + Math.random() * 900);
    const id = `ORD-${uniqueNum}-${Date.now().toString().slice(-4)}`;
    const parsedSkills = requiredSkills
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);

    const newRecord: JobOrderRecord = {
      id,
      title: designationRole,
      client: selectedClient || clientOptions[0] || "Unassigned Client",
      destinationCountry,
      headcount: Math.max(1, parseInt(newHeadcount, 10) || 1),
      fulfilledCount: 0,
      salary: salaryRange || "Not disclosed",
      skills: parsedSkills.length > 0 ? parsedSkills : ["General"],
      description: internalNotes || "",
      dueDate: newDueDate || defaultDueDate(),
      status: "OPEN",
      minExperience: minExperience || "Any",
      minAge: minAge ? Math.max(18, parseInt(minAge, 10) || 18) : undefined,
      maxAge: maxAge ? Math.min(99, parseInt(maxAge, 10) || 99) : undefined,
      industry: industry || "General",
      designation: designationRole,
      shortlistedCandidateIds: [],
      website: cleanWebsite(newWebsite),
      terms: cleanTerms(newTerms),
      posterUrl: newPoster,
      ...(newSkipAgents ? { skipAgents: true } : {}),
    };

    activity(`Created job order: ${newRecord.title} (${newRecord.client}) — ${newRecord.headcount} seat${newRecord.headcount === 1 ? "" : "s"}.`, "success");
    createJobOrderAPI(newRecord).catch(() => {});
    saveOrdersToStorage([newRecord, ...orders]);
    setIsCreateModalOpen(false);

    setSelectedClient("");
    setDestinationCountry("");
    setDesignationRole("");
    setMinExperience("");
    setMinAge("");
    setMaxAge("");
    setIndustry("");
    setRequiredSkills("");
    setSalaryRange("");
    setInternalNotes("");
    setNewHeadcount("1");
    setNewDueDate("");
    setNewWebsite(websiteDefaults());
    setNewTerms(termsDraft());
    setNewPoster(undefined);
    setNewSkipAgents(false);
  };

  const handleDeleteOrder = (id: string) => {
    const target = orders.find((o) => o.id === id);
    const label = target ? `"${target.title}" (${id})` : id;
    if (typeof window !== "undefined" && !window.confirm(`Delete job order ${label}? This cannot be undone.`)) {
      setActiveMenuId(null);
      return;
    }

    activity(`Deleted job order: ${target ? `${target.title} (${target.client})` : id}.`, "warn");
    deleteJobOrderAPI(id).catch(() => {});
    const updated = orders.filter((o) => o.id !== id);
    saveOrdersToStorage(updated);
    if (orderId === id) setOrderId("");
    setActiveMenuId(null);
  };


  const matchSummaryByOrder = useMemo(() => {
    const summary = new Map<string, { strong: number; best: number }>();
    if (dbCandidates.length === 0) return summary;

    for (const order of orders) {
      let strong = 0;
      let best = 0;

      for (const cand of dbCandidates) {
        const result = calculateCandidateMatch(order, cand);
        if (result.matchScore >= 65) strong += 1;
        if (result.matchScore > best) best = result.matchScore;
      }
      summary.set(order.id, { strong, best });
    }
    return summary;
  }, [orders, dbCandidates]);

  const activeSkillFilter = useMemo(() => {
    const required = new Set(selectedOrder?.skills || []);
    return skillFilter.filter((s) => required.has(s));
  }, [skillFilter, selectedOrder]);

  const skillTriggerLabel = useMemo(() => {
    if (activeSkillFilter.length === 0) return "All skills";
    if (activeSkillFilter.length === 1) return activeSkillFilter[0];
    return `${activeSkillFilter.length} skills · ${skillMode === "ALL" ? "all" : "any"}`;
  }, [activeSkillFilter, skillMode]);

  const toggleSkillFilter = (skill: string) => {
    setSkillFilter((prev) =>
      prev.includes(skill) ? prev.filter((s) => s !== skill) : [...prev, skill]
    );
  };

  const skillCoverage = useMemo(() => {
    const counts = new Map<string, number>();
    if (!selectedOrder) return counts;

    for (const skill of selectedOrder.skills || []) counts.set(skill, 0);

    for (const cand of dbCandidates) {
      const res = calculateCandidateMatch(selectedOrder, cand);
      for (const skill of res.matchedSkills) {
        counts.set(skill, (counts.get(skill) || 0) + 1);
      }
    }
    return counts;
  }, [selectedOrder, dbCandidates]);

  const matchedCandidateResults = useMemo(() => {
    if (!selectedOrder) return [];
    if (dbCandidates.length === 0) return [];

    let results = dbCandidates.map((cand) => calculateCandidateMatch(selectedOrder, cand));

    if (matchFilter === "TOP") {
      results = results.filter((r) => r.matchScore >= 65);
    } else if (matchFilter === "SUBMITTED") {
      results = results.filter((r) => r.isSubmitted);
    } else if (matchFilter === "ROLE") {
      results = results.filter((r) => r.roleMatched);
    }

    if (activeSkillFilter.length > 0) {
      results = results.filter((r) => {
        const held = new Set(r.matchedSkills.map((s) => s.toLowerCase()));
        return skillMode === "ALL"
          ? activeSkillFilter.every((s) => held.has(s.toLowerCase()))
          : activeSkillFilter.some((s) => held.has(s.toLowerCase()));
      });
    }

    if (matchSort === "SCORE") {
      results.sort((a, b) => b.matchScore - a.matchScore);
    } else if (matchSort === "EXP") {
      results.sort(
        (a, b) => (b.candidate.profile?.total_experience_years || 0) - (a.candidate.profile?.total_experience_years || 0)
      );
    } else if (matchSort === "NAME") {
      results.sort((a, b) => {
        const nameA = a.candidate.profile?.full_name || "";
        const nameB = b.candidate.profile?.full_name || "";
        return nameA.localeCompare(nameB);
      });
    }

    return results;
  }, [selectedOrder, dbCandidates, matchFilter, matchSort, activeSkillFilter, skillMode]);

  const handleCopyShortlistSummary = () => {
    if (!selectedOrder) return;

    const shortlisted = dbCandidates
      .map((cand) => calculateCandidateMatch(selectedOrder, cand))
      .filter((r) => r.isSubmitted);
    let summaryText = `📋 EXECUTIVE SHORTLIST SUMMARY: ${selectedOrder.title} (${selectedOrder.client})\n`;
    summaryText += `Requisition ID: ${selectedOrder.id} | Headcount: ${selectedOrder.headcount} | Budget: ₹${formatSalary(selectedOrder.salary)}\n`;
    summaryText += `Required Skills: ${selectedOrder.skills.join(", ")}\n`;
    summaryText += `--------------------------------------------------\n`;

    if (shortlisted.length === 0) {
      summaryText += `No candidates submitted for this requisition yet.\n`;
    } else {
      shortlisted.forEach((res, i) => {
        const name = res.candidate.profile?.full_name || "Candidate";
        const email = res.candidate.profile?.email || "N/A";
        const phone = res.candidate.profile?.phone || "N/A";
        const exp = res.candidate.profile?.total_experience_years || 0;
        summaryText += `${i + 1}. ${name} (${res.matchScore}% Match)\n`;
        summaryText += `   • Designation: ${res.candidate.profile?.current_designation || "N/A"}\n`;
        summaryText += `   • Experience: ${exp} yrs | Email: ${email} | Phone: ${phone}\n`;
        summaryText += `   • Matched Skills: ${res.matchedSkills.join(", ")}\n\n`;
      });
    }

    navigator.clipboard.writeText(summaryText);
    setCopiedSummary(true);
    activity(`Copied executive shortlist summary for ${selectedOrder.title} to clipboard.`, "success");
    setTimeout(() => setCopiedSummary(false), 2500);
  };

  const bumpEditDueDate = (days: number) => {
    const today = new Date();
    today.setHours(0, 0, 0, 0);
    const current = parseDueDate(editDueDate);
    const base = current && current.getTime() > today.getTime() ? current : today;
    base.setDate(base.getDate() + days);
    setEditDueDate(
      `${base.getFullYear()}-${String(base.getMonth() + 1).padStart(2, "0")}-${String(base.getDate()).padStart(2, "0")}`
    );
  };

  function renderEditModal() {
    if (!isEditModalOpen) return null;

    const editingDueMeta = getDueMeta(editDueDate);
    const editExperienceOptions = editMinExperience && !EXPERIENCE_OPTIONS.some((option) => option.value === editMinExperience)
      ? [{ value: editMinExperience, label: editMinExperience }, ...EXPERIENCE_OPTIONS]
      : EXPERIENCE_OPTIONS;
    const editIndustryOptions = editIndustry && !INDUSTRY_OPTIONS.some((option) => option.value === editIndustry)
      ? [{ value: editIndustry, label: editIndustry }, ...INDUSTRY_OPTIONS]
      : INDUSTRY_OPTIONS;
    const editCountryOptions = Array.from(new Set([
      ...(editDestinationCountry ? [editDestinationCountry] : []),
      ...countryOptions,
    ])).map((value) => ({ value, label: value }));

    return (
      <div className="cm-overlay active" onClick={closeEditModal}>
        <div
          ref={editDialogRef}
          className="cm-dialog sh-modal"
          onClick={(e) => e.stopPropagation()}
          role="dialog"
          aria-modal="true"
          aria-labelledby="edit-job-order-title"
          tabIndex={-1}
        >
          <div className="sh-modal-head">
            <div>
              <h2 id="edit-job-order-title" className="sh-modal-title">Edit job order</h2>
              {editingOrder && (
                <p className="sh-modal-sub">
                  {editingOrder.client} · {editingOrder.id}
                </p>
              )}
            </div>
            <button className="sh-modal-close" onClick={closeEditModal} aria-label="Close">
              <X size={18} />
            </button>
          </div>

          <form onSubmit={handleUpdateOrder}>
            <div className="modal-body sh-modal-body">
              <div>
                <label className="modal-label">Job Title</label>
                <input
                  type="text"
                  aria-label="Job title"
                  className="modal-input"
                  value={editTitle}
                  onChange={(e) => setEditTitle(e.target.value)}
                  required
                />
              </div>

              <div className="modal-row-2">
                <div>
                  <label className="modal-label">Headcount</label>
                  <input
                    type="number"
                    aria-label="Headcount"
                    min="1"
                    className="modal-input"
                    value={editHeadcount}
                    onChange={(e) => setEditHeadcount(e.target.value)}
                    required
                  />
                </div>
                <div>
                  <span className="modal-label">Due Date</span>
                  <DatePicker
                    value={editDueDate}
                    onChange={setEditDueDate}
                    ariaLabel="Due date"
                    placeholder="No due date"
                  />

                  <div style={{ display: "flex", alignItems: "center", gap: "5px", flexWrap: "wrap", marginTop: "6px" }}>
                    <span style={{ fontSize: "0.72rem", fontWeight: 700, color: "var(--text-light)" }}>EXTEND:</span>
                    {[7, 15, 30].map((d) => (
                      <button
                        key={d}
                        type="button"
                        onClick={() => bumpEditDueDate(d)}
                        style={{
                          background: "var(--tint-1)",
                          border: "1px solid var(--border-blue)",
                          color: "var(--text-muted)",
                          fontSize: "0.72rem",
                          fontWeight: 600,
                          padding: "2px 9px",
                          borderRadius: "6px",
                          cursor: "pointer",
                        }}
                      >
                        +{d}d
                      </button>
                    ))}
                    <span style={{ fontSize: "0.72rem", fontWeight: 600, color: editingDueMeta.color }}>
                      {editingDueMeta.label}
                    </span>
                  </div>
                </div>
              </div>

              <div className="modal-row-2">
                <div>
                  <label className="modal-label">Required Industry</label>
                  <Select
                    value={editIndustry}
                    options={editIndustryOptions}
                    onChange={setEditIndustry}
                    placeholder="Select industry"
                    ariaLabel="Required industry"
                  />
                </div>
                <div>
                  <label className="modal-label">Destination Country</label>
                  <Select
                    value={editDestinationCountry}
                    options={editCountryOptions}
                    onChange={setEditDestinationCountry}
                    placeholder="Select a country"
                    ariaLabel="Destination country"
                  />
                </div>
              </div>

              <div>
                <label className="modal-label">Required Designation</label>
                <input
                  type="text"
                  aria-label="Required designation"
                  className="modal-input"
                  value={editDesignation}
                  onChange={(e) => setEditDesignation(e.target.value)}
                />
              </div>

              <div className="modal-row-2">
                <div>
                  <label className="modal-label">Min. Experience (Years)</label>
                  <Select
                    value={editMinExperience}
                    options={editExperienceOptions}
                    onChange={setEditMinExperience}
                    placeholder="Select experience"
                    ariaLabel="Minimum experience"
                  />
                </div>
                <div>
                  <label className="modal-label">Expected Salary</label>
                  <input
                    type="text"
                    aria-label="Expected salary"
                    className="modal-input"
                    value={editSalary}
                    onChange={(e) => setEditSalary(e.target.value)}
                  />
                </div>
              </div>

              <div>
                <span className="modal-label">Age limit (Years)</span>
                <div className="jo-age-range">
                  <label>
                    <span>From</span>
                    <input
                      type="number"
                      min="18"
                      max={editMaxAge || "99"}
                      className="modal-input"
                      placeholder="18"
                      value={editMinAge}
                      onChange={(e) => setEditMinAge(e.target.value)}
                    />
                  </label>
                  <span className="jo-age-separator">to</span>
                  <label>
                    <span>To</span>
                    <input
                      type="number"
                      min={editMinAge || "18"}
                      max="99"
                      className="modal-input"
                      placeholder="60"
                      value={editMaxAge}
                      onChange={(e) => setEditMaxAge(e.target.value)}
                    />
                  </label>
                </div>
              </div>

              <div>
                <label className="modal-label">Required Skills</label>
                <input
                  type="text"
                  aria-label="Required skills"
                  className="modal-input"
                  value={editSkills}
                  onChange={(e) => setEditSkills(e.target.value)}
                  placeholder="Comma separated — e.g. React, Node, TypeScript"
                />
              </div>

              <JobPosterField
                value={editPoster}
                onChange={setEditPoster}
                // An order that has a poster keeps one: it can be replaced, not removed.
                required={Boolean(editingOrder?.posterUrl || editingOrder?.website?.posterUrl)}
                onUploadingChange={setPosterUploading}
              />

              <JobOrderTermsFields value={editTerms} onChange={setEditTerms} idPrefix="jo-edit-terms" />

              <WebsiteListingFields value={editWebsite} onChange={setEditWebsite} industry={editIndustry} />

              <div>
                <label className="modal-label">Remarks</label>
                <textarea
                  aria-label="Remarks"
                  className="modal-textarea"
                  placeholder="Sent to agents with the job order message. Not shown on the website."
                  value={editRemarks}
                  onChange={(e) => setEditRemarks(e.target.value)}
                />
              </div>
            </div>

            <div className="modal-footer">
              <button type="button" className="modal-cancel-btn" onClick={closeEditModal}>
                Cancel
              </button>
              <button type="submit" className="modal-submit-btn" disabled={posterUploading}>
                Save changes
              </button>
            </div>
          </form>
        </div>
      </div>
    );
  }

  // -------------------------------------------------------------
  // RENDER DETAILED VIEW IF AN ORDER IS SELECTED
  // -------------------------------------------------------------
  if (selectedOrder) {
    const fulfilled = (selectedOrder.submittedCandidateIds || []).length;
    const totalHead = selectedOrder.headcount || 1;
    const progressPct = Math.min(100, Math.round((fulfilled / totalHead) * 100));
    const order = selectedOrder;

    const renderMatchCard = (res: MatchResult) => {
      const profile = res.candidate.profile || {};
      const name = profile.full_name || res.candidate.source_email?.from_name || "Extracted candidate";
      const designation = profile.current_designation || "Candidate";
      const company =
        profile.current_company && profile.current_company !== designation ? profile.current_company : "";
      const expLabel = profile.total_experience_years
        ? `${profile.total_experience_years} yrs experience`
        : "Fresher";
      const email = profile.email || res.candidate.source_email?.from_addr;

      const band =
        res.matchScore >= 90
          ? { key: "perfect", label: "Perfect match" }
          : res.matchScore >= 65
            ? { key: "strong", label: "Strong match" }
            : res.matchScore >= 35
              ? { key: "partial", label: "Partial match" }
              : { key: "low", label: "Low compatibility" };

      const required = order.skills.length;
      const skillRisk =
        res.matchedSkills.length === 0 ? "bad" : res.matchedSkills.length >= required ? "good" : "warn";
      const roleRisk = res.roleMatched ? "good" : "bad";
      const expRisk = res.expMatched ? "good" : "warn";

      return (
        <article
          key={res.candidate.id}
          className={`mc-card ${res.isSubmitted ? "is-shortlisted" : ""}`}
        >
          <div className="mc-main">
            <ScoreRadialGauge
              score={res.matchScore}
              state={res.isSubmitted ? "on" : "open"}
            />

            <div className="mc-identity">
              <div className="mc-name-row">
                {/* The name is the way through to the person. Everything on
                    this card is a summary of one candidate, and reading the
                    rest of them used to mean leaving for the directory and
                    searching for a name that was already on screen. */}
                {onOpenCandidate ? (
                  <button
                    type="button"
                    className="mc-name mc-name-link"
                    title={`Open ${name}'s profile`}
                    onClick={() => onOpenCandidate(res.candidate)}
                  >
                    {name}
                  </button>
                ) : (
                  <h4 className="mc-name" title={name}>
                    {name}
                  </h4>
                )}
                <span className={`mc-badge band-${band.key}`}>{band.label}</span>
                {res.isSubmitted && (
                  <span className="mc-badge mc-badge-submitted" title={`Submitted to ${order.client} for this order`}>
                    <Send size={12} />
                    Submitted to {order.client}
                  </span>
                )}
                {res.submittedElsewhere && (
                  <span className="mc-badge mc-badge-elsewhere" title="Mapped to another job order">
                    <Send size={12} />
                    Submitted to {res.submittedElsewhere}
                  </span>
                )}
              </div>

              <p className="mc-role" title={`${designation}${company ? ` · ${company}` : ""}`}>
                {designation}
                {company ? ` · ${company}` : ""} · <strong>{expLabel}</strong>
              </p>

              <div className="mc-contacts">
                {email && (
                  <a href={`mailto:${email}`} title={email}>
                    <Mail size={12} />
                    {email}
                  </a>
                )}
                {profile.phone && (
                  <CallLink phone={profile.phone} name={name}>
                    <Phone size={12} />
                    {profile.phone}
                  </CallLink>
                )}
                {profile.location && (
                  <span title={profile.location}>
                    <MapPin size={12} />
                    {profile.location}
                  </span>
                )}
                <span title="Current candidate owner">
                  <UserCheck size={12} />
                  Allocated to {res.candidate.assigned_staff_name || "no staff member"}
                </span>
              </div>
            </div>

            <div className="mc-actions" style={{ flexWrap: "wrap", gap: "6px" }}>
              {/* Spelled out beside the name, because a heading that happens to
                  be clickable is a route most people never find. */}
              {onOpenCandidate && (
                <button
                  className="mc-btn"
                  onClick={() => onOpenCandidate(res.candidate)}
                  title={`Open ${name}'s profile`}
                >
                  <UserCheck size={15} />
                  <span>Profile</span>
                </button>
              )}
              {res.isSubmitted ? (
                <button
                  className="mc-btn mc-btn-reject"
                  onClick={() => setConfirmSubmission({ mode: "unsubmit", orderId: order.id, candidateId: res.candidate.id })}
                  disabled={submittingId !== null}
                  title={`Take the submission back from ${order.client}`}
                >
                  {submittingId === res.candidate.id ? <Loader2 size={15} className="icon-spin" /> : <RotateCcw size={15} />}
                  <span>{submittingId === res.candidate.id ? "Working\u2026" : "Unsubmit"}</span>
                </button>
              ) : (
                <button
                  className="mc-btn mc-btn-primary"
                  onClick={() => setConfirmSubmission({ mode: "submit", orderId: order.id, candidateId: res.candidate.id })}
                  disabled={submittingId !== null || res.submittedElsewhere !== null}
                  title={
                    res.submittedElsewhere
                      ? `Already submitted to job order ${res.submittedElsewhere}. Unsubmit there first.`
                      : `Submit to ${order.client} for ${order.id}`
                  }
                >
                  {submittingId === res.candidate.id ? <Loader2 size={15} className="icon-spin" /> : <Send size={15} />}
                  <span>{submittingId === res.candidate.id ? "Submitting\u2026" : "Submit"}</span>
                </button>
              )}
            </div>
          </div>

          <div className="mc-breakdown">
            <div className={`mc-stat is-${skillRisk}`}>
              <div className="mc-stat-top">
                <span className="mc-stat-label">Skills</span>
                <span className="mc-stat-value">
                  {res.matchedSkills.length}/{required}
                </span>
              </div>
              <span className="mc-track">
                <span className="mc-track-fill" style={{ width: `${(res.skillScore / 50) * 100}%` }} />
              </span>
            </div>

            <div className={`mc-stat is-${roleRisk}`}>
              <div className="mc-stat-top">
                <span className="mc-stat-label">Role</span>
                <span className="mc-stat-value" title={res.roleStatusText}>
                  {res.roleMatched ? "Aligned" : "Mismatch"}
                </span>
              </div>
              <span className="mc-track">
                <span className="mc-track-fill" style={{ width: `${(res.roleScore / 25) * 100}%` }} />
              </span>
            </div>

            <div className={`mc-stat is-${expRisk}`}>
              <div className="mc-stat-top">
                <span className="mc-stat-label">Experience</span>
                <span className="mc-stat-value" title={res.expStatusText}>
                  {res.expMatched ? "Meets" : "Short"}
                </span>
              </div>
              <span className="mc-track">
                <span className="mc-track-fill" style={{ width: `${(res.expScore / 25) * 100}%` }} />
              </span>
            </div>
          </div>

          {/* AI Fit Diagnostic Text */}
          <div style={{ padding: "6px 12px", background: "var(--tint-1, #f8fafc)", borderRadius: "6px", fontSize: "0.76rem", color: "var(--text-muted)", margin: "8px 0 4px 0", display: "flex", alignItems: "center", gap: "6px" }}>
            <Info size={13} style={{ color: "var(--primary)", flexShrink: 0 }} />
            <span>{res.summary}</span>
          </div>

          <div className="mc-matrix">
            {res.matchedSkills.length > 0 && (
              <>
                <span className="mc-matrix-label">Has</span>
                {res.matchedSkills.map((sk) => (
                  <span
                    className={`mc-chip mc-chip-hit ${activeSkillFilter.includes(sk) ? "is-filtered" : ""}`}
                    key={`matched-${sk}`}
                  >
                    <Check size={12} />
                    {sk}
                  </span>
                ))}
              </>
            )}

            {res.missingSkills.length > 0 && (
              <>
                <span className="mc-matrix-label is-gap">Missing</span>
                {res.missingSkills.map((sk) => (
                  <span className="mc-chip mc-chip-miss" key={`missing-${sk}`}>
                    <X size={12} />
                    {sk}
                  </span>
                ))}
              </>
            )}
          </div>
        </article>
      );
    };

    const renderMatchList = () => {
      const weak = matchedCandidateResults.filter((r) => r.matchScore < 35);
      if (matchFilter !== "ALL" || weak.length === 0) {
        return matchedCandidateResults.map(renderMatchCard);
      }

      const worthReading = matchedCandidateResults.filter((r) => r.matchScore >= 35);
      return (
        <>
          {worthReading.map(renderMatchCard)}
          <button
            className="mc-more"
            onClick={() => setShowWeakMatches((prev) => !prev)}
            aria-expanded={showWeakMatches}
          >
            <ChevronDown size={16} className={showWeakMatches ? "is-open" : ""} />
            <span>
              {showWeakMatches ? "Hide" : "Show"} {formatInt(weak.length)} low-compatibility profile
              {weak.length === 1 ? "" : "s"} (under 35%)
            </span>
          </button>
          {showWeakMatches && weak.map(renderMatchCard)}
        </>
      );
    };

    const detailStatus = deriveStatus(selectedOrder);
    const dueMeta = getDueMeta(selectedOrder.dueDate);
    const strongMatches = matchedCandidateResults.filter((r) => r.matchScore >= 65).length;
    const submittedCount = dbCandidates.filter((c) => mappedOrderOf(c) === selectedOrder.id).length;

    return (
      <div className="jod-root">
        {confirmSubmission && (() => {
          const who = candidateLabel(confirmSubmission.candidateId);
          const submitting = confirmSubmission.mode === "submit";
          return (
            <div className="cm-overlay active" onClick={() => setConfirmSubmission(null)}>
              <div
                ref={confirmDialogRef}
                className="cm-dialog sh-modal jo-confirm-dialog"
                onClick={(e) => e.stopPropagation()}
                role="alertdialog"
                aria-modal="true"
                aria-labelledby="jo-confirm-title"
                aria-describedby="jo-confirm-body"
                tabIndex={-1}
              >
                <div className="sh-modal-head">
                  <div>
                    <h2 id="jo-confirm-title" className="sh-modal-title">
                      {submitting ? "Submit candidate?" : "Unsubmit candidate?"}
                    </h2>
                    <p className="sh-modal-sub">{selectedOrder.title} · {selectedOrder.id}</p>
                  </div>
                  <button className="sh-modal-close" onClick={() => setConfirmSubmission(null)} aria-label="Close">
                    <X size={18} />
                  </button>
                </div>
                <p id="jo-confirm-body" className="jo-confirm-body">
                  {submitting
                    ? <>Submit <strong>{who}</strong> to <strong>{selectedOrder.client}</strong>? They will be mapped to this job order and cannot be submitted to another one until they are unsubmitted.</>
                    : <>Take back <strong>{who}</strong>&apos;s submission to <strong>{selectedOrder.client}</strong>? They will be released from this job order and can be submitted elsewhere.</>}
                </p>
                <div className="modal-footer">
                  <button type="button" className="modal-cancel-btn" onClick={() => setConfirmSubmission(null)}>
                    Cancel
                  </button>
                  <button type="button" className="modal-submit-btn" onClick={runConfirmedSubmission}>
                    {submitting ? "Yes, submit" : "Yes, unsubmit"}
                  </button>
                </div>
              </div>
            </div>
          );
        })()}
        <div>
          <button className="jod-back" onClick={() => setOrderId("")} title="Back to the job orders list">
            <ArrowLeft size={17} />
            <span>All job orders</span>
          </button>
        </div>

        {dueMeta.overdue && selectedOrder.status !== "CLOSED" && (
          <div className="jod-alert">
            <div className="jod-alert-text">
              <AlertTriangle size={20} />
              <div>
                <p className="jod-alert-title">
                  {dueMeta.days === 0 ? "This order is due today" : `Deadline passed — ${dueMeta.label.toLowerCase()}`}
                </p>
                <p className="jod-alert-note">
                  Target close date was {formatDueDate(selectedOrder.dueDate)}. Extend the deadline or close the order.
                </p>
              </div>
            </div>

            <div className="jod-alert-actions">
              <span className="jod-alert-label">Extend by</span>
              {[7, 15, 30].map((d) => (
                <button key={d} className="jod-alert-btn" onClick={() => handleExtendDueDate(selectedOrder, d)}>
                  +{d} days
                </button>
              ))}
              <button className="jod-alert-btn is-solid" onClick={() => openEditModal(selectedOrder)}>
                <Calendar size={13} />
                Pick date
              </button>
            </div>
          </div>
        )}

        <section className={`jod-card tone-${dueMeta.overdue && detailStatus !== "CLOSED" ? "red" : STATUS_TONE[detailStatus]}`}>
          <div className="jod-top">
            <div className="jod-identity">
              <div className="jod-badges">
                <span className="jod-ref">{selectedOrder.id}</span>
                <span className="jod-badge is-status">{detailStatus}</span>
                <span
                  className="jod-badge"
                  style={{ background: dueMeta.bg, color: dueMeta.color, borderColor: dueMeta.border }}
                >
                  <Clock size={12} />
                  {dueMeta.label}
                </span>
              </div>

              <div className="jod-heading">
                <h2 className="jod-title">{selectedOrder.title}</h2>
                <span className="jod-client">
                  <Building2 size={15} />
                  {selectedOrder.client}
                </span>
              </div>

              <div className="jod-actions" style={{ flexWrap: "wrap", gap: "8px" }}>
                {/* Executive Share Shortlist Summary Button */}
                <button className="jod-btn" onClick={handleCopyShortlistSummary} title="Copy Executive Shortlist Summary">
                  {copiedSummary ? <Check size={14} style={{ color: "#16a34a" }} /> : <Share2 size={14} />}
                  <span>{copiedSummary ? "Shortlist Copied!" : "Share Shortlist"}</span>
                </button>

                <button className="jod-btn" onClick={() => openEditModal(selectedOrder)}>
                  <Pencil size={14} />
                  <span>Edit order</span>
                </button>
                <button className="jod-btn" onClick={() => handleToggleCloseOrder(selectedOrder)}>
                  <CheckCircle size={14} />
                  <span>{selectedOrder.status === "CLOSED" ? "Reopen order" : "Close order"}</span>
                </button>
                <button className="jod-btn is-danger" onClick={() => handleDeleteOrder(selectedOrder.id)}>
                  <Trash2 size={14} />
                  <span>Delete</span>
                </button>
              </div>
            </div>

            <div className="jod-progress">
              <div className="jod-progress-top">
                <span className="jod-progress-label">Fulfilment</span>
                <span className="jod-progress-value">
                  {fulfilled} / {totalHead}
                </span>
              </div>
              <div className="jod-progress-track">
                <span className="jod-progress-fill" style={{ width: `${progressPct}%` }} />
              </div>
              <span className="jod-progress-note">
                {progressPct >= 100
                  ? "All positions covered by the shortlist"
                  : `${totalHead - fulfilled} position${totalHead - fulfilled === 1 ? "" : "s"} still to fill`}
              </span>
            </div>
          </div>

          <dl className="jod-specs">
            <div className="jod-spec jod-spec-wide">
              <dt>Required skills</dt>
              <dd>
                {(selectedOrder.skills || []).length === 0 ? (
                  <span className="jod-spec-empty">None specified</span>
                ) : (
                  <span className="jod-spec-chips">
                    {selectedOrder.skills.map((sk) => (
                      <span className="jod-spec-chip" key={`req-${sk}`}>
                        {sk}
                      </span>
                    ))}
                  </span>
                )}
              </dd>
            </div>

            <div className="jod-spec">
              <dt>Industry</dt>
              <dd>{selectedOrder.industry || "General"}</dd>
            </div>

            <div className="jod-spec">
              <dt>Destination</dt>
              <dd>{selectedOrder.destinationCountry || "Not specified"}</dd>
            </div>

            <div className="jod-spec">
              <dt>Designation</dt>
              <dd>{selectedOrder.designation || selectedOrder.title}</dd>
            </div>

            <div className="jod-spec">
              <dt>Min. experience</dt>
              <dd>{selectedOrder.minExperience || "Any"}</dd>
            </div>

            <div className="jod-spec">
              <dt>Age limit</dt>
              <dd>
                {selectedOrder.minAge || selectedOrder.maxAge
                  ? `${selectedOrder.minAge ?? "Any"}–${selectedOrder.maxAge ?? "Any"} years`
                  : "Any"}
              </dd>
            </div>

            <div className="jod-spec">
              <dt>Expected salary</dt>
              <dd>₹ {formatSalary(selectedOrder.salary)}</dd>
            </div>

            <div className="jod-spec">
              <dt>Due date</dt>
              <dd style={{ color: dueMeta.color }}>
                <Calendar size={13} />
                {formatDueDate(selectedOrder.dueDate)}
              </dd>
            </div>

            <JobOrderTermsSpecs terms={selectedOrder.terms} />

            <div className="jod-spec jod-spec-wide">
              <dt>Remarks</dt>
              <dd>
                {selectedOrder.description || <span className="jod-spec-empty">No remarks added</span>}
              </dd>
            </div>
          </dl>
        </section>

        {/* Candidate matching: an explainable, server-ranked shortlist. The
            keyword matches below are unchanged and remain the quick view. */}
        <CandidateMatchPanel
          order={selectedOrder}
          onActivity={activity}
          onOpenCandidate={
            onOpenCandidate
              ? (candidateId) => {
                  const record = dbCandidates.find((cand) => cand.id === candidateId);
                  if (record) onOpenCandidate(record);
                  else activity("That candidate is not in the loaded pool yet — refresh and try again.", "warn");
                }
              : undefined
          }
        />

        <div className="jod-matches">
          <div className="jod-section-head">
            <h2 className="jod-section-title">
              <Users size={19} />
              Candidate matches
            </h2>
            <span className="jod-section-count">
              {formatInt(matchedCandidateResults.length)} of {formatInt(dbCandidates.length)} profiles shown
            </span>
          </div>

          <div className="stat-tiles">
            <StatTile
              tone={scoreTone(matchedCandidateResults[0]?.matchScore ?? 0)}
              icon={Target}
              label="Top match"
              value={`${matchedCandidateResults[0]?.matchScore ?? 0}%`}
              note={matchedCandidateResults[0]?.candidate.profile?.full_name || "No candidates evaluated"}
            />
            <StatTile
              tone="blue"
              icon={UserCheck}
              label="Strong fits (65%+)"
              value={formatInt(strongMatches)}
              note={`out of ${formatInt(dbCandidates.length)} profile${dbCandidates.length === 1 ? "" : "s"} evaluated`}
            />
            <StatTile
              tone="green"
              icon={Send}
              label="Submitted"
              value={formatInt(submittedCount)}
              note={`${formatInt(totalHead)} seat${totalHead === 1 ? "" : "s"} on this order`}
            />
            <StatTile
              tone={submittedCount >= totalHead ? "green" : "slate"}
              icon={CheckCircle}
              label="Seats open"
              value={formatInt(Math.max(0, totalHead - submittedCount))}
              note="Still to be filled with submissions"
            />
          </div>

          <div className="jo-toolbar jod-toolbar">
            <div className="jo-filters">
              <span className="jo-filters-label">
                <SlidersHorizontal size={14} /> FILTER
              </span>
              {([
                { id: "ALL", label: "All matches", count: matchedCandidateResults.length },
                { id: "TOP", label: "Strong fits", count: dbCandidates.length > 0 ? strongMatches : 0 },
                { id: "SUBMITTED", label: "Submitted", count: submittedCount },
                { id: "ROLE", label: "Role aligned", count: null },
              ] as const).map((tab) => (
                <button
                  key={tab.id}
                  className={`job-order-status-chip ${matchFilter === tab.id ? "active" : ""}`}
                  onClick={() => setMatchFilter(tab.id)}
                  aria-pressed={matchFilter === tab.id}
                >
                  {tab.label}
                  {tab.count !== null && <span className="jo-chip-count">{tab.count}</span>}
                </button>
              ))}
            </div>

            <div className="jod-sort">
              <span className="jo-filters-label">
                <ArrowUpDown size={14} /> SORT
              </span>
              <Select
                size="sm"
                value={matchSort}
                options={[
                  { value: "SCORE", label: "Match score (high to low)" },
                  { value: "EXP", label: "Experience (high to low)" },
                  { value: "NAME", label: "Candidate name (A–Z)" },
                ]}
                onChange={(value) => setMatchSort(value as typeof matchSort)}
                ariaLabel="Sort candidate matches"
              />
            </div>

            {(selectedOrder.skills || []).length > 0 && (
              <div className="jod-skillsel">
                <span className="jo-filters-label">
                  <Sparkles size={14} /> SKILLS
                </span>

                <div className="jod-dd">
                  <div onClick={(e) => e.stopPropagation()}>
                    <button
                      className={`jod-dd-trigger ${skillMenuOpen ? "is-open" : ""} ${activeSkillFilter.length > 0 ? "is-set" : ""}`}
                      onClick={() => setSkillMenuOpen((prev) => !prev)}
                      aria-expanded={skillMenuOpen}
                      aria-haspopup="true"
                    >
                      <span>{skillTriggerLabel}</span>
                      {activeSkillFilter.length > 0 && (
                        <span className="jo-chip-count">{matchedCandidateResults.length}</span>
                      )}
                      <ChevronDown size={14} className={skillMenuOpen ? "is-open" : ""} />
                    </button>

                    {skillMenuOpen && (
                      <div className="jod-dd-panel" role="dialog" aria-label="Filter by skill">
                        <div className="jod-dd-list">
                          {(selectedOrder.skills || []).map((skill) => {
                            const count = skillCoverage.get(skill) ?? 0;
                            const on = activeSkillFilter.includes(skill);
                            return (
                              <label
                                key={skill}
                                className={`jod-dd-opt ${count === 0 ? "is-empty" : ""}`}
                                title={
                                  count === 0
                                    ? `No candidate in this pool has ${skill}`
                                    : `${count} candidate${count === 1 ? "" : "s"} with ${skill}`
                                }
                              >
                                <input
                                  type="checkbox"
                                  checked={on}
                                  onChange={() => toggleSkillFilter(skill)}
                                />
                                <span className="jod-dd-opt-name">{skill}</span>
                                <span className="jo-chip-count">{count}</span>
                              </label>
                            );
                          })}
                        </div>

                        {activeSkillFilter.length > 1 && (
                          <div className="jod-dd-mode" role="radiogroup" aria-label="Skill match mode">
                            {(["ANY", "ALL"] as const).map((mode) => (
                              <label key={mode} className={skillMode === mode ? "is-on" : ""}>
                                <input
                                  type="radio"
                                  name="skill-mode"
                                  checked={skillMode === mode}
                                  onChange={() => setSkillMode(mode)}
                                />
                                <span>{mode === "ANY" ? "Any of these" : "All of these"}</span>
                              </label>
                            ))}
                          </div>
                        )}

                        <div className="jod-dd-foot">
                          <button
                            className="jod-dd-clear"
                            onClick={() => setSkillFilter([])}
                            disabled={activeSkillFilter.length === 0}
                          >
                            Clear
                          </button>
                          <button className="jod-dd-done" onClick={() => setSkillMenuOpen(false)}>
                            Done
                          </button>
                        </div>
                      </div>
                    )}
                  </div>
                </div>
              </div>
            )}
          </div>

          <div className="jod-match-list">
            {candidatesLoading ? (
              <div className="jo-state">
                <Loader2 size={26} className="jo-spinner" />
                <p>Scanning the talent database for matches…</p>
              </div>
            ) : matchedCandidateResults.length === 0 ? (
              <div className="jo-state jo-state-empty">
                <Inbox size={40} strokeWidth={1.5} />
                <p>
                  {dbCandidates.length === 0
                    ? "No candidate profiles in the database yet"
                    : matchFilter === "SUBMITTED"
                      ? "No candidates submitted to this order yet"
                      : activeSkillFilter.length > 0
                        ? `Nobody in this pool has ${skillMode === "ALL" ? "all of" : "any of"
                        } ${activeSkillFilter.join(", ")}`
                        : "No candidates match this filter"}
                </p>
                <span>
                  {dbCandidates.length === 0
                    ? "Run the inbox poller to ingest resumes — matches will appear here automatically."
                    : activeSkillFilter.length > 1 && skillMode === "ALL"
                      ? "Switch the skill filter to “Any of these” to see who covers part of the requirement."
                      : "Try switching back to “All matches”, or widen the required skills on this order."}
                </span>
                {dbCandidates.length > 0 && (matchFilter !== "ALL" || activeSkillFilter.length > 0) && (
                  <button
                    className="btn-new-client"
                    onClick={() => {
                      setMatchFilter("ALL");
                      setSkillFilter([]);
                    }}
                  >
                    <RotateCcw size={15} />
                    <span>Show all matches</span>
                  </button>
                )}
              </div>
            ) : (
              renderMatchList()
            )}
          </div>
        </div>

        {renderEditModal()}
      </div>
    );
  }

  // -------------------------------------------------------------
  // RENDER CARDS LIST VIEW (Default Screen)
  // -------------------------------------------------------------
  return (
    <div className="job-orders-wrapper">
      <section className="jo-toolbar">
        <div className="jo-toolbar-top">
          <div className="search-input-wrapper">
            <Search size={18} />
            <input
              type="text"
              aria-label="Search job orders"
              className="search-input"
              placeholder="Search by job title or required skills..."
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
            />
            {searchQuery && (
              <button
                className="sourcing-search-clear"
                onClick={() => setSearchQuery("")}
                aria-label="Clear search"
              >
                <X size={16} />
              </button>
            )}
          </div>

          <button className="btn-new-client" onClick={() => setIsCreateModalOpen(true)}>
            <Plus size={16} />
            <span>Create New Order</span>
          </button>
        </div>

        <div className="jo-filters">
          <span className="jo-filters-label">
            <SlidersHorizontal size={14} /> STATUS
          </span>
          {(["ALL", "OPEN", "IN PROGRESS", "FILLED", "CLOSED", "OVERDUE"] as const).map((st) => {
            const isActive = statusFilter === st;
            const count =
              st === "ALL"
                ? orders.length
                : st === "OVERDUE"
                  ? orders.filter((o) => deriveStatus(o) !== "CLOSED" && getDueMeta(o.dueDate).overdue).length
                  : orders.filter((o) => deriveStatus(o) === st).length;
            return (
              <button
                key={st}
                className={`job-order-status-chip ${isActive ? "active" : ""}`}
                onClick={() => setStatusFilter(st)}
                aria-pressed={isActive}
              >
                {st === "ALL" ? "All orders" : st === "OVERDUE" ? "Overdue" : st}
                <span className="jo-chip-count">{count}</span>
              </button>
            );
          })}
          <div className="jo-option-filters">
            <Select
              size="sm"
              value={orderClientFilter}
              options={[
                { value: "ALL", label: "All clients" },
                ...orderFilterClients.map((client) => ({ value: client, label: client })),
              ]}
              onChange={setOrderClientFilter}
              ariaLabel="Filter job orders by client"
            />
            <Select
              size="sm"
              value={orderCountryFilter}
              options={[
                { value: "ALL", label: "All countries" },
                ...orderFilterCountries.map((country) => ({ value: country, label: country })),
              ]}
              onChange={setOrderCountryFilter}
              ariaLabel="Filter job orders by country"
            />
          </div>
        </div>
      </section>

      {!ordersLoading && filteredOrders.length > 0 && (
        <section className="ds-panel jo-register" aria-label="Job orders">
          <div className="ds-table-wrap is-ruled">
            <table className="ds-table is-ruled jo-table">
              <thead>
                <tr>
                  <th>Job order</th>
                  <th>Client</th>
                  <th>Status</th>
                  <th>Salary</th>
                  <th>Experience</th>
                  <th className="is-num">Filled</th>
                  <th>Due date</th>
                  <th>Match</th>
                  <th className="is-actions" aria-label="Actions">Actions</th>
                </tr>
              </thead>
              <tbody>
                {filteredOrders.map((item) => {
                  const fulfilled = (item.submittedCandidateIds || []).length;
                  const rowStatus = deriveStatus(item);
                  const due = getDueMeta(item.dueDate);
                  const isLate = due.overdue && rowStatus !== "CLOSED";
                  const match = matchSummaryByOrder.get(item.id);
                  const statusTone = isLate
                    ? "bad"
                    : rowStatus === "FILLED"
                      ? "ok"
                      : rowStatus === "CLOSED"
                        ? "neutral"
                        : "info";

                  return (
                    <tr className="is-clickable" key={item.id} onClick={() => setOrderId(item.id)}>
                      <td>
                        <span className="jo-table-job">
                          <strong title={item.title}>{item.title}</strong>
                          <small>
                            {(item.skills || []).slice(0, 3).join(" · ") || "No skills specified"}
                          </small>
                        </span>
                      </td>
                      <td>
                        <span className="jo-table-client">
                          <span className="ds-avatar" aria-hidden="true">{initialsOf(item.client)}</span>
                          <span title={item.client}>{item.client}</span>
                        </span>
                        {item.destinationCountry && <small>{item.destinationCountry}</small>}
                      </td>
                      <td>
                        <span className={`ds-status is-${statusTone}`}>
                          <i aria-hidden="true" />
                          {isLate ? "Overdue" : rowStatus.replace("IN PROGRESS", "In progress")}
                        </span>
                      </td>
                      <td>{formatSalary(item.salary)}</td>
                      <td>{item.minExperience && item.minExperience !== "Any" ? item.minExperience : "Open"}</td>
                      <td className="is-num"><strong>{fulfilled}</strong> of {item.headcount}</td>
                      <td>
                        <span className={`jo-table-due ${isLate ? "is-late" : ""}`}>
                          {formatDueDate(item.dueDate)}
                          <small>{due.label}</small>
                        </span>
                      </td>
                      <td>
                        <span className="jo-table-match">
                          <strong>{match?.best ?? 0}%</strong>
                          <small>{match?.strong ? `${match.strong} strong` : "No strong matches"}</small>
                        </span>
                      </td>
                      <td className="is-actions" onClick={(event) => event.stopPropagation()}>
                        <div className="jo-actions">
                          <button
                            type="button"
                            className="jo-icon-btn"
                            onClick={() => openEditModal(item)}
                            title="Edit this job order"
                            aria-label={`Edit ${item.title}`}
                          >
                            <Pencil size={14} />
                          </button>
                          <div className="jo-menu-wrap">
                            <button
                              type="button"
                              className="jo-icon-btn"
                              onClick={() => setActiveMenuId((prev) => (prev === item.id ? null : item.id))}
                              aria-label={`Actions for ${item.title}`}
                            >
                              <MoreVertical size={15} />
                            </button>
                            {activeMenuId === item.id && (
                              <div className="sourcing-dropdown-menu">
                                <button type="button" className="dropdown-item" onClick={() => openEditModal(item)}>
                                  <Pencil size={14} /><span>Edit</span>
                                </button>
                                <button type="button" className="dropdown-item" onClick={() => handleToggleCloseOrder(item)}>
                                  <CheckCircle size={14} />
                                  <span>{item.status === "CLOSED" ? "Reopen order" : "Close order"}</span>
                                </button>
                                <button type="button" className="dropdown-item danger" onClick={() => handleDeleteOrder(item.id)}>
                                  <Trash2 size={14} /><span>Delete</span>
                                </button>
                              </div>
                            )}
                          </div>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </section>
      )}

      <div className={`jo-grid ${!ordersLoading && filteredOrders.length > 0 ? "is-hidden" : ""}`}>
        {ordersLoading ? (
          <div className="jo-state">
            <Loader2 size={26} className="jo-spinner" />
            <p>Loading job orders…</p>
          </div>
        ) : filteredOrders.length === 0 ? (
          <div className="jo-state jo-state-empty">
            <Briefcase size={40} strokeWidth={1.5} />
            <p>{orders.length === 0 ? "No job orders yet" : "No orders match the current view"}</p>
            <span>
              {orders.length === 0
                ? "Create your first requisition to start matching candidates from the talent database."
                : "Clear the search box or pick a different status filter."}
            </span>
            {orders.length === 0 ? (
              <button className="btn-new-client" onClick={() => setIsCreateModalOpen(true)}>
                <Plus size={16} />
                <span>Create New Order</span>
              </button>
            ) : (
              <button
                className="btn-new-client"
                onClick={() => {
                  setSearchQuery("");
                  setStatusFilter("ALL");
                  setOrderClientFilter("ALL");
                  setOrderCountryFilter("ALL");
                }}
              >
                <RotateCcw size={15} />
                <span>Reset filters</span>
              </button>
            )}
          </div>
        ) : (
          filteredOrders.map((item) => {
            const fulfilled = (item.submittedCandidateIds || []).length;
            const cardStatus = deriveStatus(item);
            const cardDue = getDueMeta(item.dueDate);
            const isLate = cardDue.overdue && cardStatus !== "CLOSED";
            const extraSkills = Math.max(0, (item.skills || []).length - 4);
            const match = matchSummaryByOrder.get(item.id);

            return (
              <article
                className={`job-order-card tone-${isLate ? "red" : STATUS_TONE[cardStatus]} ${isLate ? "is-late" : ""}`}
                key={item.id}
                onClick={() => setOrderId(item.id)}
                role="button"
                tabIndex={0}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    setOrderId(item.id);
                  }
                }}
              >
                <header className="jo-head">
                  <span className="jo-monogram">{initialsOf(item.client)}</span>

                  <div className="jo-headings">
                    <h3 className="jo-title" title={item.title}>
                      {item.title}
                    </h3>
                    <div className="jo-head-meta">
                      <span className="jo-client" title={item.client}>
                        <Building2 size={12} />
                        {item.client}
                      </span>
                      {item.destinationCountry && (
                        <span className="jo-client" title={item.destinationCountry}>
                          <MapPin size={12} />
                          {item.destinationCountry}
                        </span>
                      )}
                      <span className="jo-sep" aria-hidden="true" />
                      <span className="jo-status">{isLate ? "OVERDUE" : cardStatus}</span>
                    </div>
                  </div>

                  <div className="jo-head-end">
                    <FulfilmentRing filled={fulfilled} headcount={item.headcount} />
                    <div className="jo-actions">
                      <button
                        className="jo-icon-btn"
                        onClick={(e) => {
                          e.stopPropagation();
                          openEditModal(item);
                        }}
                        title="Edit this job order"
                        aria-label={`Edit ${item.title}`}
                      >
                        <Pencil size={14} />
                      </button>

                      <div className="jo-menu-wrap">
                        <button
                          className="jo-icon-btn"
                          onClick={(e) => {
                            e.stopPropagation();
                            setActiveMenuId((prev) => (prev === item.id ? null : item.id));
                          }}
                          aria-label={`Actions for ${item.title}`}
                        >
                          <MoreVertical size={15} />
                        </button>

                        {activeMenuId === item.id && (
                          <div className="sourcing-dropdown-menu">
                            <button
                              className="dropdown-item"
                              onClick={(e) => {
                                e.stopPropagation();
                                setActiveMenuId(null);
                                openEditModal(item);
                              }}
                            >
                              <Pencil size={14} />
                              <span>Edit</span>
                            </button>
                            <button
                              className="dropdown-item"
                              onClick={(e) => {
                                e.stopPropagation();
                                setActiveMenuId(null);
                                handleToggleCloseOrder(item);
                              }}
                            >
                              <CheckCircle size={14} />
                              <span>
                                {item.status === "CLOSED" ? "Reopen order" : "Close order"}
                              </span>
                            </button>
                            <button
                              className="dropdown-item danger"
                              onClick={(e) => {
                                e.stopPropagation();
                                handleDeleteOrder(item.id);
                              }}
                            >
                              <Trash2 size={14} />
                              <span>Delete</span>
                            </button>
                          </div>
                        )}
                      </div>
                    </div>
                  </div>
                </header>

                <dl className="jo-meta">
                  <div className="jo-meta-item">
                    <dd className="jo-meta-value" title={item.salary}>
                      {formatSalary(item.salary)}
                    </dd>
                    <dt className="jo-meta-label">Salary</dt>
                  </div>
                  <div className="jo-meta-item">
                    <dd className="jo-meta-value">
                      {item.minExperience && item.minExperience !== "Any"
                        ? item.minExperience
                        : "Open"}
                    </dd>
                    <dt className="jo-meta-label">Experience</dt>
                  </div>
                  <div className="jo-meta-item">
                    <dd className="jo-meta-value">
                      {fulfilled} <i>of</i> {item.headcount}
                    </dd>
                    <dt className="jo-meta-label">Headcount</dt>
                  </div>
                </dl>

                <div className="jo-skill-tags">
                  {(item.skills || []).length > 0 ? (
                    <>
                      {(item.skills || []).slice(0, 4).map((sk) => (
                        <span className="jo-skill" key={`${item.id}-${sk}`}>
                          {sk}
                        </span>
                      ))}
                      {extraSkills > 0 && <span className="jo-skill-more">+{extraSkills} more</span>}
                    </>
                  ) : (
                    <span className="jo-skill jo-skill-empty">No skills specified</span>
                  )}
                </div>

                <p className={`jo-match ${match && match.strong > 0 ? "has-matches" : ""}`}>
                  <Target size={14} />
                  {match ? (
                    match.strong > 0 ? (
                      <span>
                        <strong>{match.strong}</strong> strong match
                        {match.strong === 1 ? "" : "es"} · best <strong>{match.best}%</strong>
                      </span>
                    ) : (
                      <span>
                        No strong matches yet{match.best > 0 ? ` · best ${match.best}%` : ""}
                      </span>
                    )
                  ) : (
                    <span>No candidate profiles to match against yet</span>
                  )}
                </p>

                {isLate && (
                  <div className="jo-late">
                    <span className="jo-late-head">
                      <AlertTriangle size={14} />
                      {cardDue.days === 0 ? "Due today" : cardDue.label}
                    </span>
                    <div className="jo-late-actions">
                      <span className="jo-late-label">Extend</span>
                      {[7, 15, 30].map((d) => (
                        <button
                          key={d}
                          className="jo-late-btn"
                          onClick={(e) => {
                            e.stopPropagation();
                            handleExtendDueDate(item, d);
                          }}
                        >
                          +{d}d
                        </button>
                      ))}
                      <button
                        className="jo-late-btn jo-late-btn-solid"
                        onClick={(e) => {
                          e.stopPropagation();
                          openEditModal(item);
                        }}
                      >
                        Pick date
                      </button>
                    </div>
                  </div>
                )}

                <footer className="jo-foot">
                  <span className="jo-due">
                    <Calendar size={13} />
                    {formatDueDate(item.dueDate)}
                  </span>
                  <span className="jo-due-chip" style={{ color: cardDue.color }}>
                    <Clock size={11} />
                    {cardDue.label}
                  </span>
                </footer>
              </article>
            );
          })
        )}
      </div>

      {renderEditModal()}

      {isCreateModalOpen && (
        <div className="cm-overlay active" onClick={() => setIsCreateModalOpen(false)}>
          <div
            ref={createDialogRef}
            className="cm-dialog sh-modal"
            onClick={(e) => e.stopPropagation()}
            role="dialog"
            aria-modal="true"
            aria-labelledby="create-job-order-title"
            tabIndex={-1}
          >
            <div className="sh-modal-head">
              <div>
                <h2 id="create-job-order-title" className="sh-modal-title">New job order</h2>
                <p className="sh-modal-sub">
                  Raise a requisition for an associate or client — candidates are matched to it automatically.
                </p>
              </div>
              <button className="sh-modal-close" onClick={() => setIsCreateModalOpen(false)} aria-label="Close">
                <X size={18} />
              </button>
            </div>

            <form onSubmit={handleCreateOrder}>
              <div className="modal-body sh-modal-body">
                <div className="modal-row-2">
                  <div>
                    <label className="modal-label">Associate / Client</label>
                    <Select
                      value={selectedClient}
                      options={clientOptions.map((client) => ({ value: client, label: client }))}
                      onChange={setSelectedClient}
                      placeholder="Select an associate or client"
                      ariaLabel="Client company"
                    />
                  </div>

                  <div>
                    <label className="modal-label">Designation / Role</label>
                    <input
                      type="text"
                      aria-label="Designation or role"
                      className="modal-input"
                      placeholder="e.g. Senior Frontend Developer"
                      required
                      value={designationRole}
                      onChange={(e) => setDesignationRole(e.target.value)}
                    />
                  </div>
                </div>

                <div className="modal-row-2">
                  <div>
                    <label className="modal-label">Min. Experience (Years)</label>
                    <Select
                      value={minExperience}
                      options={EXPERIENCE_OPTIONS}
                      onChange={setMinExperience}
                      placeholder="Select experience"
                      ariaLabel="Minimum experience"
                    />
                  </div>

                  <div>
                    <label className="modal-label">Destination Country</label>
                    <Select
                      value={destinationCountry}
                      options={countryOptions.map((country) => ({ value: country, label: country }))}
                      onChange={setDestinationCountry}
                      placeholder="Select a country"
                      ariaLabel="Destination country"
                    />
                  </div>
                </div>

                <div>
                  <label className="modal-label">Industry</label>
                  <Select
                    value={industry}
                    options={INDUSTRY_OPTIONS}
                    onChange={setIndustry}
                    placeholder="Select industry"
                    ariaLabel="Industry"
                  />
                </div>

                <div>
                  <span className="modal-label">Age limit (Years)</span>
                  <div className="jo-age-range">
                    <label>
                      <span>From</span>
                      <input
                        type="number"
                        min="18"
                        max={maxAge || "99"}
                        className="modal-input"
                        placeholder="18"
                        value={minAge}
                        onChange={(e) => setMinAge(e.target.value)}
                      />
                    </label>
                    <span className="jo-age-separator">to</span>
                    <label>
                      <span>To</span>
                      <input
                        type="number"
                        min={minAge || "18"}
                        max="99"
                        className="modal-input"
                        placeholder="60"
                        value={maxAge}
                        onChange={(e) => setMaxAge(e.target.value)}
                      />
                    </label>
                  </div>
                </div>

                <div className="modal-row-2">
                  <div>
                    <label className="modal-label">Headcount (Positions)</label>
                    <input
                      type="number"
                      aria-label="Headcount"
                      min="1"
                      className="modal-input"
                      placeholder="1"
                      required
                      value={newHeadcount}
                      onChange={(e) => setNewHeadcount(e.target.value)}
                    />
                  </div>

                  <div>
                    <span className="modal-label">Target Close Date</span>
                    <DatePicker
                      value={newDueDate}
                      onChange={setNewDueDate}
                      ariaLabel="Target close date"
                      placeholder="30 days from today"
                    />
                    <span style={{ fontSize: "0.72rem", color: "var(--text-light)", fontWeight: 500 }}>
                      Leave blank to default to 30 days from today.
                    </span>
                  </div>
                </div>

                <div>
                  <label className="modal-label">Required Skills & Expertise</label>
                  <input
                    type="text"
                    aria-label="Required skills and expertise"
                    className="modal-input"
                    placeholder="e.g. React, Node, AI, Typescript..."
                    value={requiredSkills}
                    onChange={(e) => setRequiredSkills(e.target.value)}
                  />
                </div>

                <div>
                  <label className="modal-label">Salary Range / Budget</label>
                  <input
                    type="text"
                    aria-label="Salary range or budget"
                    className="modal-input"
                    placeholder="e.g. ₹80,000 - ₹120,000"
                    value={salaryRange}
                    onChange={(e) => setSalaryRange(e.target.value)}
                  />
                </div>

                <JobPosterField value={newPoster} onChange={setNewPoster} required onUploadingChange={setPosterUploading} />

                <JobOrderTermsFields value={newTerms} onChange={setNewTerms} idPrefix="jo-new-terms" />

                <WebsiteListingFields value={newWebsite} onChange={setNewWebsite} industry={industry} />

                <div>
                  <label className="modal-label">Remarks</label>
                  <textarea
                    aria-label="Remarks"
                    className="modal-textarea"
                    placeholder="Sent to agents with the job order message. Not shown on the website."
                    value={internalNotes}
                    onChange={(e) => setInternalNotes(e.target.value)}
                  />
                </div>

                <SkipAgentsField checked={newSkipAgents} onChange={setNewSkipAgents} />
              </div>

              <div className="modal-footer">
                {createMissing.length > 0 && (
                  <span className="jo-missing" aria-live="polite">
                    Still needed: {createMissing.join(", ")}
                  </span>
                )}
                <button
                  type="button"
                  className="modal-cancel-btn"
                  onClick={() => setIsCreateModalOpen(false)}
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  className="modal-submit-btn"
                  disabled={createMissing.length > 0 || posterUploading}
                >
                  Create order
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}
