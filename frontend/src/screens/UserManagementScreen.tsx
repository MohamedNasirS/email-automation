"use client";

/**
 * Accounts, and which pages each of them can reach.
 *
 * Two things an admin does here, which is why the screen has two sections
 * rather than one list with a form bolted on: create a user, and decide what an
 * existing user sees.
 *
 * The one idea worth stating on the screen itself, because it is the thing
 * people get wrong about permission systems: **a grant adds a page and does not
 * widen the data behind it.** Ticking "Candidates" for a staff account puts the
 * candidates screen on their rail; it does not show them anybody else's
 * candidates, because that restriction lives in the API's own scoping and not
 * in this menu. An admin who believes otherwise will either grant too little
 * and field complaints, or grant freely and assume they have leaked the
 * database. Neither is true, so the screen says so.
 */

import { useCallback, useEffect, useMemo, useState } from "react";
import Image from "next/image";
import {
  Check,
  Eye,
  EyeOff,
  KeyRound,
  Loader2,
  Lock,
  Pencil,
  RefreshCw,
  Trash2,
  UserPlus,
  Users,
  X,
  Clock3,
} from "lucide-react";

import CallLink from "@/components/CallLink";
import AccountStatusSwitch, { hasStatus, type AccountStatus } from "@/components/ui/AccountStatusSwitch";
import BranchSwitch, { BranchSelect, sameBranch, useBranches } from "@/components/ui/BranchSwitch";
import Checkbox from "@/components/ui/Checkbox";
import Select from "@/components/ui/Select";
import DatePicker from "@/components/ui/DatePicker";
import TimePicker from "@/components/ui/TimePicker";
import { useModalFocus } from "@/components/ui/useModalFocus";
import { initialsOf, timeAgo } from "@/lib/format";
import { isEmployeeRole, roleLabel } from "@/lib/roles";
import { useRouteParam, useRouteState } from "@/lib/route";
import {
  assignWorkTiming,
  createUserAPI,
  deleteUserAPI,
  fetchWorkTiming,
  listUsersAPI,
  updateUserAPI,
  type ManagedUser,
  type WorkTiming,
} from "@/lib/api";

/**
 * Human labels for the page ids the API hands back.
 *
 * Every id in `PAGES` in `app/db/users.py` needs an entry here. Keeping the
 * vocabulary exact means an admin can never grant a page that has no screen.
 */
const PAGE_LABELS: Record<string, string> = {
  overview: "Overview",
  candidates: "Candidates",
  "candidate-entry": "Candidate Entry",
  tasks: "Callbacks",
  attendance: "Attendance",
  payroll: "Payroll",
  staff: "Staff & Allocation",
  "job-orders": "Job Orders",
  "mapping-candidates": "Mapped Candidates",
  sourcing: "Sourcing Hub",
  "b2b-enquiries": "B2B Enquiries",
  "general-queries": "General Queries",
  "data-management": "Data Management",
  users: "User Management",
  settings: "Settings",
};

const PAGE_DESCRIPTIONS: Record<string, string> = {
  overview: "Pipeline summary and performance overview",
  candidates: "Assigned candidate profiles and reviews",
  "candidate-entry": "Upload candidate documents for VeriIS extraction",
  tasks: "Candidates waiting for a call back — staff see their own",
  attendance: "Daily punches, leave, grace time and exceptions",
  payroll: "Monthly salary, attendance deductions and payment status",
  staff: "Staff roster, workload and candidate assignment controls",
  "job-orders": "View and manage client job orders",
  "mapping-candidates": "Job-order steps for mapped candidates — staff see their own",
  sourcing: "View and manage sourcing clients",
  "b2b-enquiries": "Every business enquiry — staff without this see only website requests assigned to them",
  "general-queries": "Questions from the website — staff see their own",
  "data-management": "Manage jobs, countries and screening questions",
  users: "Create accounts and change page access — high privilege",
  settings: "Personal account details",
};

const ACTION_LABELS: Record<string, string> = {
  "reallocate-candidates": "Reallocate candidates",
};

const ACTION_DESCRIPTIONS: Record<string, string> = {
  "reallocate-candidates": "Move candidates between staff and re-home orphaned profiles",
};

/**
 * The permission list, grouped the way the rail is grouped.
 *
 * One flat run of twelve checkboxes gave an admin nothing to navigate by — the
 * order was the API's tuple order, which is not an order that means anything on
 * screen. These are the rail's own groups, so what you tick here is laid out
 * like the thing it produces.
 *
 * An id the API sends that is not listed here still gets rendered, under
 * "Other" — a permission that silently vanishes from this screen because
 * somebody added it to the backend and not to this constant is worse than an
 * ungrouped row.
 */
const PAGE_GROUPS: { label: string; pages: string[] }[] = [
  { label: "General", pages: ["overview", "candidates", "candidate-entry", "tasks", "attendance", "payroll", "staff", "users"] },
  {
    label: "Tools",
    pages: [
      "job-orders",
      "mapping-candidates",
      "sourcing",
      "b2b-enquiries",
      "general-queries",
      "data-management",
    ],
  },
  { label: "Support", pages: ["settings"] },
];

/** The roles, with what each one means stated against it rather than after it. */
const ROLE_OPTIONS = [
  {
    value: "staff",
    label: "Staff",
    hint: "Reviews the candidates allocated to them.",
  },
  {
    value: "manager",
    label: "Manager",
    hint: "Runs operations, attendance and payroll without account administration.",
  },
  {
    value: "finance_manager",
    label: "Finance Manager",
    hint: "A manager for their branch who also co-approves paid leave, LOP and Extra OT for every branch.",
  },
  {
    value: "admin",
    label: "Super Admin",
    hint: "Everything, including this page.",
  },
];

