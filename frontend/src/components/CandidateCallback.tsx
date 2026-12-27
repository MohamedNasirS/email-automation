"use client";

import { useEffect, useState } from "react";
import {
  AlarmClock,
  CalendarClock,
  CheckCircle2,
  History,
  Loader2,
  Pause,
  Phone,
  PhoneCall,
  PhoneIncoming,
  PhoneMissed,
  PhoneOff,
  PhoneOutgoing,
  Play,
  X,
  type LucideIcon,
} from "lucide-react";

import CallLink from "@/components/CallLink";
import DateTimePicker from "@/components/ui/DateTimePicker";
import {
  callRecordingUrl,
  completeCallbackAPI,
  getCandidateCallsAPI,
  scheduleCallbackAPI,
  type CallStatus,
  type CandidateCall,
  type CandidateCallsResponse,
} from "@/lib/api";

/**
 * A candidate's call back, in a section of its own on the profile.
 *
 * It used to be a fourth verdict button ("Callback") that meant "rang, no
 * answer, try again in 24 hours". A call back is not a verdict on the
 * candidate, though: a shortlisted candidate can still need a call on Friday.
 * So it lives here, with a time the recruiter picks, a note, a "mark as
 * called" that closes it, and the calls the team's phones logged with this
 * candidate's number underneath, so the reason for the call back is in view.
 *
 * The Callbacks page, the bell and the PlaceDesk Calls app all read the same
 * `callback_at` this sets.
 */

interface CandidateCallbackProps {
  candidateId: string;
  candidateName: string;
  phone?: string | null;
  /** Whether this reader may schedule and close call backs (owner, or admin/manager). */
  canEdit: boolean;
  /** Something changed that the rest of the page shows: the verdict, the Callbacks count. */
  onChanged?: () => void;
  onToast?: (message: string, type?: "success" | "error" | "info") => void;
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];

function clockOf(date: Date): string {
  const hours = date.getHours();
  return `${hours % 12 || 12}:${String(date.getMinutes()).padStart(2, "0")} ${hours < 12 ? "am" : "pm"}`;
}

/** "Fri 12 Dec, 6:00 pm" in the reader's own time zone. */
function whenOf(iso: string): string {
  const date = new Date(iso);
  return `${DAYS[date.getDay()]} ${date.getDate()} ${MONTHS[date.getMonth()]}, ${clockOf(date)}`;
}

/** "in 3h", "2d 4h ago": how far a time is from now. */
function spanFrom(iso: string, now: number): string {
  const minutes = Math.round((new Date(iso).getTime() - now) / 60_000);
  const size = Math.abs(minutes);
  const text =
    size < 60 ? `${Math.max(1, size)}m`
      : size < 1440 ? `${Math.floor(size / 60)}h${size % 60 && size < 600 ? ` ${size % 60}m` : ""}`
        : `${Math.floor(size / 1440)}d${Math.floor((size % 1440) / 60) ? ` ${Math.floor((size % 1440) / 60)}h` : ""}`;
  return minutes >= 0 ? `in ${text}` : `${text} ago`;
}

