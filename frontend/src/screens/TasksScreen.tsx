"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlarmClock,
  CalendarClock,
  CheckCircle2,
  ChevronRight,
  ListChecks,
  Loader2,
  Phone,
  RefreshCw,
  Search,
  TriangleAlert,
  UserCheck,
} from "lucide-react";

import CallLink from "@/components/CallLink";
import Select from "@/components/ui/Select";
import { completeCallbackAPI, listTasksAPI, type CallbackTask, type CallbackTasksResponse } from "@/lib/api";
import { formatDayLong, initialsOf } from "@/lib/format";
import { useRouteState } from "@/lib/route";

/**
 * The follow-up list: every candidate somebody rang who did not pick up, or
 * who asked to be called back at a time the recruiter set on their phone.
 *
 * One screen, read two ways. A staff member opens it to see what they owe
 * today; an admin opens the same screen and sees every desk, which is why the
 * owner column and the per-staff filter appear only for them rather than
 * being a second screen that would have to be kept in step with this one.
 *
 * A call back is closed with "Mark as called", here or in the Call back
 * section of the candidate's profile, or by the outcome recorded on the phone
 * after the call. Both write the candidate record itself, so the list never
 * disagrees with the record it describes.
 */

type StateKey = CallbackTask["state"];

interface TasksScreenProps {
  /** Open a candidate's own screen. Absent when there is nowhere to go. */
  onOpenCandidate?: (candidateId: string) => void;
  /** How often to re-read, in milliseconds. */
  refreshMs?: number;
  /**
   * Bumped by the shell when something may have changed what is outstanding —
   * a verdict saved elsewhere, most of all. A candidate whose verdict is no
   * longer "callback" is no longer a task, and this is how that row leaves the
   * screen at the moment it stops being true rather than at the next poll.
   */
  refreshNonce?: number;
  onToast?: (message: string, type?: "success" | "error" | "info") => void;
  /** Something changed that the rest of the app counts: the rail badge. */
  onChanged?: () => void;
}

const STATE_META: Record<StateKey, { label: string; tone: string; blurb: string }> = {
  overdue: {
    label: "Overdue",
    tone: "bad",
    blurb: "Due more than a day ago and still not called back.",
  },
  due: {
    label: "Due now",
    tone: "warn",
    blurb: "Their call-back time has come — these are ready to call.",
  },
  scheduled: {
    label: "Scheduled",
    tone: "info",
    blurb: "Not due yet: at the time somebody picked, or 24 hours after an unanswered call.",
  },
};

const FILTERS: { id: "all" | StateKey; label: string }[] = [
  { id: "all", label: "All callbacks" },
  { id: "overdue", label: "Overdue" },
  { id: "due", label: "Due now" },
  { id: "scheduled", label: "Scheduled" },
];

/** "3d 4h", "6h", "40m" — the shape a person reads a waiting time in. */
function formatSpan(hours: number): string {
  const total = Math.max(0, hours);
  if (total < 1) return `${Math.max(1, Math.round(total * 60))}m`;
  if (total < 24) return `${Math.round(total)}h`;
  const days = Math.floor(total / 24);
  const rest = Math.round(total % 24);
  return rest ? `${days}d ${rest}h` : `${days}d`;
}

/** "Due in 3h", "Due 2d 4h ago": the due time as a person reads it at a glance. */
function dueSpan(dueAt: string, now: number): string {
  const hours = (new Date(dueAt).getTime() - now) / 3_600_000;
  return hours > 0 ? `Due in ${formatSpan(hours)}` : `Due ${formatSpan(-hours)} ago`;
}

/** "Sat, Jul 19, 3:30 PM" in the reader's own time zone. */
function dueWhen(dueAt: string): string {
  const date = new Date(dueAt);
  const hours = date.getHours();
  const clock = `${hours % 12 || 12}:${String(date.getMinutes()).padStart(2, "0")} ${hours < 12 ? "AM" : "PM"}`;
  return `${formatDayLong(date)}, ${clock}`;
}

