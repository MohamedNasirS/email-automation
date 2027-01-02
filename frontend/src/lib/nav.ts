/**
 * The rail's structure, in one place.
 *
 * `page.tsx` switches on these ids and the rail renders from the same list, so
 * a destination cannot exist in the navigation without a screen behind it — or
 * the other way round.
 *
 * Three groups under small uppercase headings: where you work, what you work
 * with, and what the system is doing. Flat inside each group — the grouping
 * carries the structure, so no item needs to be indented under another.
 *
 * No counts and no tags. A rail is for getting somewhere; a number on it is a
 * fact you did not ask for, and it competes with the one thing the rail has to
 * make obvious, which is where you currently are.
 */

import {
  Briefcase,
  Building2,
  Database,
  Handshake,
  CalendarCheck2,
  Banknote,
  LayoutDashboard,
  MessageCircleQuestionMark,
  MessagesSquare,
  Route,
  FilePlus2,
  Headset,
  PhoneCall,
  Settings as SettingsIcon,
  ShieldCheck,
  SlidersHorizontal,
  UserCheck,
  UserCog,
  Users,
  type LucideIcon,
} from "lucide-react";

export const NAV_IDS = [
  "overview",
  "candidates",
  "candidate-entry",
  "assigned-candidates",
  "tasks",
  "inbox",
  "attendance",
  "payroll",
  "staff",
  "job-orders",
  "mapping-candidates",
  "sourcing",
  "b2b-enquiries",
  "general-queries",
  "data-management",
  "users",
  "call-tracking",
  "configuration",
  "settings",
] as const;

export type NavId = (typeof NAV_IDS)[number];

export function isNavId(value: string): value is NavId {
  return (NAV_IDS as readonly string[]).includes(value);
}

/** Every CRM destination has its own shareable path. `/` is the sign-in entry. */
export function navPath(id: NavId): string {
  return `/${id}`;
}

/** Resolve a browser pathname into the tab it represents. */
export function navIdFromPath(pathname: string): NavId | null {
  const segment = pathname.replace(/^\/+|\/+$/g, "");
  if (!segment) return "overview";
  return !segment.includes("/") && isNavId(segment) ? segment : null;
}

export interface NavItem {
  id: NavId;
  label: string;
  icon: LucideIcon;
  /**
   * Which roles may reach this destination. Omitted means everyone.
   *
   * This is presentation only — every one of these screens is also guarded by
   * the API, which is what actually enforces the boundary. Hiding a rail item
   * a staff member cannot use keeps the rail honest; it is not the security.
   */
  roles?: string[];
}

export interface NavGroup {
  label: string;
  items: NavItem[];
  /** Named groups render as collapsible navigation sections. */
  collapsible?: boolean;
  icon?: LucideIcon;
}

/**
 * Two products behind one sign-in.
 *
 * A staff account reaches allocated candidates, candidate document entry, and
 * account settings. Everything else in this list is the Super Admin's. That is not a
 * simplification of the rail — it is the whole difference between the two
 * roles, so it is expressed here as data rather than as conditionals scattered
 * through the shell.
 *
 * Sign-out and the theme switch live on the rail's account card, not in this
 * list, so the rail still gives a staff member everything they need.
 */