/** yyyy-mm-ddTHH:mm in local time, the shape DateTimePicker speaks. */
function localValue(date: Date): string {
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function at(base: Date, dayOffset: number, hour: number, minute = 0): Date {
  return new Date(base.getFullYear(), base.getMonth(), base.getDate() + dayOffset, hour, minute);
}

/** The times a recruiter reaches for, worked out from the moment the form opened. */
function quickPicks(now: Date): { label: string; value: Date }[] {
  const picks: { label: string; value: Date }[] = [];
  const inAnHour = new Date(now.getTime() + 60 * 60_000);
  inAnHour.setMinutes(Math.ceil(inAnHour.getMinutes() / 15) * 15, 0, 0);
  picks.push({ label: "In 1 hour", value: inAnHour });
  if (now.getHours() < 17) picks.push({ label: "This evening, 6 pm", value: at(now, 0, 18) });
  picks.push({ label: "Tomorrow, 10 am", value: at(now, 1, 10) });
  picks.push({ label: "Tomorrow, 6 pm", value: at(now, 1, 18) });
  const toMonday = ((8 - now.getDay()) % 7) || 7;
  picks.push({ label: "Next Monday, 10 am", value: at(now, toMonday, 10) });
  return picks;
}

const STATE_META = {
  overdue: { label: "Overdue", tone: "bad" },
  due: { label: "Due now", tone: "warn" },
  scheduled: { label: "Scheduled", tone: "info" },
} as const;

const CALL_META: Record<CallStatus, { icon: LucideIcon; label: string }> = {
  picked: { icon: PhoneCall, label: "Picked" },
  not_answered: { icon: PhoneOff, label: "No answer" },
  talked_later: { icon: PhoneCall, label: "Called back later" },
  missed: { icon: PhoneMissed, label: "Missed" },
  declined: { icon: PhoneOff, label: "Declined" },
};

function durationOf(seconds: number): string {
  const minutes = Math.floor(seconds / 60);
  return `${minutes}:${String(seconds % 60).padStart(2, "0")}`;
}

export default function CandidateCallback({
  candidateId,
  candidateName,
  phone,
  canEdit,
  onChanged,
  onToast,
}: CandidateCallbackProps) {
  const [data, setData] = useState<CandidateCallsResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [readAt, setReadAt] = useState(() => Date.now());
  const [reloadKey, setReloadKey] = useState(0);

  /** null: the form is closed. Otherwise the picked time, local, and the note. */
  const [draft, setDraft] = useState<{ when: string; note: string; picks: { label: string; value: Date }[] } | null>(null);
  const [doneNote, setDoneNote] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [playing, setPlaying] = useState<string | null>(null);
  const [showAll, setShowAll] = useState(false);

  useEffect(() => {
    let cancelled = false;
    getCandidateCallsAPI(candidateId)
      .then((response) => {
        if (cancelled) return;
        setData(response);
        setReadAt(Date.now());
        setError(null);
      })
      .catch((reason: unknown) => {
        if (!cancelled) setError(reason instanceof Error ? reason.message : "Could not load calls.");
      });
    return () => { cancelled = true; };
  }, [candidateId, reloadKey]);

  const callback = data?.callback ?? null;

  const openForm = () => {
    const now = new Date();
    const picks = quickPicks(now);
    // An overdue call back keeps its old time on record, but that time has
    // passed and would be refused: the form starts on the first quick pick.
    const current =
      callback?.callback_at && new Date(callback.callback_at).getTime() > now.getTime()
        ? localValue(new Date(callback.callback_at))
        : "";
    setDraft({ when: current || localValue(picks[0].value), note: callback?.callback_note ?? "", picks });
    setDoneNote(null);
  };

  const schedule = async () => {
    if (!draft?.when) return;
    const instant = new Date(draft.when);
    if (Number.isNaN(instant.getTime())) return;
    setSaving(true);
    try {
      const response = await scheduleCallbackAPI(candidateId, instant.toISOString(), draft.note.trim());
      setData((current) => (current ? { ...current, ...response } : current));
      setReadAt(Date.now());
      setDraft(null);
      onToast?.(`Call back with ${candidateName} set for ${whenOf(instant.toISOString())}.`, "success");
      onChanged?.();
    } catch (reason) {
      onToast?.(reason instanceof Error ? reason.message : "Could not set the call back.", "error");
    } finally {
      setSaving(false);
    }
  };

  const complete = async () => {
    setSaving(true);
    try {
      const response = await completeCallbackAPI(candidateId, (doneNote ?? "").trim());
      setData((current) => (current ? { ...current, ...response } : current));
      setDoneNote(null);
      onToast?.(`Call back with ${candidateName} marked as done.`, "success");
      onChanged?.();
      // The call just made may already be on the phone's log.
      setReloadKey((key) => key + 1);
    } catch (reason) {
      onToast?.(reason instanceof Error ? reason.message : "Could not close the call back.", "error");
    } finally {
      setSaving(false);
    }
  };

  const calls = data?.calls ?? [];
  const shownCalls = showAll ? calls : calls.slice(0, 5);
  const picked = calls.filter((call) => call.status === "picked").length;
  const telNumber = phone ? phone.replace(/[^\d+]/g, "") : "";

  return (
    <section className="cprof-card cb-card" aria-labelledby="cb-title">
      <div className="cb-head">
        <div>
          <h3 id="cb-title" className="cprof-card-title">Call back</h3>
          <p className="cb-sub">
            {callback ? "A call back is owed to this candidate." : "No call back is scheduled."}
          </p>
        </div>
        {telNumber && (
          <CallLink className="db-btn" phone={phone || telNumber} name={candidateName}>
            <Phone size={14} /> Call {phone}
          </CallLink>
        )}
      </div>

      {error && !data && <div className="cscreen-error" role="alert">{error}</div>}
      {!data && !error && (
        <div className="cb-loading"><Loader2 size={15} className="icon-spin" /> Loading calls…</div>
      )}

      {data && (
        <>
          {/* ── The call back itself ─────────────────────────────────────── */}
          {callback && !draft && (
            <div className={`cb-task is-${callback.state}`}>
              <span className="cb-task-icon" aria-hidden="true"><AlarmClock size={18} /></span>
              <div className="cb-task-text">
                <span className="cb-task-line">
                  <strong>{callback.due_at ? whenOf(callback.due_at) : "As soon as possible"}</strong>
                  <span className={`ds-status is-${STATE_META[callback.state].tone}`}>
                    <i aria-hidden="true" />
                    {STATE_META[callback.state].label}
                  </span>
                </span>
                <small>
                  {callback.due_at && spanFrom(callback.due_at, readAt)}
                  {callback.callback_at
                    ? callback.callback_set_by_name ? ` · set by ${callback.callback_set_by_name}` : " · set on the phone"
                    : " · 24 hours after the no-answer verdict"}
                  {callback.staff_name && ` · owner ${callback.staff_name}`}
                </small>
                {callback.callback_note && <p className="cb-note">“{callback.callback_note}”</p>}
              </div>
              {canEdit && (
                <div className="cb-task-actions">
                  {doneNote === null ? (
                    <>
                      <button type="button" className="db-btn is-primary" onClick={() => setDoneNote("")} disabled={saving}>
                        <CheckCircle2 size={14} /> Mark as called
                      </button>
                      <button type="button" className="db-btn" onClick={openForm} disabled={saving}>
                        <CalendarClock size={14} /> Reschedule
                      </button>
                    </>
                  ) : null}
                </div>
              )}
            </div>
          )}

          {callback && doneNote !== null && !draft && (
            <div className="cb-form">
              <label className="cb-label" htmlFor="cb-done-note">What happened on the call? <span>Optional</span></label>
              <input
                id="cb-done-note"
                className="cb-input"
                value={doneNote}
                maxLength={500}
                onChange={(event) => setDoneNote(event.target.value)}
                placeholder="e.g. Spoke to him, sending documents tomorrow"
                autoFocus
              />
              <div className="cb-form-actions">
                <button type="button" className="db-btn is-primary" onClick={() => void complete()} disabled={saving}>
                  {saving ? <Loader2 size={14} className="icon-spin" /> : <CheckCircle2 size={14} />} Close call back
                </button>
                <button type="button" className="db-btn is-quiet" onClick={() => setDoneNote(null)} disabled={saving}>
                  Cancel
                </button>
              </div>
              {data.callback?.evaluation_status === "callback" && (
                <p className="cb-hint">The candidate&apos;s verdict goes back to Pending, ready for a real one.</p>
              )}
            </div>
          )}

          {!callback && !draft && canEdit && (
            <button type="button" className="cb-empty" onClick={openForm}>
              <CalendarClock size={18} aria-hidden="true" />
              <span>
                <strong>Schedule a call back</strong>
                <small>Pick a time. You&apos;ll be reminded from the call icon in the top bar and on your phone.</small>
              </span>
            </button>
          )}

          {draft && (
            <div className="cb-form">
              <span className="cb-label">{callback ? "Move the call back to" : "Call back on"}</span>
              <div className="cb-picks" role="group" aria-label="Quick times">
                {draft.picks.map((pick) => {
                  const value = localValue(pick.value);
                  return (
                    <button
                      key={pick.label}
                      type="button"
                      className={`cb-pick ${draft.when === value ? "is-on" : ""}`}
                      aria-pressed={draft.when === value}
                      onClick={() => setDraft({ ...draft, when: value })}
                    >
                      {pick.label}
                    </button>
                  );
                })}
              </div>
              <DateTimePicker
                value={draft.when}
                onChange={(value) => setDraft({ ...draft, when: value })}
                ariaLabel="Call-back time"
              />
              <label className="cb-label" htmlFor="cb-note">Note <span>Optional</span></label>
              <input
                id="cb-note"
                className="cb-input"
                value={draft.note}
                maxLength={500}
                onChange={(event) => setDraft({ ...draft, note: event.target.value })}
                placeholder="e.g. Asked to call after 6 pm, about the Dubai welder job"
              />
              <div className="cb-form-actions">
                <button type="button" className="db-btn is-primary" onClick={() => void schedule()} disabled={saving || !draft.when}>
                  {saving ? <Loader2 size={14} className="icon-spin" /> : <CalendarClock size={14} />}
                  {callback ? "Save new time" : "Schedule call back"}
                </button>
                <button type="button" className="db-btn is-quiet" onClick={() => setDraft(null)} disabled={saving}>
                  <X size={14} /> Cancel
                </button>
              </div>
            </div>
          )}

          {/* ── The calls the team's phones logged with this number ──────── */}
          <div className="cb-calls">
            <h4 className="cb-calls-title">
              Calls with {candidateName}
              {calls.length > 0 && (
                <span>{calls.length} call{calls.length === 1 ? "" : "s"} · {picked} picked</span>
              )}
            </h4>
            {calls.length === 0 ? (
              <p className="cb-hint">
                {data.numbers === 0
                  ? "No phone number on file to match calls against."
                  : "No calls logged with this number yet. Calls appear here once a recruiter's phone is linked to PlaceDesk Calls."}
              </p>
            ) : (
              <ol className="cb-call-list">
                {shownCalls.map((call) => (
                  <CallRow
                    key={call.id}
                    call={call}
                    playing={playing === call.id}
                    onPlay={() => setPlaying(playing === call.id ? null : call.id)}
                  />
                ))}
              </ol>
            )}
            {calls.length > 5 && (
              <button type="button" className="db-btn is-quiet cb-more" onClick={() => setShowAll(!showAll)}>
                {showAll ? "Show fewer" : `Show all ${calls.length} calls`}
              </button>
            )}
          </div>

          {data.history.length > 0 && (
            <details className="cb-history">
              <summary><History size={13} aria-hidden="true" /> Call-back history ({data.history.length})</summary>
              <ol>
                {data.history.map((entry, index) => (
                  <li key={`${entry.at}-${index}`}>
                    <strong>{entry.by_name || "Someone"}</strong>{" "}
                    {entry.action === "done"
                      ? "marked it as called"
                      : `set it for ${entry.callback_at ? whenOf(entry.callback_at) : "—"}`}
                    {entry.at && <time dateTime={entry.at}> · {whenOf(entry.at)}</time>}
                    {entry.note && <p className="cb-note">“{entry.note}”</p>}
                  </li>
                ))}
              </ol>
            </details>
          )}
        </>
      )}
    </section>
  );
}

function CallRow({ call, playing, onPlay }: { call: CandidateCall; playing: boolean; onPlay: () => void }) {
  const meta = CALL_META[call.status];
  const DirectionIcon = call.direction === "outgoing" ? PhoneOutgoing : PhoneIncoming;
  const StatusIcon = meta.icon;
  return (
    <li className={`cb-call is-${call.status === "picked" ? "picked" : "missed"}`}>
      <span className="cb-call-icon" aria-hidden="true"><StatusIcon size={14} /></span>
      <div className="cb-call-text">
        <span className="cb-call-line">
          <strong>{meta.label}</strong>
          <span className="cb-call-dir"><DirectionIcon size={12} aria-hidden="true" />{call.direction === "outgoing" ? "Outgoing" : "Incoming"}</span>
          {call.duration_sec > 0 && <span>{durationOf(call.duration_sec)}</span>}
          {call.outcome_label && <span className="cb-call-outcome">{call.outcome_label}</span>}
        </span>
        <small>
          {call.started_at ? whenOf(call.started_at) : "—"}
          {call.user_name && ` · ${call.user_name}`}
        </small>
        {call.notes && <p className="cb-note">{call.notes}</p>}
        {playing && (
          <audio className="cb-audio" src={callRecordingUrl(call.id)} controls autoPlay onEnded={onPlay} />
        )}
      </div>
      {call.has_recording && (
        <button type="button" className="ds-act" onClick={onPlay} aria-label={playing ? "Stop the recording" : "Play the recording"} title={playing ? "Stop" : "Play recording"}>
          {playing ? <Pause size={13} /> : <Play size={13} />}
        </button>
      )}
    </li>
  );
}