export default function TasksScreen({
  onOpenCandidate,
  refreshMs = 60_000,
  refreshNonce = 0,
  onToast,
  onChanged,
}: TasksScreenProps) {
  const [data, setData] = useState<CallbackTasksResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [filter, setFilter] = useRouteState<"all" | StateKey>("tasks.filter", "all");
  /** When the list was last read: the clock the "due in" times are measured against. */
  const [readAt, setReadAt] = useState(() => Date.now());
  const [owner, setOwner] = useRouteState("tasks.owner", "ALL");
  const [query, setQuery] = useRouteState("tasks.query", "");
  /** The candidate whose call back is being closed, while the request is out. */
  const [closing, setClosing] = useState<string | null>(null);

  /**
   * Bumped to ask for a fresh read. The fetch lives in an effect keyed on this
   * rather than in a callback the timer and the button both await, so a reload
   * in flight is cancelled by the cleanup when the screen closes.
   */
  const [reloadKey, setReloadKey] = useState(0);
  const reload = useCallback(() => {
    setRefreshing(true);
    setReloadKey((key) => key + 1);
  }, []);

  useEffect(() => {
    let cancelled = false;
    listTasksAPI()
      .then((response) => {
        if (cancelled) return;
        setData(response);
        setReadAt(Date.now());
        setError(null);
      })
      .catch((reason: unknown) => {
        if (cancelled) return;
        setError(reason instanceof Error ? reason.message : "Could not load callbacks.");
      })
      .finally(() => {
        if (cancelled) return;
        setLoading(false);
        setRefreshing(false);
      });
    return () => { cancelled = true; };
  }, [reloadKey, refreshNonce]);

  // Re-read on a timer, because a task becomes due and then overdue while the
  // screen is sitting open — the states are the whole point of the list, and a
  // list that only tells the truth at the moment it was opened is worse than
  // one that admits it is stale.
  useEffect(() => {
    if (!refreshMs) return;
    const timer = window.setInterval(reload, refreshMs);
    return () => window.clearInterval(timer);
  }, [reload, refreshMs]);

  const items = useMemo(() => data?.items ?? [], [data]);
  const isAdminView = data?.scope === "all";

  /**
   * The staff members who actually have work outstanding, for the picker, each
   * with what they are sitting on — the admin's reason for opening this screen.
   */
  const owners = useMemo(() => {
    const rows = new Map<string, { name: string; total: number; overdue: number; due: number }>();
    for (const task of items) {
      if (!task.staff_id) continue;
      const row = rows.get(task.staff_id) ?? {
        name: task.staff_name || "Unnamed staff",
        total: 0,
        overdue: 0,
        due: 0,
      };
      row.total += 1;
      if (task.state === "overdue") row.overdue += 1;
      if (task.state === "due") row.due += 1;
      rows.set(task.staff_id, row);
    }
    return [...rows.entries()]
      .map(([id, row]) => ({ id, ...row }))
      .sort((x, y) => x.name.localeCompare(y.name));
  }, [items]);

  const visible = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return items.filter((task) => {
      if (filter !== "all" && task.state !== filter) return false;
      if (owner !== "ALL" && task.staff_id !== owner) return false;
      if (!needle) return true;
      return [
        task.candidate_name,
        task.candidate_code,
        task.phone,
        task.email,
        task.job_title,
        task.remarks,
        task.staff_name,
      ]
        .filter(Boolean)
        .some((field) => field.toLowerCase().includes(needle));
    });
  }, [items, filter, owner, query]);

  const counts = data?.counts ?? { total: 0, overdue: 0, due: 0, scheduled: 0 };

  const markCalled = async (task: CallbackTask) => {
    setClosing(task.candidate_id);
    try {
      await completeCallbackAPI(task.candidate_id);
      onToast?.(`Call back with ${task.candidate_name} marked as done.`, "success");
      onChanged?.();
      reload();
    } catch (reason) {
      onToast?.(reason instanceof Error ? reason.message : "Could not close the call back.", "error");
    } finally {
      setClosing(null);
    }
  };

  if (loading) {
    return (
      <div className="ds-page">
        <div className="ds-empty-state">
          <Loader2 size={28} className="icon-spin" />
          <h3>Loading callbacks</h3>
          <p>Reading the call backs outstanding on your candidates.</p>
        </div>
      </div>
    );
  }

  // Nothing was ever read: zeros and "No callbacks outstanding" would be a
  // claim the screen cannot make, so it says the load failed instead.
  if (error && !data) {
    return (
      <div className="ds-page tasks-page">
        <section className="db-card db-feedback is-error" role="alert">
          <span className="db-feedback-icon"><TriangleAlert size={20} /></span>
          <div><strong>Could not load callbacks</strong><span>{error}</span></div>
          <button type="button" className="db-btn" onClick={reload} disabled={refreshing}>
            {refreshing ? <Loader2 size={14} className="icon-spin" /> : <RefreshCw size={14} />} Try again
          </button>
        </section>
      </div>
    );
  }

  return (
    <div className="ds-page tasks-page">
      {error && <div className="cscreen-error" role="alert">{error}</div>}

      {/* ── The four readings, which are also the filter ───────────────── */}
      <div className="ds-stats" role="tablist" aria-label="Filter callbacks by state">
        {FILTERS.map(({ id, label }) => {
          const value = id === "all" ? counts.total : counts[id];
          const alert = id === "overdue" && counts.overdue > 0;
          const Icon =
            id === "all" ? ListChecks : id === "overdue" ? TriangleAlert : id === "due" ? AlarmClock : CalendarClock;
          return (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={filter === id}
              className={`ds-stat ${filter === id ? "is-on" : ""}`}
              onClick={() => setFilter(id)}
            >
              <span className="ds-stat-top">
                <span className="ds-stat-label">{label}</span>
                <span className={`ds-stat-icon ${alert ? "is-alert" : ""}`} aria-hidden="true">
                  <Icon size={16} strokeWidth={2} />
                </span>
              </span>
              <span className={`ds-stat-value ${alert ? "is-alert" : ""}`}>{value}</span>
              <span className="ds-stat-foot">
                {id === "all"
                  ? isAdminView
                    ? "Across every staff member"
                    : "On candidates allocated to you"
                  : STATE_META[id].blurb}
              </span>
            </button>
          );
        })}
      </div>

      {/* ── The tasks themselves ───────────────────────────────────────── */}
      <section className="ds-panel">
        <div className="ds-panel-head is-split">
          <div>
            <h2 className="ds-panel-title">
              {FILTERS.find((entry) => entry.id === filter)?.label ?? "All callbacks"}
            </h2>
            <p className="ds-panel-sub">
              Mark one as called once you have spoken to the candidate. Open a candidate to reschedule.
              {refreshing && " Refreshing…"}
            </p>
          </div>

          <div className="ds-panel-tools">
            <label className="ds-search">
              <Search size={15} />
              <input
                type="search"
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                placeholder="Search name, phone or note"
                aria-label="Search callbacks"
              />
            </label>
            {isAdminView && owners.length > 0 && (
              <Select
                className="ds-select-control"
                size="sm"
                value={owner}
                options={[
                  { value: "ALL", label: "All staff", hint: `${items.length} callback${items.length === 1 ? "" : "s"}` },
                  ...owners.map((row) => ({
                    value: row.id,
                    label: row.name,
                    hint: `${row.total} callback${row.total === 1 ? "" : "s"}${row.overdue > 0 ? ` · ${row.overdue} overdue` : ""}`,
                  })),
                ]}
                onChange={setOwner}
                ariaLabel="Filter by staff member"
              />
            )}
            <button
              type="button"
              className="ds-ghost-btn is-sm"
              onClick={reload}
              disabled={refreshing}
            >
              {refreshing ? <Loader2 size={14} className="icon-spin" /> : <RefreshCw size={14} />}
              Refresh
            </button>
          </div>
        </div>

        {visible.length === 0 ? (
          <div className="ds-empty-state">
            <CheckCircle2 size={30} />
            <h3>{items.length === 0 ? "No callbacks outstanding" : "Nothing in this view"}</h3>
            <p>
              {items.length === 0
                ? "A candidate appears here when a call back is scheduled on their profile or the phone, or a call to them goes unanswered."
                : "Clear the search or pick a different state to see the rest."}
            </p>
          </div>
        ) : (
          <div className="ds-table-wrap is-ruled">
            <table className="ds-table is-ruled">
              <thead>
                <tr>
                  <th>Candidate</th>
                  <th>Contact</th>
                  <th>Note</th>
                  <th>Due</th>
                  <th>State</th>
                  {isAdminView && <th>Owner</th>}
                  <th className="is-actions" aria-label="Actions">Actions</th>
                </tr>
              </thead>
              <tbody>
                {visible.map((task) => {
                  const meta = STATE_META[task.state];
                  return (
                    <tr
                      key={task.candidate_id}
                      className={onOpenCandidate ? "is-clickable" : ""}
                      onClick={onOpenCandidate ? () => onOpenCandidate(task.candidate_id) : undefined}
                      tabIndex={onOpenCandidate ? 0 : undefined}
                      onKeyDown={onOpenCandidate ? (event) => {
                        // The phone link and the row button keep their own keys.
                        if (event.target !== event.currentTarget) return;
                        if (event.key === "Enter" || event.key === " ") {
                          event.preventDefault();
                          onOpenCandidate(task.candidate_id);
                        }
                      } : undefined}
                    >
                      <td>
                        <span className="ds-who">
                          <span className="ds-avatar" aria-hidden="true">
                            {initialsOf(task.candidate_name)}
                          </span>
                          <span className="ds-who-text">
                            <strong title={task.candidate_name}>{task.candidate_name}</strong>
                            {task.candidate_code && (
                              <small className="crm-record-id">Candidate ID · {task.candidate_code}</small>
                            )}
                            <small>
                              {[task.job_title, task.destination_country].filter(Boolean).join(" · ") ||
                                "No job preference recorded"}
                            </small>
                          </span>
                        </span>
                      </td>

                      {/* The number is the task. It is a link rather than text
                          so the call can be placed from the row on a phone. */}
                      <td onClick={(event) => event.stopPropagation()}>
                        {task.phone ? (
                          <CallLink className="tasks-phone" phone={task.phone} name={task.candidate_name}>
                            <Phone size={12} />
                            {task.phone}
                          </CallLink>
                        ) : (
                          <span className="ds-quiet">No number on file</span>
                        )}
                        {task.email && <small className="tasks-sub">{task.email}</small>}
                      </td>

                      <td className="is-wrap">
                        {task.callback_note || task.remarks ? (
                          <span className="tasks-remark" title={task.callback_note || task.remarks}>
                            {task.callback_note || task.remarks}
                          </span>
                        ) : (
                          <span className="ds-quiet">No note was left</span>
                        )}
                      </td>

                      <td>
                        <span className={`ds-sla ${task.state === "overdue" ? "is-over" : task.state === "due" ? "is-soon" : ""}`}>
                          <AlarmClock size={12} />
                          {task.due_at ? dueSpan(task.due_at, readAt) : "No time set"}
                        </span>
                        <small className="tasks-sub">
                          {task.due_at
                            ? `${dueWhen(task.due_at)}${
                                task.callback_at
                                  ? task.callback_set_by_name ? ` · set by ${task.callback_set_by_name}` : " · set on the phone"
                                  : " · after an unanswered call"
                              }`
                            : "No timestamp"}
                        </small>
                      </td>

                      <td>
                        <span className={`ds-status is-${meta.tone}`}>
                          <i aria-hidden="true" />
                          {meta.label}
                        </span>
                      </td>

                      {isAdminView && (
                        <td>
                          {task.staff_name ? (
                            <span className="tasks-owner-cell">
                              <UserCheck size={13} />
                              {task.staff_name}
                            </span>
                          ) : (
                            <span className="ds-quiet">Unallocated</span>
                          )}
                        </td>
                      )}

                      <td className="is-actions" onClick={(event) => event.stopPropagation()}>
                        <div className="ds-acts">
                          <button
                            type="button"
                            className="ds-act"
                            title={`Mark the call back with ${task.candidate_name} as done`}
                            aria-label={`Mark the call back with ${task.candidate_name} as done`}
                            onClick={() => void markCalled(task)}
                            disabled={closing !== null}
                          >
                            {closing === task.candidate_id ? <Loader2 size={14} className="icon-spin" /> : <CheckCircle2 size={14} />}
                          </button>
                          {onOpenCandidate && (
                            <button
                              type="button"
                              className="ds-act"
                              title={`Open ${task.candidate_name}'s profile`}
                              aria-label={`Open ${task.candidate_name}'s profile`}
                              onClick={() => onOpenCandidate(task.candidate_id)}
                            >
                              <ChevronRight size={14} />
                            </button>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
