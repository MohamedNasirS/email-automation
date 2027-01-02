"use client";

/**
 * The WhatsApp numbers, and whether the bot answers candidates on each.
 *
 * Connecting a number, its name and who may read it are the Inbox's dialog,
 * opened from here as well, so there is one place that does it.
 */

import { useState } from "react";
import { Loader2, MessagesSquare, Settings2, Smartphone, TriangleAlert } from "lucide-react";

import InboxNumbersDialog from "@/components/inbox/InboxNumbersDialog";
import { confirmDialog } from "@/components/ui/ConfirmDialog";
import {
  formatWhatsAppNumber,
  isNotLinked,
  numberName,
  saveInboxLines,
  type InboxConfig,
  type InboxLines,
  type InboxNumber,
} from "@/lib/inbox";
import type { Notify } from "@/screens/ConfigurationScreen";
import styles from "@/screens/Configuration.module.css";
import { numberTrouble } from "./lineJobs";

interface Props {
  config: InboxConfig;
  numbers: InboxNumber[];
  lines: InboxLines;
  onSaved: (lines: InboxLines) => void;
  /** A number was connected, changed or removed: read everything again. */
  onChanged: () => void;
  onActivity: Notify;
}

export default function NumbersPanel({ config, numbers, lines, onSaved, onChanged, onActivity }: Props) {
  const [managing, setManaging] = useState(false);
  const [saving, setSaving] = useState<string | null>(null);
  const [failed, setFailed] = useState<{ id: string; message: string } | null>(null);

  const active = numbers.filter((number) => number.status !== "removed");

  const turn = async (number: InboxNumber, on: boolean) => {
    const name = numberName(number, numbers);
    if (on && number.kind === "business_app") {
      if (!(await confirmDialog({
        title: `Let the bot answer on ${name}?`,
        message: "This is a phone with the WhatsApp Business app. The bot will reply to everyone who messages it and is not staff, an agent or a client in the CRM, including the owner's own contacts.",
        confirmLabel: "Turn on",
      }))) return;
    } else if (!on) {
      if (!(await confirmDialog({
        title: `Stop the bot on ${name}?`,
        message: "Candidates who message this number get no reply from the bot. Their messages stay in the Inbox for staff to answer. Attendance, job orders and alerts are not affected.",
        confirmLabel: "Turn off",
        danger: true,
      }))) return;
    }
    setSaving(number.id);
    setFailed(null);
    try {
      onSaved(await saveInboxLines({ candidates: { [number.id]: on } }));
      onActivity(on ? `The bot will answer candidates on ${name}.` : `The bot will stop answering on ${name}.`, "success");
    } catch (reason) {
      setFailed({ id: number.id, message: reason instanceof Error ? reason.message : "Could not save. Try again." });
    } finally {
      setSaving(null);
    }
  };

  return (
    <section className="ds-panel" aria-labelledby="numbers-title">
      <div className={styles.head}>
        <div>
          <h2 id="numbers-title" className="ds-panel-title">WhatsApp numbers</h2>
          <p className="ds-panel-sub">
            Their chats appear in the Inbox. Choose which ones the bot answers candidates on. A change reaches the bot
            within about a minute.
          </p>
        </div>
        <button type="button" className="db-btn is-primary" onClick={() => setManaging(true)}>
          <Settings2 size={14} aria-hidden="true" /> {active.length ? "Connect or edit numbers" : "Connect a number"}
        </button>
      </div>

      {active.length === 0 ? (
        <p className={styles.empty}>No number is connected yet. Connect the one your candidates or staff message.</p>
      ) : (
        <ul className={styles.list}>
          {active.map((number) => (
            <NumberRow
              key={number.id}
              number={number}
              name={numberName(number, numbers)}
              line={lines.numbers.find(({ id }) => id === number.id)}
              canReceive={config.webhook_ready}
              saving={saving === number.id}
              locked={saving !== null}
              error={failed?.id === number.id ? failed.message : ""}
              onTurn={(on) => void turn(number, on)}
            />
          ))}
        </ul>
      )}

      {lines.bot_only > 0 && (
        <p className={styles.footnote}>
          The bot also works on {lines.bot_only} {lines.bot_only === 1 ? "number that isn't" : "numbers that aren't"}{" "}
          connected to the CRM. Connect {lines.bot_only === 1 ? "it" : "them"} to see the chats and change what the bot
          does there.
        </p>
      )}

      {managing && (
        <InboxNumbersDialog
          config={config}
          numbers={numbers}
          onClose={() => setManaging(false)}
          onChanged={onChanged}
          onToast={onActivity}
        />
      )}
    </section>
  );
}

function NumberRow({
  number,
  name,
  line,
  canReceive,
  saving,
  locked,
  error,
  onTurn,
}: {
  number: InboxNumber;
  name: string;
  line: InboxLines["numbers"][number] | undefined;
  canReceive: boolean;
  saving: boolean;
  locked: boolean;
  error: string;
  onTurn: (on: boolean) => void;
}) {
  const phone = formatWhatsAppNumber(number.phone);
  const trouble = numberTrouble(number);
  const isPhone = number.kind === "business_app";
  const Icon = isPhone ? Smartphone : MessagesSquare;
  const on = line?.candidates ?? false;
  return (
    <li className={`${styles.row} ${styles.numberRow}`}>
      <span className={`${styles.icon} ${on ? styles.candidates : ""}`}><Icon size={18} aria-hidden="true" /></span>
      <div className={styles.text}>
        <strong>{name}</strong>
        {name !== phone && <span className={styles.phone}>{phone}</span>}
        <span>{number.owner_name ? `${number.owner_name}'s phone` : isPhone ? "WhatsApp Business app" : "Shared number"}</span>
      </div>
      <div className={styles.state}>
        <span className={`ds-status ${trouble || !canReceive ? "is-warn" : ""}`}>
          <i aria-hidden="true" />
          {number.status !== "connected"
            ? "Disconnected"
            : isNotLinked(number)
              ? "Not linked yet"
              : canReceive ? "Connected" : "No messages arriving"}
        </span>
      </div>
      <div className={styles.actions}>
        {saving && <Loader2 size={14} className="icon-spin" aria-hidden="true" />}
        <label className={styles.switch}>
          <input
            type="checkbox"
            role="switch"
            checked={on}
            disabled={locked || (Boolean(trouble) && !on)}
            onChange={(event) => onTurn(event.target.checked)}
            aria-label={`Bot answers candidates on ${name}`}
          />
          <span aria-hidden="true">{on ? "Bot answers" : "Bot is off"}</span>
        </label>
      </div>
      {error ? (
        <div className={`${styles.rowNotice} ${styles.isWarn}`} role="alert">
          <TriangleAlert size={14} aria-hidden="true" />
          <p>{error}</p>
        </div>
      ) : trouble ? (
        <div className={`${styles.rowNotice} ${styles.isWarn}`}>
          <TriangleAlert size={14} aria-hidden="true" />
          <p>This number is {trouble}. Open Connect or edit numbers to fix it.</p>
        </div>
      ) : line?.redirects ? (
        <div className={styles.rowNotice}>
          <p>The bot only tells people here to contact another number, once a day. Turn it on for full replies.</p>
        </div>
      ) : null}
    </li>
  );
}
