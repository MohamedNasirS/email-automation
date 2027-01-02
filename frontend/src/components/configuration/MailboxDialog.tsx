"use client";

/**
 * Connecting a mailbox CVs are sent to, and changing one.
 *
 * An address and its password are enough for nearly every mailbox: the server
 * finds the mail servers and signs in before anything is saved. The provider
 * can also be picked from a list, which fills in its servers. The server names
 * are asked for when neither finds them, or on request.
 */

import { useCallback, useEffect, useId, useRef, useState } from "react";
import { Check, ExternalLink, Loader2, Plug, X } from "lucide-react";

import Select, { type SelectOption } from "@/components/ui/Select";
import { useModalFocus } from "@/components/ui/useModalFocus";
import { ApiError } from "@/lib/api";
import {
  changeMailbox,
  connectMailbox,
  findMailService,
  listMailProviders,
  type Mailbox,
  type MailboxChange,
  type MailProvider,
  type MailService,
  type SmtpPort,
} from "@/lib/mailboxes";
import styles from "@/screens/Configuration.module.css";

const ADDRESS = /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/;

/** Refusals that the mail server's own name can put right. */
const ABOUT_THE_SERVER = new Set(["servers_needed", "server_not_found", "bad_certificate", "unreachable", "bad_server", "cannot_send"]);

const PORTS = [
  { value: "465", label: "465 (SSL)" },
  { value: "587", label: "587 (STARTTLS)" },
];

/** The two choices of "Mail provider" that are not a provider. */
const FIND = "find";
const OTHER = "other";

const NO_SERVERS = { username: "", imap_server: "", smtp_server: "", smtp_port: 465 as SmtpPort };

