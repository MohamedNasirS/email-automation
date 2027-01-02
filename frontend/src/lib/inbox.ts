/**
 * The shared WhatsApp inbox: what the API (`app/inbox/api.py`) sends, and the
 * calls the Inbox screen makes.
 *
 * Who may read a chat is decided by the server, per WhatsApp number: an
 * administrator reads every number, everyone else the numbers they own or were
 * given. Nothing here re-checks that; a chat this account cannot read is a 404.
 */

import { API_BASE, getToken, request } from "@/lib/api";

export type InboxNumberStatus = "connected" | "disconnected" | "removed";

/** A staff member's own phone on the WhatsApp Business app, or an API-only line. */
export type InboxNumberKind = "business_app" | "cloud_api";

export interface InboxPerson {
  id: string;
  name: string;
}

export interface InboxNumber {
  id: string;
  label: string;
  /** Digits only, with the country code. */
  phone: string;
  verified_name: string;
  kind: InboxNumberKind;
  status: InboxNumberStatus;
  disconnect_reason: string;
  /**
   * Whether WhatsApp's API can use the number. `false` is a phone whose
   * Business app was never linked to the API: Meta knows it, and sends its
   * chats nowhere. `null` is "not known yet".
   */
  api_linked?: boolean | null;
  owner_user_id: string | null;
  owner_name: string;
  /**
   * From the list route only: the staff member whose own phone number this
   * is, going by the phone on their staff record. "" when it is on nobody's
   * record, or on two people's.
   */
  staff_name?: string;
  /**
   * The import of the chats already on the phone. `refused` is WhatsApp's
   * answer and asking again gets the same one: it hands them over once, in the
   * first 24 hours after a phone is linked. `failed` is a request that did not
   * get through and can be tried again.
   */
  history: {
    status: "none" | "requested" | "syncing" | "done" | "declined" | "refused" | "failed";
    progress?: number | null;
    /** Administrators only: WhatsApp's own words when it would not hand them over. */
    error?: string;
  };
  connected_at: string | null;
  last_event_at: string | null;
  /** From the list route only; live updates carry neither. */
  unread?: number;
  people?: InboxPerson[];
  /** Administrators only. */
  staff_ids?: string[];
  waba_id?: string;
  has_token?: boolean;
}

export type InboxReplyBlock =
  | ""
  | "number_disconnected"
  | "no_phone_number"
  | "window_not_open"
  | "window_closed";

export interface InboxCandidate {
  id: string;
  name: string;
  code: string;
  status: string;
  assigned_staff_name: string;
}

export interface InboxChat {
  id: string;
  number_id: string;
  number_label: string;
  name: string;
  /** "+919876543210", or "" when WhatsApp hides this person's number. */
  phone: string;
  profile_name: string;
  contact_name: string;
  candidate: InboxCandidate | null;
  status: "open" | "closed";
  assigned_to: string | null;
  assigned_name: string;
  unread_count: number;
  last_message_at: string | null;
  last_message: { text: string; type: string; direction: "in" | "out" | ""; status: string } | null;
  /** Whether a typed reply can go out from here now, and when that ends. */
  can_reply: boolean;
  reason: InboxReplyBlock;
  window_expires_at: string | null;
}

export type InboxMessageStatus = "" | "sending" | "sent" | "delivered" | "read" | "played" | "failed";

export interface InboxMessage {
  id: string;
  chat_id: string;
  direction: "in" | "out";
  /**
   * Where it was written: by the contact, on the phone itself (`phone_app`),
   * in this inbox, by the WhatsApp bot working the same number (`bot`), or
   * before the number was connected (`history`).
   */
  origin: "contact" | "phone_app" | "inbox" | "bot" | "history" | "";
  sender_user_id: string | null;
  sender_name: string;
  type: string;
  text: string;
  media: {
    state: "pending" | "stored" | "unavailable" | "too_large";
    mime_type: string;
    filename: string;
    size: number | null;
    voice: boolean;
  } | null;
  location: { latitude?: number; longitude?: number; name?: string; address?: string } | null;
  /** What the bot offered under its words: reply buttons, or the rows of a list. */
  choices?: string[];
  reaction: string;
  status: InboxMessageStatus;
  error: { code?: number; message?: string } | null;
  edited: boolean;
  revoked: boolean;
  reply_to: string | null;
  at: string | null;
}

