"use client";

import { Fragment, useEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import {
  ArrowDownRight,
  ArrowUpRight,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  Clock3,
  Download,
  FileText,
  Headset,
  Loader2,
  Minus,
  Pause,
  PhoneCall,
  PhoneIncoming,
  PhoneMissed,
  PhoneOff,
  PhoneOutgoing,
  Play,
  RefreshCw,
  Search,
  Send,
  Smartphone,
  TriangleAlert,
  X,
  type LucideIcon,
} from "lucide-react";

import CallLink from "@/components/CallLink";
import { confirmDialog } from "@/components/ui/ConfirmDialog";
import DatePicker from "@/components/ui/DatePicker";
import Select from "@/components/ui/Select";
import {
  callLogCsvUrl,
  callRecordingUrl,
  callReportPdfUrl,
  getCallAnalyticsAPI,
  getCallLogPeopleAPI,
  getCallReportRecipientAPI,
  sendCallReportAPI,
  type CallAnalytics,
  type CallDirection,
  type CallLogFilters,
  type CallLogPeople,
  type CallLogPerson,
  type CallLogRow,
  type CallReportRecipient,
  type CallSeriesSlot,
  type CallStaffRow,
  type CallStatus,
} from "@/lib/api";
import { initialsOf, timeAgo } from "@/lib/format";
import { useRouteParam, useRouteState } from "@/lib/route";
import { roleLabel } from "@/lib/roles";
import styles from "./CallTracking.module.css";

/**
 * Call Tracking: every call the team's phones logged, read by the Super Admin.
 *
 * One date range and one person filter drive the whole page, the call log
 * included, so every number on it answers the same question. "Picked" is a
 * call that connected (any talk time at all). "Called back later" is a call
 * that did not connect, either way, with someone the team has talked to since,
 * so it is no longer counted as not picked. "Not picked" is everything else,
 * split into why: an outgoing call that rang out, an incoming call nobody
 * answered, or one declined on the handset. The
 * definitions live in `app/call_analytics.py`; this screen only draws them.
 *
 * The log shows a person once, however many calls they had: the server groups
 * it by phone number, and a row opens to the calls behind it.
 */

interface CallTrackingScreenProps {
  /** Open a candidate's profile. Absent when there is nowhere to go. */
  onOpenCandidate?: (candidateId: string) => void;
  onToast: (message: string, type?: "success" | "error" | "info") => void;
}

/* ------------------------------------------------------------------------ */
/*  Dates and numbers                                                        */
/* ------------------------------------------------------------------------ */

type Preset = "today" | "yesterday" | "7d" | "30d" | "month" | "custom";

const PRESETS: { id: Preset; label: string }[] = [
  { id: "today", label: "Today" },
  { id: "yesterday", label: "Yesterday" },
  { id: "7d", label: "7 days" },
  { id: "30d", label: "30 days" },
  { id: "month", label: "This month" },
  { id: "custom", label: "Custom" },
];

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const LOG_PAGE = 25;

function isoDay(date: Date): string {
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
}

function parseDay(value: string): Date {
  const [year, month, day] = value.split("-").map(Number);
  return new Date(year, month - 1, day);
}

function addDays(date: Date, days: number): Date {
  const next = new Date(date);
  next.setDate(next.getDate() + days);
  return next;
}

function presetRange(preset: Exclude<Preset, "custom">, now = new Date()): { from: string; to: string } {
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  switch (preset) {
    case "today":
      return { from: isoDay(today), to: isoDay(today) };
    case "yesterday": {
      const day = isoDay(addDays(today, -1));
      return { from: day, to: day };
    }
    case "7d":
      return { from: isoDay(addDays(today, -6)), to: isoDay(today) };
    case "30d":
      return { from: isoDay(addDays(today, -29)), to: isoDay(today) };
    case "month":
      return { from: isoDay(new Date(today.getFullYear(), today.getMonth(), 1)), to: isoDay(today) };
  }
}

function dayLabel(value: string, withYear = false): string {
  const date = parseDay(value);
  return `${date.getDate()} ${MONTHS[date.getMonth()]}${withYear ? ` ${date.getFullYear()}` : ""}`;
}

/** "4 – 10 Dec 2026", "28 Nov – 4 Dec 2026", "10 Dec 2026". */
function rangeLabel(from: string, to: string): string {
  if (from === to) return dayLabel(from, true);
  const first = parseDay(from);
  const last = parseDay(to);
  if (first.getFullYear() !== last.getFullYear()) return `${dayLabel(from, true)} – ${dayLabel(to, true)}`;
  if (first.getMonth() === last.getMonth()) return `${first.getDate()} – ${dayLabel(to, true)}`;
  return `${dayLabel(from)} – ${dayLabel(to, true)}`;
}

/** A call's length as a clock: "0:45", "1:35", "1:02:05". */
function clock(seconds: number): string {
  const total = Math.max(0, Math.round(seconds));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const rest = String(total % 60).padStart(2, "0");
  return hours ? `${hours}:${String(minutes).padStart(2, "0")}:${rest}` : `${minutes}:${rest}`;
}

/** Time spent talking, the way a person says it: "3h 12m", "12m", "45s". */
function talkTime(seconds: number): string {
  const total = Math.max(0, Math.round(seconds));
  if (total < 60) return `${total}s`;
  const hours = Math.floor(total / 3600);
  const minutes = Math.round((total % 3600) / 60);
  if (!hours) return `${minutes}m`;
  return minutes ? `${hours}h ${minutes}m` : `${hours}h`;
}

/** How long something has waited: "40m", "3h 10m", "2d 4h". */
function waitSpan(minutes: number): string {
  const total = Math.max(0, Math.round(minutes));
  if (total < 60) return `${Math.max(1, total)}m`;
  const hours = Math.floor(total / 60);
  if (hours < 24) {
    const rest = total % 60;
    return rest ? `${hours}h ${rest}m` : `${hours}h`;
  }
  const days = Math.floor(hours / 24);
  const rest = hours % 24;
  return rest ? `${days}d ${rest}h` : `${days}d`;
}

function stamp(iso: string | null): { day: string; time: string } {
  if (!iso) return { day: "—", time: "" };
  const date = new Date(iso);
  const hours = date.getHours();
  return {
    day: `${date.getDate()} ${MONTHS[date.getMonth()]}`,
    time: `${hours % 12 || 12}:${String(date.getMinutes()).padStart(2, "0")} ${hours < 12 ? "am" : "pm"}`,
  };
}

function plural(count: number, word: string): string {
  return `${count.toLocaleString("en-IN")} ${word}${count === 1 ? "" : "s"}`;
}

/* ------------------------------------------------------------------------ */
/*  Change against the period before                                          */
/* ------------------------------------------------------------------------ */

interface Delta {
  text: string;
  /** Whether the change is good news, bad news, or neither. */
  tone: "good" | "bad" | "flat";
  direction: "up" | "down" | "flat";
}

function countDelta(current: number, previous: number, higherIsBetter: boolean | null): Delta | null {
  if (current === 0 && previous === 0) return null;
  if (previous === 0) return { text: "New", tone: "flat", direction: "up" };
  const change = Math.round(((current - previous) / previous) * 100);
  if (change === 0) return { text: "0%", tone: "flat", direction: "flat" };
  const up = change > 0;
  return {
    text: `${up ? "+" : ""}${change}%`,
    tone: higherIsBetter === null ? "flat" : up === higherIsBetter ? "good" : "bad",
    direction: up ? "up" : "down",
  };
}

function DeltaChip({ delta, compare }: { delta: Delta; compare: string }) {
  const Icon = delta.direction === "up" ? ArrowUpRight : delta.direction === "down" ? ArrowDownRight : Minus;
  return (
    <span className={`${styles.delta} ${styles[`delta_${delta.tone}`]}`} title={`Compared with ${compare}`}>
      <Icon size={12} aria-hidden="true" />
      {delta.text}
      <span className={styles.srOnly}> compared with {compare}</span>
    </span>
  );
}

/* ------------------------------------------------------------------------ */
/*  Headline figures                                                          */
/* ------------------------------------------------------------------------ */

function Kpi({
  icon: Icon,
  label,
  value,
  foot,
  delta,
  compare,
  tone,
}: {
  icon: LucideIcon;
  label: string;
  value: string;
  foot: ReactNode;
  delta?: Delta | null;
  compare: string;
  tone?: "picked" | "later" | "missed" | "alert";
}) {
  return (
    <li className={`${styles.kpi} ${tone ? styles[`kpi_${tone}`] : ""}`}>
      <div className={styles.kpiTop}>
        <span className={styles.kpiLabel}>{label}</span>
        <span className={styles.kpiIcon} aria-hidden="true"><Icon size={15} strokeWidth={2} /></span>
      </div>
      <div className={styles.kpiValueRow}>
        <span className={styles.kpiValue}>{value}</span>
        {delta && <DeltaChip delta={delta} compare={compare} />}
      </div>
      <p className={styles.kpiFoot}>{foot}</p>
    </li>
  );
}

/* ------------------------------------------------------------------------ */
/*  Calls over time: stacked columns, picked on the baseline                  */
/* ------------------------------------------------------------------------ */

function niceScale(max: number): { step: number; ceiling: number } {
  const raw = Math.max(1, max) / 4;
  const magnitude = 10 ** Math.floor(Math.log10(raw));
  const normal = raw / magnitude;
  const nice = normal <= 1 ? 1 : normal <= 2 ? 2 : normal <= 5 ? 5 : 10;
  const step = Math.max(1, nice * magnitude);
  return { step, ceiling: Math.max(step, Math.ceil(max / step) * step) };
}

/** A column segment whose top corners are rounded: the data end, never the baseline. */
function roundedTop(x: number, top: number, width: number, height: number, radius: number): string {
  const r = Math.min(radius, width / 2, height);
  return `M${x},${top + height}V${top + r}Q${x},${top} ${x + r},${top}H${x + width - r}Q${x + width},${top} ${x + width},${top + r}V${top + height}Z`;
}

function useWidth<T extends HTMLElement>(fallback: number) {
  const ref = useRef<T>(null);
  const [width, setWidth] = useState(fallback);
  useEffect(() => {
    const node = ref.current;
    if (!node) return;
    const observer = new ResizeObserver((entries) => {
      const next = entries[0]?.contentRect.width;
      if (next && next > 0) setWidth(next);
    });
    observer.observe(node);
    return () => observer.disconnect();
  }, []);
  return [ref, width] as const;
}

function slotTitle(slot: CallSeriesSlot, granularity: CallAnalytics["range"]["granularity"]): string {
  if (granularity === "hour") return slot.label;
  if (granularity === "week") return `Week from ${slot.label}`;
  return slot.weekday ? `${slot.weekday}, ${slot.label}` : slot.label;
}

function CallsChart({
  series,
  granularity,
}: {
  series: CallSeriesSlot[];
  granularity: CallAnalytics["range"]["granularity"];
}) {
  const [wrapRef, width] = useWidth<HTMLDivElement>(720);
  const [active, setActive] = useState<number | null>(null);

  const HEIGHT = 240;
  const TOP = 14;
  const BOTTOM = 30;
  const LEFT = 34;
  const RIGHT = 6;
  const innerWidth = Math.max(160, width - LEFT - RIGHT);
  const innerHeight = HEIGHT - TOP - BOTTOM;
  const max = Math.max(0, ...series.map((slot) => slot.calls));
  const { step, ceiling } = niceScale(max);
  const ticks: number[] = [];
  for (let value = 0; value <= ceiling; value += step) ticks.push(value);
  const band = innerWidth / Math.max(1, series.length);
  const barWidth = Math.max(3, Math.min(24, band * 0.6));
  const y = (value: number) => TOP + innerHeight - (value / ceiling) * innerHeight;
  const showWeekday = granularity === "day" && series.length <= 7;
  const labelEvery = Math.max(1, Math.ceil((showWeekday ? 40 : 44) / band));

  const move = (event: KeyboardEvent<SVGSVGElement>) => {
    const last = series.length - 1;
    const current = active ?? 0;
    const next =
      event.key === "ArrowRight" ? Math.min(last, current + 1)
        : event.key === "ArrowLeft" ? Math.max(0, current - 1)
          : event.key === "Home" ? 0
            : event.key === "End" ? last
              : null;
    if (next === null) return;
    event.preventDefault();
    setActive(next);
  };

  const shown = active !== null ? series[active] : null;
  const tipLeft = active !== null ? Math.min(Math.max(LEFT + band * (active + 0.5), 90), width - 90) : 0;

  return (
    <div className={styles.chartWrap} ref={wrapRef}>
      <svg
        className={styles.chart}
        width={width}
        height={HEIGHT}
        viewBox={`0 0 ${width} ${HEIGHT}`}
        role="img"
        tabIndex={0}
        aria-label={`Calls by ${granularity}: picked, called back later and not picked. Use the arrow keys to read each ${granularity}.`}
        onKeyDown={move}
        onFocus={() => setActive((current) => current ?? Math.max(0, series.findLastIndex((slot) => slot.calls > 0)))}
        onBlur={() => setActive(null)}
        onMouseLeave={() => setActive(null)}
      >
        {ticks.map((tick) => (
          <g key={tick}>
            <line className={tick === 0 ? styles.baseline : styles.gridline} x1={LEFT} x2={LEFT + innerWidth} y1={y(tick)} y2={y(tick)} />
            <text className={styles.axisText} x={LEFT - 8} y={Math.round(y(tick))} dy="0.32em" textAnchor="end">{tick}</text>
          </g>
        ))}

        {series.map((slot, index) => {
          const center = LEFT + band * (index + 0.5);
          const x = center - barWidth / 2;
          const pickedHeight = (slot.picked / ceiling) * innerHeight;
          const laterHeight = (slot.talked_later / ceiling) * innerHeight;
          const missedHeight = (slot.not_picked / ceiling) * innerHeight;
          const baseline = TOP + innerHeight;
          // Each segment sits on the ones below it, two pixels clear of them.
          const laterTop = baseline - pickedHeight - (slot.picked > 0 ? 2 : 0) - laterHeight;
          const missedTop = (slot.talked_later > 0 ? laterTop - 2 : baseline - pickedHeight - (slot.picked > 0 ? 2 : 0)) - missedHeight;
          return (
            <g key={slot.key}>
              {active === index && (
                <rect className={styles.activeBand} x={LEFT + band * index} y={TOP} width={band} height={innerHeight} rx={4} />
              )}
              {slot.picked > 0 && (
                <path
                  className={styles.barPicked}
                  d={roundedTop(x, baseline - pickedHeight, barWidth, pickedHeight, slot.talked_later + slot.not_picked > 0 ? 0 : 4)}
                />
              )}
              {slot.talked_later > 0 && (
                <path
                  className={styles.barLater}
                  d={roundedTop(x, laterTop, barWidth, laterHeight, slot.not_picked > 0 ? 0 : 4)}
                />
              )}
              {slot.not_picked > 0 && (
                <path
                  className={styles.barMissed}
                  d={roundedTop(x, missedTop, barWidth, missedHeight, 4)}
                />
              )}
              {index % labelEvery === 0 && (
                <text className={styles.axisText} x={Math.round(center)} y={HEIGHT - 10} textAnchor="middle">
                  {showWeekday && slot.weekday ? `${slot.weekday} ${slot.label.split(" ")[0]}` : slot.label}
                </text>
              )}
              {/* The hover target is the whole column, not the thin bar in it. */}
              <rect
                className={styles.hit}
                x={LEFT + band * index}
                y={TOP}
                width={band}
                height={innerHeight + BOTTOM - 4}
                onMouseEnter={() => setActive(index)}
              />
            </g>
          );
        })}
      </svg>

      {shown && (
        <div className={styles.tooltip} style={{ left: tipLeft }} role="status">
          <strong>{slotTitle(shown, granularity)}</strong>
          <span className={styles.tipRow}><i className={styles.swatchPicked} aria-hidden="true" />Picked<b>{shown.picked}</b></span>
          <span className={styles.tipRow}><i className={styles.swatchLater} aria-hidden="true" />Called back later<b>{shown.talked_later}</b></span>
          <span className={styles.tipRow}><i className={styles.swatchMissed} aria-hidden="true" />Not picked<b>{shown.not_picked}</b></span>
          <span className={styles.tipTotal}>
            {plural(shown.calls, "call")}
          </span>
        </div>
      )}

      {/* On a wrapper: a table itself never shrinks below its columns, hidden or not. */}
      <div className={styles.srOnly}>
        <table>
          <caption>Calls by {granularity}</caption>
          <thead><tr><th>When</th><th>Calls</th><th>Picked</th><th>Called back later</th><th>Not picked</th></tr></thead>
          <tbody>
            {series.map((slot) => (
              <tr key={slot.key}><td>{slotTitle(slot, granularity)}</td><td>{slot.calls}</td><td>{slot.picked}</td><td>{slot.talked_later}</td><td>{slot.not_picked}</td></tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------------ */
/*  Ranked bars: why calls were not picked, and what came of them            */
/* ------------------------------------------------------------------------ */

interface RankedRow {
  key: string;
  label: string;
  count: number;
  hint?: string;
  muted?: boolean;
}

function RankedBars({
  rows,
  tone,
  empty,
  onPick,
  pickLabel,
}: {
  rows: RankedRow[];
  tone: "picked" | "missed";
  empty: string;
  onPick?: (key: string) => void;
  pickLabel?: string;
}) {
  const total = rows.reduce((sum, row) => sum + row.count, 0);
  const max = Math.max(1, ...rows.map((row) => row.count));
  if (total === 0) return <p className={styles.emptyNote}>{empty}</p>;
  return (
    <ul className={styles.ranked}>
      {rows.map((row) => {
        const share = Math.round((row.count / total) * 100);
        const body = (
          <>
            <span className={styles.rankedHead}>
              <span className={styles.rankedLabel}>{row.label}</span>
              <span className={styles.rankedValue}>
                {row.count.toLocaleString("en-IN")}
                <small>{share}%</small>
              </span>
            </span>
            <span className={styles.rankedTrack} aria-hidden="true">
              <span
                className={`${styles.rankedBar} ${row.muted ? styles.rankedBarMuted : tone === "picked" ? styles.rankedBarPicked : styles.rankedBarMissed}`}
                style={{ width: `${Math.max(row.count ? 2 : 0, (row.count / max) * 100)}%` }}
              />
            </span>
            {row.hint && <small className={styles.rankedHint}>{row.hint}</small>}
          </>
        );
        return (
          <li key={row.key}>
            {onPick && row.count > 0 ? (
              <button
                type="button"
                className={styles.rankedRow}
                onClick={() => onPick(row.key)}
                title={pickLabel ? `${pickLabel}: ${row.label}` : undefined}
              >
                {body}
              </button>
            ) : (
              <div className={styles.rankedRow}>{body}</div>
            )}
          </li>
        );
      })}
    </ul>
  );
}

/* ------------------------------------------------------------------------ */
/*  Busiest hours: weekday by hour                                            */
/* ------------------------------------------------------------------------ */

function hourName(hour: number): string {
  return `${hour % 12 || 12} ${hour < 12 ? "am" : "pm"}`;
}

function Heatmap({ cells }: { cells: CallAnalytics["heatmap"] }) {
  const [hover, setHover] = useState<{ weekday: number; hour: number } | null>(null);
  const grid = useMemo(() => {
    const map = new Map<string, { calls: number; picked: number }>();
    for (const cell of cells) map.set(`${cell.weekday}-${cell.hour}`, { calls: cell.calls, picked: cell.picked });
    return map;
  }, [cells]);
  const hours = useMemo(() => {
    const used = cells.filter((cell) => cell.calls > 0).map((cell) => cell.hour);
    const first = Math.min(9, ...used);
    const last = Math.max(19, ...used);
    return Array.from({ length: last - first + 1 }, (_, index) => first + index);
  }, [cells]);
  const max = Math.max(1, ...cells.map((cell) => cell.calls));
  const busiest = cells.reduce<CallAnalytics["heatmap"][number] | null>(
    (best, cell) => (!best || cell.calls > best.calls ? cell : best),
    null,
  );
  const shown = hover ? grid.get(`${hover.weekday}-${hover.hour}`) ?? { calls: 0, picked: 0 } : null;

  return (
    <div className={styles.heat}>
      <div className={styles.heatGrid} style={{ gridTemplateColumns: `2.6rem repeat(${hours.length}, minmax(14px, 1fr))` }} onMouseLeave={() => setHover(null)}>
        <span />
        {hours.map((hour) => (
          <span key={hour} className={styles.heatHour}>{hour % 3 === 0 ? hourName(hour).replace(" ", "") : ""}</span>
        ))}
        {WEEKDAYS.map((day, weekday) => (
          <div key={day} className={styles.heatRowContents}>
            <span className={styles.heatDay}>{day}</span>
            {hours.map((hour) => {
              const cell = grid.get(`${weekday}-${hour}`);
              const calls = cell?.calls ?? 0;
              const strength = calls ? 0.14 + 0.86 * (calls / max) : 0;
              return (
                <span
                  key={hour}
                  className={`${styles.heatCell} ${calls ? "" : styles.heatEmpty} ${hover?.weekday === weekday && hover.hour === hour ? styles.heatActive : ""}`}
                  style={calls ? { background: `rgba(var(--primary-rgb), ${strength.toFixed(3)})` } : undefined}
                  onMouseEnter={() => setHover({ weekday, hour })}
                  aria-label={`${day} ${hourName(hour)}: ${plural(calls, "call")}, ${cell?.picked ?? 0} picked`}
                  role="img"
                />
              );
            })}
          </div>
        ))}
      </div>
      <div className={styles.heatFoot}>
        <span className={styles.heatReadout} aria-live="polite">
          {hover && shown
            ? `${WEEKDAYS[hover.weekday]} ${hourName(hover.hour)}–${hourName((hover.hour + 1) % 24)} · ${plural(shown.calls, "call")}${shown.calls ? ` · ${shown.picked} picked` : ""}`
            : busiest && busiest.calls > 0
              ? `Busiest: ${WEEKDAYS[busiest.weekday]} ${hourName(busiest.hour)} · ${plural(busiest.calls, "call")}`
              : "No calls in this range"}
        </span>
        <span className={styles.heatScale} aria-hidden="true">
          Fewer<i />More
        </span>
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------------ */
/*  Small pieces                                                              */
/* ------------------------------------------------------------------------ */

function Sparkline({ values }: { values: number[] }) {
  const WIDTH = 84;
  const HEIGHT = 24;
  if (values.length < 2) return <span className={styles.quiet}>—</span>;
  const max = Math.max(1, ...values);
  const points = values.map((value, index) => [
    (index / (values.length - 1)) * (WIDTH - 4) + 2,
    HEIGHT - 3 - (value / max) * (HEIGHT - 6),
  ]);
  const line = points.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const [lastX, lastY] = points[points.length - 1];
  const idle = values.every((value) => value === 0);
  return (
    <svg className={styles.spark} width={WIDTH} height={HEIGHT} viewBox={`0 0 ${WIDTH} ${HEIGHT}`} aria-hidden="true">
      <polygon className={idle ? undefined : styles.sparkArea} points={`2,${HEIGHT - 3} ${line} ${WIDTH - 2},${HEIGHT - 3}`} />
      <polyline className={idle ? styles.sparkIdle : styles.sparkLine} points={line} />
      {!idle && <circle className={styles.sparkDot} cx={lastX} cy={lastY} r={2.5} />}
    </svg>
  );
}

const STATUS_META: Record<CallStatus, { label: string; className: string; icon: LucideIcon }> = {
  picked: { label: "Picked", className: "statusPicked", icon: PhoneCall },
  talked_later: { label: "Called back later", className: "statusLater", icon: PhoneCall },
  not_answered: { label: "No answer", className: "statusMissed", icon: PhoneOff },
  missed: { label: "Missed", className: "statusMissed", icon: PhoneMissed },
  declined: { label: "Declined", className: "statusMissed", icon: PhoneOff },
};

function directionOf(direction: CallDirection): { label: string; icon: LucideIcon } {
  if (direction === "outgoing") return { label: "Outgoing", icon: PhoneOutgoing };
  if (direction === "unknown") return { label: "Unknown", icon: PhoneCall };
  return { label: "Incoming", icon: PhoneIncoming };
}

function Avatar({ name }: { name: string }) {
  return <span className={`ds-avatar ${styles.avatar}`} aria-hidden="true">{initialsOf(name)}</span>;
}

/* ------------------------------------------------------------------------ */
/*  Staff table                                                               */
/* ------------------------------------------------------------------------ */

type SortKey = "name" | "calls" | "picked" | "not_picked" | "outgoing" | "talk_sec" | "talked_later" | "missed" | "callbacks_overdue" | "last_call_at";

const SORTS: { key: SortKey; label: string; numeric: boolean }[] = [
  { key: "name", label: "Staff", numeric: false },
  { key: "calls", label: "Calls", numeric: true },
  { key: "outgoing", label: "Outgoing", numeric: true },
  { key: "picked", label: "Picked", numeric: true },
  { key: "not_picked", label: "Not picked", numeric: true },
  { key: "talked_later", label: "Called back later", numeric: true },
  { key: "missed", label: "Missed", numeric: true },
  { key: "talk_sec", label: "Talk time", numeric: true },
  { key: "callbacks_overdue", label: "Callbacks overdue", numeric: true },
  { key: "last_call_at", label: "Last call", numeric: true },
];

function sortValue(row: CallStaffRow, key: SortKey): number | string {
  if (key === "name") return row.name.toLowerCase();
  if (key === "last_call_at") return row.last_call_at ? new Date(row.last_call_at).getTime() : -1;
  return row[key];
}

function PhoneState({ row }: { row: CallStaffRow }) {
  if (row.device_status === "approved") {
    return (
      <span className={styles.phoneState}>
        <i className={styles.dotOn} aria-hidden="true" />
        <span>
          Linked
          <small>{row.device_last_seen_at ? `Seen ${timeAgo(row.device_last_seen_at)}` : "Not seen yet"}</small>
        </span>
      </span>
    );
  }
  return (
    <span className={styles.phoneState}>
      <i className={styles.dotOff} aria-hidden="true" />
      <span className={styles.quiet}>{row.device_status === "revoked" ? "Unlinked" : "No phone"}</span>
    </span>
  );
}

/* ------------------------------------------------------------------------ */
/*  The call log: one row a person, their calls underneath                    */
/* ------------------------------------------------------------------------ */

function Contact({
  candidate,
  name,
  phone,
  onOpenCandidate,
}: {
  candidate: CallLogRow["candidate"];
  name: string | null;
  phone: string;
  onOpenCandidate?: (candidateId: string) => void;
}) {
  return (
    <span className={styles.contact}>
      {candidate && onOpenCandidate ? (
        <button
          type="button"
          className={styles.link}
          onClick={(event) => { event.stopPropagation(); onOpenCandidate(candidate.id); }}
        >
          {candidate.name}
        </button>
      ) : (
        <strong>{candidate?.name || name || phone || "Unknown number"}</strong>
      )}
      {(candidate || name) && <small>{phone}</small>}
    </span>
  );
}

function StatusBadge({ row }: { row: CallLogRow }) {
  const status = STATUS_META[row.status];
  const Icon = status.icon;
  const later = row.talked_later_at ? stamp(row.talked_later_at) : null;
  return (
    <span
      className={`${styles.status} ${styles[status.className]}`}
      title={later ? `Not picked at first, then talked to on ${later.day}, ${later.time}` : undefined}
    >
      <Icon size={12} aria-hidden="true" />
      {status.label}
    </span>
  );
}

function Notes({ text }: { text: string | null }) {
  return text ? <span title={text}>{text}</span> : <span className={styles.quiet}>—</span>;
}

/** What became of the calls one way. The three add up to the card's number. */
function waySplit(picked: number, notPicked: number, later: number): string {
  const count = (value: number) => value.toLocaleString("en-IN");
  return `${count(picked)} picked · ${count(notPicked)} not picked · ${count(later)} called back later`;
}

/** One call. `nested` sits under the person it belongs to, so it does not name them again. */
function CallRow({
  row,
  nested = false,
  playing,
  onPlay,
  onOpenCandidate,
}: {
  row: CallLogRow;
  nested?: boolean;
  playing: string | null;
  onPlay: (id: string | null) => void;
  onOpenCandidate?: (candidateId: string) => void;
}) {
  const at = stamp(row.started_at);
  const direction = directionOf(row.direction);
  const DirectionIcon = direction.icon;
  return (
    <tr className={nested ? styles.nestedRow : undefined}>
      <td className={styles.toggleCell} />
      <td><span className={styles.when}>{at.day}<small>{at.time}</small></span></td>
      <td><span className={styles.staffCell}><Avatar name={row.user_name} />{row.user_name || "—"}</span></td>
      <td>
        {!nested && (
          <Contact candidate={row.candidate} name={row.contact_name} phone={row.phone_number} onOpenCandidate={onOpenCandidate} />
        )}
      </td>
      <td><span className={styles.direction}><DirectionIcon size={13} aria-hidden="true" />{direction.label}</span></td>
      <td><StatusBadge row={row} /></td>
      <td className={styles.num}>{row.duration_sec ? clock(row.duration_sec) : <span className={styles.quiet}>—</span>}</td>
      <td>{row.outcome_label ?? <span className={styles.quiet}>—</span>}</td>
      <td className={styles.notes}><Notes text={row.notes} /></td>
      <td>
        {!row.has_recording ? (
          <span className={styles.quiet}>—</span>
        ) : playing === row.id ? (
          <span className={styles.player}>
            <audio src={callRecordingUrl(row.id)} controls autoPlay onEnded={() => onPlay(null)} />
            <button type="button" className="ds-act" aria-label="Close the player" onClick={() => onPlay(null)}>
              <Pause size={13} />
            </button>
          </span>
        ) : (
          <button type="button" className={`ds-ghost-btn is-sm ${styles.playBtn}`} onClick={() => onPlay(row.id)}>
            <Play size={12} /> Play
          </button>
        )}
      </td>
    </tr>
  );
}

const STATUS_ORDER: CallStatus[] = ["picked", "talked_later", "not_answered", "missed", "declined"];

/** Everyone the team spoke to more than once: the latest call, and the whole count behind it. */
function PersonRow({
  person,
  open,
  onToggle,
  onOpenCandidate,
}: {
  person: CallLogPerson;
  open: boolean;
  onToggle: () => void;
  onOpenCandidate?: (candidateId: string) => void;
}) {
  const latest = person.calls[0];
  const at = stamp(latest.started_at);
  const name = latest.candidate?.name || person.contact_name || latest.phone_number || "this number";
  const others = person.staff.slice(1);
  const ways = [person.outgoing && `${person.outgoing} out`, person.incoming && `${person.incoming} in`].filter(Boolean);
  const results = STATUS_ORDER.flatMap((status) => {
    const count = person.statuses[status];
    return count ? [`${count} ${STATUS_META[status].label.toLowerCase()}`] : [];
  });
  return (
    <tr className={`is-clickable ${open ? styles.rowOn : ""}`} onClick={onToggle}>
      <td className={styles.toggleCell}>
        <button
          type="button"
          className={styles.toggle}
          aria-expanded={open}
          aria-label={`${open ? "Hide" : "Show"} the ${person.count} calls with ${name}`}
          onClick={(event) => { event.stopPropagation(); onToggle(); }}
        >
          <ChevronRight size={15} className={open ? styles.toggleOpen : undefined} aria-hidden="true" />
        </button>
      </td>
      <td><span className={styles.when}>{at.day}<small>{at.time}</small></span></td>
      <td>
        <span className={styles.staffCell} title={person.staff.map((member) => member.name).join(", ")}>
          <Avatar name={latest.user_name} />
          <span>
            {latest.user_name || "—"}
            {others.length > 0 && <small className={styles.sub}>and {others.length === 1 ? others[0].name : `${others.length} others`}</small>}
          </span>
        </span>
      </td>
      <td><Contact candidate={latest.candidate} name={person.contact_name} phone={latest.phone_number} onOpenCandidate={onOpenCandidate} /></td>
      <td className={styles.nowrap}>
        <strong>{plural(person.count, "call")}</strong>
        <small className={styles.sub}>{ways.join(" · ")}</small>
      </td>
      <td>
        <StatusBadge row={latest} />
        <small className={styles.sub}>{results.join(" · ")}</small>
      </td>
      <td className={styles.num}>
        {person.talk_sec ? <>{clock(person.talk_sec)}<small className={styles.sub}>in total</small></> : <span className={styles.quiet}>—</span>}
      </td>
      <td>{person.outcome_label ?? <span className={styles.quiet}>—</span>}</td>
      <td className={styles.notes}><Notes text={person.notes} /></td>
      <td className={styles.nowrap}>
        {person.recordings ? plural(person.recordings, "recording") : <span className={styles.quiet}>—</span>}
      </td>
    </tr>
  );
}

/* ------------------------------------------------------------------------ */
/*  The screen                                                                */
/* ------------------------------------------------------------------------ */

type LogStatus = NonNullable<CallLogFilters["status"]> | "";
type LogDirection = NonNullable<CallLogFilters["direction"]> | "";

export default function CallTrackingScreen({ onOpenCandidate, onToast }: CallTrackingScreenProps) {
  const [preset, setPreset] = useRouteState<Preset>("calls.preset", "7d");
  // Only dates picked by hand are kept. "Last 7 days" is worked out again, so
  // coming back to this page tomorrow does not show yesterday's week.
  const [picked, setPicked] = useRouteState<{ from: string; to: string } | null>("calls.picked", null);
  const range = useMemo(
    () => (preset !== "custom" ? presetRange(preset) : picked ?? presetRange("7d")),
    [picked, preset],
  );
  /** Whose calls these are. Choosing a person is a step Back returns from. */
  const [userId, setUserId] = useRouteParam("person");
  const [reloadKey, setReloadKey] = useState(0);

  const [data, setData] = useState<CallAnalytics | null>(null);
  const [loadedKey, setLoadedKey] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  /** When the figures were read: the clock "waiting" times are measured against. */
  const [readAt, setReadAt] = useState(() => Date.now());
  /** Everyone who can carry a phone, kept from the last whole-team read for the person picker. */
  const [roster, setRoster] = useState<{ id: string; name: string; calls: number }[]>([]);

  const [sort, setSort] = useRouteState<{ key: SortKey; desc: boolean }>("calls.staffSort", { key: "calls", desc: true });

  const [logStatus, setLogStatus] = useRouteState<LogStatus>("calls.logStatus", "");
  const [logDirection, setLogDirection] = useRouteState<LogDirection>("calls.logDirection", "");
  const [logOutcome, setLogOutcome] = useRouteState("calls.logOutcome", "");
  const [search, setSearch] = useRouteState("calls.search", "");
  const [query, setQuery] = useRouteState("calls.query", "");
  const [page, setPage] = useRouteState("calls.peoplePage", 0);
  const [log, setLog] = useState<CallLogPeople | null>(null);
  const [logLoadedKey, setLogLoadedKey] = useState<string | null>(null);
  const [logError, setLogError] = useState<string | null>(null);
  const [playing, setPlaying] = useState<string | null>(null);
  /** The people whose calls are opened out in the log, by `CallLogPerson.key`. */
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set());
  const logRef = useRef<HTMLElement>(null);
  /** Whose WhatsApp the staff report goes to; null until known, or when there is nobody to send it to. */
  const [reportTo, setReportTo] = useState<CallReportRecipient | null>(null);
  const [sending, setSending] = useState(false);

  useEffect(() => {
    let cancelled = false;
    getCallReportRecipientAPI()
      .then((response) => { if (!cancelled) setReportTo(response.recipient); })
      .catch(() => undefined); // The report can still be opened and saved.
    return () => { cancelled = true; };
  }, []);

  const requestKey = `${range.from}|${range.to}|${userId}|${reloadKey}`;
  const loading = loadedKey !== requestKey;

  useEffect(() => {
    let cancelled = false;
    getCallAnalyticsAPI({ date_from: range.from, date_to: range.to, user_id: userId || undefined })
      .then((response) => {
        if (cancelled) return;
        setData(response);
        setReadAt(Date.now());
        setError(null);
        if (!response.user_id) {
          setRoster(response.staff.map((row) => ({ id: row.user_id, name: row.name, calls: row.calls })));
        }
      })
      .catch((reason: unknown) => {
        if (!cancelled) setError(reason instanceof Error ? reason.message : "Could not load call tracking.");
      })
      .finally(() => {
        if (!cancelled) setLoadedKey(requestKey);
      });
    return () => { cancelled = true; };
  }, [range.from, range.to, userId, requestKey]);

  // The search box waits for a pause in typing before it asks the server.
  // Nothing to do when it already has: returning to the page must not send the
  // log back to its first page.
  useEffect(() => {
    if (search.trim() === query) return;
    const timer = window.setTimeout(() => {
      setQuery(search.trim());
      setPage(0);
    }, 300);
    return () => window.clearTimeout(timer);
  }, [query, search, setPage, setQuery]);

  const filters: CallLogFilters = useMemo(() => ({
    date_from: range.from,
    date_to: range.to,
    user_id: userId || undefined,
    status: logStatus || undefined,
    direction: logDirection || undefined,
    outcome: logOutcome || undefined,
    q: query || undefined,
  }), [range.from, range.to, userId, logStatus, logDirection, logOutcome, query]);

  const logKey = `${JSON.stringify(filters)}|${page}|${reloadKey}`;
  const logLoading = logLoadedKey !== logKey;

  useEffect(() => {
    let cancelled = false;
    getCallLogPeopleAPI(filters, LOG_PAGE, page * LOG_PAGE)
      .then((response) => {
        if (cancelled) return;
        setLog(response);
        setLogError(null);
      })
      .catch((reason: unknown) => {
        if (!cancelled) setLogError(reason instanceof Error ? reason.message : "Could not load the call log.");
      })
      .finally(() => {
        if (!cancelled) setLogLoadedKey(logKey);
      });
    return () => { cancelled = true; };
  }, [filters, page, logKey]);

  const choosePreset = (next: Preset) => {
    // "Custom" starts from the dates on screen.
    if (next === "custom") setPicked(range);
    setPreset(next);
    setPage(0);
  };

  const chooseDay = (field: "from" | "to", value: string) => {
    if (!value) return;
    const next = { ...range, [field]: value };
    // A start after the end, or an end before the start, moves the other one with it.
    if (next.from > next.to) {
      if (field === "from") next.to = next.from;
      else next.from = next.to;
    }
    setPicked(next);
    setPage(0);
  };

  const choosePerson = (id: string) => {
    // From one person to the next is the same step: Back is the whole team.
    setUserId(id, { keepScroll: true, replace: Boolean(userId && id) });
    setPage(0);
  };

  const togglePerson = (key: string) => {
    setOpen((current) => {
      const next = new Set(current);
      if (!next.delete(key)) next.add(key);
      return next;
    });
  };

  const showInLog = (patch: { status?: LogStatus; outcome?: string }) => {
    setLogStatus(patch.status ?? "");
    setLogOutcome(patch.outcome ?? "");
    setLogDirection("");
    setPage(0);
    logRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
  };

  const reportRange = { date_from: range.from, date_to: range.to };

  const sendReport = async () => {
    if (!reportTo) return;
    const confirmed = await confirmDialog({
      title: `Send the staff report to ${reportTo.name}?`,
      message: `One page with everyone's calls for ${rangeLabel(range.from, range.to)} goes to ${reportTo.name}'s WhatsApp${reportTo.phone ? `, ${reportTo.phone}` : ""}.`,
      confirmLabel: "Send report",
    });
    if (!confirmed) return;
    setSending(true);
    try {
      const { to } = await sendCallReportAPI(reportRange);
      onToast(`Report sent to ${to.name} on WhatsApp`, "success");
    } catch (reason) {
      onToast(reason instanceof Error ? reason.message : "Could not send the report.", "error");
    } finally {
      setSending(false);
    }
  };

  const today = isoDay(new Date());
  const compare = data ? `${rangeLabel(data.range.previous_from, data.range.previous_to)}` : "the period before";
  const totals = data?.totals;
  const previous = data?.previous;

  const staffRows = useMemo(() => {
    const rows = [...(data?.staff ?? [])];
    rows.sort((left, right) => {
      const a = sortValue(left, sort.key);
      const b = sortValue(right, sort.key);
      const order = typeof a === "string" && typeof b === "string" ? a.localeCompare(b) : (a as number) - (b as number);
      return (sort.desc ? -order : order) || left.name.localeCompare(right.name);
    });
    return rows;
  }, [data, sort]);

  const personName = roster.find((person) => person.id === userId)?.name ?? data?.staff[0]?.name ?? "";

  const reasons: RankedRow[] = totals
    ? [
        { key: "not_answered", label: "No answer", count: totals.not_answered, hint: "Outgoing, and nobody has talked to them since" },
        { key: "missed", label: "Missed", count: totals.missed, hint: "Incoming, and nobody has talked to them since" },
        { key: "declined", label: "Declined", count: totals.declined, hint: "Rejected on the handset, and nobody has talked to them since" },
      ].sort((a, b) => b.count - a.count)
    : [];

  const outcomes: RankedRow[] = (data?.outcomes ?? []).map((row) => ({
    key: row.key,
    label: row.label,
    count: row.count,
    muted: row.key === "none",
    hint: row.key === "none" ? "Picked calls with nothing recorded against them" : undefined,
  }));

  const outcomeOptions = [
    { value: "", label: "Any outcome" },
    ...(data?.outcomes ?? []).map((row) => ({ value: row.key, label: row.label, hint: String(row.count) })),
  ];
  if (logOutcome && !outcomeOptions.some((option) => option.value === logOutcome)) {
    outcomeOptions.push({ value: logOutcome, label: logOutcome, hint: "0" });
  }

  /* ── First read ─────────────────────────────────────────────────────── */
  if (!data && !error) {
    return (
      <div className="ds-page">
        <div className="ds-empty-state">
          <Loader2 size={28} className="icon-spin" />
          <h3>Loading call tracking</h3>
          <p>Reading every call your team&apos;s phones logged.</p>
        </div>
      </div>
    );
  }

  if (!data) {
    return (
      <div className="ds-page">
        <section className="db-card db-feedback is-error" role="alert">
          <span className="db-feedback-icon"><TriangleAlert size={20} /></span>
          <div><strong>Could not load call tracking</strong><span>{error}</span></div>
          <button type="button" className="db-btn" onClick={() => setReloadKey((key) => key + 1)}>
            <RefreshCw size={14} /> Try again
          </button>
        </section>
      </div>
    );
  }

  const t = totals!;
  const p = previous!;
  const noPhones = data.phones.linked === 0;

  return (
    <div className={`ds-page ${styles.root}`}>
      {/* ── Head ───────────────────────────────────────────────────────── */}
      <header className="ds-head">
        <div>
          <h1 className="ds-head-title">Call Tracking</h1>
          <p className="ds-head-sub">
            Every call your team&apos;s phones logged: who picked up, who didn&apos;t, and what came of it.
          </p>
        </div>
        <div className="ds-head-actions">
          <button
            type="button"
            className="ds-ghost-btn"
            onClick={() => setReloadKey((key) => key + 1)}
            disabled={loading}
          >
            {loading ? <Loader2 size={14} className="icon-spin" /> : <RefreshCw size={14} />}
            Refresh
          </button>
          <a className="ds-ghost-btn" href={callLogCsvUrl(filters)} download>
            <Download size={14} />
            Export CSV
          </a>
          <a
            className={reportTo ? "ds-ghost-btn" : "ds-primary-btn"}
            href={callReportPdfUrl(reportRange)}
            target="_blank"
            rel="noreferrer"
            title="Everyone's calls in this range, on one page"
          >
            <FileText size={14} />
            Staff report
          </a>
          {reportTo && (
            <button type="button" className="ds-primary-btn" onClick={sendReport} disabled={sending}>
              {sending ? <Loader2 size={14} className="icon-spin" /> : <Send size={14} />}
              Send to {reportTo.name}
            </button>
          )}
        </div>
      </header>

      {/* ── Filters: one row, date presets first ───────────────────────── */}
      <div className={styles.filters}>
        <div className="ds-seg" role="group" aria-label="Date range">
          {PRESETS.map((entry) => (
            <button
              key={entry.id}
              type="button"
              className={`ds-seg-btn ${preset === entry.id ? "is-on" : ""}`}
              aria-pressed={preset === entry.id}
              onClick={() => choosePreset(entry.id)}
            >
              {entry.label}
            </button>
          ))}
        </div>
        {preset === "custom" && (
          <div className={styles.customRange}>
            <DatePicker value={range.from} max={today} onChange={(value) => chooseDay("from", value)} ariaLabel="From date" />
            <span className={styles.quiet}>to</span>
            <DatePicker value={range.to} min={range.from} max={today} onChange={(value) => chooseDay("to", value)} ariaLabel="To date" />
          </div>
        )}
        <Select
          className="ds-select-control"
          size="sm"
          value={userId}
          onChange={choosePerson}
          ariaLabel="Show one staff member"
          options={[
            { value: "", label: "All staff", hint: `${roster.length} ${roster.length === 1 ? "person" : "people"}` },
            ...roster.map((person) => ({ value: person.id, label: person.name, hint: plural(person.calls, "call") })),
          ]}
        />
        <span className={styles.rangeNote}>
          {rangeLabel(data.range.from, data.range.to)}
          <span className={styles.quiet}> · vs {compare}</span>
          {loading && <Loader2 size={13} className="icon-spin" aria-label="Updating" />}
        </span>
      </div>

      {userId && (
        <div className={styles.personBar}>
          <Avatar name={personName} />
          <span>Showing <strong>{personName}</strong>&apos;s calls only</span>
          <button type="button" className="ds-ghost-btn is-sm" onClick={() => choosePerson("")}>
            <X size={13} /> Show everyone
          </button>
        </div>
      )}

      {error && <div className="cscreen-error" role="alert">{error}</div>}

      {noPhones && (
        <section className={styles.notice} role="note">
          <Smartphone size={18} aria-hidden="true" />
          <div>
            <strong>{userId ? "This person has not linked a phone" : "No phone is linked yet"}</strong>
            <span>
              Calls appear here once each recruiter links PlaceDesk Calls on their work phone: the phone icon in the
              top bar shows them a QR code to scan. Calls already logged stay counted after a phone is unlinked.
            </span>
          </div>
        </section>
      )}

      <div className={`${styles.body} ${loading ? styles.stale : ""}`}>
        {/* ── Headline figures ──────────────────────────────────────────── */}
        <ul className={styles.kpis} aria-label="Headline figures">
          <Kpi
            icon={PhoneCall}
            label="Total calls"
            value={t.calls.toLocaleString("en-IN")}
            delta={countDelta(t.calls, p.calls, null)}
            compare={compare}
            foot={`${t.outgoing.toLocaleString("en-IN")} outgoing · ${t.incoming.toLocaleString("en-IN")} incoming`}
          />
          <Kpi
            icon={PhoneOutgoing}
            label="Outgoing calls"
            value={t.outgoing.toLocaleString("en-IN")}
            delta={countDelta(t.outgoing, p.outgoing, null)}
            compare={compare}
            foot={waySplit(t.outgoing_picked, t.outgoing_not_picked, t.outgoing_talked_later)}
          />
          <Kpi
            icon={PhoneIncoming}
            label="Incoming calls"
            value={t.incoming.toLocaleString("en-IN")}
            delta={countDelta(t.incoming, p.incoming, null)}
            compare={compare}
            foot={waySplit(t.incoming_picked, t.incoming_not_picked, t.incoming_talked_later)}
          />
          <Kpi
            icon={CheckCircle2}
            label="Picked"
            tone="picked"
            value={t.picked.toLocaleString("en-IN")}
            delta={countDelta(t.picked, p.picked, true)}
            compare={compare}
            foot="Connected, with any talk time"
          />
          {/* The next three carry no change on the period before: its calls have had
              longer to be followed up, so this period would always look worse. */}
          <Kpi
            icon={PhoneMissed}
            label="Not picked"
            tone="missed"
            value={t.not_picked.toLocaleString("en-IN")}
            compare={compare}
            foot={`${t.not_answered} no answer · ${t.missed} missed · ${t.declined} declined`}
          />
          <Kpi
            icon={PhoneCall}
            label="Called back later"
            tone="later"
            value={t.talked_later.toLocaleString("en-IN")}
            compare={compare}
            foot={
              t.avg_return_min !== null
                ? `Not picked at first, then talked to · after ${waitSpan(t.avg_return_min)} on average`
                : "Not picked at first, then talked to"
            }
          />
          <Kpi
            icon={TriangleAlert}
            label="Missed"
            tone={t.missed > 0 ? "alert" : undefined}
            value={t.missed.toLocaleString("en-IN")}
            compare={compare}
            foot={t.missed ? "They rang, and nobody has talked to them since" : "Nobody is waiting for a call back"}
          />
          <Kpi
            icon={Clock3}
            label="Talk time"
            value={talkTime(t.talk_sec)}
            delta={countDelta(t.talk_sec, p.talk_sec, true)}
            compare={compare}
            foot={t.avg_talk_sec !== null ? `${clock(t.avg_talk_sec)} average · ${clock(t.longest_sec)} longest` : "No connected calls"}
          />
        </ul>

        {/* ── Over time ───────────────────────────────────────────────── */}
        <section className="ds-panel">
          <div className="ds-panel-head is-split">
            <div>
              <h2 className="ds-panel-title">Calls over time</h2>
              <p className="ds-panel-sub">
                By {data.range.granularity}, {rangeLabel(data.range.from, data.range.to)}. Hover or tab in for the numbers.
              </p>
            </div>
            <div className={styles.legend} aria-hidden="true">
              <span><i className={styles.swatchPicked} />Picked</span>
              <span><i className={styles.swatchLater} />Called back later</span>
              <span><i className={styles.swatchMissed} />Not picked</span>
            </div>
          </div>
          {t.calls === 0 ? (
            <div className="ds-empty-state">
              <PhoneCall size={28} />
              <h3>No calls in this range</h3>
              <p>Pick a longer range, or check that phones are linked and signed in.</p>
            </div>
          ) : (
            <CallsChart series={data.series} granularity={data.range.granularity} />
          )}
        </section>

        {/* ── Why not, and what came of it ──────────────────────────────── */}
        <div className={styles.split}>
          <section className="ds-panel">
            <div className="ds-panel-head">
              <h2 className="ds-panel-title">Why calls weren&apos;t picked</h2>
              <p className="ds-panel-sub">{plural(t.not_picked, "call")} that did not connect. Pick one to list them below.</p>
            </div>
            <RankedBars
              rows={reasons}
              tone="missed"
              empty="Every call in this range connected."
              onPick={(key) => showInLog({ status: key as LogStatus })}
              pickLabel="Show these calls in the log"
            />
          </section>
          <section className="ds-panel">
            <div className="ds-panel-head">
              <h2 className="ds-panel-title">Call outcomes</h2>
              <p className="ds-panel-sub">What recruiters recorded after a call, from their phones.</p>
            </div>
            <RankedBars
              rows={outcomes}
              tone="picked"
              empty="No outcomes recorded in this range."
              onPick={(key) => showInLog({ outcome: key, status: key === "none" ? "picked" : "" })}
              pickLabel="Show these calls in the log"
            />
          </section>
        </div>

        {/* ── People ─────────────────────────────────────────────────────── */}
        <section className="ds-panel">
          <div className="ds-panel-head">
            <h2 className="ds-panel-title">Staff performance</h2>
            <p className="ds-panel-sub">
              Everyone who can carry a work phone, quiet ones included. Click a person to see only their calls.
            </p>
          </div>
          <div className="ds-table-wrap is-ruled">
            <table className={`ds-table is-ruled ${styles.staffTable}`}>
              <thead>
                <tr>
                  {SORTS.slice(0, 1).map((column) => (
                    <SortHeader key={column.key} column={column} sort={sort} onSort={setSort} />
                  ))}
                  <th>Phone</th>
                  {SORTS.slice(1).map((column) => (
                    <SortHeader key={column.key} column={column} sort={sort} onSort={setSort} />
                  ))}
                  <th title="Outcomes recorded on calls to candidates">Outcomes logged</th>
                  <th>Trend</th>
                </tr>
              </thead>
              <tbody>
                {staffRows.map((row) => (
                  <tr
                    key={row.user_id}
                    className={`is-clickable ${row.user_id === userId ? styles.rowOn : ""}`}
                    tabIndex={0}
                    onClick={() => choosePerson(row.user_id === userId ? "" : row.user_id)}
                    onKeyDown={(event) => {
                      if (event.key === "Enter" || event.key === " ") {
                        event.preventDefault();
                        choosePerson(row.user_id === userId ? "" : row.user_id);
                      }
                    }}
                  >
                    <td>
                      <span className="ds-who">
                        <Avatar name={row.name} />
                        <span className="ds-who-text">
                          <strong>{row.name}</strong>
                          <small>{[roleLabel(row.role), row.branch].filter(Boolean).join(" · ")}{row.active ? "" : " · inactive"}</small>
                        </span>
                      </span>
                    </td>
                    <td><PhoneState row={row} /></td>
                    <td className={styles.num}>{row.calls}</td>
                    <td className={styles.num}>{row.outgoing}</td>
                    <td className={styles.num}>{row.picked}</td>
                    <td className={styles.num}>{row.not_picked}</td>
                    <td className={styles.num}>{row.talked_later}</td>
                    <td className={styles.num}>
                      {row.missed > 0 ? <span className={styles.alertNum}>{row.missed}</span> : 0}
                    </td>
                    <td className={styles.num}>
                      {talkTime(row.talk_sec)}
                      {row.avg_talk_sec !== null && <small className={styles.sub}>{clock(row.avg_talk_sec)} avg</small>}
                    </td>
                    <td className={styles.num}>
                      {row.callbacks_overdue > 0 ? <span className={styles.alertNum}>{row.callbacks_overdue}</span> : 0}
                    </td>
                    <td>
                      {row.last_call_at ? (
                        <span title={new Date(row.last_call_at).toLocaleString("en-IN")}>{timeAgo(row.last_call_at)}</span>
                      ) : (
                        <span className={styles.quiet}>No calls</span>
                      )}
                    </td>
                    <td className={styles.num}>
                      {row.outcomes_expected ? `${row.outcomes_logged} / ${row.outcomes_expected}` : <span className={styles.quiet}>—</span>}
                    </td>
                    <td><Sparkline values={row.trend} /></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>

        {/* ── When, and who is still waiting ─────────────────────────────── */}
        <div className={styles.split}>
          <section className="ds-panel">
            <div className="ds-panel-head">
              <h2 className="ds-panel-title">Busiest hours</h2>
              <p className="ds-panel-sub">Calls by day of the week and hour. Darker is busier.</p>
            </div>
            <Heatmap cells={data.heatmap} />
          </section>

          <section className="ds-panel">
            <div className="ds-panel-head">
              <h2 className="ds-panel-title">Missed calls waiting</h2>
              <p className="ds-panel-sub">
                People who rang and nobody has talked to yet, longest wait first. Talking to them from any phone clears one.
              </p>
            </div>
            {data.waiting.length === 0 ? (
              <div className={styles.allClear}>
                <CheckCircle2 size={22} aria-hidden="true" />
                <span>
                  {t.missed
                    ? "Only missed calls from hidden numbers are left, and those cannot be called back."
                    : t.incoming_talked_later
                      ? "The team has talked to everyone whose call was missed in this range."
                      : "No missed calls in this range."}
                </span>
              </div>
            ) : (
              <ul className={styles.waiting}>
                {data.waiting.map((row) => {
                  const who = row.candidate?.name || row.contact_name || row.phone_number || "Unknown number";
                  const waited = row.missed_at ? (readAt - new Date(row.missed_at).getTime()) / 60_000 : null;
                  return (
                    <li key={row.id}>
                      <span className={styles.waitingIcon} aria-hidden="true"><PhoneMissed size={14} /></span>
                      <span className={styles.waitingText}>
                        {row.candidate && onOpenCandidate ? (
                          <button type="button" className={styles.link} onClick={() => onOpenCandidate(row.candidate!.id)}>{who}</button>
                        ) : (
                          <strong>{who}</strong>
                        )}
                        <small>
                          {[who !== row.phone_number ? row.phone_number : "", row.user_name ? `missed by ${row.user_name}` : ""]
                            .filter(Boolean)
                            .join(" · ")}
                        </small>
                      </span>
                      <span className={styles.waitingAge}>
                        {waited !== null ? waitSpan(waited) : "—"}
                        <small>waiting</small>
                      </span>
                      {row.phone_number && (
                        <CallLink className="ds-act" phone={row.phone_number} name={who} title={`Call ${who}`} aria-label={`Call ${who}`}>
                          <PhoneCall size={14} />
                        </CallLink>
                      )}
                    </li>
                  );
                })}
              </ul>
            )}
          </section>
        </div>
      </div>

      {/* ── Every call ──────────────────────────────────────────────────── */}
      <section className="ds-panel" ref={logRef}>
        <div className="ds-panel-head is-split">
          <div>
            <h2 className="ds-panel-title">Call log</h2>
            <p className="ds-panel-sub">
              {log ? `${plural(log.calls, "call")} with ${log.total.toLocaleString("en-IN")} ${log.total === 1 ? "person" : "people"}` : "Every call"}
              {" "}in this range{userId ? ` for ${personName}` : ""}, latest first. Open a row to see each call.
              {logLoading && " Loading…"}
            </p>
          </div>
          <div className="ds-panel-tools">
            <label className="ds-search">
              <Search size={15} />
              <input
                type="search"
                value={search}
                onChange={(event) => setSearch(event.target.value)}
                placeholder="Number, name or staff"
                aria-label="Search the call log"
              />
            </label>
            <Select
              className="ds-select-control"
              size="sm"
              value={logStatus}
              onChange={(value) => { setLogStatus(value as LogStatus); setPage(0); }}
              ariaLabel="Filter by result"
              options={[
                { value: "", label: "Any result" },
                { value: "picked", label: "Picked" },
                { value: "talked_later", label: "Called back later" },
                { value: "not_picked", label: "Not picked" },
                { value: "not_answered", label: "No answer" },
                { value: "missed", label: "Missed" },
                { value: "declined", label: "Declined" },
              ]}
            />
            <Select
              className="ds-select-control"
              size="sm"
              value={logDirection}
              onChange={(value) => { setLogDirection(value as LogDirection); setPage(0); }}
              ariaLabel="Filter by direction"
              options={[
                { value: "", label: "In and out" },
                { value: "outgoing", label: "Outgoing" },
                { value: "incoming", label: "Incoming" },
              ]}
            />
            <Select
              className="ds-select-control"
              size="sm"
              value={logOutcome}
              onChange={(value) => { setLogOutcome(value); setPage(0); }}
              ariaLabel="Filter by outcome"
              options={outcomeOptions}
            />
          </div>
        </div>

        {logError && <div className="cscreen-error" role="alert">{logError}</div>}

        {log && log.items.length === 0 ? (
          <div className="ds-empty-state">
            <Headset size={28} />
            <h3>No calls match</h3>
            <p>Clear a filter or the search, or pick a longer date range.</p>
          </div>
        ) : (
          <div className={`ds-table-wrap is-ruled ${logLoading ? styles.stale : ""}`}>
            <table className={`ds-table is-ruled ${styles.logTable}`}>
              <thead>
                <tr>
                  <th aria-label="Show calls" className={styles.toggleCell} />
                  <th>When</th>
                  <th>Staff</th>
                  <th>Contact</th>
                  <th>Calls</th>
                  <th>Result</th>
                  <th className={styles.num}>Duration</th>
                  <th>Outcome</th>
                  <th>Notes</th>
                  <th aria-label="Recording">Recording</th>
                </tr>
              </thead>
              <tbody>
                {(log?.items ?? []).map((person) => {
                  const isOpen = open.has(person.key);
                  const cells = { playing, onPlay: setPlaying, onOpenCandidate };
                  if (person.count === 1) return <CallRow key={person.key} row={person.calls[0]} {...cells} />;
                  return (
                    <Fragment key={person.key}>
                      <PersonRow person={person} open={isOpen} onToggle={() => togglePerson(person.key)} onOpenCandidate={onOpenCandidate} />
                      {isOpen && person.calls.map((row) => <CallRow key={row.id} row={row} nested {...cells} />)}
                      {isOpen && person.count > person.calls.length && (
                        <tr className={styles.nestedRow}>
                          <td />
                          <td colSpan={9} className={styles.quiet}>
                            Showing the latest {person.calls.length} of {person.count.toLocaleString("en-IN")} calls. Pick a shorter
                            range, or export the CSV, for the rest.
                          </td>
                        </tr>
                      )}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}

        {log && log.total > LOG_PAGE && (
          <div className={styles.pager}>
            <span className={styles.quiet}>
              {page * LOG_PAGE + 1}–{Math.min(log.total, (page + 1) * LOG_PAGE)} of {log.total.toLocaleString("en-IN")} people
            </span>
            <button type="button" className="ds-ghost-btn is-sm" disabled={page === 0} onClick={() => setPage((current) => current - 1)}>
              <ChevronLeft size={14} /> Newer
            </button>
            <button
              type="button"
              className="ds-ghost-btn is-sm"
              disabled={(page + 1) * LOG_PAGE >= log.total}
              onClick={() => setPage((current) => current + 1)}
            >
              Older <ChevronRight size={14} />
            </button>
          </div>
        )}
      </section>
    </div>
  );
}

function SortHeader({
  column,
  sort,
  onSort,
}: {
  column: { key: SortKey; label: string; numeric: boolean };
  sort: { key: SortKey; desc: boolean };
  onSort: (next: { key: SortKey; desc: boolean }) => void;
}) {
  const on = sort.key === column.key;
  return (
    <th aria-sort={on ? (sort.desc ? "descending" : "ascending") : "none"} className={column.numeric ? styles.num : undefined}>
      <button
        type="button"
        className={`${styles.sortBtn} ${on ? styles.sortOn : ""}`}
        onClick={() => onSort({ key: column.key, desc: on ? !sort.desc : column.numeric })}
      >
        {column.label}
        <span aria-hidden="true">{on ? (sort.desc ? "↓" : "↑") : ""}</span>
      </button>
    </th>
  );
}