function PasswordInput({
  id,
  value,
  onChange,
  placeholder,
  disabled = false,
}: {
  id: string;
  value: string;
  onChange: (value: string) => void;
  placeholder: string;
  disabled?: boolean;
}) {
  const [visible, setVisible] = useState(false);

  return (
    <div className="um-password-control">
      <input
        id={id}
        className="modal-input"
        type={visible ? "text" : "password"}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        placeholder={placeholder}
        autoComplete="new-password"
        disabled={disabled}
      />
      <button
        type="button"
        className="um-password-reveal"
        disabled={disabled}
        onClick={() => setVisible((current) => !current)}
        aria-label={visible ? "Hide password" : "Show password"}
        title={visible ? "Hide password" : "Show password"}
      >
        {visible ? <EyeOff size={16} /> : <Eye size={16} />}
      </button>
    </div>
  );
}

/**
 * Pages a role already reaches without being granted anything.
 *
 * Mirrors `ROLE_DEFAULT_PAGES` in `app/db/users.py`, and is used only to grey
 * out a checkbox that would do nothing. The API is what actually decides; this
 * is here so an admin is not left ticking a box that cannot change anything.
 */
const ROLE_FLOOR: Record<string, string[]> = {
  admin: Object.keys(PAGE_LABELS),
  manager: Object.keys(PAGE_LABELS).filter((page) => page !== "users"),
  finance_manager: Object.keys(PAGE_LABELS).filter((page) => page !== "users"),
  staff: ["candidates", "candidate-entry", "tasks", "mapping-candidates", "attendance", "payroll", "settings"],
};

type Section = "create" | "manage";

interface Props {
  onActivity?: (message: string, type?: "info" | "success" | "error") => void;
  /** Refresh signed-in account details when its own record was edited. */
  onUserUpdated?: (user: ManagedUser) => void;
  /** The signed-in admin, so the screen can refuse to let them lock themselves out. */
  currentUserId?: string;
}

