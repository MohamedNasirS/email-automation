"use client";

/**
 * What an administrator sets up once and rarely touches again: the WhatsApp
 * numbers, what the bot does on each, and the mailboxes CVs are sent to.
 *
 * In the order a new setup needs them: a number has to be connected before it
 * can be given a job. Nothing here is copied to the bot. It asks the CRM about
 * once a minute, and the mail poll reads the mailboxes afresh each time, so a
 * change takes effect without restarting anything.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { RefreshCw, TriangleAlert } from "lucide-react";

import MailboxesPanel from "@/components/configuration/MailboxesPanel";
import NumberJobsPanel from "@/components/configuration/NumberJobsPanel";
import NumbersPanel from "@/components/configuration/NumbersPanel";
import {
  getInboxConfig,
  getInboxLines,
  listInboxNumbers,
  type InboxConfig,
  type InboxLines,
  type InboxNumber,
} from "@/lib/inbox";
import { subscribeRealtime } from "@/lib/realtime";
import styles from "./Configuration.module.css";

export type Notify = (message: string, type?: "info" | "success" | "error") => void;

interface WhatsAppSetup {
  config: InboxConfig;
  numbers: InboxNumber[];
  lines: InboxLines;
}

/** What changes the page while it is open. */
const RELOAD_ON = new Set(["connected", "inbox_number", "inbox_history"]);

async function readSetup(): Promise<WhatsAppSetup> {
  const [config, numbers, lines] = await Promise.all([getInboxConfig(), listInboxNumbers(), getInboxLines()]);
  return { config, numbers: numbers.items, lines };
}

export default function ConfigurationScreen({ onToast }: { onToast: Notify }) {
  const [setup, setSetup] = useState<WhatsAppSetup | null>(null);
  const [error, setError] = useState("");
  const [readKey, setReadKey] = useState(0);
  const reload = useCallback(() => setReadKey((key) => key + 1), []);

  useEffect(() => {
    let live = true;
    readSetup()
      .then((result) => {
        if (!live) return;
        setSetup(result);
        setError("");
      })
      .catch((reason: unknown) => {
        if (live) setError(reason instanceof Error ? reason.message : "Could not load the WhatsApp numbers.");
      });
    return () => {
      live = false;
    };
  }, [readKey]);

  // A number connects, drops off or brings in its earlier chats while this is
  // open. Earlier chats arrive as a run of events, and one read is enough for it.
  const timer = useRef<number | null>(null);
  useEffect(() => {
    const stop = subscribeRealtime((event) => {
      if (!RELOAD_ON.has(event.type) || timer.current) return;
      timer.current = window.setTimeout(() => {
        timer.current = null;
        reload();
      }, 1000);
    });
    return () => {
      stop();
      if (timer.current) window.clearTimeout(timer.current);
      timer.current = null;
    };
  }, [reload]);

  const saved = (lines: InboxLines) => setSetup((current) => current && { ...current, lines });

  return (
    <div className={`ds-page ${styles.page}`}>
      <header className="ds-head">
        <div>
          <h1 className="ds-head-title">Configuration</h1>
          <p className="ds-head-sub">Your WhatsApp numbers, what the bot does on each, and the mailboxes CVs come in through.</p>
        </div>
      </header>

      {setup ? (
        <>
          <BotNotice setup={setup} />
          <NumbersPanel
            config={setup.config}
            numbers={setup.numbers}
            lines={setup.lines}
            onSaved={saved}
            onChanged={reload}
            onActivity={onToast}
          />
          <NumberJobsPanel numbers={setup.numbers} lines={setup.lines} onSaved={saved} onActivity={onToast} />
        </>
      ) : (
        <section className="ds-panel" aria-label="WhatsApp numbers">
          {error ? (
            <div className={styles.notice} role="alert">
              <TriangleAlert size={16} aria-hidden="true" />
              <div>
                <strong>The WhatsApp numbers could not be loaded.</strong>
                <p>{error}</p>
                <button type="button" className="ds-ghost-btn is-sm" onClick={reload}>
                  <RefreshCw size={13} aria-hidden="true" /> Try again
                </button>
              </div>
            </div>
          ) : (
            <div className="dm-inline-loading" role="status" aria-live="polite">
              <span className="app-boot-spinner" aria-hidden="true" />
              Loading WhatsApp numbers…
            </div>
          )}
        </section>
      )}

      <MailboxesPanel onActivity={onToast} />
    </div>
  );
}

/** What stands between the choices below and the bot acting on them. */
function BotNotice({ setup: { config, lines } }: { setup: WhatsAppSetup }) {
  const [title, text] = !config.relay
    ? config.relay_known
      ? ["The WhatsApp bot has been quiet for some minutes.", "It is answering nobody until it is back. What you choose here is saved and used when it returns."]
      : ["The WhatsApp bot isn't connected to this CRM yet.", "What you choose here is saved and used once it is."]
    : !lines.bot_follows
      ? ["The WhatsApp bot doesn't follow this page yet.", "It needs its latest version. Until then it goes on as it is set up now, and what you choose here is saved."]
      : ["", ""];
  if (!title) return null;
  return (
    <div className={styles.notice} role="status">
      <TriangleAlert size={16} aria-hidden="true" />
      <div>
        <strong>{title}</strong>
        <p>{text}</p>
      </div>
    </div>
  );
}
