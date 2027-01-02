import { BellRing, CalendarCheck2, Handshake, type LucideIcon } from "lucide-react";

import { formatWhatsAppNumber, isNotLinked, numberName, type InboxNumber, type LineJob } from "@/lib/inbox";

/** The jobs one number does at a time, in the order the page lists them. */
export const LINE_JOBS: { job: LineJob; title: string; what: string; icon: LucideIcon }[] = [
  {
    job: "attendance",
    title: "Attendance",
    what: "Staff message this number to check in and check out.",
    icon: CalendarCheck2,
  },
  {
    job: "agents",
    title: "Job orders to agents",
    what: "New job orders go out to your agents from this number.",
    icon: Handshake,
  },
  {
    job: "alerts",
    title: "Staff alerts",
    what: "Staff and administrators get the CRM's WhatsApp alerts from this number.",
    icon: BellRing,
  },
];

/** "Main line (+91 98765 43210)", or only the number when it has no name. */
export function numberWithName(number: InboxNumber, among: InboxNumber[]): string {
  const phone = formatWhatsAppNumber(number.phone);
  const name = numberName(number, among);
  return !phone || name === phone ? name : `${name} (${phone})`;
}

/** Why a number cannot do its job now, or "" when it can. */
export function numberTrouble(number: InboxNumber): string {
  if (number.status !== "connected") return "disconnected";
  return isNotLinked(number) ? "not linked to WhatsApp yet" : "";
}