export default function MailboxDialog({
  mailbox,
  lookbackDays,
  processedFolder,
  onCancel,
  onSaved,
}: {
  /** The mailbox to change; null connects a new one. */
  mailbox: Mailbox | null;
  lookbackDays: number;
  processedFolder: string;
  onCancel: () => void;
  onSaved: (mailbox: Mailbox) => void;
}) {
  const [address, setAddress] = useState(mailbox?.address ?? "");
  const [password, setPassword] = useState("");
  const [username, setUsername] = useState(mailbox && mailbox.username !== mailbox.address ? mailbox.username : "");
  const [imapServer, setImapServer] = useState(mailbox?.imap_server ?? "");
  const [smtpServer, setSmtpServer] = useState(mailbox?.smtp_server ?? "");
  const [smtpPort, setSmtpPort] = useState<SmtpPort>(mailbox?.smtp_port ?? 465);
  const [readFrom, setReadFrom] = useState<"today" | "recent">("today");
  /** FIND, OTHER (the servers are typed), or a provider's id. */
  const [choice, setChoice] = useState(FIND);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const close = useCallback(() => { if (!saving) onCancel(); }, [saving, onCancel]);
  const dialogRef = useModalFocus<HTMLDivElement>(true, close);
  const id = useId();

  // The form is taller than the dialog, and the button that fails is at its end.
  const errorRef = useRef<HTMLParagraphElement>(null);
  useEffect(() => {
    if (error) errorRef.current?.scrollIntoView({ block: "nearest" });
  }, [error]);

  const providers = useMailProviders(!mailbox);
  const preset = providers?.find((provider) => provider.id === choice) ?? null;
  const byHand = choice === OTHER;
  const typed = address.trim().toLowerCase();
  // A provider picked from the list needs no looking up.
  const found = useMailService(preset ? "" : typed);
  const service = preset ? asService(preset) : found;
  // No password opens a Microsoft mailbox. The way past that is a mail server of our own.
  const unsupported = !mailbox && choice === FIND && found?.supported === false ? found : null;
  const ready = mailbox
    ? Boolean(imapServer.trim())
    : ADDRESS.test(typed) && Boolean(password) && !unsupported;

  /** Whether the servers are still the ones `provider` filled in. */
  const filledBy = (provider: MailProvider) =>
    imapServer.trim().toLowerCase() === provider.imap_server &&
    smtpServer.trim().toLowerCase() === provider.smtp_server &&
    smtpPort === provider.smtp_port;

  const choose = (value: string) => {
    const next = providers?.find((provider) => provider.id === value);
    if (next) {
      setImapServer(next.imap_server);
      setSmtpServer(next.smtp_server);
      setSmtpPort(next.smtp_port);
    } else if (preset && filledBy(preset)) {
      // Another provider's servers are not what somebody about to type their own means to keep.
      setImapServer("");
      setSmtpServer("");
      setSmtpPort(465);
    }
    setChoice(value);
    setError("");
  };

  const save = (event: React.FormEvent) => {
    event.preventDefault();
    if (!ready || saving) return;
    setError("");
    setSaving(true);
    const servers = {
      username: username.trim(),
      imap_server: imapServer.trim(),
      smtp_server: smtpServer.trim(),
      smtp_port: smtpPort,
    };
    const work = mailbox
      ? changeMailbox(mailbox.id, changesTo(mailbox, { ...servers, password }))
      : connectMailbox({
          // Servers typed and then put away again are not used. A provider's
          // servers left as it filled them in are sent as its name, so that
          // every server it has is tried (Zoho has two).
          ...(choice === FIND
            ? NO_SERVERS
            : preset && filledBy(preset)
              ? { ...NO_SERVERS, username: servers.username, smtp_port: preset.smtp_port }
              : servers),
          service: preset?.id ?? "",
          address: typed,
          password,
          read_from: readFrom,
        });
    work.then(onSaved).catch((reason: unknown) => {
      if (!mailbox && choice === FIND && reason instanceof ApiError && reason.code && ABOUT_THE_SERVER.has(reason.code)) {
        setChoice(OTHER);
      }
      setError(reason instanceof Error ? reason.message : "Could not save. Try again.");
      setSaving(false);
    });
  };

  const providerOptions: SelectOption[] = [
    { value: FIND, label: "Find it from the address" },
    ...(providers ?? []).map((provider) => ({
      value: provider.id,
      label: provider.name,
      hint: provider.hint,
      disabled: !provider.supported,
    })),
    { value: OTHER, label: "Other — enter the servers" },
  ];
  const providerNote = preset
    ? "Its servers are filled in below. Change them only if your provider gave you different ones."
    : byHand
      ? "Enter the server names your email provider gives you below."
      : found?.name
        ? `Found from the address: ${found.name}. Pick another from the list if that's not right.`
        : "It is found from the email address below. You can also pick it from the list.";

  const days = lookbackDays > 0 ? `the last ${lookbackDays} days` : "any time";
  return (
    <div className="cm-overlay active" onClick={close}>
      <div
        ref={dialogRef}
        className="cm-dialog dm-dialog is-compact"
        role="dialog"
        aria-modal="true"
        aria-labelledby={`${id}-title`}
        tabIndex={-1}
        onClick={(event) => event.stopPropagation()}
      >
        <form className={styles.dialogForm} autoComplete="off" onSubmit={save}>
          <div className="modal-header">
            <h2 className="modal-title" id={`${id}-title`}>{mailbox ? `Edit ${mailbox.address}` : "Connect a mailbox"}</h2>
            <button type="button" className="modal-close" onClick={close} aria-label="Close" disabled={saving}>
              <X size={16} />
            </button>
          </div>

          <div className="modal-body">
            {error && <p className="sh-form-error" role="alert" ref={errorRef}>{error}</p>}
            {mailbox?.set_on === "server" && (
              <p className={styles.aside}>
                This mailbox is still on the password in the server&apos;s settings. A new password saved here is used
                from then on.
              </p>
            )}
            {mailbox?.service && mailbox.service_name && (
              <p className={styles.aside}>Mail provider: <strong>{mailbox.service_name}</strong></p>
            )}
            {!mailbox && (
              <div className="field-group">
                <span className="modal-label">Mail provider</span>
                <Select
                  ariaLabel="Mail provider"
                  value={choice}
                  options={providerOptions}
                  onChange={choose}
                  disabled={saving}
                />
                <div className="modal-hint" role="status">{providerNote}</div>
              </div>
            )}
            {!mailbox && (
              <div className="field-group">
                <label className="modal-label" htmlFor={`${id}-address`}>Email address</label>
                <input
                  id={`${id}-address`}
                  className="modal-input"
                  type="email"
                  autoComplete="off"
                  spellCheck={false}
                  maxLength={254}
                  placeholder="cv@yourcompany.com"
                  value={address}
                  onChange={(event) => setAddress(event.target.value)}
                  disabled={saving}
                  aria-describedby={`${id}-address-hint`}
                  data-dialog-initial-focus
                />
                <div className="modal-hint" id={`${id}-address-hint`}>The address candidates send their CVs to.</div>
                <div role="status">
                  {unsupported && <p className={`${styles.aside} ${styles.isRefused}`}>{unsupported.message}</p>}
                </div>
              </div>
            )}

            {!unsupported && (
              <>
                <div className="field-group">
                  <label className="modal-label" htmlFor={`${id}-password`}>
                    {mailbox ? "New password" : service?.app_password ? `${service.name} app password` : "Password"}
                  </label>
                  <input
                    id={`${id}-password`}
                    className="modal-input"
                    type="password"
                    autoComplete="new-password"
                    maxLength={512}
                    placeholder={mailbox ? "Leave empty to keep the saved one" : undefined}
                    value={password}
                    onChange={(event) => setPassword(event.target.value)}
                    disabled={saving}
                    aria-describedby={`${id}-password-hint`}
                    {...(mailbox ? { "data-dialog-initial-focus": true } : {})}
                  />
                  <div className="modal-hint" id={`${id}-password-hint`}>
                    <PasswordHint service={service?.supported ? service : null} />
                  </div>
                </div>

                {(mailbox || choice !== FIND) && (
                  <>
                    <div className="field-group">
                      <label className="modal-label" htmlFor={`${id}-imap`}>Incoming mail server (IMAP)</label>
                      <input
                        id={`${id}-imap`}
                        className="modal-input"
                        autoCapitalize="none"
                        spellCheck={false}
                        maxLength={253}
                        placeholder="imap.yourcompany.com"
                        value={imapServer}
                        onChange={(event) => setImapServer(event.target.value)}
                        disabled={saving}
                        aria-describedby={`${id}-imap-hint`}
                      />
                      <div className="modal-hint" id={`${id}-imap-hint`}>
                        {preset
                          ? "The CRM reads it over port 993 (SSL)."
                          : "Your email provider lists it in its help pages."}
                      </div>
                    </div>
                    <div className={styles.pair}>
                      <div className="field-group">
                        <label className="modal-label" htmlFor={`${id}-smtp`}>Outgoing mail server (SMTP)</label>
                        <input
                          id={`${id}-smtp`}
                          className="modal-input"
                          autoCapitalize="none"
                          spellCheck={false}
                          maxLength={253}
                          placeholder={mailbox ? "smtp.yourcompany.com" : "Same as incoming"}
                          value={smtpServer}
                          onChange={(event) => setSmtpServer(event.target.value)}
                          disabled={saving}
                        />
                      </div>
                      <div className="field-group">
                        <span className="modal-label">Outgoing port</span>
                        <Select
                          ariaLabel="Outgoing port"
                          value={String(smtpPort)}
                          options={PORTS}
                          onChange={(port) => setSmtpPort(port === "587" ? 587 : 465)}
                          disabled={saving}
                        />
                      </div>
                    </div>
                    <div className="field-group">
                      <label className="modal-label" htmlFor={`${id}-user`}>Sign-in name (optional)</label>
                      <input
                        id={`${id}-user`}
                        className="modal-input"
                        autoCapitalize="none"
                        autoComplete="off"
                        spellCheck={false}
                        maxLength={254}
                        placeholder={mailbox?.address ?? "Same as the email address"}
                        value={username}
                        onChange={(event) => setUsername(event.target.value)}
                        disabled={saving}
                      />
                    </div>
                  </>
                )}

                {!mailbox && (
                  <fieldset className={styles.options} disabled={saving}>
                    <legend className="modal-label">Which CVs should come in?</legend>
                    <label>
                      <input
                        type="radio" name={`${id}-from`} checked={readFrom === "today"}
                        onChange={() => setReadFrom("today")}
                      />
                      <span>CVs that arrive from today on</span>
                    </label>
                    <label>
                      <input
                        type="radio" name={`${id}-from`} checked={readFrom === "recent"}
                        onChange={() => setReadFrom("recent")}
                      />
                      <span>Also the ones in unread mail from {days}</span>
                    </label>
                  </fieldset>
                )}

                {!mailbox && (
                  <p className={styles.aside}>
                    An email whose CV was read moves to the folder <strong>{processedFolder}</strong> in this mailbox.
                    Other email stays as it is.
                  </p>
                )}
              </>
            )}
          </div>

          <div className="modal-footer">
            <button type="button" className="modal-cancel-btn" onClick={close} disabled={saving}>Cancel</button>
            <button type="submit" className="db-btn is-primary" disabled={!ready || saving}>
              {saving
                ? <Loader2 size={14} className="icon-spin" aria-hidden="true" />
                : mailbox ? <Check size={14} aria-hidden="true" /> : <Plug size={14} aria-hidden="true" />}
              {saving ? "Signing in…" : mailbox ? "Save" : "Connect mailbox"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

/** Who runs an address's mail, once it looks like a whole address. Null while unknown. */
function useMailService(address: string): MailService | null {
  const [found, setFound] = useState<{ domain: string; service: MailService } | null>(null);
  const domain = ADDRESS.test(address) ? address.split("@")[1] : "";
  const known = found?.domain === domain;

  useEffect(() => {
    if (!domain || known) return;
    const stop = new AbortController();
    const wait = window.setTimeout(() => {
      // The part before the @ decides nothing, so it isn't waited for.
      findMailService(`cv@${domain}`, stop.signal)
        .then((service) => setFound({ domain, service }))
        // Only a hint is lost: connecting looks the servers up again.
        .catch(() => undefined);
    }, 400);
    return () => {
      window.clearTimeout(wait);
      stop.abort();
    };
  }, [domain, known]);

  return domain && known ? found.service : null;
}

/** The providers the form offers, asked for once each time it opens. Null until they come, or when not `wanted`. */
function useMailProviders(wanted: boolean): MailProvider[] | null {
  const [items, setItems] = useState<MailProvider[] | null>(null);

  useEffect(() => {
    if (!wanted) return;
    const stop = new AbortController();
    listMailProviders(stop.signal)
      .then((answer) => setItems(answer.items))
      // Without the list the address still finds the provider, and the servers can still be typed.
      .catch(() => undefined);
    return () => stop.abort();
  }, [wanted]);

  return wanted ? items : null;
}

/** A picked provider as the password field describes it. */
function asService(provider: MailProvider): MailService {
  return {
    name: provider.name,
    supported: provider.supported,
    message: provider.supported ? "" : provider.hint,
    app_password: provider.app_password,
    help_url: provider.help_url,
  };
}

function PasswordHint({ service }: { service: MailService | null }) {
  const kept = "Stored encrypted and never shown again.";
  if (!service?.app_password) {
    return (
      <>
        {service?.name && `The password of this ${service.name} mailbox. `}{kept}
        {service?.help_url && <> If it signs in with a second step, use an <HelpLink url={service.help_url}>app password</HelpLink>.</>}
      </>
    );
  }
  return (
    <>
      Not the password you sign in with. {service.name} makes a separate one for the CRM, once 2-step verification is
      on: <HelpLink url={service.help_url}>create an app password</HelpLink>. {kept}
    </>
  );
}

function HelpLink({ url, children }: { url: string; children: React.ReactNode }) {
  return (
    <a className={styles.mapLink} href={url} target="_blank" rel="noopener noreferrer">
      {children} <ExternalLink size={11} aria-hidden="true" />
    </a>
  );
}

/** Only what differs from the saved mailbox, so an untouched form signs in nowhere. */
function changesTo(
  mailbox: Mailbox,
  draft: Required<MailboxChange>,
): MailboxChange {
  const change: MailboxChange = {};
  if (draft.password) change.password = draft.password;
  if ((draft.username || mailbox.address) !== mailbox.username) change.username = draft.username;
  if (draft.imap_server !== mailbox.imap_server) change.imap_server = draft.imap_server;
  if (draft.smtp_server !== mailbox.smtp_server) change.smtp_server = draft.smtp_server;
  if (draft.smtp_port !== mailbox.smtp_port) change.smtp_port = draft.smtp_port;
  return change;
}
