/**
 * The mailboxes CVs are sent to: what the API (`app/mailboxes_api.py`) sends, and
 * the calls the Configuration page makes.
 *
 * A password goes to the server and is never given back.
 */

import { request } from "@/lib/api";

export interface Mailbox {
  id: string;
  address: string;
  /** "google", "zoho"; "" for a mail server of our own. */
  service: string;
  /** "Gmail / Google Workspace", "Zoho Mail"; "" for a mail server of our own. */
  service_name: string;
  /** The sign-in name: the address, for nearly everyone. */
  username: string;
  imap_server: string;
  smtp_server: string;
  smtp_port: SmtpPort;
  /** "server": still on the password in the server's settings. "crm": saved on this page. */
  set_on: "crm" | "server";
  /** Whether the server's settings name it too, so it can be started again after it was removed here. */
  on_server: boolean;
  /** Removed here: not read, though the server's settings still name it. */
  stopped: boolean;
  /** When the CRM last signed in and read it. */
  checked_at: string | null;
  /** Why it can't be read, until it can be again. */
  problem: { code: string; message: string } | null;
  cv_count: number;
  last_cv_at: string | null;
}

export type SmtpPort = 465 | 587;

export interface Mailboxes {
  items: Mailbox[];
  /** False when this server reads no mail at all, whatever is connected. */
  automatic: boolean;
  /** Whether new applicants get an automatic reply, which leaves from the mailbox they wrote to. */
  auto_reply: boolean;
  /** Where an email goes once its CV was read. */
  processed_folder: string;
  /** How far back unread mail is read; 0 is all of it. */
  lookback_days: number;
}

/** Who runs an address's mail, so the form can ask for the right password. */
export interface MailService {
  name: string;
  supported: boolean;
  /** Why it can't be connected, when it isn't supported. */
  message: string;
  app_password: boolean;
  help_url: string;
}

/** A provider the form offers to pick, and the settings it fills in. */
export interface MailProvider {
  /** Sent back as `service` when connecting. */
  id: string;
  /** "Gmail / Google Workspace", "Zoho Mail (India)". */
  name: string;
  imap_server: string;
  smtp_server: string;
  smtp_port: SmtpPort;
  app_password: boolean;
  help_url: string;
  /** False: no password opens it, and `hint` says so. */
  supported: boolean;
  /** One line: which password it takes, or why it can't be connected. */
  hint: string;
}

interface MailServers {
  username: string;
  imap_server: string;
  smtp_server: string;
  smtp_port: SmtpPort;
}

export interface NewMailbox extends MailServers {
  address: string;
  password: string;
  /** A `MailProvider` id; "" finds the provider from the address. Servers sent win over both. */
  service: string;
  read_from: "today" | "recent";
}

/** Only what is sent is changed. */
export type MailboxChange = Partial<MailServers & { password: string }>;

const PATH = "/api/mailboxes";

function send<T>(method: string, path: string, body: unknown, signal?: AbortSignal): Promise<T> {
  return request<T>(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
}

export const listMailboxes = () => request<Mailboxes>(PATH, { cache: "no-store" });

export const listMailProviders = (signal?: AbortSignal) =>
  request<{ items: MailProvider[] }>(`${PATH}/providers`, { cache: "no-store", signal });

export const findMailService = (address: string, signal?: AbortSignal) =>
  send<MailService>("POST", `${PATH}/lookup`, { address }, signal);

export const connectMailbox = (mailbox: NewMailbox) => send<Mailbox>("POST", PATH, mailbox);

export const changeMailbox = (id: string, change: MailboxChange) =>
  send<Mailbox>("PATCH", `${PATH}/${encodeURIComponent(id)}`, change);

export const checkMailbox = (id: string) =>
  request<Mailbox>(`${PATH}/${encodeURIComponent(id)}/check`, { method: "POST" });

/** Read a mailbox from the server's settings again, after it was removed here. */
export const startMailbox = (id: string) =>
  request<Mailbox>(`${PATH}/${encodeURIComponent(id)}/start`, { method: "POST" });

export const removeMailbox = (id: string) =>
  request<{ address: string }>(`${PATH}/${encodeURIComponent(id)}`, { method: "DELETE" });