export interface InboxConfig {
  can_manage: boolean;
  /**
   * Whether a WhatsApp message can reach this server at all: from Meta itself,
   * or as the copy the WhatsApp bot passes on. False means every number stays
   * empty, whatever its own status says.
   */
  webhook_ready: boolean;
  /** Administrators only: true while the WhatsApp bot is passing the inbox's numbers on. */
  relay?: boolean | null;
  /** Administrators only: true when the bot has ever done so, even if it has gone quiet since. */
  relay_known?: boolean | null;
  /** Administrators only: the server settings Connect with WhatsApp still needs, when `signup` is null. */
  signup_missing?: string[] | null;
  webhook_path: string | null;
  /** True when the Meta app is shared with the WhatsApp bot and each number is routed here on its own. */
  shared_app?: boolean | null;
  /** Present when Meta's sign-up window can be opened from here. */
  signup: { app_id: string; config_id: string; graph_version: string } | null;
}

export type InboxView = "all" | "mine" | "unassigned" | "unread" | "closed";

const BASE = "/api/inbox";

function json(method: string, body?: unknown): RequestInit {
  return {
    method,
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  };
}

export function getInboxConfig(): Promise<InboxConfig> {
  return request<InboxConfig>(`${BASE}/config`, { cache: "no-store" });
}

/** How many chats are waiting on this account: unread, open, and theirs or nobody's. */
export function getInboxUnread(): Promise<{ chats: number }> {
  return request<{ chats: number }>(`${BASE}/unread`, { cache: "no-store" });
}

export function listInboxNumbers(): Promise<{ items: InboxNumber[] }> {
  return request<{ items: InboxNumber[] }>(`${BASE}/numbers`, { cache: "no-store" });
}

/** The jobs one number does at a time. Candidates are answered on many. */
export type LineJob = "attendance" | "agents" | "alerts";

/** What each number does for the WhatsApp bot. Administrators only. */
export interface InboxLines {
  /** False while the bot is older than the Configuration page and does not follow it. */
  bot_follows: boolean;
  /** How many numbers the bot works on that are not connected to the CRM. */
  bot_only: number;
  numbers: {
    id: string;
    /** Whether the bot answers candidates on it now. */
    candidates: boolean;
    /** False when that is the bot's own setting, and nobody chose it here. */
    candidates_chosen: boolean;
    /** The bot only tells people here to write to another number. */
    redirects: boolean;
  }[];
  /** For each job: the number chosen here, and the one the bot uses when none is. */
  jobs: Record<LineJob, { chosen: string | null; bot: string | null }>;
}

export function getInboxLines(): Promise<InboxLines> {
  return request<InboxLines>(`${BASE}/lines`, { cache: "no-store" });
}

/** Only what is sent is changed. A job given null goes back to the bot's own setting. */
export function saveInboxLines(choices: {
  candidates?: Record<string, boolean>;
  jobs?: Partial<Record<LineJob, string | null>>;
}): Promise<InboxLines> {
  return request<InboxLines>(`${BASE}/lines`, json("PUT", choices));
}

export interface InboxNumberAccess {
  label?: string;
  owner_user_id?: string | null;
  staff_ids?: string[];
}

export function connectInboxNumber(
  payload: InboxNumberAccess & { phone_number_id: string; waba_id: string; access_token: string },
): Promise<InboxNumber> {
  return request<InboxNumber>(`${BASE}/numbers`, json("POST", payload));
}

/** Hand Meta's one-time code to the server, which is the only place it may be spent. */
export function finishInboxSignup(
  payload: InboxNumberAccess & { code: string; waba_id: string; phone_number_id?: string | null },
): Promise<InboxNumber> {
  return request<InboxNumber>(`${BASE}/numbers/signup`, json("POST", payload));
}

/** Ask WhatsApp again whether its API can use a number it could not use before. */
export function checkInboxNumber(id: string): Promise<InboxNumber> {
  return request<InboxNumber>(`${BASE}/numbers/${encodeURIComponent(id)}/check`, { method: "POST" });
}

export function updateInboxNumber(id: string, payload: InboxNumberAccess): Promise<InboxNumber> {
  return request<InboxNumber>(`${BASE}/numbers/${encodeURIComponent(id)}`, json("PATCH", payload));
}

