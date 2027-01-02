"use client";

/** The mailboxes candidates send their CVs to: which ones, whether they can be read, and what came in. */

import { useCallback, useEffect, useRef, useState } from "react";
import { Loader2, Mail, Pencil, Play, Plus, RefreshCw, Trash2, TriangleAlert } from "lucide-react";

import { confirmDialog } from "@/components/ui/ConfirmDialog";
import { formatInt, timeAgo } from "@/lib/format";
import { checkMailbox, listMailboxes, removeMailbox, startMailbox, type Mailbox, type Mailboxes } from "@/lib/mailboxes";
import { subscribeRealtime } from "@/lib/realtime";
import type { Notify } from "@/screens/ConfigurationScreen";
import styles from "@/screens/Configuration.module.css";
import MailboxDialog from "./MailboxDialog";

/** "Last checked" and the CV counts move on by themselves; this keeps them honest. */
const REFRESH_MS = 60_000;

/** The dialog for a mailbox that is not connected yet. */
const NEW_MAILBOX = "new";

export default function MailboxesPanel({ onActivity }: { onActivity: Notify }) {
  const [data, setData] = useState<Mailboxes | null>(null);
  const [error, setError] = useState("");
  const [open, setOpen] = useState<Mailbox | typeof NEW_MAILBOX | null>(null);
  const [working, setWorking] = useState<string | null>(null);
  const [readKey, setReadKey] = useState(0);
  const reload = useCallback(() => setReadKey((key) => key + 1), []);

  useEffect(() => {
    let live = true;
    listMailboxes()
      .then((result) => {
        if (!live) return;
        setData(result);
        setError("");
      })
      .catch((reason: unknown) => {
        if (live) setError(reason instanceof Error ? reason.message : "Could not load the mailboxes.");
      });
    return () => {
      live = false;
    };
  }, [readKey]);

  // A mailbox stops or starts working, or a CV arrives from one. CVs come in
  // runs, and one read is enough for a run.
  const timer = useRef<number | null>(null);
  useEffect(() => {
    const stop = subscribeRealtime((event) => {
      if (event.type !== "connected" && event.type !== "mailbox" && event.type !== "candidate_ingested") return;
      if (timer.current) return;
      timer.current = window.setTimeout(() => {
        timer.current = null;
        reload();
      }, 1000);
    });
    const refresh = window.setInterval(() => {
      if (!document.hidden) reload();
    }, REFRESH_MS);
    return () => {
      stop();
      window.clearInterval(refresh);
      if (timer.current) window.clearTimeout(timer.current);
      timer.current = null;
    };
  }, [reload]);

  const run = (mailbox: Mailbox, work: () => Promise<void>) => {
    setWorking(mailbox.id);
    work()
      .catch((reason: unknown) => onActivity(reason instanceof Error ? reason.message : "That did not work.", "error"))
      .finally(() => {
        setWorking(null);
        reload();
      });
  };

  const check = (mailbox: Mailbox) =>
    run(mailbox, async () => {
      const { problem } = await checkMailbox(mailbox.id);
      if (problem) onActivity(`${mailbox.address} can't be read. ${problem.message}`, "error");
      else onActivity(`${mailbox.address} works. Reading its new mail now.`, "success");
    });

  const remove = async (mailbox: Mailbox) => {
    if (!(await confirmDialog({
      title: `Remove ${mailbox.address}?`,
      message: "CVs sent to it stop coming into the CRM. Candidates already in the CRM are kept, and nothing is deleted from the mailbox.",
      confirmLabel: "Remove",
      danger: true,
    }))) return;
    run(mailbox, async () => {
      await removeMailbox(mailbox.id);
      onActivity(`${mailbox.address} was removed.`, "success");
    });
  };

  const start = (mailbox: Mailbox) =>
    run(mailbox, async () => {
      await startMailbox(mailbox.id);
      onActivity(`${mailbox.address} is being read again.`, "success");
    });

  return (
    <section className="ds-panel" aria-labelledby="mailboxes-title">
      <div className={styles.head}>
        <div>
          <h2 id="mailboxes-title" className="ds-panel-title">CV mailboxes</h2>
          <p className="ds-panel-sub">
            CVs emailed to these addresses are read and added to Candidates automatically.
            {data?.auto_reply && " New applicants get a reply from the address they wrote to."}
          </p>
        </div>
        {data && (
          <button type="button" className="db-btn is-primary" onClick={() => setOpen(NEW_MAILBOX)}>
            <Plus size={14} aria-hidden="true" /> Connect a mailbox
          </button>
        )}
      </div>

      {data && !data.automatic && data.items.length > 0 && (
        <div className={styles.notice} role="status">
          <TriangleAlert size={16} aria-hidden="true" />
          <div>
            <strong>Email isn&apos;t being read on this server.</strong>
            <p>Automatic reading is switched off in the server&apos;s settings (<code>MAIL_AUTOPOLL_ENABLED</code>).</p>
          </div>
        </div>
      )}

      {!data ? (
        error ? (
          <div className={styles.notice} role="alert">
            <TriangleAlert size={16} aria-hidden="true" />
            <div>
              <strong>The mailboxes could not be loaded.</strong>
              <p>{error}</p>
              <button type="button" className="ds-ghost-btn is-sm" onClick={reload}>
                <RefreshCw size={13} aria-hidden="true" /> Try again
              </button>
            </div>
          </div>
        ) : (
          <div className="dm-inline-loading" role="status" aria-live="polite">
            <span className="app-boot-spinner" aria-hidden="true" />
            Loading mailboxes…
          </div>
        )
      ) : data.items.length === 0 ? (
        <p className={styles.empty}>No mailbox is connected yet. Connect the address candidates send their CVs to.</p>
      ) : (
        <ul className={styles.list}>
          {data.items.map((mailbox) => (
            <MailboxRow
              key={mailbox.id}
              mailbox={mailbox}
              busy={working === mailbox.id}
              onCheck={() => check(mailbox)}
              onEdit={() => setOpen(mailbox)}
              onRemove={() => void remove(mailbox)}
              onStart={() => start(mailbox)}
            />
          ))}
        </ul>
      )}

      {data && open && (
        <MailboxDialog
          mailbox={open === NEW_MAILBOX ? null : open}
          lookbackDays={data.lookback_days}
          processedFolder={data.processed_folder}
          onCancel={() => setOpen(null)}
          onSaved={(saved) => {
            setOpen(null);
            onActivity(
              open === NEW_MAILBOX ? `${saved.address} is connected. CVs sent to it now come into the CRM.` : `${saved.address} saved.`,
              "success",
            );
            reload();
          }}
        />
      )}
    </section>
  );
}

