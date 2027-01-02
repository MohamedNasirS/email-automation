"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import dynamic from "next/dynamic";
import { usePathname } from "next/navigation";
import { AlertTriangle } from "lucide-react";

import Sidebar from "@/components/Sidebar";
import TopBar from "@/components/TopBar";
import OverviewScreen from "@/screens/OverviewScreen";
import SourcingHub from "@/screens/SourcingHub";
import B2BEnquiries from "@/screens/B2BEnquiries";
import GeneralQueries from "@/screens/GeneralQueries";
import DataManagementScreen from "@/screens/DataManagementScreen";
import UserManagementScreen from "@/screens/UserManagementScreen";
import CandidatesView from "@/screens/CandidatesView";
import JobOrders from "@/screens/JobOrders";
import MappingCandidatesScreen from "@/screens/MappingCandidatesScreen";
import SettingsScreen from "@/screens/SettingsScreen";
import CandidateProfileScreen from "@/screens/CandidateProfileScreen";
import TasksScreen from "@/screens/TasksScreen";
import CandidateEditScreen from "@/screens/CandidateEditScreen";
import CandidateUploadScreen, { type CandidateUploadFiles } from "@/screens/CandidateUploadScreen";
import LoginScreen from "@/screens/LoginScreen";
import AdminStaffManagement from "@/screens/AdminStaffManagement";
import StaffDashboard from "@/screens/StaffDashboard";
import AttendanceScreen from "@/screens/AttendanceScreen";
import PayrollScreen from "@/screens/PayrollScreen";
// Only a Super Admin ever opens Call Tracking, so its charts load on demand
// instead of riding in everyone's first download.
const CallTrackingScreen = dynamic(() => import("@/screens/CallTrackingScreen"), { ssr: false });
import RecruitmentPanel from "@/components/RecruitmentPanel";
import { getInboxUnread } from "@/lib/inbox";
import CandidateDocuments from "@/components/CandidateDocuments";
import CandidateCallback from "@/components/CandidateCallback";
import { ConfirmHost } from "@/components/ui/ConfirmDialog";
import Toast, { type ToastState, type ToastType } from "@/components/Toast";
import { useModalFocus } from "@/components/ui/useModalFocus";
import type { LogEntry } from "@/components/dashboard/ActivityLog";
import { candidateNameOf } from "@/lib/format";
import { appendUnseen, type DirectorySnapshot } from "@/lib/candidateDirectory";
import { summariseProfileChange } from "@/lib/candidateProfile";
import { useRealtime, type RealtimeEvent } from "@/lib/realtime";
import {
  forgetRoutes,
  goBack,
  hrefWith,
  navigate,
  returnTo,
  useRouteLocation,
} from "@/lib/route";
import {
  NAV_META,
  defaultNavFor,
  navGroupsFor,
  navIdFromPath,
  navPath,
  type NavId,
} from "@/lib/nav";
import {
  appendCandidateLog,
  dropCandidateLogs,
} from "@/lib/candidateLog";
import {
  uploadCandidateDocuments,
  evaluateCandidate,
  fetchMe,
  getCandidate,
  getToken,
  logout as clearSession,
  deleteCandidateAPI,
  listAllCandidates,
  listCandidates,
  beforeTheRest,
  getOverviewRowsAPI,
  type OverviewRow,
  listTasksAPI,
  markCandidateViewed,
  runPollCycle,
  updateCandidateProfile,
  unverifyCandidate,
  verifyCandidate,
  type AuthUser,
  type CandidateProfile,
  type CandidateRecord,
  type CandidateReadContext,
  type SlaAlert,
  fetchOffices,
  listCountriesAPI,
  listStaff,
  type CountryRow,
  type Office,
  type StaffMember,
  listSourcingClientsAPI,
  type SourcingClientRecord,
} from "@/lib/api";
import type { Verdict } from "@/screens/CandidateProfileScreen";

/**
 * A candidate-scoped screen that takes over the content column.
 *
 * These are screens, not overlays, and each one does exactly one job: read the
 * profile, change the profile, or read the profile's history. Keeping them
 * apart is what lets the executive view carry no edit control at all and the
 * editor carry nothing but controls.
 *
 * The candidate is held by id rather than by record: the list holds projections
 * with the heavy fields left out, so opening one of these fetches the whole
 * record for that candidate alone.
 *
 * Which one is open is read from the address, as parameters on the page it was
 * opened from (`/tasks?candidate=…`). Back is then always that page.
 */
interface CandidateScreen {
  mode: "profile" | "edit";
  candidateId: string;
  readContext?: CandidateReadContext;
}

interface CandidateExtractionState {
  status: "extracting" | "complete" | "error";
  filename: string;
  title: string;
  detail: string;
  candidateId?: string;
}

/**
 * How often the directory refreshes itself with nothing else going on.
 *
 * This is a backstop for a tab left open, not a live feed. It used to be five
 * seconds, which meant a page of 200 candidate documents out of Atlas twelve
 * times a minute per open tab, forever — the API's single heaviest load, and
 * almost all of it re-fetching rows nobody was looking at. Everything that
 * actually changes the data — a sync, a save, a verify, a delete — refreshes
 * the list itself, so this only has to catch what another user did.
 */
// Loaded when the Inbox is opened: it is three panes and a dialog that most
// sessions never visit, and none of it can render on the server.
const InboxScreen = dynamic(() => import("@/screens/InboxScreen"), { ssr: false });
const ConfigurationScreen = dynamic(() => import("@/screens/ConfigurationScreen"), { ssr: false });

const BACKGROUND_REFRESH_MS = 45000;

/** One array, so a screen given "nothing yet" is not handed a new nothing each render. */
const NO_CANDIDATES: CandidateRecord[] = [];

const CANDIDATE_SCREEN_META: Record<
  CandidateScreen["mode"],
  { eyebrow: string; title: string; subtitle: string }
> = {
  profile: {
    eyebrow: "Talent Pool",
    title: "Executive Profile",
    subtitle: "The complete parsed résumé. Read-only — nothing here can be changed.",
  },
  edit: {
    eyebrow: "Talent Pool",
    title: "Edit Candidate",
    subtitle: "Change the stored details. Only the fields you can edit are shown.",
  },
};

/** The address parameters a candidate screen is made of. */
const CANDIDATE_PARAMS = { candidate: null, view: null, via: null };

/** The address of one candidate's screen, over the page that is open now. */
const candidateHref = (candidateId: string, mode: CandidateScreen["mode"], readContext?: CandidateReadContext) =>
  hrefWith({
    candidate: candidateId,
    view: mode === "edit" ? "edit" : null,
    via: readContext === "job-orders" ? "job-orders" : null,
  });

/** What an address is called on a Back button. */
function placeName(href: string): string {
  const url = new URL(href, "http://crm");
  if (url.searchParams.get("candidate")) return url.searchParams.get("view") === "edit" ? "editor" : "profile";
  const id = navIdFromPath(url.pathname);
  if (id === "job-orders" && url.searchParams.get("order")) return "job order";
  return id ? NAV_META[id].title.toLowerCase() : "the CRM";
}

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

const logEntry = (message: string, type: LogEntry["type"] = "info"): LogEntry => ({
  time: new Date().toLocaleTimeString(),
  type,
  message,
});