export function removeInboxNumber(
  id: string,
  purge: boolean,
): Promise<{ status: string; purged: boolean; chats: number; messages: number }> {
  return request(`${BASE}/numbers/${encodeURIComponent(id)}?purge=${purge ? "true" : "false"}`, { method: "DELETE" });
}

export function syncInboxNumber(id: string): Promise<InboxNumber> {
  return request<InboxNumber>(`${BASE}/numbers/${encodeURIComponent(id)}/sync`, { method: "POST" });
}

export function listInboxChats(options: {
  number?: string;
  view?: InboxView;
  q?: string;
  before?: string | null;
  limit?: number;
}): Promise<{ items: InboxChat[]; has_more: boolean }> {
  const params = new URLSearchParams();
  if (options.number) params.set("number", options.number);
  if (options.view) params.set("view", options.view);
  if (options.q?.trim()) params.set("q", options.q.trim());
  if (options.before) params.set("before", options.before);
  if (options.limit) params.set("limit", String(options.limit));
  const query = params.toString();
  return request(`${BASE}/chats${query ? `?${query}` : ""}`, { cache: "no-store" });
}

function chatPath(chatId: string): string {
  return `${BASE}/chats/${encodeURIComponent(chatId)}`;
}

export function getInboxChat(chatId: string): Promise<InboxChat> {
  return request<InboxChat>(chatPath(chatId), { cache: "no-store" });
}

export function updateInboxChat(
  chatId: string,
  changes: { assigned_to?: string | null; status?: "open" | "closed" },
): Promise<InboxChat> {
  return request<InboxChat>(chatPath(chatId), json("PATCH", changes));
}

export function markInboxChatRead(chatId: string): Promise<InboxChat> {
  return request<InboxChat>(`${chatPath(chatId)}/read`, { method: "POST" });
}

export function linkInboxCandidate(chatId: string, candidateId: string | null): Promise<InboxChat> {
  return request<InboxChat>(`${chatPath(chatId)}/candidate`, json("POST", { candidate_id: candidateId }));
}

export function listInboxMessages(
  chatId: string,
  options: { before?: string; after?: string; limit?: number } = {},
): Promise<{ items: InboxMessage[]; has_more: boolean }> {
  const params = new URLSearchParams();
  if (options.before) params.set("before", options.before);
  if (options.after) params.set("after", options.after);
  if (options.limit) params.set("limit", String(options.limit));
  const query = params.toString();
  return request(`${chatPath(chatId)}/messages${query ? `?${query}` : ""}`, { cache: "no-store" });
}

/**
 * Send a typed reply. `seen` is the newest message on this screen: the server
 * refuses (`someone_replied`) when a colleague answered after it, so two people
 * do not send the same candidate the same answer.
 */
export function sendInboxMessage(chatId: string, text: string, seen: string | null): Promise<InboxMessage> {
  return request<InboxMessage>(`${chatPath(chatId)}/messages`, json("POST", { text, seen }));
}

export function retryInboxMessage(messageId: string): Promise<InboxMessage> {
  return request<InboxMessage>(`${BASE}/messages/${encodeURIComponent(messageId)}/retry`, { method: "POST" });
}

/**
 * Where a message's photo, document or voice note is served from.
 *
 * The session rides in the URL, as it does for résumés and call recordings,
 * so an `<img>` or `<audio>` can load it without a preflighted request.
 */
export function inboxMediaUrl(messageId: string): string {
  const token = getToken();
  const query = token ? `?token=${encodeURIComponent(token)}` : "";
  return `${API_BASE}${BASE}/messages/${encodeURIComponent(messageId)}/media${query}`;
}

// --------------------------------------------------------------------------- //
//  Words
// --------------------------------------------------------------------------- //

/** "+91 98765 43210" for the numbers this agency mostly sees; otherwise as stored. */
export function formatWhatsAppNumber(value: string | null | undefined): string {
  const digits = String(value ?? "").replace(/\D/g, "");
  if (!digits) return "";
  if (digits.length === 12 && digits.startsWith("91")) {
    return `+91 ${digits.slice(2, 7)} ${digits.slice(7)}`;
  }
  return `+${digits}`;
}

