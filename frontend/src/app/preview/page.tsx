"use client";

/* TEMPORARY design harness — not part of the product.
   Renders the real shell around any one screen, so the redesign can be looked
   at without clicking through the app. Query parameters:

     ?screen=candidates   which screen to mount (default: overview)
     ?screen=profile      one candidate, with the job and document sections
     ?theme=dark          stamps the theme the rail's pill would
     ?token=…             seeds the API session, so the screens that fetch
                          their own data get real rows back

   Delete this route once the redesign is signed off. */

import { useEffect, useMemo, useState } from "react";

import Sidebar from "@/components/Sidebar";
import TopBar from "@/components/TopBar";
import OverviewScreen from "@/screens/OverviewScreen";
import CandidatesView from "@/screens/CandidatesView";
import RecruitmentPanel from "@/components/RecruitmentPanel";
import type { SourcingClientRecord } from "@/lib/api";
import JobOrders from "@/screens/JobOrders";
import SourcingHub from "@/screens/SourcingHub";
import DataManagementScreen from "@/screens/DataManagementScreen";
import UserManagementScreen from "@/screens/UserManagementScreen";
import SettingsScreen from "@/screens/SettingsScreen";
import AdminStaffManagement from "@/screens/AdminStaffManagement";
import CandidateProfileScreen from "@/screens/CandidateProfileScreen";
import { NAV_META, type NavId } from "@/lib/nav";
import { setTheme } from "@/lib/theme";
import { useIsMounted } from "@/lib/useIsMounted";
import { setToken, type AuthUser, type CandidateRecord } from "@/lib/api";

const USER: AuthUser = {
  id: "preview",
  email: "recruiter@adira.co",
  name: "Aarthi Menon",
  role: "admin",
};

const FIRST = ["Arun", "Priya", "Rahul", "Meera", "Vikram", "Sana", "Karthik", "Divya", "Imran", "Nisha", "Joseph", "Lakshmi"];
const LAST = ["Kumar", "Nair", "Sharma", "Iyer", "Reddy", "Fernandes", "Bose", "Menon", "Khan", "Pillai", "Thomas", "Rao"];
const ROLES = [
  "Senior Site Engineer",
  "MEP Draughtsman",
  "Welder (6G)",
  "Warehouse Supervisor",
  "HVAC Technician",
  "QA/QC Inspector",
  "Heavy Vehicle Driver",
  "Electrical Foreman",
];
const PLACES = ["Chennai, TN", "Kochi, KL", "Dubai, UAE", "Coimbatore, TN", "Doha, QA", "Madurai, TN"];
const SKILLS = ["Welding", "AutoCAD", "Safety", "QA/QC", "Rigging", "Revit", "Forklift"];

/** Deterministic PRNG, so the harness renders the same page every reload. */
function rng(seed: number) {
  let s = seed;
  return () => {
    s = (s * 1664525 + 1013904223) % 4294967296;
    return s / 4294967296;
  };
}

function buildCandidates(count: number): CandidateRecord[] {
  const rand = rng(20260824);
  const out: CandidateRecord[] = [];

  for (let i = 0; i < count; i += 1) {
    // Weight arrivals toward mid-week and toward the recent past, so the plot
    // and the weekday chart have a shape rather than noise.
    const daysAgo = Math.floor(rand() ** 1.6 * 58);
    const created = new Date(Date.now() - daysAgo * 86400000 - Math.floor(rand() * 86400000));
    const confidence = 0.55 + rand() ** 0.6 * 0.44;
    const verified = confidence > 0.85 && rand() > 0.45;

    out.push({
      id: `c${(1000 + i).toString(16)}${Math.floor(rand() * 1e6).toString(16)}`,
      status: verified ? "verified" : "parsed",
      source: i % 5 < 2 ? "whatsapp" : i % 5 === 2 ? "upload" : "email",
      assigned_staff_id: i % 7 ? `preview-staff-${i % 4}` : null,
      assigned_staff_name: i % 7 ? ["Aarthi Menon", "Rafi Ahmed", "Noorul Huda", "Sreya Nair"][i % 4] : null,
      evaluated_at: verified || i % 3 === 0 ? created.toISOString() : null,
      recruitment_status: i % 6 === 0 ? "submitted" : i % 11 === 0 ? "interviewing" : "available",
      job: { country: { selected_names: [["Saudi Arabia", "UAE", "Qatar", "Malaysia"][i % 4]] } },
      created_at: created.toISOString(),
      updated_at: created.toISOString(),
      profile: {
        confidence,
        full_name: `${FIRST[Math.floor(rand() * FIRST.length)]} ${LAST[Math.floor(rand() * LAST.length)]}`,
        email: `candidate${i}@example.com`,
        phone: `+91 90${(100000 + Math.floor(rand() * 899999)).toString()}`,
        location: PLACES[Math.floor(rand() * PLACES.length)],
        current_designation: ROLES[Math.floor(rand() * ROLES.length)],
        total_experience_years: Math.floor(rand() * 18) + 1,
        skills: SKILLS.slice(0, 2 + Math.floor(rand() * 4)),
      },
    } as CandidateRecord);
  }

  return out;
}

