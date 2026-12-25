"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Hash,
  Inbox,
  Loader2,
  MessageCircleQuestionMark,
  Search,
  Trash2,
  UserCheck,
  X,
} from "lucide-react";

import CallLink from "@/components/CallLink";
import type { LogEntry } from "@/components/dashboard/ActivityLog";
import { confirmDialog } from "@/components/ui/ConfirmDialog";
import Select from "@/components/ui/Select";
import { useModalFocus } from "@/components/ui/useModalFocus";
import {
  addGeneralQueryRemarkAPI,
  assignGeneralQueryAPI,
  deleteGeneralQueryAPI,
  listGeneralQueriesAPI,
  listGeneralQueryAssigneesAPI,
  updateGeneralQueryAPI,
  type GeneralQueryRecord,
  type GeneralQueryStatus,
} from "@/lib/api";
import { formatDateFull, formatInt, initialsOf, timeAgo } from "@/lib/format";
import { subscribeRealtime } from "@/lib/realtime";
import { useRouteParam, useRouteState } from "@/lib/route";

/**
 * General Queries — questions people sent through the website.
 *
 * Every query has one owner, chosen in turn when it arrives. A staff member
 * sees only their own; an admin or a manager sees all of them, can narrow the
 * list to one person, and can hand a query to somebody else. The API enforces
 * that, and says which of the two this is in `scope`.
 */

const STATUSES: { key: GeneralQueryStatus; label: string; tone: string }[] = [
  { key: "new", label: "New", tone: "new" },
  { key: "in_progress", label: "In progress", tone: "reviewing" },
  { key: "closed", label: "Closed", tone: "closed" },
];

const TYPE_LABELS: Record<string, string> = {
  general: "General",
  employer_partnerships: "Employer partnerships",
  job_seeker: "Job seeker",
  visa: "Visa",
};

/** The Staff filter's value for queries nobody could be given. */
const UNASSIGNED = "unassigned";

/** As many as the API returns in one answer. */
const LIMIT = 2000;

/** Several changes in one moment are one reload. */
const RELOAD_DELAY_MS = 400;

const messageOf = (error: unknown, fallback: string) => (error instanceof Error && error.message) || fallback;
const typeLabel = (query: GeneralQueryRecord) => TYPE_LABELS[query.type] ?? "General";
const statusOf = (query: GeneralQueryRecord) => STATUSES.find((s) => s.key === query.status) ?? STATUSES[0];
const nameOf = (query: GeneralQueryRecord) => query.name || "No name given";

/** The line that says what they want: their message, or the job they named. */
function summaryOf(query: GeneralQueryRecord): string {
  if (query.message) return query.message;
  return query.looking_for ? `Looking for: ${query.looking_for}` : "No message";
}

function fullDate(value?: string | null): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return `${formatDateFull(date)}, ${date.toLocaleTimeString("en-IN", { hour: "numeric", minute: "2-digit" })}`;
}

interface GeneralQueriesProps {
  /** Only an admin may delete. */
  canDelete: boolean;
  onActivity?: (message: string, type?: LogEntry["type"]) => void;
}