/**
 * The name that is a number's own, or "" when it has none.
 *
 * A number saved without a name took the business's verified name from
 * WhatsApp, and every number of that business carries the same one. That name,
 * and any name another number in `among` (the numbers the reader sees) carries
 * as well, tells no number apart, so neither counts as its own.
 */
export function givenNumberName(
  number: Pick<InboxNumber, "id" | "label" | "verified_name">,
  among: readonly Pick<InboxNumber, "id" | "label">[] = [],
): string {
  const label = (number.label ?? "").trim();
  const same = (other: string | null | undefined) => (other ?? "").trim().toLowerCase() === label.toLowerCase();
  if (!label || same(number.verified_name)) return "";
  return among.some((other) => other.id !== number.id && same(other.label)) ? "" : label;
}

/** The staff member whose phone this number is, or "" when the CRM cannot tell. */
export function numberPerson(number: Pick<InboxNumber, "owner_name" | "staff_name">): string {
  return (number.owner_name ?? "").trim() || (number.staff_name ?? "").trim();
}

/**
 * What a number is called on screen: its own name, else the staff member whose
 * phone it is, else the number itself.
 *
 * Whose phone it is: the person an administrator named as its owner, and
 * failing that the person whose staff record carries this number. The
 * business's name ("Adira Enterprises", which every one of its phones shows on
 * WhatsApp) is never used: it names nobody. Neither is a name another number
 * carries too, unless nothing else is known.
 */
export function numberName(
  number: Pick<InboxNumber, "id" | "label" | "verified_name" | "owner_name" | "staff_name" | "phone">,
  among: readonly Pick<InboxNumber, "id" | "label" | "verified_name">[] = [],
): string {
  const label = (number.label ?? "").trim();
  const business = [number, ...among].some(
    (other) => label !== "" && (other.verified_name ?? "").trim().toLowerCase() === label.toLowerCase(),
  );
  return (
    givenNumberName(number, among) ||
    numberPerson(number) ||
    (business ? "" : label) ||
    formatWhatsAppNumber(number.phone)
  );
}

/** Whether a number has neither a name of its own nor a person, so it can only be shown as its number. */
export function numberIsUnnamed(
  number: Pick<InboxNumber, "id" | "label" | "verified_name" | "owner_name" | "staff_name">,
  among: readonly Pick<InboxNumber, "id" | "label" | "verified_name">[] = [],
): boolean {
  return !givenNumberName(number, among) && !numberPerson(number);
}

/** Why the reply box is closed, in the words a recruiter needs. */
export function replyBlockText(chat: Pick<InboxChat, "reason">): string {
  switch (chat.reason) {
    case "number_disconnected":
      return "This number is disconnected from the CRM, so replies can't be sent from here. Reply from the phone until an administrator reconnects it.";
    case "no_phone_number":
      return "WhatsApp is hiding this person's phone number, so a reply can't be sent from here yet. Reply from the phone.";
    case "window_not_open":
      return "WhatsApp lets the CRM reply only after this person messages this number. Until they do, reply from the phone.";
    case "window_closed":
      return "More than 24 hours have passed since their last message, and WhatsApp blocks typed replies from here after that. Reply from the phone, or wait for them to write again.";
    default:
      return "";
  }
}

const DISCONNECT_REASONS: Record<string, string> = {
  PRIMARY_INACTIVITY: "the WhatsApp Business app was not opened on the phone for too long",
  PARTNER_REMOVED: "the connection was removed in the WhatsApp Business app",
  ACCOUNT_OFFBOARDED: "the number was moved off the WhatsApp Business app connection",
  ACCESS_LOST: "the CRM's access to it expired or was withdrawn",
  "Removed in the CRM": "it was removed here",
};

/** A number that is saved here but whose chats cannot arrive, because Meta has not linked it. */
export function isNotLinked(number: InboxNumber): boolean {
  return number.status === "connected" && number.api_linked === false;
}

/**
 * A number WhatsApp has linked, from which nothing has reached the CRM so far.
 * Normal for a moment after connecting; after that it means its messages are
 * going somewhere else.
 */
export function isQuiet(number: InboxNumber): boolean {
  return number.status === "connected" && number.api_linked !== false && !number.last_event_at;
}

export function disconnectReasonText(reason: string): string {
  if (!reason) return "";
  return DISCONNECT_REASONS[reason] ?? reason.replaceAll("_", " ").toLowerCase();
}