export default function UserManagementScreen({
  onActivity,
  onUserUpdated,
  currentUserId,
}: Props) {
  // In the address, so "Add staff" on the staff console can open the form itself.
  const [sectionParam, setSectionParam] = useRouteParam("section");
  const section: Section = sectionParam === "create" ? "create" : "manage";
  const setSection = useCallback(
    (next: Section) => setSectionParam(next === "create" ? "create" : "", { keepScroll: true }),
    [setSectionParam],
  );
  const [users, setUsers] = useState<ManagedUser[]>([]);
  const [pages, setPages] = useState<string[]>([]);
  const [actions, setActions] = useState<string[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [editingId, setEditingId] = useRouteParam("user");
  const editing = users.find((user) => user.id === editingId) ?? null;
  const setEditing = (user: ManagedUser | null) => setEditingId(user?.id ?? "", { keepScroll: true });
  const [branchFilter, setBranchFilter] = useRouteState("users.branchFilter", "");
  const [statusFilter, setStatusFilter] = useRouteState<AccountStatus>("users.statusFilter", "active");
  const branches = useBranches();

  const say = useCallback(
    (message: string, type: "info" | "success" | "error" = "info") => onActivity?.(message, type),
    [onActivity],
  );

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await listUsersAPI();
      setUsers(res.items ?? []);
      setActions(res.actions ?? []);
      setPages(
        Array.from(
          new Set(
            (res.pages ?? [])
              .filter((page) => page !== "activity")
              .map((page) => (page === "my-queue" ? "candidates" : page)),
          ),
        ),
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    // Deferred into a microtask rather than called straight from the effect
    // body: `load` sets state, and doing that synchronously while the effect
    // runs makes React re-render on top of the render that scheduled it. The
    // flag drops the result of a run whose dependencies have already changed.
    let live = true;
    void (async () => {
      if (live) await load();
    })();
    return () => {
      live = false;
    };
  }, [load]);

  useEffect(() => {
    const onPhotoUpdated = (event: Event) => {
      const detail = (event as CustomEvent<{ id: string; photo: string }>).detail;
      if (!detail?.id || !detail.photo) return;
      setUsers((current) => current.map((account) => (
        account.id === detail.id ? { ...account, profile_photo: detail.photo } : account
      )));
    };
    window.addEventListener("adira-profile-photo-updated", onPhotoUpdated);
    return () => window.removeEventListener("adira-profile-photo-updated", onPhotoUpdated);
  }, []);

  // Each switch counts what it would show with the other one left as it is.
  const branchCounts = useMemo(() => {
    const shown = users.filter((u) => hasStatus(u, statusFilter));
    const counts: Record<string, number> = { "": shown.length };
    for (const name of branches) {
      counts[name] = shown.filter((u) => sameBranch(u.effective_branch, name)).length;
    }
    return counts;
  }, [branches, statusFilter, users]);

  const branchUsers = useMemo(
    () => branchFilter ? users.filter((u) => sameBranch(u.effective_branch, branchFilter)) : users,
    [branchFilter, users],
  );
  const visibleUsers = useMemo(
    () => branchUsers.filter((u) => hasStatus(u, statusFilter)),
    [branchUsers, statusFilter],
  );

  const activeAdmins = useMemo(
    () => users.filter((u) => u.role === "admin" && u.active).length,
    [users],
  );

  const create = async (draft: CreateDraft) => {
    try {
      const created = await createUserAPI({
        email: draft.email.trim(),
        password: draft.password,
        name: draft.name.trim(),
        phone: draft.phone.trim(),
        branch: draft.branch.trim(),
        role: draft.role,
        page_grants: draft.grants,
        action_grants: draft.actionGrants,
        crm_access: draft.crmAccess,
      });
      const label = draft.name.trim() || draft.email;
      const timing = draft.timing;
      const custom = timing && (timing.start !== DEFAULT_TIMING.start
        || timing.end !== DEFAULT_TIMING.end
        || timing.breakMinutes !== DEFAULT_TIMING.breakMinutes);
      if (custom && isEmployeeRole(draft.role)) {
        try {
          await assignWorkTiming({
            employee_id: created.user.id,
            effective_from: todayIso(),
            shift: { start: `${timing.start}:00`, end: `${timing.end}:00`, break_minutes: Number(timing.breakMinutes) || 0 },
            reason: "Set when the account was created",
          });
        } catch (err) {
          say(`${label} was created, but the work timing was not saved: ${err instanceof Error ? err.message : err}. Set it from Edit account.`, "error");
          setSection("manage");
          await load();
          return;
        }
      }
      say(`${label} created`, "success");
      setSection("manage");
      await load();
    } catch (err) {
      say(err instanceof Error ? err.message : "Could not create the user", "error");
    }
  };

  const save = async (user: ManagedUser, patch: Parameters<typeof updateUserAPI>[1], timingNote = "") => {
    try {
      const result = await updateUserAPI(user.id, patch);
      onUserUpdated?.(result.user);
      say(`${result.user.email} updated${timingNote ? `. ${timingNote}` : ""}`, "success");
      setEditing(null);
      await load();
    } catch (err) {
      const message = err instanceof Error ? err.message : "Could not update the user";
      throw new Error(message);
    }
  };

  const remove = async (user: ManagedUser) => {
    if (user.id === currentUserId) {
      say("You cannot delete your own signed-in account.", "error");
      return;
    }
    if (
      !window.confirm(
        `Permanently delete ${user.name || user.email}? The account will be removed from the database and cannot sign in again.`,
      )
    ) {
      return;
    }
    try {
      const result = await deleteUserAPI(user.id);
      const moved = result.reallocated ? ` ${result.reallocated} candidate(s) were reassigned.` : "";
      say(`${user.email} deleted permanently.${moved}`, "success");
      if (editing?.id === user.id) setEditing(null);
      await load();
    } catch (err) {
      say(err instanceof Error ? err.message : "Could not delete the user", "error");
    }
  };

  if (loading) {
    return (
      <section className="db-card">
        <span className="app-boot-spinner" />
      </section>
    );
  }


  return (
    <div className="staff-admin">
      {error && (
        <section className="db-card">
          <h3 className="db-card-title">Could not load</h3>
          <p className="db-card-sub">{error}</p>
          <button type="button" className="db-btn" onClick={() => void load()}>
            Try again
          </button>
        </section>
      )}

      <header className="ds-head">
        <div>
          <h1 className="ds-head-title">User management</h1>
          <p className="ds-head-sub">
            Accounts, roles, and which pages each person can reach.
          </p>
        </div>

        <div className="ds-head-actions">
          <button type="button" className="ds-ghost-btn" onClick={() => void load()} title="Refresh">
            <RefreshCw size={15} /> Refresh
          </button>
          <button type="button" className="ds-primary-btn" onClick={() => setSection("create")}>
            <UserPlus size={15} /> Create user
          </button>
        </div>
      </header>

      {section === "create" && (
        <CreateUserForm pages={pages} actions={actions} branches={branches} onCancel={() => setSection("manage")} onCreate={create} />
      )}

      <section className="db-card">
        <header className="db-card-head">
          <div>
            <h3 className="db-card-title">Accounts matrix</h3>
            <p className="db-card-sub">
              {visibleUsers.length === users.length
                ? `${users.length} total accounts.`
                : `${visibleUsers.length} of ${users.length} accounts${branchFilter ? ` at ${branchFilter}` : ""}.`}{" "}
              A grant puts a page on someone&apos;s rail. It does not widen the data behind it.
            </p>
          </div>
          <div className="account-filters">
            <AccountStatusSwitch value={statusFilter} onChange={setStatusFilter} accounts={branchUsers} />
            <BranchSwitch value={branchFilter} onChange={setBranchFilter} branches={branches} counts={branchCounts} ariaLabel="Filter accounts by branch" />
          </div>
        </header>

        {visibleUsers.length === 0 ? (
          <div className="db-empty">
            <Users size={22} />
            <p className="db-empty-title">{`No ${statusFilter === "all" ? "" : `${statusFilter} `}accounts${branchFilter ? ` at ${branchFilter}` : ""}`}</p>
          </div>
        ) : (
          <div className="ds-table-wrap is-ruled">
            <table className="ds-table is-ruled staff-table">
              <thead>
                <tr>
                  <th>Account</th>
                  <th>Mobile</th>
                  <th>Role</th>
                  <th>Branch</th>
                  <th>Added</th>
                  <th>Pages</th>
                  <th className="is-actions" aria-label="Actions">Actions</th>
                </tr>
              </thead>
              <tbody>
                {visibleUsers.map((user) => (
                  <tr key={user.id} className={user.active ? "" : "is-inactive"}>
                    <td>
                      <span className="ds-who">
                        <span className="ds-avatar" aria-hidden="true">
                          {user.profile_photo
                            ? <Image src={user.profile_photo} alt="" width={32} height={32} unoptimized />
                            : initialsOf(user.name || user.email)}
                        </span>
                        <span className="ds-who-text">
                          <strong>
                            {user.name || user.email}
                            {!user.active && <em className="staff-flag">deactivated</em>}
                          </strong>
                          {isEmployeeRole(user.role) && (
                            <small className="crm-record-id">
                              Staff ID · {user.staff_code || `STF-${user.id.slice(-12).toUpperCase()}`}
                            </small>
                          )}
                          {user.crm_access === false
                            ? <small><em className="staff-flag">payroll only · no CRM access</em></small>
                            : <small>{user.email}</small>}
                        </span>
                      </span>
                    </td>
                    {/* Dialable where the browser can, plain text where it
                        cannot — an admin reading this column is usually about
                        to ring the person in it. */}
                    <td>
                      {user.phone ? (
                        <CallLink className="um-phone" phone={user.phone} name={user.name || user.email}>
                          {user.phone}
                        </CallLink>
                      ) : (
                        <span className="um-phone is-empty">—</span>
                      )}
                    </td>
                    <td>
                      <span className={`ds-status ${user.role === "admin" ? "is-info" : "is-ok"}`}>
                        <i aria-hidden="true" />
                        {roleLabel(user.role)}
                      </span>
                    </td>
                    <td>{user.effective_branch || user.branch || "—"}</td>
                    <td>{user.created_at ? timeAgo(user.created_at) : "—"}</td>
                    {/* The one column that can run long, so it is the one
                        allowed to wrap rather than widen the table. */}
                    <td className="is-wrap">
                      {user.role === "admin"
                        ? "Everything"
                        : Array.from(
                            new Set(
                              user.pages
                                .filter((page) => page !== "activity")
                                .map((page) => (page === "my-queue" ? "candidates" : page)),
                            ),
                          ).map((page) => PAGE_LABELS[page] ?? page).join(", ") || "—"}
                    </td>
                    <td className="is-actions">
                      <div className="staff-actions">
                        <button
                          type="button"
                          className="ds-ghost-btn is-sm"
                          onClick={() => setEditing(user)}
                          title="Edit account details and permissions"
                        >
                          <Pencil size={14} />
                          Edit
                        </button>
                        <button
                          type="button"
                          className="ds-ghost-btn is-sm is-danger"
                          onClick={() => void remove(user)}
                          disabled={
                            user.id === currentUserId
                            || (user.role === "admin" && user.active && activeAdmins <= 1)
                          }
                          title={
                            user.id === currentUserId
                              ? "You cannot delete your own account"
                              : user.role === "admin" && user.active && activeAdmins <= 1
                                ? "Promote another administrator before deleting this account"
                                : "Permanently delete this account"
                          }
                        >
                          <Trash2 size={14} />
                          Delete
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        {activeAdmins <= 1 && (
          <div className="db-card-sub" style={{ marginTop: "1rem" }}>
            <Lock size={12} /> One active administrator. They cannot be demoted or disabled until
            somebody else is promoted — there would be no way back in.
          </div>
        )}
      </section>

      {editing && (
        <EditUserModal
          user={editing}
          pages={pages}
          branches={branches}
          actions={actions}
          isSelf={editing.id === currentUserId}
          isLastAdmin={editing.role === "admin" && activeAdmins <= 1}
          onCancel={() => setEditing(null)}
          onSave={(patch, timingNote) => save(editing, patch, timingNote)}
        />
      )}
    </div>
  );
}

/* ------------------------------------------------------------------ */

interface CreateDraft {
  email: string;
  password: string;
  name: string;
  /** Free text. Optional, and no format is imposed — see the field's hint. */
  phone: string;
  /**
   * Which branch this employee is payrolled at. Optional: an employee without
   * one is valid and shows as "Unassigned" in payroll rather than breaking it.
   */
  branch: string;
  role: string;
  grants: string[];
  actionGrants: string[];
  /** False: attendance and payroll only — cannot sign in, gets no candidates. */
  crmAccess: boolean;
  /** Work timing for staff and managers; the office default unless changed. */
  timing: TimingDraft | null;
}

interface TimingDraft {
  start: string;
  end: string;
  breakMinutes: string;
}

const DEFAULT_TIMING: TimingDraft = { start: "10:00", end: "19:00", breakMinutes: "60" };

function CreateUserForm({
  pages,
  actions,
  branches,
  onCancel,
  onCreate,
}: {
  pages: string[];
  actions: string[];
  branches: string[];
  onCancel: () => void;
  onCreate: (draft: CreateDraft) => void;
}) {
  const [email, setEmail] = useState("");
  const [name, setName] = useState("");
  const [phone, setPhone] = useState("");
  const [branch, setBranch] = useState("");
  const [password, setPassword] = useState("");
  const [passwordConfirmation, setPasswordConfirmation] = useState("");
  const [role, setRole] = useState("staff");
  const [grants, setGrants] = useState<string[]>([]);
  const [actionGrants, setActionGrants] = useState<string[]>([]);
  const [crmAccess, setCrmAccess] = useState(true);
  const [timing, setTiming] = useState<TimingDraft>(DEFAULT_TIMING);
  // Payroll-only staff (no CRM access) have no attendance, so no work timing.
  const employee = isEmployeeRole(role) && crmAccess;
  const timingInvalid = employee && (!timing.start || !timing.end || timing.start === timing.end);

  // Stated once, next to the control it governs, rather than being discovered
  // by pressing a disabled button and guessing why.
  const tooShort = password.length > 0 && password.length < 6;
  const passwordsDiffer =
    passwordConfirmation.length > 0 && passwordConfirmation !== password;
  const passwordConfirmed =
    password.length >= 6 && passwordConfirmation === password;
  const ready = !timingInvalid && (crmAccess
    ? Boolean(email.trim()) && passwordConfirmed
    : Boolean(name.trim()) && (!password || passwordConfirmed));

  return (
    <div className="db-card um-create-card">
      <div className="db-card-head">
        <div className="um-create-head">
          <UserPlus size={16} />
          <div>
            <h3 className="db-card-title">Create a user</h3>
            <p className="db-card-sub">
              {crmAccess
                ? "They can sign in as soon as this is saved."
                : "Added to payroll only. They cannot sign in to the CRM and have no attendance."}
            </p>
          </div>
        </div>
      </div>

      {/* Two columns of equal-width fields, and every label on the same
          baseline as the one beside it — which is what `.um-form-grid` buys
          over the old `.modal-row-2`: a hint under one field no longer pushes
          its neighbour's input out of line, because the hint sits in the
          field's own row rather than in the grid's. */}
      <div className="um-form">
        <div className="field-group">
          <Checkbox
            checked={crmAccess}
            onChange={setCrmAccess}
            label="CRM access"
            hint={crmAccess
              ? "Signs in with the email and password below."
              : "Payroll only: paid the monthly salary with no attendance, cannot sign in and is never allocated candidates. Email and password are optional."}
          />
        </div>
        <div className="um-form-grid">
          <div className="field-group">
            <label className="modal-label" htmlFor="u-name">
              Name
            </label>
            <input
              id="u-name"
              className="modal-input"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="Priya Raman"
            />
          </div>
          <div className="field-group">
            <label className="modal-label" htmlFor="u-email">
              Email
            </label>
            <input
              id="u-email"
              className="modal-input"
              type="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder="priya@example.com"
            />
          </div>

          <div className="field-group">
            <label className="modal-label" htmlFor="u-phone">
              Mobile number
            </label>
            <input
              id="u-phone"
              className="modal-input"
              type="tel"
              value={phone}
              onChange={(e) => setPhone(e.target.value)}
              placeholder="+91 98765 43210"
            />
            <p className="modal-hint">
              Optional, and stored as typed — country code, extension or a second number all fit.
            </p>
          </div>

          <div className="field-group">
            <label className="modal-label" htmlFor="u-branch">
              Branch
            </label>
            <BranchSelect id="u-branch" value={branch} onChange={setBranch} branches={branches} />
            <p className="modal-hint">
              Payroll and attendance are grouped by branch. Add new branches in Data Management.
            </p>
          </div>

          <div className="field-group">
            <label className="modal-label" htmlFor="u-password">
              Password
            </label>
            <PasswordInput
              id="u-password"
              value={password}
              onChange={setPassword}
              placeholder="At least 6 characters"
            />
            <p className={`modal-hint ${tooShort ? "is-warn" : ""}`}>
              {tooShort
                ? "Six characters minimum."
                : "Never shown back. You can set a new one from this screen at any time."}
            </p>
          </div>
          <div className="field-group">
            <label className="modal-label" htmlFor="u-password-confirmation">
              Confirm password
            </label>
            <PasswordInput
              id="u-password-confirmation"
              value={passwordConfirmation}
              onChange={setPasswordConfirmation}
              placeholder="Enter the same password again"
            />
            <p className={`modal-hint ${passwordsDiffer ? "is-warn" : ""}`}>
              {passwordsDiffer
                ? "The passwords do not match."
                : passwordConfirmed
                  ? "Password confirmed."
                  : "Required so a typing mistake cannot lock out the new user."}
            </p>
          </div>
          <div className="field-group">
            <span className="modal-label">Role</span>
            <Select
              value={role}
              options={ROLE_OPTIONS}
              onChange={setRole}
              ariaLabel="Role"
            />
            <p className="modal-hint">
              {role === "admin"
                ? "Full access, and can edit these permissions."
                : "Sees only the candidates allocated to them."}
            </p>
          </div>
        </div>

        {employee && (
          <div className="field-group um-work-timing">
            <span className="modal-label"><Clock3 size={12} /> Work timing</span>
            <p className="modal-hint">
              Office default is 10:00 AM – 7:00 PM with a 60-minute break. Change it here for staff on different hours; it applies from today.
            </p>
            <div className="um-form-grid">
              <div className="field-group">
                <label className="modal-label" htmlFor="u-wt-start">Start</label>
                <TimePicker id="u-wt-start" value={timing.start} onChange={(value) => setTiming({ ...timing, start: value })} ariaLabel="Work start" />
              </div>
              <div className="field-group">
                <label className="modal-label" htmlFor="u-wt-end">End</label>
                <TimePicker id="u-wt-end" value={timing.end} onChange={(value) => setTiming({ ...timing, end: value })} ariaLabel="Work end" />
              </div>
              <div className="field-group">
                <label className="modal-label" htmlFor="u-wt-break">Break (minutes)</label>
                <input id="u-wt-break" className="modal-input" type="number" min={0} max={480} value={timing.breakMinutes} onChange={(e) => setTiming({ ...timing, breakMinutes: e.target.value })} />
              </div>
            </div>
            {timingInvalid && <p className="modal-hint is-warn">Start and end time must differ.</p>}
          </div>
        )}

        <PagePicker role={role} grants={grants} pages={pages} onChange={setGrants} />
        <ActionPicker role={role} grants={actionGrants} actions={actions} onChange={setActionGrants} />
      </div>

      <div className="modal-footer">
        <button type="button" className="modal-cancel-btn" onClick={onCancel}>
          Cancel
        </button>
        <button
          type="button"
          className="db-btn is-primary"
          disabled={!ready}
          onClick={() => onCreate({ email, password, name, phone, branch, role, grants, actionGrants, crmAccess, timing: employee ? timing : null })}
        >
          <Check size={14} /> Create
        </button>
      </div>
    </div>
  );
}

function EditUserModal({
  user,
  pages,
  actions,
  isSelf,
  isLastAdmin,
  branches,
  onCancel,
  onSave,
}: {
  user: ManagedUser;
  pages: string[];
  actions: string[];
  isSelf: boolean;
  isLastAdmin: boolean;
  branches: string[];
  onCancel: () => void;
  onSave: (patch: Parameters<typeof updateUserAPI>[1], timingNote?: string) => Promise<void>;
}) {
  const [crmAccess, setCrmAccess] = useState(user.crm_access !== false);
  const [name, setName] = useState(user.name);
  const [email, setEmail] = useState(user.email);
  const [emailError, setEmailError] = useState("");
  const [phone, setPhone] = useState(user.phone ?? "");
  const [branch, setBranch] = useState(user.branch ?? "");
  const [role, setRole] = useState(user.role);
  const [active, setActive] = useState(user.active);
  const [password, setPassword] = useState("");
  const [passwordConfirmation, setPasswordConfirmation] = useState("");
  const [grants, setGrants] = useState<string[]>(user.page_grants ?? []);
  const [actionGrants, setActionGrants] = useState<string[]>(user.action_grants ?? []);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState("");
  const close = () => {
    if (!saving) onCancel();
  };
  const dialogRef = useModalFocus<HTMLFormElement>(true, close);

  // Payroll-only accounts have no attendance, so no work timing to edit.
  const hasTiming = isEmployeeRole(user.role) && user.crm_access !== false;
  const workTiming = useWorkTiming(user.id, hasTiming);
  const savesTiming = hasTiming && crmAccess && workTiming.changed;
  const timingInvalid = savesTiming && workTiming.invalid;

  const locked = isLastAdmin;
  const passwordInvalid =
    password.length > 0 && (password.length < 6 || password !== passwordConfirmation);

  const validateEmail = (input: HTMLInputElement) => {
    setEmailError(input.validity.valueMissing
      ? "Email address is required."
      : input.validity.typeMismatch ? "Enter a valid email address." : "");
  };

  const submit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (saving || passwordInvalid || timingInvalid || !email.trim()) return;
    setSaving(true);
    setSaveError("");
    try {
      // Before the account itself: saving that closes this window, and a
      // timing that failed to save has to be seen here, not lost with it.
      const timingNote = savesTiming ? await workTiming.save() : undefined;
      await onSave({
        email: email.trim(),
        name,
        phone,
        branch: branch.trim(),
        role,
        active,
        page_grants: grants,
        action_grants: actionGrants,
        crm_access: crmAccess,
        ...(password ? { password } : {}),
      }, timingNote);
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : "Could not save this account. Try again.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="modal-overlay active" onClick={close}>
      <form ref={dialogRef} className="modal-container is-narrow" role="dialog" aria-modal="true" aria-labelledby="edit-user-title" aria-describedby="edit-user-email" aria-busy={saving} tabIndex={-1} onClick={(e) => e.stopPropagation()} onSubmit={submit}>
        <div className="modal-header">
          <div>
            <h2 className="modal-title" id="edit-user-title">Edit account</h2>
            <p className="modal-subtitle" id="edit-user-email">{email.trim() || user.email}</p>
          </div>
          <button type="button" className="modal-close" onClick={close} disabled={saving} aria-label="Close account editor">
            <X size={16} />
          </button>
        </div>

        <div className="modal-body">
          <div className="um-form-grid">
            <div className="field-group">
              <label className="modal-label" htmlFor="e-name">
                Name
              </label>
              <input
                id="e-name"
                className="modal-input"
                value={name}
                onChange={(e) => setName(e.target.value)}
                disabled={saving}
              />
            </div>
            <div className="field-group">
              <label className="modal-label" htmlFor="e-email">Email address</label>
              <input
                id="e-email"
                className="modal-input"
                type="email"
                required
                autoComplete="email"
                value={email}
                disabled={saving}
                aria-invalid={emailError ? true : undefined}
                aria-describedby={emailError ? "e-email-hint e-email-error" : "e-email-hint"}
                onChange={(event) => {
                  setEmail(event.target.value);
                  if (emailError) validateEmail(event.currentTarget);
                }}
                onBlur={(event) => validateEmail(event.currentTarget)}
                onInvalid={(event) => validateEmail(event.currentTarget)}
              />
              <p className="modal-hint" id="e-email-hint">Used to sign in to this account.</p>
              {emailError && <p className="sh-form-error" id="e-email-error" role="alert">{emailError}</p>}
            </div>
            <div className="field-group">
              <label className="modal-label" htmlFor="e-phone">
                Mobile number
              </label>
              <input
                id="e-phone"
                className="modal-input"
                type="tel"
                value={phone}
                onChange={(e) => setPhone(e.target.value)}
                placeholder="+91 98765 43210"
                disabled={saving}
              />
            </div>
            <div className="field-group">
              <label className="modal-label" htmlFor="e-branch">
                Branch
              </label>
              <BranchSelect id="e-branch" value={branch} onChange={setBranch} branches={branches} />
              <p className="modal-hint">
                Drives the branch filter in payroll and attendance.
              </p>
            </div>
          </div>

          <div className="um-form-grid">
            <div className="field-group">
              <span className="modal-label">Role</span>
              <Select
                value={role}
                options={ROLE_OPTIONS}
                onChange={setRole}
                disabled={locked || saving}
                ariaLabel="Role"
              />
            </div>
            <div className="field-group">
              <span className="modal-label">Status</span>
              {/* The checkbox is the control, so it sits where an input would —
                  on the field's own row, aligned with the dropdown beside it.
                  It used to live inside the label, which put it half a line
                  above every other control in the form. */}
              <div className="um-form-control">
                <Checkbox
                  checked={active}
                  disabled={locked || saving}
                  onChange={setActive}
                  label="Account is active"
                  hint={
                    active
                      ? "Receives new allocations."
                      : "Keeps existing work, receives nothing new."
                  }
                />
              </div>
              {isSelf && <p className="modal-hint">This is you.</p>}
            </div>
          </div>

          <div className="field-group">
            <Checkbox
              checked={crmAccess}
              disabled={locked || isSelf || saving}
              onChange={setCrmAccess}
              label="CRM access"
              hint={crmAccess
                ? "Can sign in and receive candidate allocations."
                : "Payroll only: no attendance, cannot sign in and is never allocated candidates."}
            />
          </div>

          {hasTiming && crmAccess && <WorkTimingSection form={workTiming} disabled={saving} />}

          {locked && (
            <div className="modal-hint">
              <Lock size={12} /> The last active administrator. Promote somebody else before changing
              this account’s role or disabling it.
            </div>
          )}

          <div className="field-group">
            <label className="modal-label" htmlFor="e-password">
              <KeyRound size={12} /> New password
            </label>
            <PasswordInput
              id="e-password"
              value={password}
              placeholder="Leave blank to keep the current one"
              onChange={setPassword}
              disabled={saving}
            />
          </div>

          {password && (
            <div className="field-group">
              <label className="modal-label" htmlFor="e-password-confirmation">
                <KeyRound size={12} /> Confirm new password
              </label>
              <PasswordInput
                id="e-password-confirmation"
                value={passwordConfirmation}
                placeholder="Enter the new password again"
                onChange={setPasswordConfirmation}
                disabled={saving}
              />
              <p className={`modal-hint ${passwordInvalid ? "is-warn" : ""}`}>
                {password.length < 6
                  ? "The new password must contain at least six characters."
                  : password !== passwordConfirmation
                    ? "The passwords do not match."
                    : "Password confirmed."}
              </p>
            </div>
          )}

          <PagePicker role={role} grants={grants} pages={pages} onChange={setGrants} disabled={saving} />
          <ActionPicker role={role} grants={actionGrants} actions={actions} onChange={setActionGrants} disabled={saving} />
          {saveError && <p className="sh-form-error" role="alert">{saveError}</p>}
        </div>

        <div className="modal-footer">
          <button type="button" className="modal-cancel-btn" onClick={close} disabled={saving}>
            Cancel
          </button>
          <button
            type="submit"
            className="db-btn is-primary"
            disabled={passwordInvalid || timingInvalid || saving}
          >
            {saving ? <Loader2 size={14} className="icon-spin" /> : <Check size={14} />}
            {saving ? "Saving…" : "Save"}
          </button>
        </div>
      </form>
    </div>
  );
}

/**
 * The page checkboxes.
 *
 * A page the role already reaches is shown ticked and locked. Staff always need
 * their assigned Candidates and personal Settings; every other destination is
 * controlled exactly by its checkbox.
 */
function PagePicker({
  role,
  grants,
  pages,
  onChange,
  disabled = false,
}: {
  role: string;
  grants: string[];
  pages: string[];
  onChange: (next: string[]) => void;
  disabled?: boolean;
}) {
  const floor = new Set(ROLE_FLOOR[role] ?? []);
  const isAdmin = role === "admin";

  const toggle = (page: string) => {
    onChange(grants.includes(page) ? grants.filter((p) => p !== page) : [...grants, page]);
  };

  // Grouped the way the rail is grouped, and only over the ids the API actually
  // sent. Anything it sent that no group claims lands in "Other" rather than
  // being dropped — see PAGE_GROUPS.
  const available = new Set(pages);
  const claimed = new Set(PAGE_GROUPS.flatMap((group) => group.pages));
  const groups = [
    ...PAGE_GROUPS.map((group) => ({
      label: group.label,
      pages: group.pages.filter((page) => available.has(page)),
    })),
    { label: "Other", pages: pages.filter((page) => !claimed.has(page)) },
  ].filter((group) => group.pages.length > 0);

  const grantedCount = pages.filter((page) => floor.has(page) || grants.includes(page)).length;

  return (
    <div className="um-pages">
      <div className="um-pages-head">
        <div>
          <span className="modal-label">Pages this account can reach</span>
          <p className="modal-hint">
            {isAdmin
              ? "A Super Admin reaches every page, including this one. Nothing to choose."
              : "Checked pages appear in their navigation after refresh. Unchecked pages are completely hidden. Candidates still shows only profiles assigned to that staff member."}
          </p>
        </div>
        {/* A running count, because the answer to "what does this account
            reach?" is otherwise a manual tally of twelve checkboxes. */}
        <span className="um-pages-count">
          {isAdmin ? "All pages" : `${grantedCount} of ${pages.length}`}
        </span>
      </div>

      <div className="um-page-grid">
        {groups.map((group) => (
          <div key={group.label} className="um-page-group">
            <p className="um-page-group-label">{group.label}</p>
            {group.pages.map((page) => {
              const inFloor = floor.has(page);
              return (
                <Checkbox
                  key={page}
                  checked={grants.includes(page)}
                  // Required role pages use a lock. Optional pages say exactly
                  // whether the user will see or not see the destination.
                  locked={isAdmin || inFloor}
                  disabled={disabled}
                  onChange={() => toggle(page)}
                  label={PAGE_LABELS[page] ?? page}
                  hint={
                    <>
                      {PAGE_DESCRIPTIONS[page] ?? "Application section"}
                      {" · "}
                      {inFloor && !isAdmin
                        ? "Required for staff — always visible"
                        : grants.includes(page)
                          ? "Visible in this user’s navigation"
                          : "Hidden completely from this user"}
                    </>
                  }
                />
              );
            })}
          </div>
        ))}
      </div>
    </div>
  );
}

/** High-impact controls that are deliberately independent of page access. */
function ActionPicker({
  role,
  grants,
  actions,
  onChange,
  disabled = false,
}: {
  role: string;
  grants: string[];
  actions: string[];
  onChange: (next: string[]) => void;
  disabled?: boolean;
}) {
  if (actions.length === 0) return null;
  const isAdmin = role === "admin";
  const toggle = (action: string) => {
    onChange(grants.includes(action)
      ? grants.filter((item) => item !== action)
      : [...grants, action]);
  };

  return (
    <div className="um-pages">
      <div className="um-pages-head">
        <div>
          <span className="modal-label">Action permissions</span>
          <p className="modal-hint">
            Page access controls what a user can see. These permissions control what they can change.
          </p>
        </div>
        <span className="um-pages-count">
          {isAdmin ? "All actions" : `${grants.filter((action) => actions.includes(action)).length} of ${actions.length}`}
        </span>
      </div>
      <div className="um-page-grid">
        <div className="um-page-group">
          <p className="um-page-group-label">Candidate ownership</p>
          {actions.map((action) => (
            <Checkbox
              key={action}
              checked={grants.includes(action)}
              locked={isAdmin}
              disabled={disabled}
              onChange={() => toggle(action)}
              label={ACTION_LABELS[action] ?? action}
              hint={
                <>
                  {ACTION_DESCRIPTIONS[action] ?? "High-impact application action"}
                  {" · "}
                  {isAdmin
                    ? "Included with the Super Admin role"
                    : grants.includes(action)
                      ? "Allowed for this user"
                      : "Not allowed for this user"}
                </>
              }
            />
          ))}
        </div>
      </div>
    </div>
  );
}


function hhmm(value: string): string {
  return value.slice(0, 5);
}

function clockLabel(value: string): string {
  const [hours, minutes] = hhmm(value).split(":").map(Number);
  const suffix = hours >= 12 ? "PM" : "AM";
  return `${((hours + 11) % 12) + 1}:${String(minutes).padStart(2, "0")} ${suffix}`;
}

function todayIso(): string {
  return new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Kolkata" }).format(new Date());
}

function dayLabel(iso: string): string {
  return new Intl.DateTimeFormat("en-IN", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" })
    .format(new Date(`${iso}T00:00:00Z`));
}

function hoursLabel(shift: { start: string; end: string }): string {
  return `${clockLabel(shift.start)} – ${clockLabel(shift.end)}`;
}

/**
 * Custom work timing: the hours this employee works from a date onwards.
 *
 * Held by the account form and saved by its one Save button. It used to have a
 * button of its own, so a timing changed here and saved with the form's Save
 * was dropped without a word, and the old hours were back the next time.
 */
function useWorkTiming(userId: string, enabled: boolean) {
  const [timing, setTiming] = useState<WorkTiming | null>(null);
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const [breakMinutes, setBreakMinutes] = useState("");
  const [effectiveFrom, setEffectiveFrom] = useState(todayIso());
  const [reason, setReason] = useState("");
  const [loadError, setLoadError] = useState("");

  const load = useCallback(async () => {
    try {
      const result = await fetchWorkTiming(userId);
      setTiming(result);
      setStart(hhmm(result.current.start));
      setEnd(hhmm(result.current.end));
      setBreakMinutes(String(result.current.break_minutes));
      setEffectiveFrom(todayIso());
      setReason("");
      setLoadError("");
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : "Could not load work timing");
    }
  }, [userId]);

  useEffect(() => {
    if (!enabled) return;
    void (async () => {
      await load();
    })();
  }, [enabled, load]);

  const minutes = Number(breakMinutes);
  const problem = !start || !end
    ? "Choose a start and an end time."
    : start === end
      ? "Start and end time must differ."
      : !breakMinutes.trim() || !Number.isInteger(minutes) || minutes < 0 || minutes > 480
        ? "Break must be between 0 and 480 minutes."
        : !effectiveFrom ? "Choose the date this starts from." : "";
  // A date picked by hand is a change too: the same hours can be given from another day.
  const changed = timing !== null && (
    start !== hhmm(timing.current.start)
    || end !== hhmm(timing.current.end)
    || breakMinutes.trim() !== String(timing.current.break_minutes)
    || effectiveFrom !== todayIso()
  );

  /** Saves the timing and says what was saved. */
  const save = async (): Promise<string> => {
    try {
      await assignWorkTiming({
        employee_id: userId,
        effective_from: effectiveFrom,
        shift: { start: `${start}:00`, end: `${end}:00`, break_minutes: minutes },
        reason: reason.trim() || "Changed in Edit account",
      });
    } catch (err) {
      throw new Error(`Nothing was saved. Work timing: ${err instanceof Error ? err.message : err}`);
    }
    const note = `Work timing ${hoursLabel({ start, end })} from ${dayLabel(effectiveFrom)}.`;
    // If the account then fails to save, trying again must not save this twice.
    await load();
    return note;
  };

  return {
    timing, loadError, changed, invalid: Boolean(problem), problem, save,
    start, setStart, end, setEnd, breakMinutes, setBreakMinutes,
    effectiveFrom, setEffectiveFrom, reason, setReason,
  };
}

function WorkTimingSection({ form, disabled }: { form: ReturnType<typeof useWorkTiming>; disabled: boolean }) {
  const { timing, loadError, changed, problem, start, end, breakMinutes, effectiveFrom, reason } = form;
  // Until the saved hours arrive there is nothing to edit: they would overwrite it.
  const locked = disabled || timing === null;
  const today = todayIso();
  // Newest first, so the last one after a date is the next to take effect.
  const upcoming = timing?.history.filter((row) => row.effective_from > today).at(-1);
  const takesOver = changed && effectiveFrom
    ? timing?.history.filter((row) => row.effective_from > effectiveFrom).at(-1)
    : undefined;

  return (
    <div className="field-group um-work-timing">
      <span className="modal-label"><Clock3 size={12} /> Work timing</span>
      {loadError
        ? <p className="sh-form-error" role="alert">Work timing could not be loaded: {loadError}</p>
        : (
          <p className="modal-hint">
            {timing
              ? `Currently ${hoursLabel(timing.current)} with a ${timing.current.break_minutes}-minute break.${upcoming ? ` Changes to ${hoursLabel(upcoming.shift)} on ${dayLabel(upcoming.effective_from)}.` : ""}`
              : "Loading…"}
          </p>
        )}
      <div className="um-form-grid">
        <div className="field-group">
          <label className="modal-label" htmlFor="wt-start">Start</label>
          <TimePicker id="wt-start" value={start} onChange={form.setStart} disabled={locked} ariaLabel="Work start" />
        </div>
        <div className="field-group">
          <label className="modal-label" htmlFor="wt-end">End</label>
          <TimePicker id="wt-end" value={end} onChange={form.setEnd} disabled={locked} ariaLabel="Work end" />
        </div>
        <div className="field-group">
          <label className="modal-label" htmlFor="wt-break">Break (minutes)</label>
          <input id="wt-break" className="modal-input" type="number" min={0} max={480} value={breakMinutes} onChange={(e) => form.setBreakMinutes(e.target.value)} disabled={locked} />
        </div>
        <div className="field-group">
          <label className="modal-label" htmlFor="wt-from">Effective from</label>
          <DatePicker id="wt-from" value={effectiveFrom} onChange={form.setEffectiveFrom} disabled={locked} clearable={false} ariaLabel="Work timing effective date" />
        </div>
      </div>
      <div className="field-group">
        <label className="modal-label" htmlFor="wt-reason">Reason (optional)</label>
        <input id="wt-reason" className="modal-input" value={reason} onChange={(e) => form.setReason(e.target.value)} placeholder="e.g. Royapettah office hours" maxLength={1000} disabled={locked} />
      </div>
      {changed && (
        <p className={`modal-hint ${problem ? "is-warn" : ""}`} role="status">
          {problem || `Save will set ${hoursLabel({ start, end })} from ${dayLabel(effectiveFrom)}.`}
        </p>
      )}
      {takesOver && !problem && (
        <p className="modal-hint is-warn">
          Only until {dayLabel(takesOver.effective_from)}: {hoursLabel(takesOver.shift)} is already saved from that day and takes over.
        </p>
      )}
      {timing && timing.history.length > 0 && (
        <ul className="um-work-timing-history">
          {timing.history.slice(0, 5).map((row) => (
            <li key={row.id}>
              From {dayLabel(row.effective_from)}: {hoursLabel(row.shift)}
              {row.reason ? ` · ${row.reason}` : ""}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