function receivedText({ cv_count: count, last_cv_at: last }: Mailbox): string {
  if (!count) return "No CVs received yet.";
  return `${formatInt(count)} ${count === 1 ? "CV" : "CVs"} received${last ? `, the last one ${timeAgo(last)}` : ""}.`;
}

function MailboxRow({
  mailbox,
  busy,
  onCheck,
  onEdit,
  onRemove,
  onStart,
}: {
  mailbox: Mailbox;
  busy: boolean;
  onCheck: () => void;
  onEdit: () => void;
  onRemove: () => void;
  onStart: () => void;
}) {
  const { address, problem, stopped } = mailbox;
  return (
    <li className={`${styles.row} ${styles.numberRow}`}>
      <span className={styles.icon}><Mail size={18} aria-hidden="true" /></span>
      <div className={styles.text}>
        <strong>{address}</strong>
        <span>{mailbox.service_name || mailbox.imap_server}</span>
        <span>{receivedText(mailbox)}</span>
      </div>
      <div className={styles.state}>
        <span className={`ds-status ${problem || stopped ? "is-warn" : ""}`}>
          <i aria-hidden="true" />{stopped ? "Removed" : problem ? "Can't be read" : "Connected"}
        </span>
        {!stopped && mailbox.checked_at && <span className={styles.note}>Last read {timeAgo(mailbox.checked_at)}</span>}
      </div>
      <div className={styles.actions}>
        {stopped ? (
          <button type="button" className="ds-ghost-btn is-sm" disabled={busy} onClick={onStart} aria-label={`Start reading ${address} again`}>
            {busy
              ? <Loader2 size={13} className="icon-spin" aria-hidden="true" />
              : <Play size={13} aria-hidden="true" />} Start again
          </button>
        ) : (
          <>
            <button type="button" className="ds-ghost-btn is-sm" disabled={busy} onClick={onCheck} aria-label={`Check ${address} now`}>
              {busy
                ? <Loader2 size={13} className="icon-spin" aria-hidden="true" />
                : <RefreshCw size={13} aria-hidden="true" />} Check now
            </button>
            <button type="button" className="ds-ghost-btn is-sm" disabled={busy} onClick={onEdit} aria-label={`Edit ${address}`}>
              <Pencil size={13} aria-hidden="true" /> Edit
            </button>
            <button type="button" className="ds-ghost-btn is-sm is-danger" disabled={busy} onClick={onRemove} aria-label={`Remove ${address}`}>
              <Trash2 size={13} aria-hidden="true" /> Remove
            </button>
          </>
        )}
      </div>
      {problem && (
        <div className={`${styles.rowNotice} ${styles.isWarn}`}>
          <TriangleAlert size={14} aria-hidden="true" />
          <p>{problem.message} CVs sent to it wait in the mailbox until it can be read again.</p>
        </div>
      )}
    </li>
  );
}