export const NAV_GROUPS: NavGroup[] = [
  {
    label: "Overview",
    items: [
      // What each role opens onto: the admin's summary of the whole pipeline,
      // and the staff member's own allocated queue. One group, because they
      // are the same thing seen from the two seats.
      { id: "overview", label: "Overview", icon: LayoutDashboard, roles: ["admin", "manager", "finance_manager"] },
    ],
  },
  {
    label: "Candidates",
    collapsible: true,
    icon: Users,
    items: [
      { id: "candidates", label: "All Candidates", icon: Users, roles: ["admin", "manager", "finance_manager", "staff"] },
      { id: "candidate-entry", label: "Candidate Entry", icon: FilePlus2, roles: ["admin", "manager", "finance_manager", "staff"] },
      { id: "assigned-candidates", label: "Assigned Candidates", icon: UserCheck, roles: ["admin", "manager", "finance_manager", "staff"] },
      // The candidates waiting for a call back. Its id stays "tasks", the page
      // permission it has always been granted under, so nobody loses it.
      { id: "tasks", label: "Callbacks", icon: PhoneCall, roles: ["admin", "manager", "finance_manager", "staff"] },
    ],
  },
  {
    // The WhatsApp chats of the numbers connected to the CRM: staff members'
    // own phones, and any shared line. Everyone reaches the page; what it
    // shows is decided per number by the API, so an account that was given no
    // number opens an empty inbox rather than somebody else's chats.
    label: "Messages",
    items: [
      { id: "inbox", label: "Inbox", icon: MessagesSquare, roles: ["admin", "manager", "finance_manager", "staff"] },
      // Questions sent through the website. Staff see the ones assigned to them.
      { id: "general-queries", label: "General Queries", icon: MessageCircleQuestionMark, roles: ["admin", "manager", "finance_manager", "staff"] },
    ],
  },
  {
    label: "Staff Management",
    collapsible: true,
    icon: ShieldCheck,
    items: [
      { id: "staff", label: "Staff Directory", icon: ShieldCheck, roles: ["admin", "manager", "finance_manager"] },
      { id: "attendance", label: "Attendance", icon: CalendarCheck2, roles: ["admin", "manager", "finance_manager", "staff"] },
      { id: "payroll", label: "Payroll", icon: Banknote, roles: ["admin", "manager", "finance_manager", "staff"] },
      // Every recruiter's calls side by side: the Super Admin's alone, and
      // never grantable (`ADMIN_ONLY_PAGES` in app/db/users.py).
      { id: "call-tracking", label: "Call Tracking", icon: Headset, roles: ["admin"] },
    ],
  },
  {
    label: "User Management",
    items: [
      { id: "users", label: "User Management", icon: UserCog, roles: ["admin"] },
    ],
  },
  {
    label: "Recruitment",
    items: [
      { id: "job-orders", label: "Job Orders", icon: Briefcase, roles: ["admin", "manager", "finance_manager"] },
      // Every candidate mapped to a job order, and the steps from résumé to
      // travel. Staff reach it too: the API scopes them to the candidates
      // allocated to them, exactly as their own review queue is scoped.
      { id: "mapping-candidates", label: "Mapped Candidates", icon: Route, roles: ["admin", "manager", "finance_manager", "staff"] },
      { id: "sourcing", label: "Sourcing Hub", icon: Building2, roles: ["admin", "manager", "finance_manager"] },
      // Sits under the hub rather than beside it: the parties are the address
      // book and these are the requirements they raise, so a recruiter reads
      // one and then the other. What arrives here is collected by the WhatsApp
      // bot from agents, the same bot that registers candidates, and from
      // employers on the website. Staff see the website ones assigned to them.
      { id: "b2b-enquiries", label: "B2B Enquiries", icon: Handshake, roles: ["admin", "manager", "finance_manager", "staff"] },
      // The jobs and countries the agency recruits for, as data. What is
      // configured here decides two things a long way from this screen: which
      // options the WhatsApp bot offers candidates, and whether a candidate is
      // asked for a CV.
      { id: "data-management", label: "Data Management", icon: Database, roles: ["admin", "manager", "finance_manager"] },
    ],
  },
  {
    label: "Support",
    items: [
      // The WhatsApp numbers, what the bot does on each, and the CV mailboxes.
      // It holds passwords, so it is the Super Admin's alone (`ADMIN_ONLY_PAGES`).
      { id: "configuration", label: "Configuration", icon: SlidersHorizontal, roles: ["admin"] },
      { id: "settings", label: "Settings", icon: SettingsIcon, roles: ["admin", "manager", "finance_manager", "staff"] },
    ],
  },
];

/**
 * The rail as one account sees it, with any group that empties out dropped.
 *
 * `pages` is what the API computed for this user: their role's floor plus
 * whatever an admin granted them. When it is present it decides the rail, which
 * is how a staff member ends up with "Job Orders" on theirs without becoming an
 * admin. When it is absent — an older session, or a caller that has not fetched
 * the user yet — the `roles` on each item decide, exactly as before.
 *
 * Neither is the security. Every screen behind these is guarded by the API, and
 * the API decides the scope: All Candidates permits shared profile reads,
 * while Assigned Candidates and review actions stay tied to allocation.
 */
export function navGroupsFor(role: string | undefined, pages?: string[]): NavGroup[] {
  const allowed = pages
    ? new Set(pages.map((page) => (page === "my-queue" ? "candidates" : page)))
    : undefined;

  /**
   * Destinations the account reaches by reaching Candidates, whether or not the
   * API named them.
   *
   * `assigned-candidates` is not in the API's page vocabulary at all, and
   * `tasks` is newer than any API deployed before it — an older one answers
   * with a list that has never heard of it, and an admin who may reach every
   * page would lose the item along with everybody else. Both are the same
   * candidates seen a different way, so reaching the candidates is the right
   * test for both, and it is one the API cannot be out of date about.
   *
   * Still not the security: `/tasks` is guarded by `require_page("tasks")`, and
   * it answers a staff member with their own desk and nobody else's.
   */
  const impliedByCandidates = new Set<NavId>(["assigned-candidates", "tasks"]);

  return NAV_GROUPS.map((group) => ({
    ...group,
    items: group.items.filter((item) =>
      allowed
        ? allowed.has(item.id) ||
          (impliedByCandidates.has(item.id) && allowed.has("candidates")) ||
          // Not a grant: without the page the API answers a staff member with
          // the website requests assigned to them, and nothing else.
          (item.id === "b2b-enquiries" && role === "staff")
        : !item.roles || item.roles.includes(role ?? ""),
    ),
  })).filter((group) => group.items.length > 0);
}

