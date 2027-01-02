"use client";

/**
 * Which number attendance, job orders and staff alerts use.
 *
 * Until one is chosen the bot's own setting applies, and the list says which
 * number that is. A job that starts a chat can only move to a number whose
 * WhatsApp account has the approved messages for it; the server checks that
 * and its answer is shown under the choice.
 */

import { useState } from "react";
import { Loader2 } from "lucide-react";

import { confirmDialog } from "@/components/ui/ConfirmDialog";
import Select, { type SelectOption } from "@/components/ui/Select";
import { saveInboxLines, type InboxLines, type InboxNumber, type LineJob } from "@/lib/inbox";
import type { Notify } from "@/screens/ConfigurationScreen";
import styles from "@/screens/Configuration.module.css";
import { LINE_JOBS, numberTrouble, numberWithName } from "./lineJobs";

/** The bot's own setting. */
const DEFAULT = "";

interface Props {
  numbers: InboxNumber[];
  lines: InboxLines;
  onSaved: (lines: InboxLines) => void;
  onActivity: Notify;
}

export default function NumberJobsPanel({ numbers, lines, onSaved, onActivity }: Props) {
  const [saving, setSaving] = useState<LineJob | null>(null);
  const [failed, setFailed] = useState<{ job: LineJob; message: string } | null>(null);

  const usable = numbers.filter((number) => number.status !== "removed");
  const byId = (id: string | null) => usable.find((number) => number.id === id);

  /** The number the bot uses for a job when nothing is chosen here. */
  const ownNumber = (job: LineJob): string => {
    const { bot } = lines.jobs[job];
    if (!bot) return lines.bot_follows ? "No number is set" : "Set on the bot";
    const number = byId(bot);
    return number ? numberWithName(number, numbers) : "A number that isn't connected to the CRM";
  };

  const choose = async (job: LineJob, title: string, value: string) => {
    if (value === (lines.jobs[job].chosen ?? DEFAULT)) return;
    const number = byId(value);
    const to = number ? numberWithName(number, numbers) : ownNumber(job);
    if (!(await confirmDialog({
      title: `Change the number for ${title.toLowerCase()}?`,
      message: job === "attendance"
        ? `Staff will have to check in on ${to}. Check-ins sent to the old number stop working, so tell them first.`
        : `${title} will come from ${to}.`,
      confirmLabel: "Change",
    }))) return;

    setSaving(job);
    setFailed(null);
    try {
      onSaved(await saveInboxLines({ jobs: { [job]: value || null } }));
      onActivity(`${title} now uses ${to}.`, "success");
    } catch (reason) {
      setFailed({ job, message: reason instanceof Error ? reason.message : "Could not save. Try again." });
    } finally {
      setSaving(null);
    }
  };

  const optionsFor = (job: LineJob): SelectOption[] => [
    { value: DEFAULT, label: "The bot's own setting", hint: ownNumber(job) },
    ...usable.map((number) => {
      const trouble = numberTrouble(number);
      return {
        value: number.id,
        label: numberWithName(number, numbers),
        hint: trouble
          ? `Can't be used: ${trouble}`
          : number.kind === "business_app"
            ? "A phone with the WhatsApp Business app"
            : undefined,
        disabled: Boolean(trouble) && number.id !== lines.jobs[job].chosen,
      };
    }),
  ];

  const noteFor = (job: LineJob): { text: string; warn: boolean } | null => {
    const { chosen } = lines.jobs[job];
    if (!chosen) return { text: `Uses: ${ownNumber(job)}`, warn: false };
    const number = byId(chosen);
    const trouble = number ? numberTrouble(number) : "not connected";
    return trouble ? { text: `Not working now: this number is ${trouble}.`, warn: true } : null;
  };

  return (
    <section className="ds-panel" aria-labelledby="number-jobs-title">
      <div className={styles.head}>
        <div>
          <h2 id="number-jobs-title" className="ds-panel-title">Attendance, job orders and alerts</h2>
          <p className="ds-panel-sub">Each of these uses one number. The same number can do all three.</p>
        </div>
      </div>

      {usable.length === 0 ? (
        <p className={styles.empty}>Connect a WhatsApp number first. Then choose here what it does.</p>
      ) : (
        <ul className={styles.list}>
          {LINE_JOBS.map(({ job, title, what, icon: Icon }) => {
            const note = noteFor(job);
            return (
              <li key={job} className={`${styles.row} ${styles.jobRow}`}>
                <span className={`${styles.icon} ${styles[job]}`}><Icon size={18} aria-hidden="true" /></span>
                <div className={styles.text}>
                  <strong>{title}</strong>
                  <span>{what}</span>
                </div>
                <div className={styles.choice}>
                  <Select
                    ariaLabel={`Number for ${title.toLowerCase()}`}
                    value={lines.jobs[job].chosen ?? DEFAULT}
                    options={optionsFor(job)}
                    disabled={saving !== null}
                    onChange={(value) => void choose(job, title, value)}
                  />
                  {saving === job ? (
                    <span className={styles.note} role="status">
                      <Loader2 size={13} className="icon-spin" aria-hidden="true" /> Saving…
                    </span>
                  ) : failed?.job === job ? (
                    <span className={`${styles.note} ${styles.isError}`} role="alert">{failed.message}</span>
                  ) : note ? (
                    <span className={`${styles.note} ${note.warn ? styles.isWarn : ""}`}>{note.text}</span>
                  ) : null}
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