/** One fully-populated record — every section the profile screen can draw. */
/** Enough taxonomy for the reassignment form to have something to offer. */
const PREVIEW_COUNTRIES = [
  { id: "singapore", name: "Singapore" },
  { id: "germany", name: "Germany" },
];
const PREVIEW_OFFICES = [
  { id: "mount_road", name: "Mount Road", active: true },
];
/** Sourcing relationships, so the submit form has names to offer. */
const PREVIEW_PARTNERS = [
  { id: "p1", name: "Keppel Shipyard", type: "client", status: "ACTIVE",
    contact: "", phone: "", email: "", date: "" },
  { id: "p2", name: "Sembcorp Marine", type: "client", status: "ACTIVE",
    contact: "", phone: "", email: "", date: "" },
  { id: "p3", name: "Gulf Manpower Associates", type: "agent", status: "ACTIVE",
    contact: "", phone: "", email: "", date: "" },
  { id: "p4", name: "Retired Yard Co", type: "client", status: "INACTIVE",
    contact: "", phone: "", email: "", date: "" },
] satisfies SourcingClientRecord[];

const PROFILE_CANDIDATE = {
  id: "preview-candidate",
  // Mid-pipeline, so the harness shows the panel with something in it rather
  // than in its empty state.
  recruitment_status: "submitted_to_company",
  submission_target_type: "company",
  submission_target_name: "Keppel Shipyard",
  submission_date: "2026-09-01T09:00:00.000Z",
  interview_status: "scheduled",
  interview_at: "2026-09-12T04:30:00.000Z",
  recruitment_history: [
    {
      type: "submitted", at: "2026-09-01T09:00:00.000Z", actor_name: "Sreya",
      target_type: "company", target_name: "Keppel Shipyard", notes: "Strong fit for the yard role",
    },
    {
      type: "interview", at: "2026-09-08T11:15:00.000Z", actor_name: "Sreya",
      status: "scheduled", notes: "Technical round on the 12th",
    },
  ],
  source: "whatsapp",
  status: "parsed",
  cv_required: false,
  created_at: "2026-08-13T09:30:00.000Z",
  updated_at: "2026-08-13T09:30:00.000Z",
  profile: {
    confidence: 0.92,
    full_name: "NASIM SHAH",
    current_designation: "Electrician",
    email: "nasimshah096@example.com",
    phone: "+91-6205611280",
    location: "Vill – Chaturbuhjwa, Po-Roari, Ps - Shikarpur, Dist- West Champaran, Bihar –845453, India",
    country: "India",
    destination_country: "Singapore",
    job_title: "Electrician",
    job_category: "electrician",
    job_preference: "Site electrician on a commercial project",
    course_or_trade: "ITI Electrician (NCVT), 2019",
    state_preference: "Jurong / Tuas",
    available_from: "After 2 months — serving notice",
    passport_number: "Z1234567",
    passport_expiry: "2031-03-14",
    trade_skills: ["Panel wiring", "Cable tray erection", "Motor termination", "Megger testing"],
    skills: ["Electrical maintenance", "Wiring", "Troubleshooting", "Safety compliance"],
    languages: ["Hindi", "Bhojpuri", "English"],
    total_experience_years: 6,
    resume_summary: "Six years as a site electrician across residential and light-industrial projects.",
    job_answers: [
      { question_id: "q1", question: "How many years have you worked as an electrician?", answer: "6 years", kind: "text" },
      { question_id: "q2", question: "Do you hold a valid wireman licence?", answer: "Yes — Bihar state licence, valid to 2028", kind: "choice" },
      { question_id: "q3", question: "Have you worked overseas before?", answer: "No, this would be my first placement abroad", kind: "choice" },
    ],
    work_experience: [
      {
        company: "Shree Constructions",
        designation: "Site Electrician",
        start_date: "Mar 2021",
        end_date: "Present",
        location: "Patna, Bihar",
        description: "Panel wiring and terminations for a 9-tower residential site.\nMegger testing and handover documentation for each block.",
      },
    ],
    education: [{ degree: "ITI — Electrician", institution: "Govt. ITI West Champaran", end_date: "2019", grade: "First class" }],
    certifications: ["Wireman licence (Bihar)", "Basic fire safety"],
    additional_info: { industry: "Construction", highest_qualification: "ITI Electrician" },
  },
} as unknown as CandidateRecord;