/**
 * Where a role lands on sign-in.
 *
 * Admins open on the whole-CRM Overview. Reviewers open directly on the
 * candidate queue assigned to them.
 */
export function defaultNavFor(role: string | undefined, pages?: string[]): NavId {
  const visible = navGroupsFor(role, pages).flatMap((group) => group.items.map((item) => item.id));
  if ((role === "admin" || role === "manager" || role === "finance_manager") && visible.includes("overview")) return "overview";
  if (role === "staff" && visible.includes("assigned-candidates")) return "assigned-candidates";
  if (visible.includes("candidates")) return "candidates";
  return visible[0] ?? "settings";
}

/** Header copy per destination — the eyebrow/title/subtitle every screen opens with. */
export const NAV_META: Record<NavId, { eyebrow: string; title: string; subtitle: string }> = {
  overview: {
    eyebrow: "Recruitment CRM",
    title: "Overview",
    subtitle: "Candidate sourcing, email extraction, and processing pipeline in one view.",
  },
  candidates: {
    eyebrow: "Candidates",
    title: "Candidates",
    subtitle: "Every parsed profile in the database.",
  },
  staff: {
    eyebrow: "Staff Management",
    title: "Staff & Allocation",
    // No hours in the copy: the window is configuration, every screen that
    // reports it reads the real value from /config, and a number frozen into a
    // subtitle is the one that goes stale the day someone changes it.
    subtitle: "Accounts, workload balance, review progress, and overdue work.",
  },
  "job-orders": {
    eyebrow: "Recruitment",
    title: "Job Orders",
    subtitle: "Client requisitions and the candidate matching pipeline.",
  },
  "mapping-candidates": {
    eyebrow: "Recruitment",
    title: "Mapped Candidates",
    subtitle: "Candidates mapped to job orders, and each one's steps from résumé to travel.",
  },
  sourcing: {
    eyebrow: "Recruitment",
    title: "Sourcing Hub",
    subtitle: "Agents, associations and business clients who submit talent requirements.",
  },
  "b2b-enquiries": {
    eyebrow: "Recruitment",
    title: "B2B Enquiries",
    subtitle:
      "Manpower requirements from agents on WhatsApp and employers on the website — review one, then raise the job order.",
  },
  "general-queries": {
    eyebrow: "Messages",
    title: "General Queries",
    subtitle: "Questions sent through the website, each assigned to one staff member.",
  },
  "data-management": {
    eyebrow: "Recruitment",
    title: "Data Management",
    subtitle:
      "Job designations, destination countries, and the CV rule that applies to each pairing.",
  },
  users: {
    eyebrow: "Administration",
    title: "User Management",
    subtitle: "Accounts, roles, and which pages each person can reach.",
  },
  configuration: {
    eyebrow: "Administration",
    title: "Configuration",
    subtitle: "WhatsApp numbers, what the bot does on each, and the mailboxes CVs come in through.",
  },
  settings: {
    eyebrow: "Support",
    title: "Settings",
    subtitle: "Account details and configured communication channels.",
  },
  inbox: {
    eyebrow: "Messages",
    title: "Inbox",
    subtitle: "WhatsApp chats from the numbers connected to the CRM.",
  },
  tasks: {
    eyebrow: "Candidates",
    title: "Callbacks",
    subtitle:
      "Every candidate waiting for a call back — when it is due, who owes it, and what was said.",
  },
  "call-tracking": {
    eyebrow: "Staff Management",
    title: "Call Tracking",
    subtitle: "Every call your team's phones logged: who picked up, who didn't, and what came of it.",
  },
  "candidate-entry": {
    eyebrow: "Candidates",
    title: "Candidate Entry",
    subtitle: "Upload a resume and identity documents for VeriIS extraction.",
  },
  "assigned-candidates": {
    eyebrow: "Candidates",
    title: "Assigned Candidates",
    subtitle: "Candidate profiles currently assigned to a staff member.",
  },
  attendance: {
    eyebrow: "Staff Management",
    title: "Attendance",
    subtitle: "Daily punches, permission balance, exceptions, and provisional deductions.",
  },
  payroll: {
    eyebrow: "Staff Management",
    title: "Payroll",
    subtitle: "Monthly salary, attendance deductions, paid leave, and payment status.",
  },
};