export default function Home() {
  // Next's own pathname is only for the server render and hydration; from then
  // on the address comes from one place, path and parameters together.
  const initialPath = usePathname();
  const location = useRouteLocation();
  const pathname = location?.pathname ?? initialPath;
  // null = signed out. `checking` covers the first paint, where a stored token
  // exists but has not been validated yet — without it the login screen would
  // flash on every refresh for an already-signed-in user.
  const [user, setUser] = useState<AuthUser | null>(null);
  const [checking, setChecking] = useState(true);

  const [railCollapsed, setRailCollapsed] = useState(false);
  const [mobileOpen, setMobileOpen] = useState(false);

  // Bumped whenever a push event says the allocation data moved, so the staff
  // and admin screens reload without polling on a timer.
  const [realtimeNonce, setRealtimeNonce] = useState(0);
  // The admin's SLA modal. Held here rather than in the staff screen because it
  // has to appear over whatever the admin is currently looking at.
  const [slaPopup, setSlaPopup] = useState<{ message: string; alerts: SlaAlert[] } | null>(null);
  const slaDialogRef = useModalFocus<HTMLDivElement>(Boolean(slaPopup), () => setSlaPopup(null));
  // Candidates that arrived over the socket during this session, so the queue
  // can still mark them "new" long after the toast has faded.
  const [arrivedIds, setArrivedIds] = useState<Set<string>>(() => new Set());

  const [candidates, setCandidates] = useState<CandidateRecord[]>([]);
  const [candidateDataLoaded, setCandidateDataLoaded] = useState(false);
  const [candidateLoading, setCandidateLoading] = useState(true);
  // The first load arrives newest first. Until the rest of it is here, this is
  // how many there will be, and only a screen that says so may show the rows.
  const [candidatePartialTotal, setCandidatePartialTotal] = useState<number | null>(null);
  // A staff member's own queue, which is read on its own ahead of the rest.
  const [ownCandidatesLoaded, setOwnCandidatesLoaded] = useState(false);
  // The Overview's figures, which are small enough to come ahead of the list.
  const [overviewRows, setOverviewRows] = useState<OverviewRow[] | null>(null);
  const candidatesCompleteRef = useRef(false);
  const [candidateLoadError, setCandidateLoadError] = useState<string | null>(null);
  const [logs, setLogs] = useState<LogEntry[]>([]);
  const [toast, setToast] = useState<ToastState | null>(null);

  const openId = user ? location?.params.get("candidate") ?? null : null;
  const openMode: CandidateScreen["mode"] = location?.params.get("view") === "edit" ? "edit" : "profile";
  const openContext: CandidateReadContext | undefined =
    location?.params.get("via") === "job-orders" ? "job-orders" : undefined;
  const screen = useMemo<CandidateScreen | null>(
    () => (openId ? { mode: openMode, candidateId: openId, readContext: openContext } : null),
    [openContext, openId, openMode],
  );
  // The whole record for whichever candidate a screen is open on. Fetched per
  // candidate because the list no longer carries the full profile — and it has
  // to be the whole record before the editor may open, or a save would write
  // back the projection and erase every field the list left out.
  const [detail, setDetail] = useState<CandidateRecord | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [detailNonce, setDetailNonce] = useState(0);
  const [saving, setSaving] = useState(false);
  const [creationError, setCreationError] = useState<string | null>(null);
  const [candidateExtraction, setCandidateExtraction] = useState<CandidateExtractionState | null>(null);
  const [candidateEntryReset, setCandidateEntryReset] = useState(0);
  // Identifies the upload owned by the current signed-in session. Signing out
  // invalidates the id so a slow VeriIS response cannot notify the next user.
  const candidateExtractionRunRef = useRef(0);
  const [verifying, setVerifying] = useState(false);
  /** A staff verdict in flight, which locks the review screen's own buttons. */
  const [evaluating, setEvaluating] = useState(false);
  // Ids with a DELETE in flight — a second click must not fire a second request.
  const deletingRef = useRef<Set<string>>(new Set());

  const [syncing, setSyncing] = useState(false);
  // Reported by the Overview and Gmail Sync screens. Null means "not this
  // session" rather than "never" — the backend keeps no run history.
  const syncingRef = useRef(false);
  const bootLoggedRef = useRef(false);
  // When the list was last known to be current, so returning to the tab can
  // refresh a stale one without re-fetching a list that is seconds old.
  const lastRefreshRef = useRef(0);

  /** The only destinations this account is allowed to discover or open. */
  const reachableTabs = useMemo(
    () =>
      user
        ? new Set(
            navGroupsFor(user.role, user.pages).flatMap((group) =>
              group.items.map((item) => item.id),
            ),
          )
        : null,
    [user],
  );
  const canReadCandidates = reachableTabs?.has("candidates") ?? false;
  const canReadTasks = reachableTabs?.has("tasks") ?? false;
  const canReadInbox = reachableTabs?.has("inbox") ?? false;

  /**
   * Callbacks owed right now, for the rail's alert.
   *
   * Due and overdue only — a callback that is merely scheduled is not yet work
   * anybody is late on, and counting it would leave the badge permanently lit
   * and therefore unreadable. The figure is whatever `/tasks` returns for this
   * account, so a staff member's badge counts their own desk and an admin's
   * counts everybody's, with no second rule to keep in step.
   */
  const [taskAlerts, setTaskAlerts] = useState(0);
  /** Bumped whenever something may have changed what is outstanding. */
  const [taskNonce, setTaskNonce] = useState(0);

  useEffect(() => {
    // An account with no Tasks destination never reads the count; the badge is
    // suppressed where it is rendered rather than by zeroing it here, so this
    // effect only ever starts or stops the poll.
    if (!canReadTasks) return;
    let cancelled = false;
    const read = () => {
      listTasksAPI()
        .then((response) => {
          if (!cancelled) setTaskAlerts(response.counts.due + response.counts.overdue);
        })
        .catch(() => {
          // The rail is navigation. A count that will not load leaves the badge
          // as it was rather than putting an error in front of the menu.
        });
    };
    read();
    const timer = window.setInterval(read, 60_000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [canReadTasks, taskNonce]);

  /**
   * WhatsApp chats waiting on this account, for the rail's other alert: unread,
   * still open, and theirs or nobody's. Read again whenever the inbox says
   * something changed, a moment later so a burst of messages is one request.
   */
  const [inboxWaiting, setInboxWaiting] = useState(0);
  const [inboxNonce, setInboxNonce] = useState(0);
  const inboxTimer = useRef<number | null>(null);
  const refreshInboxSoon = useCallback(() => {
    if (inboxTimer.current) return;
    inboxTimer.current = window.setTimeout(() => {
      inboxTimer.current = null;
      setInboxNonce((nonce) => nonce + 1);
    }, 1200);
  }, []);

  useEffect(
    () => () => {
      if (inboxTimer.current) window.clearTimeout(inboxTimer.current);
    },
    [],
  );

  useEffect(() => {
    if (!canReadInbox) return;
    let cancelled = false;
    getInboxUnread()
      .then((response) => {
        if (!cancelled) setInboxWaiting(response.chats);
      })
      .catch(() => {
        // As with the task count: the badge stays as it was.
      });
    return () => {
      cancelled = true;
    };
  }, [canReadInbox, inboxNonce]);

  // The address is the page state. Native history updates keep this large
  // client workspace mounted, while Back/Forward changes the address and
  // therefore what is rendered, without a second copy in React state.
  const routeTab = navIdFromPath(pathname) ?? "overview";

  // A bookmarked route may be valid application-wide but unavailable to the
  // signed-in account. Render the role's safe landing page and correct the URL
  // without leaving the forbidden destination in browser history.
  useEffect(() => {
    if (!user || !reachableTabs) return;
    if (reachableTabs.has(routeTab)) return;
    const fallback = defaultNavFor(user.role, user.pages);
    navigate(navPath(fallback), { replace: true });
  }, [reachableTabs, routeTab, user]);

  // ---- helpers ---------------------------------------------------------- //
  /**
   * Two logs, and an entry belongs to exactly one of them. Anything scoped to a
   * candidate — viewed, edited, verified, deleted — is that person's history and
   * lives on their own activity screen. The dashboard's trace is reserved for
   * the pipeline and for record-level changes, so a few minutes of browsing
   * profiles no longer buries the sync it is there to show.
   */
  const log = useCallback((message: string, type: LogEntry["type"] = "info") => {
    setLogs((prev) => [...prev, logEntry(message, type)]);
  }, []);

  /** How many events each candidate has — the directory shows this on the row. */
  const showToast = useCallback((message: string, type: ToastType = "info") => {
    setToast({ message, type, key: Date.now() });
  }, []);

  /**
   * Record a user action in the dashboard trace and acknowledge it immediately.
   * Screens that already describe their create, update, delete and failure
   * outcomes through `onActivity` can therefore share the same popup feedback
   * without maintaining a second set of messages. A warning is an expected
   * destructive outcome (for example, "job order deleted"), not a failed
   * operation, so it uses the neutral toast treatment.
   */
  const announceActivity = useCallback(
    (message: string, type: LogEntry["type"] = "info") => {
      log(message, type);
      showToast(message, type === "warn" ? "info" : type);
    },
    [log, showToast],
  );

  /** Resolve an id to the person's name so the log reads like a sentence. */
  const nameOf = useCallback(
    (candidateId: string) => candidateNameOf(candidates.find((c) => c.id === candidateId)),
    [candidates],
  );

  const dismissToast = useCallback(() => setToast(null), []);

  /** The newest rows, while a first load is still fetching the others. */
  const showPartialCandidates = useCallback((data: DirectorySnapshot) => {
    // A complete list is never swapped for part of one.
    if (candidatesCompleteRef.current) return;
    setCandidates((current) => appendUnseen(data.items, current));
    setCandidatePartialTotal(data.total);
  }, []);

  const showAllCandidates = useCallback((data: DirectorySnapshot) => {
    candidatesCompleteRef.current = true;
    lastRefreshRef.current = Date.now();
    setCandidates(data.items);
    setCandidateDataLoaded(true);
    setCandidatePartialTotal(null);
    setOverviewRows(null);
    setCandidateLoadError(null);
  }, []);

  const refreshCandidates = useCallback(async () => {
    try {
      const data = await listAllCandidates(showPartialCandidates);
      showAllCandidates(data);
      return data.items;
    } catch (err) {
      setCandidateLoadError("Check your connection and try again. Your stored candidate records have not been changed.");
      log(err instanceof Error ? err.message : "Failed to fetch candidates from DB.", "error");
      // null, not []: callers that report the record count must not turn a
      // failed fetch into "0 records remaining".
      return null;
    } finally {
      setCandidateLoading(false);
    }
  }, [log, showAllCandidates, showPartialCandidates]);

  // ---- session ---------------------------------------------------------- //
  useEffect(() => {
    let active = true;
    const token = getToken();
    // Resolve through a promise even when there is no token, so every state
    // update happens in a callback rather than synchronously inside the effect.
    const check = token ? fetchMe() : Promise.reject(new Error("no session"));

    check.then(
      (me) => {
        if (!active) return;
        setUser(me);
        setChecking(false);
      },
      () => {
        // No token, or expired/tampered — api.ts has already cleared it.
        if (active) setChecking(false);
      },
    );

    return () => {
      active = false;
    };
  }, []);

  // Protected deep links never leave a signed-out visitor sitting on a CRM
  // URL. Collapse them to the single login address; successful authentication
  // then sends the account to its own permitted landing page.
  useEffect(() => {
    if (checking || user || pathname === "/") return;
    navigate("/", { replace: true });
  }, [checking, pathname, user]);

  const handleSignOut = useCallback(() => {
    candidateExtractionRunRef.current += 1;
    clearSession();
    setUser(null);
    setCandidates([]);
    candidatesCompleteRef.current = false;
    setCandidatePartialTotal(null);
    setOverviewRows(null);
    setOwnCandidatesLoaded(false);
    setCandidateDataLoaded(false);
    setCandidateLoading(true);
    setCandidateLoadError(null);
    setLogs([]);
    setCandidateExtraction(null);
    setCreationError(null);
    // Candidate history is deliberately NOT cleared: it is the record's audit
    // trail, not this session's scratch state, and the next sign-in should find
    // it intact.
    // So the next session opens with its own connect banner.
    bootLoggedRef.current = false;
    forgetRoutes();
    navigate("/", { replace: true });
  }, []);

  // ---- bootstrap -------------------------------------------------------- //
  useEffect(() => {
    if (!user || !canReadCandidates) return;
    let active = true;

    // A review queue is sorted by who has waited longest, so the newest rows
    // alone would show the wrong work. It is short: read it whole, first.
    if (user.role === "staff" && !candidatesCompleteRef.current) {
      const limit = 1000;
      beforeTheRest(listCandidates(limit, 0, false)).then(
        (own) => {
          if (!active || candidatesCompleteRef.current || own.items.length === limit) return;
          setCandidates((current) => appendUnseen(current, own.items));
          setOwnCandidatesLoaded(true);
        },
        // The whole directory is on its way and carries the same rows.
        () => undefined,
      );
    }

    if (user.pages?.includes("overview") && !candidatesCompleteRef.current) {
      beforeTheRest(getOverviewRowsAPI()).then(
        (rows) => {
          if (active && !candidatesCompleteRef.current) setOverviewRows(rows);
        },
        // Without them the page waits for the list, as it always did.
        () => undefined,
      );
    }

    listAllCandidates((data) => active && showPartialCandidates(data)).then(
      (data) => {
        if (!active) return;
        showAllCandidates(data);
        setCandidateLoading(false);
        // The connect banner is a once-per-session statement. A remount — a
        // dev fast-refresh, a re-run of this effect — was appending a second
        // identical pair, so the trace opened with the same two lines twice.
        if (bootLoggedRef.current) return;
        bootLoggedRef.current = true;
        setLogs((prev) => [
          ...prev,
          logEntry(
            `Connected to MongoDB Atlas — ${data.total} candidate record(s) loaded.`,
            "success",
          ),
          logEntry("Waiting for Gmail sync requests...", "info"),
        ]);
      },
      (err: unknown) => {
        if (!active) return;
        setCandidateLoading(false);
        setCandidateLoadError("Check your connection and try again. Your stored candidate records have not been changed.");
        if (bootLoggedRef.current) return;
        bootLoggedRef.current = true;
        setLogs((prev) => [
          ...prev,
          logEntry(
            `Backend unreachable: ${err instanceof Error ? err.message : String(err)}`,
            "error",
          ),
        ]);
      },
    );

    return () => {
      active = false;
    };
  }, [canReadCandidates, showAllCandidates, showPartialCandidates, user]);

  /**
   * The backstop refresh: slow, and only when someone is actually looking.
   *
   * A hidden tab is refreshed for nobody, so it is skipped entirely and caught
   * up the moment it comes back — but only if what it is holding has gone stale,
   * so flicking between tabs does not fire a request each time. A sync is
   * skipped too: it refreshes the list itself when it finishes, with a summary
   * of what it ingested.
   */
  useEffect(() => {
    if (!user || !canReadCandidates) return;

    const refreshIfIdle = () => {
      if (syncingRef.current) return;
      void refreshCandidates();
    };

    const interval = setInterval(() => {
      if (document.hidden) return;
      refreshIfIdle();
    }, BACKGROUND_REFRESH_MS);

    const onVisible = () => {
      if (document.hidden) return;
      if (Date.now() - lastRefreshRef.current < BACKGROUND_REFRESH_MS) return;
      refreshIfIdle();
    };
    document.addEventListener("visibilitychange", onVisible);

    return () => {
      clearInterval(interval);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [canReadCandidates, refreshCandidates, user]);

  /**
   * The destination actually shown, which is not always the one in state.
   *
   * A staff member signing in — or restoring a session last left on Overview —
   * holds a tab their rail no longer offers and the API refuses. Correcting it
   * is a derivation, not an effect: computing it here renders the right screen
   * on the first pass, where writing it back would render the wrong one first
   * and then correct itself a frame later.
   */
  const currentTab = useMemo(() => {
    if (!user || !reachableTabs) return routeTab;
    return reachableTabs.has(routeTab) ? routeTab : defaultNavFor(user.role, user.pages);
  }, [user, reachableTabs, routeTab]);
  const canReallocate = user?.role === "admin" || Boolean(user?.actions?.includes("reallocate-candidates"));
  // The recruitment transitions all sit behind `require_page("job-orders")`.
  const canMovePipeline = Boolean(user?.pages?.includes("job-orders"));

  // Reference data the recruitment panel needs to offer a destination, an
  // office and a new owner. Loaded once for the session rather than per
  // profile: it changes rarely, and re-fetching it every time a reviewer opens
  // a candidate would be three requests for data that has not moved.
  const [countries, setCountries] = useState<CountryRow[]>([]);
  const [offices, setOffices] = useState<Office[]>([]);
  const [staffRoster, setStaffRoster] = useState<StaffMember[]>([]);
  // The companies and associates a candidate can be submitted to, so the name
  // is picked from the Sourcing Hub rather than typed twice differently.
  const [partners, setPartners] = useState<SourcingClientRecord[]>([]);

  useEffect(() => {
    if (!user) return;
    let active = true;
    // Each is optional scenery: a reviewer without permission to reassign has
    // no use for them, and a failure here must not break the profile screen.
    void listCountriesAPI()
      .then(({ items }) => active && setCountries(items.filter((row) => row.active)))
      .catch(() => undefined);
    void fetchOffices()
      .then(({ items }) => active && setOffices(items))
      .catch(() => undefined);
    void listSourcingClientsAPI()
      .then(({ items }) => active && setPartners(items ?? []))
      .catch(() => undefined);
    if (canReallocate) {
      void listStaff(false)
        .then(({ items }) => active && setStaffRoster(items.filter((person) => person.active)))
        .catch(() => undefined);
    }
    return () => {
      active = false;
    };
  }, [user, canReallocate]);
  const usesCandidateData = canReadCandidates && ["overview", "candidates", "assigned-candidates", "staff"].includes(currentTab);
  // Three screens can be useful before the whole list is here. Everything else
  // counts across it, and part of a count is a wrong number.
  const candidateDataReady = candidateDataLoaded
    || (currentTab === "overview" && overviewRows !== null && candidatePartialTotal !== null)
    || (currentTab === "candidates" && candidatePartialTotal !== null)
    || (currentTab === "assigned-candidates" && user?.role === "staff" && ownCandidatesLoaded);
  const candidateDataBlocked = usesCandidateData && !candidateDataReady;

  /**
   * Whether this session gets a navigation rail.
   *
   * Derived from the rail's own contents rather than from the role, so a rail
   * can never appear with one item in it — if the destinations ever change,
   * this follows automatically.
   */
  const hasRail = useMemo(() => {
    const destinations = navGroupsFor(user?.role, user?.pages).flatMap((group) => group.items);
    return destinations.length >= 1;
  }, [user]);

  /**
   * Push events from `/ws`.
   *
   * The server has already decided what this user is allowed to be told — a
   * staff member only receives their own allocations, an admin only the SLA
   * alerts — so this switches on the event and does not re-check the role.
   *
   * An assignment refreshes the list because the new profile is not in it yet;
   * an SLA alert does not, because nothing about the candidate data changed.
   */
  const handleRealtime = useCallback(
    (event: RealtimeEvent) => {
      switch (event.type) {
        case "candidate_assigned": {
          showToast(event.message, "info");
          setRealtimeNonce((n) => n + 1);
          // Mark it as new so the queue can point at what just arrived; the
          // toast is gone in four seconds and the row has to still say so.
          setArrivedIds((current) => {
            const next = new Set(current);
            if (event.candidate?.id) next.add(event.candidate.id);
            return next;
          });
          if (canReadCandidates) void refreshCandidates();
          break;
        }
        // The admin's copy of the same moment. Without this, the person who
        // pressed Sync watched a poll run and was told nothing at all.
        case "candidate_ingested": {
          showToast(event.message, "success");
          setRealtimeNonce((n) => n + 1);
          if (canReadCandidates) void refreshCandidates();
          break;
        }
        // From the website: somebody applied again, or a query or an employer
        // request was given to this person (or, for an admin, to nobody).
        case "candidate_reapplied": {
          showToast(event.message, "info");
          setRealtimeNonce((n) => n + 1);
          if (canReadCandidates) void refreshCandidates();
          break;
        }
        case "general_query_assigned":
        case "employer_request_assigned": {
          showToast(event.message, "info");
          setRealtimeNonce((n) => n + 1);
          break;
        }
        case "sla_alert": {
          setSlaPopup({
            message: `${event.count} profile${event.count === 1 ? " is" : "s are"} beyond the ${
              event.threshold_hours
            }-hour review window.`,
            alerts: event.alerts,
          });
          setRealtimeNonce((n) => n + 1);
          break;
        }
        // WhatsApp. The Inbox screen keeps itself current from this same
        // socket; all the shell does is keep the rail's count honest, and say
        // so when a chat this person is handling gets a message while they are
        // on another page.
        case "inbox_message": {
          refreshInboxSoon();
          if (
            event.live &&
            event.message.direction === "in" &&
            currentTab !== "inbox" &&
            event.chat &&
            event.chat.assigned_to === user?.id
          ) {
            showToast(`New WhatsApp message from ${event.chat.name}`, "info");
          }
          break;
        }
        case "inbox_chat":
        case "inbox_number":
        case "inbox_history":
          refreshInboxSoon();
          break;
        // The socket came back: whatever it missed is not coming again.
        case "connected":
          if (canReadInbox) refreshInboxSoon();
          break;
        default:
          break;
      }
    },
    [canReadCandidates, canReadInbox, currentTab, refreshCandidates, refreshInboxSoon, showToast, user?.id],
  );

  const { status: realtimeStatus } = useRealtime(Boolean(user), handleRealtime);

  // ---- the open candidate ------------------------------------------------ //
  const openCandidateId = screen?.candidateId ?? null;
  const candidateReadContext = screen?.readContext;

  /**
   * Fetch the whole record for whichever candidate is open.
   *
   * Re-runs on `detailNonce`, which a save or a verify bumps: the id has not
   * changed, but what is stored under it has.
   */
  // Clearing the last screen's error — and the record itself when nothing is
  // open — is an adjustment to the id changing, not work to do afterwards.
  // Done from the effect it cost a committed render still showing the previous
  // state; done here the corrected values are what gets painted. The two
  // clearings differ deliberately: closing a candidate empties the record,
  // while opening a different one keeps the last one on screen until the new
  // record arrives, which is what it did before.
  const [detailFor, setDetailFor] = useState({ id: openCandidateId, nonce: detailNonce, context: candidateReadContext });
  if (detailFor.id !== openCandidateId || detailFor.nonce !== detailNonce || detailFor.context !== candidateReadContext) {
    setDetailFor({ id: openCandidateId, nonce: detailNonce, context: candidateReadContext });
    setDetailError(null);
    if (!openCandidateId || detailFor.context !== candidateReadContext) setDetail(null);
  }

  useEffect(() => {
    if (!openCandidateId) return;

    let active = true;

    getCandidate(openCandidateId, candidateReadContext).then(
      (record) => active && setDetail(record),
      (err: unknown) =>
        active &&
        setDetailError(
          err instanceof Error ? err.message : "Could not load this candidate.",
        ),
    );

    return () => {
      active = false;
    };
  }, [openCandidateId, detailNonce, candidateReadContext]);

  const handleNavigate = useCallback(
    (next: NavId, params = "") => {
      // Internal dashboard cards may suggest another destination. Treat them
      // exactly like the rail: if it was not granted, the click learns nothing
      // and opens nothing.
      if (!reachableTabs?.has(next)) return;
      // The page's plain address: whatever was open on it (a candidate, a job
      // order) is closed, and is one Back away.
      navigate(`${navPath(next)}${params}`);
      // Only when what is held has gone stale, on the same rule the
      // visibility handler above uses. Every click on Candidates used to
      // re-download the whole directory — megabytes of it on a real pool —
      // while the background timer was already keeping it current.
      if (next === "candidates" && Date.now() - lastRefreshRef.current >= BACKGROUND_REFRESH_MS) {
        void refreshCandidates();
      }
    },
    [reachableTabs, refreshCandidates],
  );

  /**
   * "Add staff" on the staff console.
   *
   * Creating a person is account work, so it happens where accounts live: this
   * carries the intent over to User Management and opens its create form there,
   * rather than duplicating a second, thinner create path on the staff screen.
   */
  const handleCreateStaff = useCallback(() => {
    handleNavigate("users", "?section=create");
  }, [handleNavigate]);

  // ---- pipeline run ----------------------------------------------------- //
  const runPipeline = useCallback(async () => {
    if (syncingRef.current) return;
    syncingRef.current = true;
    setSyncing(true);

    log("Step 1: Connecting to Gmail API & searching for unread candidate emails...", "info");
    await sleep(600);

    try {
      log("Step 2: Applying resume detection filter & score validation...", "info");
      await sleep(600);

      const summary = await runPollCycle();

      log(`Step 3: Fetched ${summary.fetched} email(s); reading attachments...`, "info");
      const didWork = summary.ingested_candidates > 0 || summary.processed > 0;

      // Report what the backend actually did, every outcome of it. The previous
      // version logged attachments only on a successful cycle and matched a
      // status ("failed") the API never sends, so a poll that failed on every
      // resume looked identical to a poll with nothing to do.
      let ignoredEmails = 0;
      let alreadyHandled = 0;
      for (const msgRes of summary.results ?? []) {
        if (msgRes.status === "suppressed") {
          log("[NOTICE] Email skipped — its candidate was deleted, so it is never re-ingested.", "warn");
          continue;
        }
        // A message the pipeline returned early on carries no attachment
        // results, and those early exits mean opposite things: an email with
        // nothing resume-like in it, versus one already ingested by an earlier
        // poll. Reporting both as "no resume attachment detected" made a
        // successful ingest look like the file had been rejected.
        // The backend always says *why* it returned early. Swallowing that
        // reason turned "your filename matched a blocklist word" into an
        // unexplained "no resume attachment detected", and a real candidate's
        // CV was dropped for days before anyone could see which rule did it.
        if (msgRes.attachments.length === 0) {
          if ((msgRes.reason ?? "").startsWith("already processed")) alreadyHandled += 1;
          else {
            ignoredEmails += 1;
            // log(`[NOTICE] Email ignored — ${msgRes.reason || "no reason given"}.`, "warn");
          }
          continue;
        }
        for (const att of msgRes.attachments) {
          const why = att.detail ? ` — ${att.detail}` : "";
          switch (att.status) {
            case "ingested":
              log(`[SUCCESS] '${att.filename}': parsed and saved to MongoDB Atlas${why}.`, "success");
              break;
            case "duplicate":
              // log(`[NOTICE] '${att.filename}': skipped${why || " — already ingested"}.`, "warn");
              break;
            case "suppressed":
              // log(`[NOTICE] '${att.filename}': skipped — previously deleted by a user.`, "warn");
              break;
            case "not_resume":
              // log(`[NOTICE] '${att.filename}': not usable as a resume${why}.`, "warn");
              break;
            case "error":
              log(`[ERROR] '${att.filename}': extraction failed${why}.`, "error");
              break;
            default:
              log(`[NOTICE] '${att.filename}': ${att.status}${why}.`, "warn");
          }
        }
      }
      if (ignoredEmails > 0) {
        log(`${ignoredEmails} email(s) ignored (reasons above).`, "info");
      }
      if (alreadyHandled > 0) {
        log(
          `${alreadyHandled} email(s) already ingested by an earlier poll — skipped, ` +
          "nothing was lost.",
          "info",
        );
      }

      if (didWork) {
        log("Step 4: Writing structured Candidate Profile to MongoDB Atlas collection 'candidates'...", "info");
        await sleep(700);
      }

      // A cycle that declined the lock did no work at all. Saying "no new
      // resumes found" there would be a lie — nothing was even looked at.
      if (summary.skipped_reason) {
        log(`[NOTICE] ${summary.skipped_reason}`, "warn");
        showToast("A sync is already running. Its results will appear shortly.", "info");
      } else {
        const parts = [
          `Fetched=${summary.fetched}`,
          `Ingested=${summary.ingested_candidates}`,
          `Skipped=${summary.skipped}`,
        ];
        if (summary.suppressed) parts.push(`Deleted-and-ignored=${summary.suppressed}`);
        if (summary.errors) parts.push(`Errors=${summary.errors}`);
        log(
          `[COMPLETE] Pipeline finished. ${parts.join(", ")}.`,
          summary.errors ? "warn" : "success",
        );

        if (summary.ingested_candidates > 0) {
          showToast(
            `Ingestion completed! Added ${summary.ingested_candidates} new candidate profile(s).`,
            "success",
          );
        } else {
          showToast("Sync completed. No new unread candidate resumes found in Gmail inbox.", "info");
        }
      }

      await refreshCandidates();
    } catch (err: unknown) {
      const message = err instanceof Error ? err.message : "Unknown error";
      log(`[ERROR] Inbound pipeline execution failed: ${message}`, "error");
      showToast("Failed to poll Gmail inbox.", "error");
    }

    await sleep(4000);
    setSyncing(false);
    syncingRef.current = false;
  }, [log, refreshCandidates, showToast]);

  // ---- candidate mutations ---------------------------------------------- //
  const handleSave = async (candidateId: string, profile: CandidateProfile) => {
    setSaving(true);
    // Read the name and the stored profile before the save lands — an edit can
    // rename the record, and the entry has to say what changed, which needs the
    // values as they were.
    const previousName = nameOf(candidateId);
    const previousProfile = candidates.find((c) => c.id === candidateId)?.profile;
    const nextName = profile.full_name?.trim() || previousName;
    const renamed = nextName !== previousName;

    try {
      const saved = await updateCandidateProfile(candidateId, profile);
      // A save can succeed with something to say — an email address another
      // candidate already holds is kept, but not used to match duplicates.
      if (saved.notice) showToast(saved.notice, "info");
      else showToast("Candidate profile updated successfully.", "success");
      appendCandidateLog(
        candidateId,
        renamed ? "Renamed" : "Edited",
        previousProfile
          ? summariseProfileChange(previousProfile, profile)
          : `Profile saved for ${nextName}.`,
        "success",
        user?.email,
      );
      await refreshCandidates();
      // Straight to the executive view of what was just saved, so the edit is
      // confirmed by the record itself rather than by a toast alone — re-read
      // from the API, because what is stored under this id has just changed.
      setDetailNonce((n) => n + 1);
      // Only if the editor is still what is open: a slow save must not pull the
      // reader back from wherever they have gone since.
      const params = new URLSearchParams(window.location.search);
      if (params.get("candidate") === candidateId && params.get("view") === "edit") {
        returnTo(hrefWith({ view: null }));
      }
    } catch (err) {
      const message = err instanceof Error ? err.message : "Connection error saving profile.";
      // The reason, not just the fact: "Failed to save" alone left a reviewer
      // with an edit they could neither save nor understand.
      showToast(`Could not save the profile — ${message}`, "error");
      appendCandidateLog(candidateId, "Failed", `Save failed — ${message}`, "error", user?.email);
    } finally {
      setSaving(false);
    }
  };

  const handleCreateCandidate = async (files: CandidateUploadFiles) => {
    if (candidateExtraction?.status === "extracting") return;
    const runId = candidateExtractionRunRef.current + 1;
    const displayName = files.resume?.name || files.full_name || "Manual candidate";
    const hasDocuments = Boolean(files.resume || files.aadhaar?.length || files.passport?.length);
    candidateExtractionRunRef.current = runId;
    setCreationError(null);
    setCandidateExtraction({
      status: "extracting",
      filename: displayName,
      title: hasDocuments ? "VeriIS extracting" : "Creating candidate",
      detail: hasDocuments
        ? "The documents are queued or being extracted. You can continue working."
        : "The candidate is being added. You can continue working.",
    });
    showToast(hasDocuments ? "Candidate extraction started." : "Candidate creation started.", "info");
    try {
      const result = await uploadCandidateDocuments(files);
      if (candidateExtractionRunRef.current !== runId) return;
      const created = result.candidate;
      setCandidateExtraction({
        status: "complete",
        filename: displayName,
        title: `${candidateNameOf(created)} is ready`,
        detail: hasDocuments
          ? "Extraction finished. Open the completed candidate profile."
          : "Candidate created. Open the completed profile.",
        candidateId: created.id,
      });
      setCandidateEntryReset((nonce) => nonce + 1);
      setRealtimeNonce((nonce) => nonce + 1);
      void refreshCandidates();
      const creationDetail = result.processed.length
        ? `Candidate created from ${result.processed.join(", ")} using VeriIS.`
        : `Candidate created manually${files.job_title ? ` for ${files.job_title}` : ""}.`;
      appendCandidateLog(created.id, "Created", creationDetail, "success", user?.email);
      log(`Added candidate: ${candidateNameOf(created)}.`, "success");
      const identityNames = result.processed.filter((item) => item !== "resume");
      const identityCopy = identityNames.length
        ? ` ${identityNames.map((item) => item === "aadhaar" ? "Aadhaar" : "passport").join(" and ")} extracted.`
        : "";
      showToast(`${hasDocuments ? "Candidate extracted" : "Candidate created"} successfully.${identityCopy}`, "success");
    } catch (err) {
      if (candidateExtractionRunRef.current !== runId) return;
      const message = err instanceof Error ? err.message : "Could not add the candidate.";
      setCreationError(message);
      setCandidateExtraction({
        status: "error",
        filename: displayName,
        title: hasDocuments ? "Extraction needs attention" : "Candidate was not created",
        detail: message,
      });
      showToast(message, "error");
    }
  };

  const handleVerify = async (candidateId: string) => {
    setVerifying(true);
    const who = nameOf(candidateId);
    try {
      await verifyCandidate(candidateId);
      showToast("Candidate marked as verified.", "success");
      appendCandidateLog(candidateId, "Verified", `Profile marked as verified.`, "success", user?.email);
      // The open screen stays open; re-reading the record is what flips the
      // status badge to Verified in place.
      setDetailNonce((n) => n + 1);
      await refreshCandidates();
    } catch (err) {
      const message = err instanceof Error ? err.message : "Connection error verifying candidate.";
      showToast("Failed to verify candidate.", "error");
      appendCandidateLog(
        candidateId,
        "Failed",
        `Verification failed for ${who} — ${message}`,
        "error",
        user?.email,
      );
    } finally {
      setVerifying(false);
    }
  };

  const handleUnverify = async (candidateId: string) => {
    setVerifying(true);
    const who = nameOf(candidateId);
    try {
      await unverifyCandidate(candidateId);
      showToast("Candidate returned to the review queue.", "success");
      appendCandidateLog(
        candidateId,
        "Unverified",
        "Profile returned to the review queue.",
        "warn",
        user?.email,
      );
      setDetailNonce((n) => n + 1);
      await refreshCandidates();
    } catch (err) {
      const message = err instanceof Error ? err.message : "Connection error unverifying candidate.";
      showToast("Failed to unverify candidate.", "error");
      appendCandidateLog(
        candidateId,
        "Failed",
        `Unverify failed for ${who} — ${message}`,
        "error",
        user?.email,
      );
    } finally {
      setVerifying(false);
    }
  };

  const handleDeleteCandidate = async (candidateId: string) => {
    if (deletingRef.current.has(candidateId)) return;
    deletingRef.current.add(candidateId);
    // Resolved up front: once the record is gone the name cannot be looked up.
    const who = nameOf(candidateId);
    try {
      await deleteCandidateAPI(candidateId);
      showToast("Candidate permanently deleted from MongoDB Atlas.", "success");
      dropCandidateLogs(candidateId);
      if (new URLSearchParams(window.location.search).get("candidate") === candidateId) {
        returnTo(hrefWith(CANDIDATE_PARAMS));
      }
      const remaining = await refreshCandidates();
      // The deletion is reported on the dashboard trace, not in the candidate's
      // own history, which has just been dropped along with the record. It also
      // changes the count the trace opened with ("… N candidate record(s)
      // loaded"), so without this the trace shows a stale total and never says
      // why it changed.
      log(
        remaining
          ? `Deleted profile: ${who} — ${remaining.length} candidate record(s) remaining.`
          : `Deleted profile: ${who} — removed from MongoDB Atlas.`,
        "warn",
      );
    } catch (err) {
      const message = err instanceof Error ? err.message : "Connection error deleting candidate.";
      showToast("Failed to delete candidate.", "error");
      // The record survived, so its own history is still reachable and is where
      // the reason belongs — and on the dashboard trace, where the user is
      // watching the count that did not change.
      appendCandidateLog(candidateId, "Failed", `Delete failed — ${message}`, "error", user?.email);
      log(`Failed to delete ${who}: ${message}`, "error");
    } finally {
      deletingRef.current.delete(candidateId);
    }
  };

  // ---- candidate screens -------------------------------------------------- //
  /**
   * Open a candidate over the page the reader is on, so Back is that page.
   * `replace` is for moving along a queue: Back from the fifth profile of a run
   * is the queue, not the fourth profile.
   */
  const openScreen = (
    mode: CandidateScreen["mode"],
    candidateId: string,
    readContext?: CandidateReadContext,
    replace = false,
  ) => navigate(candidateHref(candidateId, mode, readContext), { replace });

  /**
   * Open a candidate's full screen — profile and, for staff, the verdict form.
   *
   * The single entry point for both roles and every route in: a queue row, the
   * eye icon, "Review next", a notification. A staff member's first open also
   * stops that profile's SLA clock, which is why the stamp lives here rather
   * than in the queue — this is the moment the résumé is actually on screen.
   */
  const handleOpenCandidate = (candidate: CandidateRecord, readContext?: CandidateReadContext, replace = false) => {
    openScreen("profile", candidate.id, readContext, replace);
    appendCandidateLog(candidate.id, "Viewed", `Executive profile opened.`, "info", user?.email);

    if (user?.role !== "staff" || candidate.assigned_staff_id !== user.id) return;
    void markCandidateViewed(candidate.id)
      // A first view changes the queue's counts and its SLA colouring, so the
      // list behind the screen has to be re-read. A repeat open changes
      // nothing and is not worth a request's worth of refresh.
      .then((result) => result.first_view && void refreshCandidates())
      .catch(() => {
        // Losing the stamp costs an SLA row its stop-clock; it must not stop
        // the reviewer reading the profile that is already on screen.
      });
  };

  const handleEditCandidate = (candidate: CandidateRecord) => {
    openScreen("edit", candidate.id, screen?.readContext);
    appendCandidateLog(candidate.id, "Opened editor", `Edit screen opened.`, "info", user?.email);
  };

  const handleAddCandidate = () => {
    setCreationError(null);
    handleNavigate("candidate-entry");
  };

  /** The page underneath the open candidate. */
  const closeScreen = () => returnTo(hrefWith(CANDIDATE_PARAMS));
  /** The screen's Back button: wherever the reader came from. */
  const leaveScreen = () => goBack(hrefWith(CANDIDATE_PARAMS));

  /**
   * The profile a reviewer should see next, excluding whatever is on screen:
   * the unopened one closest to its deadline, and once nothing is unopened,
   * the opened one that has waited longest for a verdict.
   *
   * It used to be unopened profiles only. A reviewer working through
   * "Pending review" — every profile opened, none judged — therefore never
   * had a next, and every profile offered "Save & finish" instead.
   *
   * Read from the same list the queue sorts, so "Save & next" and the queue's
   * own "Review next" always agree about what is most urgent.
   */
  const nextInQueue = useMemo(() => {
    if (user?.role !== "staff") return null;
    const waiting = candidates.filter(
      (candidate) => candidate.assigned_staff_id === user.id
        && (candidate.evaluation_status ?? "pending") === "pending"
        && candidate.id !== screen?.candidateId,
    );
    if (waiting.length === 0) return null;
    const since = (candidate: CandidateRecord) =>
      new Date(candidate.assigned_at ?? candidate.created_at).getTime();
    // Unopened first — their SLA clock is still running — then oldest
    // allocation first, which is the one nearest (or furthest past) the window.
    return waiting.reduce((best, candidate) => {
      const unopened = Number(!candidate.viewed_at) - Number(!best.viewed_at);
      if (unopened !== 0) return unopened > 0 ? candidate : best;
      return since(candidate) < since(best) ? candidate : best;
    });
  }, [candidates, screen?.candidateId, user]);

  /**
   * Record a verdict from the review screen, and optionally move straight on.
   *
   * `advance` swaps the candidate under a mounted screen rather than closing
   * and reopening one, so a reviewer working a queue never watches the shell
   * unmount between profiles. When there is nothing left to advance to it
   * closes, which is the honest end of the run.
   */
  /**
   * A pipeline transition succeeded, so re-read what the server now holds.
   *
   * Bumping the detail nonce is the established way this page refreshes an open
   * profile (see `handleVerify`): the record returned by the transition is
   * authoritative, but the list behind the screen has moved too — a candidate
   * who accepted an offer has just left the matchable pool — so both are
   * refreshed rather than patching one and letting the other drift.
   */
  const handleRecruitmentChanged = useCallback(() => {
    setDetailNonce((n) => n + 1);
    void refreshCandidates();
  }, [refreshCandidates]);

  const handleSaveEvaluation = async (
    candidateId: string,
    verdict: Verdict,
    advance: boolean,
    complete = false,
  ) => {
    setEvaluating(true);
    // Read before the save: `nextInQueue` is derived from a list this save is
    // about to change, and after the refresh the profile just judged is no
    // longer waiting — so the "next" computed afterwards could be a different
    // one from the button the reviewer actually pressed.
    const following = advance ? nextInQueue : null;
    try {
      await evaluateCandidate(candidateId, {
        status: verdict.status,
        score: verdict.score,
        // The API keeps the established `notes` key for compatibility; in the
        // reviewer-facing language this is the candidate's staff remarks.
        notes: verdict.remarks,
      });
      appendCandidateLog(
        candidateId,
        "Evaluated",
        `Recorded as ${verdict.status}${verdict.score ? ` · ${verdict.score} of 5` : ""}.`,
        "success",
        user?.email,
      );
      if (complete) {
        // "Save & complete": the verdict is stored first, so the review is only
        // ever completed with the remarks that were just written.
        await verifyCandidate(candidateId);
        appendCandidateLog(candidateId, "Verified", "Review completed.", "success", user?.email);
      }
      await refreshCandidates();
      // The task list is every candidate whose verdict is "callback". This save
      // may have just moved one off it — or onto it — so the rail's count and
      // an open Tasks screen are re-read now instead of up to a minute later.
      setTaskNonce((nonce) => nonce + 1);

      if (following) {
        showToast(`Saved. Opening ${candidateNameOf(following)}.`, "success");
        handleOpenCandidate(following, undefined, true);
      } else {
        showToast(
          complete ? "Saved and review completed." : advance ? "Saved — nothing else is waiting." : "Evaluation saved.",
          "success",
        );
        if (advance) closeScreen();
        else setDetailNonce((n) => n + 1);
      }
    } catch (err) {
      const message = err instanceof Error ? err.message : "Could not save the evaluation.";
      showToast(message, "error");
      appendCandidateLog(candidateId, "Failed", `Evaluation failed — ${message}`, "error", user?.email);
    } finally {
      setEvaluating(false);
    }
  };

  /** Search results and notifications open profiles without requiring queue membership. */
  const handleOpenCandidateById = (candidateId: string) => {
    if (!reachableTabs?.has("candidates")) return;
    const candidate = candidates.find((record) => record.id === candidateId);
    if (candidate) {
      handleOpenCandidate(candidate);
    } else {
      openScreen("profile", candidateId);
    }
  };

  /**
   * The record the open screen is showing, and only once it is the *whole*
   * record for that candidate — a detail still in flight, or one left over from
   * the previously open candidate, resolves to null and the screen waits.
   */
  const screenCandidate =
    screen && detail && detail.id === screen.candidateId
      ? detail
      : null;
  const ownsCandidate = Boolean(
    screenCandidate && (user?.role !== "staff" || screenCandidate.assigned_staff_id === user.id),
  );
  const canReviewCandidate = canReadCandidates && ownsCandidate;
  const candidateBackLabel = screen ? `Back to ${placeName(location?.from ?? hrefWith(CANDIDATE_PARAMS))}` : "Back";

  const meta = screen ? CANDIDATE_SCREEN_META[screen.mode] : NAV_META[currentTab];

  /** A staff member reading a candidate: the one screen that gets no page head. */
  const isStaffReview = user?.role === "staff" && screen?.mode === "profile";

  /**
   * The CV and attachments panel, shared by the profile and the editor.
   *
   * Uploading follows the profile-edit rule exactly — an administrator, or the
   * staff member the candidate is allocated to — because the server applies
   * the same one. Everyone who can read the profile can download.
   */
  const documentsPanel = screenCandidate ? (
    <CandidateDocuments
      candidate={screenCandidate}
      readContext={candidateReadContext}
      canManage={canReviewCandidate}
      isAdmin={user?.role === "admin"}
      currentUserId={user?.id}
      onToast={showToast}
      onChanged={(summary) => {
        appendCandidateLog(screenCandidate.id, "Documents", summary, "success", user?.email);
        setDetailNonce((n) => n + 1);
        void refreshCandidates();
      }}
    />
  ) : null;

  // Screens that draw their own title row. The dashboard's header carries the
  // window it is showing and the controls that change it, and the candidates
  // pool carries its own title, subtitle and the date range, add and export
  // controls — so for both, the generic eyebrow/title/subtitle block above
  // would be a second heading for the same page, and the one without the
  // controls.
  const ownsItsHeader =
    !screen &&
    ["overview", "candidates", "assigned-candidates", "candidate-entry", "attendance", "payroll", "staff", "users", "data-management", "mapping-candidates", "call-tracking", "inbox", "configuration"].includes(
      currentTab,
    );

  if (checking && pathname !== "/") {
    return (
      <div className="app-boot">
        <span className="app-boot-spinner" />
      </div>
    );
  }

  // `/` is always the sign-in screen, even when a previous session token is
  // still valid. The CRM itself begins at `/overview` after authentication.
  if (pathname === "/" || !user) {
    return (
      <LoginScreen
        onSuccess={(u) => {
          setUser(u);
          const landing = defaultNavFor(u.role, u.pages);
          navigate(navPath(landing), { replace: true });
        }}
      />
    );
  }

  return (
    <div
      className={`app-shell ${railCollapsed ? "is-collapsed" : ""} ${hasRail ? "" : "is-railless"}`}
    >
      <a className="skip-link" href="#workspace-content">Skip to main content</a>
      <TopBar
        user={user}
        syncing={syncing}
        realtime={realtimeStatus}
        realtimeNonce={realtimeNonce}
        hasRail={hasRail}
        candidates={canReadCandidates ? candidates : []}
        candidatesLoading={candidateLoading && canReadCandidates}
        onNavigate={handleNavigate}
        onOpenCandidate={canReadCandidates ? handleOpenCandidateById : undefined}
        candidateExtraction={candidateExtraction}
        onOpenCandidateExtraction={
          candidateExtraction?.status === "complete" && candidateExtraction.candidateId
            ? () => handleOpenCandidateById(candidateExtraction.candidateId as string)
            : candidateExtraction?.status === "error"
              ? () => handleNavigate("candidate-entry")
              : undefined
        }
        onDismissCandidateExtraction={() => setCandidateExtraction(null)}
        onSync={runPipeline}
        onToggleRail={() => setMobileOpen((open) => !open)}
        onOpenProfile={() => handleNavigate("settings")}
        onSignOut={handleSignOut}
      />

      <div className="app-body">
        {/* Accounts with more than one reachable destination keep the rail;
            a tightly restricted account can still use the compact top bar. */}
        {hasRail && (
          <Sidebar
            activeId={currentTab}
            collapsed={railCollapsed}
            mobileOpen={mobileOpen}
            user={user}
            alerts={{ tasks: canReadTasks ? taskAlerts : 0, inbox: canReadInbox ? inboxWaiting : 0 }}
            onNavigate={handleNavigate}
            onToggleCollapse={() => setRailCollapsed((open) => !open)}
            onCloseMobile={() => setMobileOpen(false)}
          />
        )}

        <main id="workspace-content" className="workspace" tabIndex={-1}>
          <div className="db-page">
            {/* Every destination opens the same way, the staff workspace
                included. It used to be excepted here on the grounds that it
                carried its own header; it does not, so the screen began at a
                row of buttons with nothing naming it.

                The one exception is the reviewer's own candidate screen. That
                screen is a candidate — their name, their photo-sized monogram,
                their résumé — and a page title above it saying "Executive
                Profile" was a second heading competing with the one that
                matters. The chrome there is the bar's pulse and bell, and
                nothing else. */}
            {!isStaffReview && !ownsItsHeader && (
              <header className="db-page-head">
                <div>
                  <span className="db-eyebrow">{meta.eyebrow}</span>
                  <h1 className="db-title">{meta.title}</h1>
                  <p className="db-subtitle">{meta.subtitle}</p>
                </div>
              </header>
            )}

            {/* A candidate screen owns the whole workspace while it is open.
                Nothing is layered over anything else — the profile, the editor
                and the activity log are three destinations, not three modes of
                one. */}
            {/* Admins and staff can both record candidate remarks and a verdict.
                Staff additionally get the queue-oriented Save & next action. */}
            {screenCandidate && screen?.mode === "profile" && (
              <CandidateProfileScreen
                // Identity, not just data: "Save & next" swaps the candidate
                // without unmounting the screen, and the verdict controls hold
                // draft state seeded from the record. Keying on the id makes a
                // different candidate a different component, so no reviewer
                // ever sees the previous one's notes in the box.
                key={`${candidateReadContext ?? "candidates"}:${screenCandidate.id}`}
                candidate={screenCandidate}
                verifying={verifying}
                onBack={leaveScreen}
                backLabel={candidateBackLabel}
                readContext={candidateReadContext}
                onEdit={canReviewCandidate ? () => handleEditCandidate(screenCandidate) : undefined}
                // Completing a review now happens from the verdict panel ("Save &
                // complete"); only admins can take a completed review back.
                onUnverify={user?.role === "admin" ? handleUnverify : undefined}
                evaluation={canReviewCandidate ? {
                  saving: evaluating,
                  allowAdvance: user?.role === "staff" && candidateReadContext !== "job-orders",
                  nextName: nextInQueue ? candidateNameOf(nextInQueue) : null,
                  onSave: (verdict, advance, complete) =>
                    void handleSaveEvaluation(screenCandidate.id, verdict, advance, complete),
                } : undefined}
                documents={documentsPanel}
                // The calls endpoint is a Candidates-page read; a reader who
                // came in through a job order without that page sees no panel.
                callbackPanel={canReadCandidates ? (
                  <CandidateCallback
                    candidateId={screenCandidate.id}
                    candidateName={candidateNameOf(screenCandidate)}
                    phone={screenCandidate.profile?.phone}
                    canEdit={canReviewCandidate}
                    onToast={showToast}
                    onChanged={() => {
                      // A closed no-answer call back sends the verdict back to
                      // pending, and the Callbacks count moves either way.
                      setTaskNonce((nonce) => nonce + 1);
                      handleRecruitmentChanged();
                    }}
                  />
                ) : undefined}
                recruitment={
                  <RecruitmentPanel
                    candidate={screenCandidate}
                    // The pipeline endpoints are gated on the `job-orders`
                    // page, so an account without it is shown the state and
                    // not the controls — rather than buttons whose only
                    // possible outcome is a 404.
                    canManage={canMovePipeline && ownsCandidate}
                    canReassign={canReallocate}
                    countries={countries}
                    offices={offices}
                    staff={staffRoster}
                    partners={partners}
                    onToast={showToast}
                    onChanged={handleRecruitmentChanged}
                  />
                }
              />
            )}

            {screenCandidate && screen?.mode === "edit" && (
              <CandidateEditScreen
                candidate={screenCandidate}
                saving={saving}
                verifying={verifying}
                onBack={leaveScreen}
                backLabel={candidateBackLabel}
                onSave={handleSave}
                onVerify={user?.role === "admin" ? handleVerify : undefined}
                onUnverify={user?.role === "admin" ? handleUnverify : undefined}
                documents={documentsPanel}
              />
            )}

            {/* The record is fetched when the screen opens, so there is a
                moment with nothing to show — and, if it cannot be fetched, no
                screen to show at all. Neither may fall through to the
                directory: that would read as "the candidate is gone". */}
            {screen && !screenCandidate && (
              <section className="db-card">
                {detailError ? (
                  <>
                    <h3 className="db-card-title">Could not open this candidate</h3>
                    <p className="db-card-sub">{detailError}</p>
                    <button type="button" className="db-btn" onClick={leaveScreen}>
                      {candidateBackLabel}
                    </button>
                  </>
                ) : (
                  <span className="app-boot-spinner" />
                )}
              </section>
            )}

            {!screen && usesCandidateData && (candidateDataBlocked || candidateLoadError) && (
              <section className="candidate-data-state">
                {candidateDataBlocked && <h1 className="ds-head-title">{meta.title}</h1>}
                <div className={`db-card db-feedback ${candidateLoading ? "is-loading" : "is-error"}`} role="status" aria-live="polite">
                  <span className={candidateLoading ? "app-boot-spinner" : "db-feedback-icon"} aria-hidden="true">
                    {!candidateLoading && <AlertTriangle size={20} />}
                  </span>
                  <div>
                    <strong>{candidateLoading ? "Loading candidate records…" : candidateDataLoaded ? "Candidate data could not be refreshed" : "Could not load candidate records"}</strong>
                    <span>{candidateLoading ? "Please wait while your workspace loads." : candidateDataLoaded ? "Showing the last loaded records. Retry to get the latest data." : candidateLoadError}</span>
                  </div>
                  {!candidateLoading && <button type="button" className="db-btn" onClick={() => { setCandidateLoading(true); void refreshCandidates(); }}>Retry</button>}
                </div>
                {candidateDataBlocked && candidateLoading && (
                  <div className="candidate-data-skeleton" aria-hidden="true">
                    {[0, 1, 2].map((item) => <div key={item} className="dash-skel" />)}
                  </div>
                )}
              </section>
            )}

            {!screen && !candidateDataBlocked && (
              <>
                {currentTab === "overview" && (
                  <OverviewScreen
                    candidates={candidateDataLoaded ? candidates : overviewRows ?? candidates}
                    profiles={candidates}
                    profilesLoading={!candidateDataLoaded}
                    logs={logs}
                    onNavigate={handleNavigate}
                    onOpenCandidate={handleOpenCandidate}
                  />
                )}

                {currentTab === "sourcing" && <SourcingHub onActivity={announceActivity} />}

                {currentTab === "b2b-enquiries" && <B2BEnquiries onActivity={announceActivity} canReassign={user.role !== "staff"} isAdmin={user.role === "admin"} />}

                {currentTab === "general-queries" && (
                  <GeneralQueries canDelete={user.role === "admin"} onActivity={announceActivity} />
                )}

                {currentTab === "data-management" && <DataManagementScreen onActivity={announceActivity} />}

                {currentTab === "candidate-entry" && (
                  <CandidateUploadScreen
                    key={candidateEntryReset}
                    saving={candidateExtraction?.status === "extracting"}
                    error={creationError}
                    onSubmit={(files) => void handleCreateCandidate(files)}
                  />
                )}

                {currentTab === "users" && (
                  <UserManagementScreen
                    onActivity={announceActivity}
                    currentUserId={user?.id}
                    onUserUpdated={(updated) => setUser((current) => current?.id === updated.id
                      ? { ...current, email: updated.email, name: updated.name }
                      : current)}
                  />
                )}

                {currentTab === "candidates" && (
                  <CandidatesView
                    candidates={candidates}
                    loadingTotal={candidateDataLoaded ? null : candidatePartialTotal}
                    canReallocate={canReallocate}
                    onAddCandidate={handleAddCandidate}
                    onOpenCandidate={handleOpenCandidate}
                    onEditCandidate={handleEditCandidate}
                    canEditCandidate={(candidate) => user.role !== "staff" || candidate.assigned_staff_id === user.id}
                    onDeleteCandidate={user.role === "admin" ? handleDeleteCandidate : undefined}
                    onAssignmentChanged={() => void refreshCandidates()}
                    onToast={showToast}
                  />
                )}

                {currentTab === "staff" && (
                  <AdminStaffManagement
                    candidates={candidates}
                    canReallocate={canReallocate}
                    refreshNonce={realtimeNonce}
                    onToast={showToast}
                    onCandidatesChanged={() => void refreshCandidates()}
                    onOpenCandidate={handleOpenCandidate}
                    onCreateStaff={
                      reachableTabs?.has("users") ? handleCreateStaff : undefined
                    }
                  />
                )}

                {currentTab === "assigned-candidates" && (
                  user?.role === "staff" ? (
                    <StaffDashboard
                      candidates={candidates.filter((candidate) => candidate.assigned_staff_id === user.id)}
                      arrivedIds={arrivedIds}
                      onToast={showToast}
                      onOpenCandidate={handleOpenCandidate}
                    />
                  ) : (
                    <CandidatesView
                      assignedOnly
                      assignedToUserId={user.id}
                      candidates={candidates}
                      canReallocate={canReallocate}
                      onAddCandidate={handleAddCandidate}
                      onOpenCandidate={handleOpenCandidate}
                      onEditCandidate={handleEditCandidate}
                      onDeleteCandidate={user.role === "admin" ? handleDeleteCandidate : undefined}
                      onAssignmentChanged={() => void refreshCandidates()}
                      onToast={showToast}
                    />
                  )
                )}

                {currentTab === "tasks" && (
                  <TasksScreen
                    refreshNonce={taskNonce}
                    onOpenCandidate={canReadCandidates ? handleOpenCandidateById : undefined}
                    onToast={showToast}
                    onChanged={() => {
                      setTaskNonce((nonce) => nonce + 1);
                      void refreshCandidates();
                    }}
                  />
                )}

                {currentTab === "attendance" && (
                  <AttendanceScreen user={user} onToast={showToast} />
                )}

                {currentTab === "payroll" && <PayrollScreen user={user} onToast={showToast} />}

                {currentTab === "call-tracking" && user.role === "admin" && (
                  <CallTrackingScreen
                    onOpenCandidate={canReadCandidates ? handleOpenCandidateById : undefined}
                    onToast={showToast}
                  />
                )}

                {currentTab === "inbox" && (
                  <InboxScreen
                    user={user}
                    candidates={canReadCandidates ? candidates : []}
                    onOpenCandidate={canReadCandidates ? handleOpenCandidateById : undefined}
                    onToast={showToast}
                  />
                )}

                {currentTab === "configuration" && user.role === "admin" && (
                  <ConfigurationScreen onToast={showToast} />
                )}

                {currentTab === "settings" && (
                  <SettingsScreen user={user} onSignOut={handleSignOut} />
                )}
              </>
            )}

            {/* Preserve the selected order and matching filters while reading
                a candidate, so both Back buttons return to that exact order. */}
            {currentTab === "job-orders" && (
              <div hidden={Boolean(screen)}>
                <JobOrders
                  candidates={candidateDataLoaded ? candidates : NO_CANDIDATES}
                  refreshKey={detailNonce}
                  onActivity={announceActivity}
                  onOpenCandidate={(candidate) => handleOpenCandidate(candidate, "job-orders")}
                />
              </div>
            )}

            {/* Kept mounted behind an open profile for the same reason: Back
                returns to the same filters, page and open job-order group. */}
            {currentTab === "mapping-candidates" && (
              <div hidden={Boolean(screen)}>
                <MappingCandidatesScreen
                  role={user.role}
                  refreshKey={realtimeNonce}
                  onToast={showToast}
                  onOpenProfile={canReadCandidates ? handleOpenCandidateById : undefined}
                />
              </div>
            )}
          </div>
        </main>
      </div>

      {/* The SLA alert is a modal rather than a toast on purpose: it reports
          that someone has stopped working on something, which is not a message
          that should be allowed to time out unread. */}
      {slaPopup && (
        <div className="modal-overlay active" onClick={() => setSlaPopup(null)}>
          <div
            className="modal-container is-narrow"
            ref={slaDialogRef}
            tabIndex={-1}
            role="alertdialog"
            aria-modal="true"
            aria-label="Overdue reviews"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="modal-header">
              <div>
                <h3 className="modal-title">Profiles past the review window</h3>
                <p className="modal-subtitle">{slaPopup.message}</p>
              </div>
              <button
                type="button"
                className="modal-close"
                onClick={() => setSlaPopup(null)}
                aria-label="Dismiss"
              >
                ×
              </button>
            </div>
            <div className="modal-body">
              <div className="sla-list">
                {slaPopup.alerts.slice(0, 8).map((alert) => (
                  <div key={alert.candidate_id} className="sla-row">
                    <span className="sla-hours">{Math.round(alert.hours_overdue)}h</span>
                    <div className="sla-body">
                      <span className="sla-name">{alert.full_name ?? alert.candidate_name}</span>
                      <span className="sla-meta">
                        {alert.assigned_staff_name} ·{" "}
                        {alert.reason === "unviewed" ? "never opened" : "opened, not evaluated"}
                      </span>
                    </div>
                  </div>
                ))}
                {slaPopup.alerts.length > 8 && (
                  <p className="db-card-sub">and {slaPopup.alerts.length - 8} more.</p>
                )}
              </div>
            </div>
            <div className="modal-footer">
              <button
                type="button"
                className="modal-cancel-btn"
                onClick={() => setSlaPopup(null)}
              >
                Dismiss
              </button>
              <button
                type="button"
                className="modal-submit-btn"
                onClick={() => {
                  setSlaPopup(null);
                  handleNavigate("staff");
                }}
              >
                Review workload
              </button>
            </div>
          </div>
        </div>
      )}

      <Toast toast={toast} onDismiss={dismissToast} />
      <ConfirmHost />
    </div>
  );
}