const noop = () => {};

export default function PreviewPage() {
  const [collapsed, setCollapsed] = useState(false);
  const [mobileOpen, setMobileOpen] = useState(false);

  const params = useMemo(
    () => (typeof window === "undefined" ? null : new URLSearchParams(window.location.search)),
    [],
  );

  // Two external systems, which is what an effect is for: the document's theme
  // attribute and the token in storage. Neither is React state — so nothing
  // here re-renders, and the mount gate below no longer costs a render of its
  // own the way a `useState` flag set from this effect did.
  useEffect(() => {
    const theme = params?.get("theme");
    if (theme === "dark" || theme === "light") setTheme(theme);
    const token = params?.get("token");
    if (token) setToken(token);
  }, [params]);

  // False on the server and through hydration, true immediately after — so the
  // token has been written by the time anything below is allowed to mount.
  const ready = useIsMounted();

  const candidates = useMemo(() => buildCandidates(240), []);
  // The raw parameter, because the harness offers one view that is not a nav
  // destination: a single candidate's profile.
  const screenParam = params?.get("screen") ?? "overview";
  const screen = screenParam as NavId;
  const meta = NAV_META[screen] ?? NAV_META.overview;

  // The screens that fetch for themselves must not mount before the token is in
  // storage, or their first request goes out unauthenticated.
  if (!ready) return null;

  const go = (id: NavId) => {
    const next = new URLSearchParams(params ?? undefined);
    next.set("screen", id);
    window.location.search = next.toString();
  };

  return (
    <div className={`app-shell ${collapsed ? "is-collapsed" : ""}`}>
      <TopBar
        user={USER}
        syncing={false}
        realtime="live"
        hasRail
        candidates={candidates}
        onNavigate={go}
        onSync={noop}
        onToggleRail={() => setMobileOpen((open) => !open)}
        onOpenProfile={() => go("settings")}
        onSignOut={noop}
      />

      <div className="app-body">
        <Sidebar
          activeId={screen}
          collapsed={collapsed}
          mobileOpen={mobileOpen}
          user={USER}
          onNavigate={go}
          onToggleCollapse={() => setCollapsed((c) => !c)}
          onCloseMobile={() => setMobileOpen(false)}
        />

        <main className="workspace">
          <div className="db-page">
            {!["overview", "candidates", "assigned-candidates", "staff", "users", "data-management"].includes(screen) &&
              screenParam !== "profile" && (
              <header className="db-page-head">
                <div>
                  <span className="db-eyebrow">{meta.eyebrow}</span>
                  <h1 className="db-title">{meta.title}</h1>
                  <p className="db-subtitle">{meta.subtitle}</p>
                </div>
              </header>
            )}

            {screen === "overview" && (
              <OverviewScreen
                candidates={candidates}
                profiles={candidates}
                logs={[]}
                onNavigate={go}
                onOpenCandidate={noop}
              />
            )}

            {screen === "candidates" && (
              <CandidatesView
                candidates={candidates}
                onAddCandidate={noop}
                onOpenCandidate={noop}
                onEditCandidate={noop}
                onDeleteCandidate={noop}
              />
            )}

            {screen === "assigned-candidates" && (
              <CandidatesView
                assignedOnly
                candidates={candidates}
                onAddCandidate={noop}
                onOpenCandidate={noop}
                onEditCandidate={noop}
                onDeleteCandidate={noop}
              />
            )}

            {screenParam === "profile" && (
              <CandidateProfileScreen
                candidate={PROFILE_CANDIDATE}
                onBack={noop}
                recruitment={
                  <RecruitmentPanel
                    candidate={PROFILE_CANDIDATE}
                    canManage
                    canReassign
                    countries={PREVIEW_COUNTRIES}
                    offices={PREVIEW_OFFICES}
                    staff={[]}
                    partners={PREVIEW_PARTNERS}
                    onToast={noop}
                    onChanged={noop}
                  />
                }
              />
            )}

            {screen === "job-orders" && <JobOrders candidates={candidates} />}
            {screen === "sourcing" && <SourcingHub />}
            {screen === "data-management" && <DataManagementScreen />}
            {screen === "users" && <UserManagementScreen currentUserId={USER.id} />}
            {screen === "staff" && (
              <AdminStaffManagement
                candidates={candidates}
                refreshNonce={0}
                onToast={noop}
                onCandidatesChanged={noop}
                onOpenCandidate={noop}
              />
            )}
            {screen === "settings" && <SettingsScreen user={USER} onSignOut={noop} />}
          </div>
        </main>
      </div>
    </div>
  );
}