export default function GeneralQueries({ canDelete, onActivity }: GeneralQueriesProps) {
  const [records, setRecords] = useState<GeneralQueryRecord[]>([]);
  const [scope, setScope] = useState<"mine" | "all">("mine");
  const [assignees, setAssignees] = useState<{ id: string; name: string }[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");

  const [status, setStatus] = useRouteState<"all" | GeneralQueryStatus>("queries.status", "all");
  const [type, setType] = useRouteState("queries.type", "all");
  const [staff, setStaff] = useRouteState("queries.staff", "all");
  const [search, setSearch] = useRouteState("queries.search", "");
  const [openId, setOpenId] = useRouteParam("query");

  // ---- loading ----------------------------------------------------------- //
  const [reloadKey, setReloadKey] = useState(0);
  const reload = useCallback(() => setReloadKey((key) => key + 1), []);

  useEffect(() => {
    let active = true;
    listGeneralQueriesAPI(LIMIT)
      .then((response) => {
        if (!active) return;
        setRecords(response.items);
        setScope(response.scope);
        setLoadError("");
      })
      .catch((error: unknown) => {
        if (active) setLoadError(messageOf(error, "Could not load the queries."));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [reloadKey]);

  const managesAll = scope === "all";
  useEffect(() => {
    if (!managesAll) return;
    let active = true;
    listGeneralQueryAssigneesAPI()
      .then((response) => active && setAssignees(response.items))
      .catch(() => {
        // Only the Reassign list depends on it, and that says when it is empty.
      });
    return () => {
      active = false;
    };
  }, [managesAll]);

  // Somebody's query arrived, moved or changed. A reconnect may have missed one.
  const reloadTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => {
    const unsubscribe = subscribeRealtime((event) => {
      if (event.type !== "general_queries_changed" && event.type !== "connected") return;
      if (reloadTimer.current) clearTimeout(reloadTimer.current);
      reloadTimer.current = setTimeout(reload, RELOAD_DELAY_MS);
    });
    return () => {
      unsubscribe();
      if (reloadTimer.current) clearTimeout(reloadTimer.current);
    };
  }, [reload]);

  // ---- derived ------------------------------------------------------------ //
  /** Everyone the filter can name: who holds a query now, and who could. */
  const people = useMemo(() => {
    const named = new Map(assignees.map((person) => [person.id, person.name]));
    for (const query of records) {
      if (query.assigned_staff_id && !named.has(query.assigned_staff_id)) {
        named.set(query.assigned_staff_id, query.assigned_staff_name || "Former staff");
      }
    }
    return [...named].map(([value, label]) => ({ value, label })).sort((a, b) => a.label.localeCompare(b.label));
  }, [assignees, records]);

  /** Type, staff and search applied; the status tabs count what is left. */
  const matching = useMemo(() => {
    const needle = search.trim().toLowerCase();
    return records.filter((query) => {
      if (type !== "all" && query.type !== type) return false;
      if (managesAll && staff !== "all" && (query.assigned_staff_id ?? UNASSIGNED) !== staff) return false;
      if (!needle) return true;
      return [query.id, query.name, query.email, query.phone, query.city, query.message, query.looking_for,
        query.assigned_staff_name]
        .some((field) => field?.toLowerCase().includes(needle));
    });
  }, [records, type, staff, search, managesAll]);

  const visible = status === "all" ? matching : matching.filter((query) => query.status === status);
  const isFiltered = status !== "all" || type !== "all" || staff !== "all" || Boolean(search.trim());
  const open = records.find((query) => query.id === openId) ?? null;

  const clearFilters = () => {
    setStatus("all");
    setType("all");
    setStaff("all");
    setSearch("");
  };

  const applyUpdate = useCallback((updated: GeneralQueryRecord) => {
    setRecords((current) => current.map((query) => (query.id === updated.id ? updated : query)));
  }, []);

  const close = () => setOpenId("", { keepScroll: true });

  // ---- render ------------------------------------------------------------- //
  return (
    <div className="be-root">
      <div className="sh-toolbar">
        <div className="sh-segment" role="tablist" aria-label="Query status">
          {[{ key: "all" as const, label: "All" }, ...STATUSES].map((tab) => (
            <button
              key={tab.key}
              type="button"
              role="tab"
              aria-selected={status === tab.key}
              className={`sh-segment-btn ${status === tab.key ? "active" : ""}`}
              onClick={() => setStatus(tab.key)}
            >
              <span>{tab.label}</span>
              <span className="sh-segment-count">
                {formatInt(tab.key === "all" ? matching.length : matching.filter((q) => q.status === tab.key).length)}
              </span>
            </button>
          ))}
        </div>

        <div className="sh-toolbar-right">
          <div className="sh-search">
            <Search size={16} className="sh-search-icon" />
            <input
              type="text"
              className="sh-search-input"
              placeholder="Search name, phone, message…"
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              aria-label="Search queries"
            />
            {search && (
              <button type="button" className="sourcing-search-clear" onClick={() => setSearch("")} aria-label="Clear search">
                <X size={14} />
              </button>
            )}
          </div>
          <Select
            className="sh-sort-select"
            size="sm"
            value={type}
            options={[
              { value: "all", label: "All types" },
              ...Object.entries(TYPE_LABELS).map(([value, label]) => ({ value, label })),
            ]}
            onChange={setType}
            ariaLabel="Filter by type"
          />
          {managesAll && (
            <Select
              className="sh-sort-select"
              size="sm"
              value={staff}
              options={[{ value: "all", label: "All staff" }, { value: UNASSIGNED, label: "Unassigned" }, ...people]}
              onChange={setStaff}
              ariaLabel="Filter by staff member"
            />
          )}
        </div>
      </div>

      {loadError && (
        <p className="be-banner" role="alert">
          <AlertTriangle size={14} />
          {loadError}
          <button type="button" className="sh-clear-link" onClick={reload}>
            Try again
          </button>
        </p>
      )}

      <div className="sh-resultbar">
        <span className="sh-result-count">
          {loading
            ? "Loading queries…"
            : `${formatInt(visible.length)} of ${formatInt(records.length)} quer${records.length === 1 ? "y" : "ies"}${
                records.length >= LIMIT ? ` (the newest ${formatInt(LIMIT)})` : ""
              }`}
        </span>
        {isFiltered && !loading && (
          <button type="button" className="sh-clear-link" onClick={clearFilters}>
            <X size={13} />
            Clear filters
          </button>
        )}
      </div>

      {loading ? (
        <div className="ds-empty-state">
          <Loader2 size={28} className="icon-spin" />
          <h3>Loading queries</h3>
        </div>
      ) : visible.length === 0 ? (
        !loadError && (
          <div className="ds-empty-state">
            <Inbox size={30} />
            <h3>{records.length ? "Nothing matches these filters" : "No queries yet"}</h3>
            <p>
              {records.length
                ? "Try a different search, or clear the filters."
                : managesAll
                  ? "Questions sent through the website arrive here on their own, each assigned to a staff member."
                  : "Questions sent through the website appear here when one is assigned to you."}
            </p>
          </div>
        )
      ) : (
        <div className="ds-table-wrap is-ruled">
          <table className="ds-table is-ruled">
            <thead>
              <tr>
                <th>From</th>
                <th>Type</th>
                <th>Query</th>
                <th>Status</th>
                {managesAll && <th>Assigned to</th>}
                <th>Received</th>
              </tr>
            </thead>
            <tbody>
              {visible.map((query) => (
                <tr
                  key={query.id}
                  className="is-clickable"
                  tabIndex={0}
                  onClick={() => setOpenId(query.id, { keepScroll: true })}
                  onKeyDown={(event) => {
                    if (event.key !== "Enter" && event.key !== " ") return;
                    event.preventDefault();
                    setOpenId(query.id, { keepScroll: true });
                  }}
                >
                  <td>
                    <span className="ds-who">
                      <span className="ds-avatar" aria-hidden="true">{initialsOf(query.name)}</span>
                      <span className="ds-who-text">
                        <strong className={query.name ? undefined : "ds-quiet"}>{nameOf(query)}</strong>
                        <small className="crm-record-id">{query.id}</small>
                      </span>
                    </span>
                  </td>
                  <td>{typeLabel(query)}</td>
                  <td className="is-wrap">
                    <span className="gq-summary">{summaryOf(query)}</span>
                  </td>
                  <td>
                    <span className={`be-status is-${statusOf(query).tone}`}>{statusOf(query).label}</span>
                  </td>
                  {managesAll && (
                    <td>
                      {query.assigned_staff_name ? (
                        <span className="tasks-owner-cell">
                          <UserCheck size={13} />
                          {query.assigned_staff_name}
                        </span>
                      ) : (
                        <span className="ds-quiet">Unassigned</span>
                      )}
                    </td>
                  )}
                  <td title={fullDate(query.received_at)}>{timeAgo(query.received_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {open && (
        <QueryDialog
          key={open.id}
          query={open}
          assignees={managesAll ? assignees : null}
          canDelete={canDelete}
          onChanged={applyUpdate}
          onDeleted={() => {
            setRecords((current) => current.filter((query) => query.id !== open.id));
            onActivity?.(`Deleted general query ${open.id}.`, "warn");
            close();
          }}
          onActivity={onActivity}
          onClose={close}
        />
      )}
    </div>
  );
}

interface QueryDialogProps {
  query: GeneralQueryRecord;
  /** Who it can be given to; null for a staff member, who cannot reassign. */
  assignees: { id: string; name: string }[] | null;
  canDelete: boolean;
  onChanged: (updated: GeneralQueryRecord) => void;
  onDeleted: () => void;
  onActivity?: (message: string, type?: LogEntry["type"]) => void;
  onClose: () => void;
}

function QueryDialog({ query, assignees, canDelete, onChanged, onDeleted, onActivity, onClose }: QueryDialogProps) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [remark, setRemark] = useState("");
  const dialogRef = useModalFocus<HTMLDivElement>(true, () => {
    if (!busy) onClose();
  });

  /** One change at a time. True when it went through. */
  const run = async (change: () => Promise<GeneralQueryRecord>, fallback: string): Promise<boolean> => {
    setBusy(true);
    setError("");
    try {
      onChanged(await change());
      return true;
    } catch (reason) {
      setError(messageOf(reason, fallback));
      return false;
    } finally {
      setBusy(false);
    }
  };

  const moveTo = async (next: (typeof STATUSES)[number]) => {
    if (await run(() => updateGeneralQueryAPI(query.id, next.key), "Could not change the status.")) {
      onActivity?.(`General query ${query.id} marked ${next.label.toLowerCase()}.`);
    }
  };

  const addRemark = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!remark.trim()) return;
    if (await run(() => addGeneralQueryRemarkAPI(query.id, remark.trim()), "Could not save the remark.")) setRemark("");
  };

  const reassign = async (staffId: string) => {
    if (staffId === query.assigned_staff_id) return;
    const name = assignees?.find((person) => person.id === staffId)?.name ?? "another staff member";
    if (await run(() => assignGeneralQueryAPI(query.id, staffId), "Could not reassign the query.")) {
      onActivity?.(`General query ${query.id} given to ${name}.`);
    }
  };

  const remove = async () => {
    const confirmed = await confirmDialog({
      title: "Delete this query?",
      message: "This removes the question and its remarks for good. If it has been dealt with, close it instead.",
      confirmLabel: "Delete permanently",
      danger: true,
    });
    if (!confirmed) return;
    setBusy(true);
    setError("");
    try {
      await deleteGeneralQueryAPI(query.id);
      onDeleted();
    } catch (reason) {
      setError(messageOf(reason, "Could not delete the query."));
      setBusy(false);
    }
  };

  const facts: { label: string; value: React.ReactNode }[] = [
    {
      label: "Phone",
      value: query.phone && <CallLink className="sh-link" phone={query.phone} name={query.name}>{query.phone}</CallLink>,
    },
    {
      label: "WhatsApp",
      value: query.whatsapp && query.whatsapp !== query.phone &&
        <CallLink className="sh-link" phone={query.whatsapp} name={query.name}>{query.whatsapp}</CallLink>,
    },
    { label: "Email", value: query.email && <a className="sh-link" href={`mailto:${query.email}`}>{query.email}</a> },
    { label: "City", value: [query.city, query.state, query.country].filter(Boolean).join(", ") },
    { label: "Looking for", value: query.looking_for },
    { label: "Received", value: fullDate(query.received_at) },
    { label: "Assigned to", value: assignees ? null : query.assigned_staff_name },
  ].filter((fact) => Boolean(fact.value));

  return (
    <div className="cm-overlay active" onClick={() => !busy && onClose()}>
      <div
        ref={dialogRef}
        className="cm-dialog be-dialog"
        onClick={(event) => event.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-label={`General query ${query.id}`}
        tabIndex={-1}
      >
        <div className="be-dialog-head">
          <div className="be-dialog-headings">
            <span className="be-dialog-eyebrow">
              <Hash size={12} />
              {query.id}
              <span className={`be-status is-${statusOf(query).tone}`}>{statusOf(query).label}</span>
            </span>
            <h2 className="be-dialog-title">{nameOf(query)}</h2>
            <p className="be-dialog-sub">{typeLabel(query)} query from the website</p>
          </div>
          <button type="button" className="sh-modal-close" onClick={onClose} disabled={busy} aria-label="Close query">
            <X size={18} />
          </button>
        </div>

        <div className="modal-body be-dialog-body">
          {query.message && (
            <section className="be-quote">
              <span className="be-quote-label">Their message</span>
              <p className="be-quote-body" dir="auto">{query.message}</p>
            </section>
          )}

          <dl className="be-facts">
            {facts.map((fact) => (
              <div className="be-fact" key={fact.label}>
                <dt className="be-fact-label">{fact.label}</dt>
                <dd className="be-fact-value">{fact.value}</dd>
              </div>
            ))}
          </dl>

          {assignees && (
            <div className="sh-field">
              <label className="modal-label" htmlFor="gq-owner">Assigned to</label>
              <Select
                id="gq-owner"
                value={query.assigned_staff_id ?? ""}
                placeholder={query.assigned_staff_name || (assignees.length ? "Unassigned" : "No active staff")}
                options={assignees.map((person) => ({ value: person.id, label: person.name }))}
                onChange={(staffId) => void reassign(staffId)}
                disabled={busy || assignees.length === 0}
              />
            </div>
          )}

          <section className="gq-remarks">
            <span className="be-quote-label">Remarks</span>
            {query.remarks.length === 0 && <p className="be-hint">Nothing noted yet.</p>}
            {query.remarks.map((entry) => (
              <article className="be-quote is-note" key={entry.id}>
                <p className="be-quote-body" dir="auto">{entry.text}</p>
                <small className="be-hint">{entry.author_name} · {fullDate(entry.created_at)}</small>
              </article>
            ))}
            <form onSubmit={addRemark} className="gq-remark-form">
              <textarea
                className="modal-textarea"
                value={remark}
                onChange={(event) => setRemark(event.target.value)}
                maxLength={2000}
                placeholder="What was said, or what happens next"
                aria-label="Add a remark"
              />
              <button type="submit" className="db-btn" disabled={busy || !remark.trim()}>Add remark</button>
            </form>
          </section>

          {error && (
            <p className="sh-form-error" role="alert">
              <AlertTriangle size={14} />
              {error}
            </p>
          )}
        </div>

        <div className="modal-footer be-dialog-foot">
          {canDelete ? (
            <button type="button" className="be-danger-link" onClick={() => void remove()} disabled={busy}>
              <Trash2 size={14} />
              Delete
            </button>
          ) : (
            <span className="be-dialog-eyebrow"><MessageCircleQuestionMark size={14} />General query</span>
          )}
          <div className="be-foot-actions">
            {STATUSES.filter((next) => next.key !== query.status).map((next) => (
              <button
                key={next.key}
                type="button"
                className={next.key === "in_progress" ? "db-btn is-primary" : "modal-cancel-btn"}
                disabled={busy}
                onClick={() => void moveTo(next)}
              >
                {next.key === "new" ? "Mark as new" : next.key === "closed" ? "Close query" : query.status === "closed" ? "Reopen" : "Start"}
              </button>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}
