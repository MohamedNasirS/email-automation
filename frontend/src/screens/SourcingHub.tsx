"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  Plus,
  Users,
  Briefcase,
  Search,
  Building2,
  MoreVertical,
  User,
  Phone,
  Mail,
  X,
  Trash2,
  Pencil,
  Copy,
  Check,
  Zap,
  Target,
  Inbox,
  AlertTriangle,
  Globe2,
  UserCog,
  type LucideIcon,
} from "lucide-react";

import CallLink from "@/components/CallLink";
import Select from "@/components/ui/Select";
import MultiSelect from "@/components/ui/MultiSelect";
import Combobox from "@/components/ui/Combobox";
import { useModalFocus } from "@/components/ui/useModalFocus";
import HandlingStaffField from "@/components/staff/HandlingStaffField";
import AssignAgentsModal from "@/components/staff/AssignAgentsModal";
import type { LogEntry } from "@/components/dashboard/ActivityLog";
import { formatDateFull, formatInt, initialsOf } from "@/lib/format";
import { deriveStatus } from "@/screens/JobOrders";
import type {
  DestinationGroup,
  JobOrderRecord,
  SourcingClientRecord,
  SourcingContact,
  SourcingType,
  StaffContact,
} from "@/types";
import {
  listSourcingClientsAPI,
  createSourcingClientAPI,
  deleteSourcingClientAPI,
  listJobOrdersAPI,
  listCountriesAPI,
} from "@/lib/api";
import { CACHE_KEYS, readCache, writeCache } from "@/lib/localCache";
import { useRouteState } from "@/lib/route";

/**
 * What kind of party this is.
 *
 * Three: an *agent* introduces candidates, an *association* represents a
 * membership, and a *client* is a named account that hires under a contract.
 * They are sourced differently and chased differently, so the record says which.
 *
 * "Business" was a fourth, and it is gone. It meant "hires directly", which is
 * what a client is — the two were never chased differently, and a person adding
 * a company had to guess which of the two words the agency meant that day.
 *
 * The stored values are unchanged, so every row already in the database reads
 * back as exactly what it was. Rows written as `business` are normalised to
 * `client` on the way in — see `normaliseType` — so nothing disappears from the
 * screen because a category was retired underneath it.
 */
export type { SourcingType };

/**
 * What the API hands back, mapped onto what this screen offers.
 *
 * Only ever widens to `client`: the retired `business` meant a company that
 * hires directly, and an unrecognised value from a newer API is more usefully
 * shown as a client than dropped. A record is never hidden for having a type
 * this build does not know about.
 */
export function normaliseType(raw: string | undefined): SourcingType {
  return raw === "agent" || raw === "association" ? raw : "client";
}

// `SourcingClientRecord` in `@/types`, which is what `lib/api` sends and
// receives. Aliased here because this screen has always called it a
// SourcingRecord and several call sites read better that way.
export type SourcingRecord = SourcingClientRecord;

type TypeFilter = "all" | SourcingType;
type SortKey = "recent" | "name" | "demand";

/** Demand a client is carrying, rolled up from its job orders. */
interface Engagement {
  orders: number;
  live: number;
  seats: number;
  filled: number;
}

/**
 * What state a client is in, which is the one thing a card is colour-coded by.
 * `live` = hiring right now, `filled` = every seat covered, `idle` = no demand.
 */
type ClientTone = "live" | "filled" | "idle";

const INITIAL_RECORDS: SourcingRecord[] = [];

const TYPE_TABS: { key: TypeFilter; label: string; icon: LucideIcon }[] = [
  { key: "all", label: "Everyone", icon: Building2 },
  { key: "agent", label: "Agents", icon: User },
  { key: "association", label: "Associates", icon: Users },
  { key: "client", label: "Clients", icon: Target },
];

/** Singular labels, for the places that describe one record rather than a filter. */
const TYPE_LABEL: Record<SourcingType, string> = {
  agent: "agent",
  association: "associate",
  client: "client",
};

/** The prefix on a generated id, so a reference read over the phone says what it is. */
const TYPE_PREFIX: Record<SourcingType, string> = {
  agent: "AGT",
  association: "ASS",
  client: "CLI",
};

/**
 * How each kind is badged on a card.
 *
 * A table rather than the two-way conditional this used to be: with three kinds
 * a ternary silently labelled agents as associates, and would do the same to
 * whatever is added next.
 */
const TYPE_CHIP: Record<SourcingType, { label: string; icon: React.ReactNode }> = {
  agent: { label: "Agent", icon: <User size={11} /> },
  association: { label: "Associate", icon: <Users size={11} /> },
  client: { label: "Client", icon: <Briefcase size={11} /> },
};

const SORT_LABELS: Record<SortKey, string> = {
  recent: "Recently added",
  name: "Name (A–Z)",
  demand: "Most demand",
};

const TYPE_OPTIONS = [
  { value: "agent", label: "Agent", hint: "Introduces candidates" },
  { value: "association", label: "Associate", hint: "Represents a membership" },
  { value: "client", label: "Client", hint: "A company hiring under contract" },
];

const SECTOR_OPTIONS: Record<SourcingType, string[]> = {
  client: [
    "IT Services", "Software & Tech", "Healthcare", "Finance & Banking",
    "Manufacturing", "Consulting", "Logistics & Transport", "Oil & Gas",
  ],
  agent: ["General Recruitment", "Skilled Trades", "Technical Recruitment", "Overseas Recruitment"],
  association: ["Professional Guild", "Technology Hub", "Trade Association", "Educational Network", "Non-Profit"],
};

/** Records created before dates were normalised still carry M/D/YYYY. */
function parseRecordDate(value: string | undefined): Date | null {
  if (!value) return null;
  const iso = value.match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (iso) return new Date(Number(iso[1]), Number(iso[2]) - 1, Number(iso[3]));
  const slash = value.match(/^(\d{1,2})\/(\d{1,2})\/(\d{4})$/);
  if (slash) return new Date(Number(slash[3]), Number(slash[1]) - 1, Number(slash[2]));
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? null : parsed;
}

function displayDate(value: string | undefined): string {
  const parsed = parseRecordDate(value);
  return parsed ? formatDateFull(parsed) : "—";
}

function todayISO(): string {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

/** A blank phone/email is stored as the literal "N/A" by the create form. */
function hasValue(value: string | undefined): boolean {
  const v = (value || "").trim();
  return v !== "" && v.toUpperCase() !== "N/A";
}

const EMPTY_CONTACT: SourcingContact = { name: "", phone: "", email: "" };

/** Read both new multi-contact records and rows created by older builds. */
function contactsOf(record: SourcingRecord): SourcingContact[] {
  if (record.contacts?.length) {
    return record.contacts.map((contact) => ({
      name: contact.name || "",
      phone: contact.phone || "N/A",
      email: contact.email || "N/A",
    }));
  }
  return [{
    name: record.contact || "",
    phone: record.phone || "N/A",
    email: record.email || "N/A",
  }];
}

/** An agent's job destination countries, tolerating a record that stored one as text. */
function destinationCountriesOf(record: SourcingRecord): string[] {
  const raw = record.destinationCountries as unknown;
  const list = Array.isArray(raw) ? raw : typeof raw === "string" ? [raw] : [];
  return list.map((item) => String(item ?? "").trim()).filter(Boolean);
}

/**
 * The agent form's destination choices until `GET /sourcing-clients` sends the
 * real list (`app/destination_groups.py`, which also holds the countries each
 * group covers). Names only: without the member lists an older single country
 * simply stays as it is.
 */
const FALLBACK_DESTINATION_GROUPS: DestinationGroup[] = [
  { name: "Singapore", countries: [] },
  { name: "Malaysia", countries: [] },
  { name: "Mauritius", countries: [] },
  { name: "GCC countries", countries: [] },
  { name: "Europe", countries: [] },
];

const countryKey = (value: string) => value.trim().replace(/\s+/g, " ").toLowerCase();

/**
 * An agent's saved destinations, as the form's groups.
 *
 * Agents saved before the groups existed list single countries ("Saudi
 * Arabia", "Germany"). Each one that belongs to a group is shown as that group,
 * so saving the form moves the agent onto it; `folded` names them so the form
 * can say so. Anything outside every group ("Any country", a country no group
 * covers) is kept as it is, after the groups.
 */
function groupDestinations(
  values: string[],
  groups: DestinationGroup[],
): { values: string[]; folded: string[] } {
  const groupOf = new Map<string, string>();
  for (const group of groups) {
    groupOf.set(countryKey(group.name), group.name);
    for (const country of group.countries) groupOf.set(countryKey(country), group.name);
  }
  const chosen = new Set<string>();
  const kept: string[] = [];
  const folded: string[] = [];
  for (const value of values) {
    const group = groupOf.get(countryKey(value));
    if (group) {
      chosen.add(group);
      if (countryKey(group) !== countryKey(value)) folded.push(value);
    } else if (!kept.some((item) => countryKey(item) === countryKey(value))) {
      kept.push(value);
    }
  }
  return {
    values: [...groups.map((group) => group.name).filter((name) => chosen.has(name)), ...kept],
    folded,
  };
}

function toneOf(engagement: Engagement | undefined): ClientTone {
  if (!engagement || engagement.orders === 0) return "idle";
  if (engagement.live > 0) return "live";
  return "filled";
}

interface SourcingHubProps {
  /** Reports what happened, by name, to the dashboard's activity log. */
  onActivity?: (message: string, type?: LogEntry["type"]) => void;
}

export default function SourcingHub({ onActivity }: SourcingHubProps) {
  const activity = useCallback(
    (message: string, type: LogEntry["type"] = "info") => onActivity?.(message, type),
    [onActivity],
  );

  const [typeFilter, setTypeFilter] = useRouteState<TypeFilter>("sourcing.typeFilter", "all");
  const [searchQuery, setSearchQuery] = useRouteState("sourcing.searchQuery", "");
  const [sortKey, setSortKey] = useRouteState<SortKey>("sourcing.sortKey", "recent");
  const [liveOnly, setLiveOnly] = useRouteState("sourcing.liveOnly", false);
  const [countryFilter, setCountryFilter] = useRouteState("sourcing.countryFilter", "all");

  const [records, setRecords] = useState<SourcingRecord[]>(INITIAL_RECORDS);
  const [loading, setLoading] = useState(true);
  const [jobOrders, setJobOrders] = useState<JobOrderRecord[]>([]);

  const [isModalOpen, setIsModalOpen] = useState(false);
  const [isAssignOpen, setIsAssignOpen] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [activeMenuId, setActiveMenuId] = useState<string | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [formError, setFormError] = useState("");

  // Form state, shared by the create and edit flows
  const [newType, setNewType] = useState<SourcingType>("client");
  const [newName, setNewName] = useState("");
  const [newIndustryOrCategory, setNewIndustryOrCategory] = useState("");
  const [newRegNo, setNewRegNo] = useState("");
  const [newCountry, setNewCountry] = useState("");
  /** Agents only: which job orders they are sent, by destination group. */
  const [newDestinationCountries, setNewDestinationCountries] = useState<string[]>([]);
  /** Single countries on the record being edited that the form folded into a group. */
  const [foldedDestinations, setFoldedDestinations] = useState<string[]>([]);
  const [destinationGroups, setDestinationGroups] = useState<DestinationGroup[]>(FALLBACK_DESTINATION_GROUPS);
  /** Agents only: the staff member who handles them. Required on a new agent. */
  const [newHandlingStaff, setNewHandlingStaff] = useState<StaffContact | undefined>(undefined);
  const [newContacts, setNewContacts] = useState<SourcingContact[]>([{ ...EMPTY_CONTACT }]);
  const [newAddress, setNewAddress] = useState("");
  const [countryOptions, setCountryOptions] = useState<string[]>([]);

  // Job orders carry a `client` name, which is what ties a sourcing record to
  // real demand. Without this the hub is just an address book.
  useEffect(() => {
    listJobOrdersAPI()
      .then((res) => setJobOrders(res.items ?? []))
      .catch(() => setJobOrders([]));
  }, []);

  // Use the shared country register for suggestions. The field stays editable
  // if this lookup fails or the required country has not been registered yet.
  useEffect(() => {
    listCountriesAPI()
      .then((res) => setCountryOptions(
        (res.items ?? []).filter((item) => item.active).map((item) => item.name),
      ))
      .catch(() => setCountryOptions([]));
  }, []);

  // The DB is the source of truth. Whatever it returns replaces the table
  // outright — an empty list means the user deleted everything, not that the
  // lookup missed. The cache is only consulted when the request fails, and is
  // never pushed back to the API.
  useEffect(() => {
    let active = true;

    listSourcingClientsAPI()
      .then((res) => {
        if (!active) return;
        // Types are normalised on the way in, not trusted as they arrive: the
        // database still holds rows written as `business`, and a row whose type
        // this build does not recognise would fall out of every tab and render
        // an undefined badge. `normaliseType` shows it as a client instead.
        const items = ((res.items ?? []) as SourcingRecord[]).map((item) => ({
          ...item,
          type: normaliseType(item.type),
        }));
        if (res.destination_groups?.length) setDestinationGroups(res.destination_groups);
        setRecords(items);
        writeCache(CACHE_KEYS.sourcingClients, items);
      })
      .catch(() => {
        // API unreachable — fall back to the last response we saw, which may
        // predate the retired type just as the API's rows do.
        const cached = readCache<SourcingRecord>(CACHE_KEYS.sourcingClients);
        if (active && cached) {
          setRecords(cached.map((item) => ({ ...item, type: normaliseType(item.type) })));
        }
      })
      .finally(() => {
        if (active) setLoading(false);
      });

    return () => {
      active = false;
    };
  }, []);

  // The row menu only ever toggled from its own button, so clicking anywhere
  // else left it hanging open. Any pointer-down outside a menu closes it.
  useEffect(() => {
    if (!activeMenuId) return;

    const closeOnOutside = (event: MouseEvent) => {
      const target = event.target as HTMLElement | null;
      if (!target?.closest?.(".sh-actions")) {
        setActiveMenuId(null);
        setConfirmDeleteId(null);
      }
    };
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setActiveMenuId(null);
        setConfirmDeleteId(null);
      }
    };

    document.addEventListener("mousedown", closeOnOutside);
    document.addEventListener("keydown", closeOnEscape);
    return () => {
      document.removeEventListener("mousedown", closeOnOutside);
      document.removeEventListener("keydown", closeOnEscape);
    };
  }, [activeMenuId]);

  const resetForm = useCallback(() => {
    setNewName("");
    setNewIndustryOrCategory("");
    setNewRegNo("");
    setNewCountry("");
    setNewDestinationCountries([]);
    setFoldedDestinations([]);
    setNewHandlingStaff(undefined);
    setNewContacts([{ ...EMPTY_CONTACT }]);
    setNewAddress("");
    setFormError("");
  }, []);

  const openCreateModal = useCallback(() => {
    setEditingId(null);
    resetForm();
    // Adding from a filtered view pre-selects that kind, which is almost always
    // what the person clicking "Add" while looking at Agents meant.
    setNewType(typeFilter === "all" ? "client" : typeFilter);
    setIsModalOpen(true);
  }, [resetForm, typeFilter]);

  const openEditModal = useCallback((item: SourcingRecord) => {
    setEditingId(item.id);
    setNewType(item.type);
    setNewName(item.name);
    setNewIndustryOrCategory(item.industryOrCategory || "");
    setNewRegNo(item.regNo || "");
    setNewCountry(item.country || "");
    const destinations = groupDestinations(destinationCountriesOf(item), destinationGroups);
    setNewDestinationCountries(destinations.values);
    setFoldedDestinations(destinations.folded);
    setNewHandlingStaff(item.handlingStaff);
    setNewContacts(contactsOf(item).map((contact) => ({
      name: contact.name,
      phone: hasValue(contact.phone) ? contact.phone : "",
      email: hasValue(contact.email) ? contact.email : "",
    })));
    setNewAddress(item.address || "");
    setFormError("");
    setIsModalOpen(true);
    setActiveMenuId(null);
  }, [destinationGroups]);

  useEffect(() => {
    const handleOpenModal = () => openCreateModal();
    window.addEventListener("open-new-client-modal", handleOpenModal);
    return () => window.removeEventListener("open-new-client-modal", handleOpenModal);
  }, [openCreateModal]);

  /**
   * Demand per client, keyed on the client name the job order stores. Matching
   * is case- and space-insensitive because both sides are free text.
   */
  const engagementByClient = useMemo(() => {
    const key = (value: string) => value.trim().toLowerCase().replace(/\s+/g, " ");
    const map = new Map<string, Engagement>();

    for (const order of jobOrders) {
      const id = key(order.client || "");
      if (!id) continue;

      const entry = map.get(id) ?? { orders: 0, live: 0, seats: 0, filled: 0 };
      const status = deriveStatus(order);
      entry.orders += 1;
      if (status === "OPEN" || status === "IN PROGRESS") entry.live += 1;
      entry.seats += order.headcount || 1;
      entry.filled += (order.shortlistedCandidateIds || []).length || order.fulfilledCount || 0;
      map.set(id, entry);
    }

    return { map, key };
  }, [jobOrders]);

  const engagementOf = useCallback(
    (name: string): Engagement | undefined => engagementByClient.map.get(engagementByClient.key(name)),
    [engagementByClient],
  );

  const countFor = (key: TypeFilter) =>
    key === "all" ? records.length : records.filter((r) => r.type === key).length;

  const visibleRecords = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();

    const filtered = records.filter((rec) => {
      if (typeFilter !== "all" && rec.type !== typeFilter) return false;
      if (liveOnly && (engagementOf(rec.name)?.live ?? 0) === 0) return false;
      if (countryFilter !== "all" && (rec.country || "") !== countryFilter) return false;
      if (!q) return true;
      return (
        rec.name.toLowerCase().includes(q) ||
        contactsOf(rec).some((contact) =>
          [contact.name, contact.phone, contact.email].some((value) =>
            value.toLowerCase().includes(q),
          ),
        ) ||
        rec.id.toLowerCase().includes(q) ||
        (rec.regNo || "").toLowerCase().includes(q) ||
        (rec.country || "").toLowerCase().includes(q) ||
        destinationCountriesOf(rec).some((country) => country.toLowerCase().includes(q)) ||
        (rec.handlingStaff?.name || "").toLowerCase().includes(q) ||
        (rec.address || "").toLowerCase().includes(q) ||
        (rec.industryOrCategory || "").toLowerCase().includes(q)
      );
    });

    const sorted = [...filtered];
    if (sortKey === "name") {
      sorted.sort((a, b) => a.name.localeCompare(b.name));
    } else if (sortKey === "demand") {
      sorted.sort((a, b) => {
        const ea = engagementOf(a.name);
        const eb = engagementOf(b.name);
        return (
          (eb?.live ?? 0) - (ea?.live ?? 0) ||
          (eb?.seats ?? 0) - (ea?.seats ?? 0) ||
          a.name.localeCompare(b.name)
        );
      });
    } else {
      sorted.sort((a, b) => {
        const da = parseRecordDate(a.date)?.getTime() ?? 0;
        const db = parseRecordDate(b.date)?.getTime() ?? 0;
        return db - da || a.name.localeCompare(b.name);
      });
    }
    return sorted;
  }, [records, typeFilter, liveOnly, countryFilter, searchQuery, sortKey, engagementOf]);

  const recordCountries = useMemo(
    () => Array.from(new Set(records.map((record) => record.country).filter(Boolean) as string[]))
      .sort((a, b) => a.localeCompare(b)),
    [records],
  );

  const isFiltered = Boolean(searchQuery.trim()) || liveOnly || typeFilter !== "all" || countryFilter !== "all";

  const sourcingSummary = useMemo(() => {
    let hiring = 0;
    let liveOrders = 0;
    let openSeats = 0;

    records.forEach((record) => {
      const engagement = engagementOf(record.name);
      const live = engagement?.live ?? 0;
      if (live > 0) hiring += 1;
      liveOrders += live;
      openSeats += Math.max(0, (engagement?.seats ?? 0) - (engagement?.filled ?? 0));
    });

    return { hiring, liveOrders, openSeats };
  }, [records, engagementOf]);

  const clearFilters = () => {
    setSearchQuery("");
    setLiveOnly(false);
    setTypeFilter("all");
    setCountryFilter("all");
  };

  const persist = (updated: SourcingRecord[]) => {
    setRecords(updated);
    writeCache(CACHE_KEYS.sourcingClients, updated);
  };

  const handleSubmitClient = (e: React.FormEvent) => {
    e.preventDefault();
    if (!newName.trim()) {
      setFormError("A client name is required.");
      return;
    }
    if (!newContacts[0]?.name.trim()) {
      setFormError("A contact person is required — it is who the job order gets chased through.");
      return;
    }
    if (newContacts.some((contact) => !contact.name.trim())) {
      setFormError("Enter a name for each contact, or remove the empty contact.");
      return;
    }
    if (newType === "agent" && !editingId && !newHandlingStaff) {
      setFormError("Choose the staff member who handles this agent — their number goes on the job orders the agent is sent.");
      return;
    }

    const contacts = newContacts.map((contact) => ({
      name: contact.name.trim(),
      phone: contact.phone.trim() || "N/A",
      email: contact.email.trim() || "N/A",
    }));
    const primaryContact = contacts[0];

    // Two clients with the same name cannot be told apart by the job orders,
    // which match on name alone. Catch it here rather than silently merging
    // both clients' demand into one card.
    const nameKey = engagementByClient.key(newName);
    const clash = records.some(
      (r) => r.id !== editingId && engagementByClient.key(r.name) === nameKey,
    );
    if (clash) {
      setFormError("Another client already uses this name. Job orders match clients by name, so names must be unique.");
      return;
    }

    if (editingId) {
      const existing = records.find((r) => r.id === editingId);
      if (!existing) return;

      const updatedRecord: SourcingRecord = {
        ...existing,
        name: newName.trim(),
        type: newType,
        contact: primaryContact.name,
        phone: primaryContact.phone,
        email: primaryContact.email,
        contacts,
        industryOrCategory: newIndustryOrCategory.trim(),
        regNo: newRegNo.trim(),
        country: newCountry.trim(),
        // Only agents are sent job orders; any other type drops the list.
        destinationCountries: newType === "agent" ? newDestinationCountries : undefined,
        handlingStaff: newType === "agent" ? newHandlingStaff : undefined,
        address: newAddress.trim(),
      };

      activity(
        existing.name === updatedRecord.name
          ? `Updated client: ${updatedRecord.name}.`
          : `Updated client: ${existing.name} — renamed to ${updatedRecord.name}.`,
        "success",
      );
      // POST /sourcing-clients upserts on `id`, so the same call saves an edit.
      createSourcingClientAPI(updatedRecord).catch(() => {});
      persist(records.map((r) => (r.id === editingId ? updatedRecord : r)));
    } else {
      const prefix = TYPE_PREFIX[newType] ?? "SRC";
      const uniqueNum = Math.floor(100 + Math.random() * 900);
      const id = `${prefix}-${uniqueNum}-${Date.now().toString().slice(-4)}`;

      const newRecord: SourcingRecord = {
        id,
        name: newName.trim(),
        type: newType,
        contact: primaryContact.name,
        phone: primaryContact.phone,
        email: primaryContact.email,
        contacts,
        date: todayISO(),
        status: "ACTIVE",
        industryOrCategory: newIndustryOrCategory.trim(),
        regNo: newRegNo.trim(),
        country: newCountry.trim(),
        destinationCountries: newType === "agent" ? newDestinationCountries : undefined,
        handlingStaff: newType === "agent" ? newHandlingStaff : undefined,
        address: newAddress.trim(),
      };

      activity(`Added ${TYPE_LABEL[newType]}: ${newRecord.name}.`, "success");
      createSourcingClientAPI(newRecord).catch(() => {});
      persist([newRecord, ...records]);
    }

    setIsModalOpen(false);
    setEditingId(null);
    resetForm();
  };

  const agents = useMemo(() => records.filter((r) => r.type === "agent"), [records]);
  const unassignedAgents = agents.filter((agent) => !agent.handlingStaff?.id).length;

  /** The bulk window saved these agents: merge them in by id. */
  const handleAgentsAssigned = (updated: SourcingRecord[]) => {
    const byId = new Map(updated.map((record) => [record.id, record]));
    persist(records.map((r) => {
      const saved = byId.get(r.id);
      return saved ? { ...r, handlingStaff: saved.handlingStaff } : r;
    }));
    activity(
      `Assigned ${updated.length} agent${updated.length === 1 ? "" : "s"} to staff.`,
      "success",
    );
    setIsAssignOpen(false);
  };

  const handleDeleteRecord = (id: string) => {
    // Resolved before the record leaves the list.
    const target = records.find((r) => r.id === id);
    activity(`Deleted client: ${target?.name ?? id}.`, "warn");

    deleteSourcingClientAPI(id).catch(() => {});
    persist(records.filter((r) => r.id !== id));
    setActiveMenuId(null);
    setConfirmDeleteId(null);
  };

  const handleCopyEmail = async (item: SourcingRecord) => {
    if (!hasValue(item.email)) return;
    try {
      await navigator.clipboard.writeText(item.email);
      setCopiedId(item.id);
      setTimeout(() => setCopiedId((prev) => (prev === item.id ? null : prev)), 1600);
    } catch {
      /* clipboard unavailable (insecure origin) — nothing useful to say */
    }
  };

  const closeModal = () => {
    setIsModalOpen(false);
    setEditingId(null);
  };
  const dialogRef = useModalFocus<HTMLDivElement>(isModalOpen, closeModal);

  const updateContact = (index: number, field: keyof SourcingContact, value: string) => {
    setNewContacts((contacts) => contacts.map((contact, contactIndex) =>
      contactIndex === index ? { ...contact, [field]: value } : contact,
    ));
  };

  const addContact = () => {
    setNewContacts((contacts) => [...contacts, { ...EMPTY_CONTACT }]);
  };

  const removeContact = (index: number) => {
    setNewContacts((contacts) => contacts.filter((_, contactIndex) => contactIndex !== index));
  };

  /**
   * Whether the party being added is a company.
   *
   * This was `isBusiness` and turned on the retired type. A client is the
   * company now, so the company-shaped wording — HR contact, company
   * registration number, head office — follows it rather than disappearing with
   * the category.
   */
  const isCompany = newType === "client";
  /** Field labels that name the kind of party being added, rather than guessing. */
  const nameLabel = {
    agent: "Agent name *",
    association: "Associate name *",
    client: "Client name *",
  }[newType];
  const namePlaceholder = {
    agent: "e.g. Ravi Recruitment Services",
    association: "e.g. Activ Guild",
    client: "e.g. Gulf Steel Works",
  }[newType];
  const sectorLabel = {
    agent: "Region / speciality",
    association: "Category / domain",
    client: "Industry / sector",
  }[newType];
  const sectorPlaceholder = {
    agent: "e.g. Tamil Nadu — welders",
    association: "e.g. Professional Guild",
    client: "e.g. Oil & Gas",
  }[newType];
  const sectorOptions = Array.from(new Set([
    ...(newIndustryOrCategory ? [newIndustryOrCategory] : []),
    ...SECTOR_OPTIONS[newType],
  ])).map((value) => ({ value, label: value }));
  // Sourcing partners live in a country; the shared register, by contrast,
  // contains countries candidates travel *to*. India therefore needs to be
  // available here even when it is intentionally absent from the destination
  // register used by candidate intake.
  const selectableCountries = Array.from(new Set([
    ...(newCountry ? [newCountry] : []),
    "India",
    ...countryOptions,
  ]));
  // Where an agent sends people: the destination groups, plus anything
  // the record still lists outside them ("Any country" on an older agent), so
  // it shows and can be removed.
  const destinationOptions = Array.from(new Set([
    ...destinationGroups.map((group) => group.name),
    ...newDestinationCountries,
  ])).map((value) => {
    const group = destinationGroups.find((item) => item.name === value);
    return {
      value,
      label: value,
      ...(group && group.countries.length > 1 ? { hint: `${group.countries.length} countries` } : {}),
    };
  });

  // ---- pieces ------------------------------------------------------------ //

  const renderRow = (item: SourcingRecord) => {
    const e = engagementOf(item.name);
    const tone = toneOf(e);
    const seats = e?.seats ?? 0;
    const filled = e?.filled ?? 0;
    const pct = seats > 0 ? Math.min(100, Math.round((filled / seats) * 100)) : 0;
    const contacts = contactsOf(item);
    const primaryContact = contacts[0];

    return (
      <tr className="sh-table-row" key={item.id}>
        <td>
          <span className="ds-who sh-table-partner">
            <span className="sh-monogram" aria-hidden="true">{initialsOf(item.name)}</span>
            <span className="ds-who-text">
              <strong title={item.name}>{item.name}</strong>
              <small>
                <span className={`sh-type-chip ${item.type}`}>
                  {TYPE_CHIP[item.type].icon} {TYPE_CHIP[item.type].label}
                </span>
                <span title={item.industryOrCategory}>
                  {item.industryOrCategory || (item.type === "client" ? "No sector set" : "No category set")}
                </span>
              </small>
              {item.type === "agent" && (
                item.handlingStaff?.name ? (
                  <small
                    className="sh-table-staff"
                    title={item.handlingStaff.phone ? `${item.handlingStaff.name} — ${item.handlingStaff.phone}` : item.handlingStaff.name}
                  >
                    <UserCog size={11} /> Staff: {item.handlingStaff.name}
                  </small>
                ) : (
                  <small className="sh-table-staff is-unset" title="Assign a staff member to handle this agent">
                    <AlertTriangle size={11} /> No staff assigned
                  </small>
                )
              )}
            </span>
          </span>
        </td>
        <td>
          <span className="sh-table-contact">
            <strong title={primaryContact.name}>{primaryContact.name || "No contact name"}</strong>
            {hasValue(primaryContact.phone) ? (
              <CallLink className="sh-link" phone={primaryContact.phone} name={primaryContact.name} title={primaryContact.phone}>
                <Phone size={12} /> {primaryContact.phone}
              </CallLink>
            ) : (
              <small>No phone provided</small>
            )}
            {hasValue(primaryContact.email) ? (
              <span className="sh-table-email">
                <a className="sh-link" href={`mailto:${primaryContact.email}`} title={primaryContact.email}>
                  <Mail size={12} /> {primaryContact.email}
                </a>
                <button
                  type="button"
                  className="sh-copy"
                  onClick={() => handleCopyEmail(item)}
                  title="Copy email address"
                  aria-label={`Copy email address for ${item.name}`}
                >
                  {copiedId === item.id ? <Check size={12} /> : <Copy size={12} />}
                </button>
              </span>
            ) : (
              <small>No email provided</small>
            )}
            {contacts.length > 1 && (
              <small title={contacts.slice(1).map((contact) => contact.name).join(", ")}>
                +{contacts.length - 1} more {item.type === "client" ? "HR " : ""}contact{contacts.length === 2 ? "" : "s"}
              </small>
            )}
          </span>
        </td>
        <td className="is-wrap">
          <span className="sh-table-office-cell">
            {item.country && (
              <strong className="sh-table-country"><Globe2 size={12} />{item.country}</strong>
            )}
            {item.type === "agent" && (
              destinationCountriesOf(item).length ? (
                <small className="sh-table-destinations" title={destinationCountriesOf(item).join(", ")}>
                  <Briefcase size={11} /> Jobs: {destinationCountriesOf(item).join(", ")}
                </small>
              ) : (
                <small
                  className="sh-table-destinations is-unset"
                  title="This agent is sent no job orders until countries are chosen"
                >
                  <AlertTriangle size={11} /> No job countries
                </small>
              )
            )}
            <span className="sh-table-office" title={item.address || undefined}>
              {item.address || "Not provided"}
            </span>
          </span>
        </td>
        <td>
          <span className="sh-table-demand">
            <span className="sh-demand-head">
              <strong>{e ? `${formatInt(e.orders)} order${e.orders === 1 ? "" : "s"}` : "No orders"}</strong>
              {tone === "live" ? (
                <span className="sh-live-pill"><span className="sh-live-dot" />{formatInt(e?.live ?? 0)} live</span>
              ) : tone === "filled" ? (
                <span className="sh-done-pill"><Check size={11} />Closed</span>
              ) : (
                <span className="sh-demand-quiet">Idle</span>
              )}
            </span>
            <span className="sh-bar"><span className="sh-bar-fill" style={{ width: `${pct}%` }} /></span>
            <small>{e ? `${formatInt(filled)} of ${formatInt(seats)} seats filled · ${pct}%` : "No hiring demand"}</small>
          </span>
        </td>
        <td>
          <span className="sh-table-reference">
            <strong title={item.regNo || item.id}>{item.regNo || item.id}</strong>
            <small>{displayDate(item.date)}</small>
          </span>
        </td>
        <td>
          <span className={`ds-status ${item.status === "ACTIVE" ? "is-ok" : item.status === "PENDING" ? "is-warn" : "is-neutral"}`}>
            <i aria-hidden="true" /> {item.status === "ACTIVE" ? "Active" : item.status === "PENDING" ? "Pending" : "Inactive"}
          </span>
        </td>
        <td className="is-actions">
          <div className="sh-actions">
            <button
              type="button"
              className="sh-icon-btn"
              onClick={() => {
                setActiveMenuId((prev) => (prev === item.id ? null : item.id));
                setConfirmDeleteId(null);
              }}
              aria-label={`Actions for ${item.name}`}
              aria-expanded={activeMenuId === item.id}
            >
              <MoreVertical size={18} />
            </button>
            {activeMenuId === item.id && (
              <div className="sourcing-dropdown-menu sh-menu">
                {confirmDeleteId === item.id ? (
                  <div className="sh-confirm">
                    <p className="sh-confirm-title"><AlertTriangle size={13} />Delete {item.name}?</p>
                    <p className="sh-confirm-note">Its job orders stay, but they will no longer match a client.</p>
                    <div className="sh-confirm-row">
                      <button className="sh-confirm-cancel" onClick={() => setConfirmDeleteId(null)}>Cancel</button>
                      <button className="sh-confirm-go" onClick={() => handleDeleteRecord(item.id)}>Delete</button>
                    </div>
                  </div>
                ) : (
                  <>
                    <button
                      className="dropdown-item"
                      onClick={(event) => {
                        // This menu item unmounts as the editor opens. Keep the
                        // persistent row trigger as the focus-return target.
                        event.currentTarget.closest(".sh-actions")
                          ?.querySelector<HTMLButtonElement>(".sh-icon-btn")?.focus();
                        openEditModal(item);
                      }}
                    ><Pencil size={14} /><span>Edit details</span></button>
                    <button className="dropdown-item danger" onClick={() => setConfirmDeleteId(item.id)}><Trash2 size={14} /><span>Delete</span></button>
                  </>
                )}
              </div>
            )}
          </div>
        </td>
      </tr>
    );
  };

  const renderEmpty = () => (
    <div className="sh-empty">
      <span className="sh-empty-icon">{isFiltered ? <Search size={26} /> : <Inbox size={26} />}</span>
      {isFiltered ? (
        <>
          <p className="sh-empty-title">Nothing matches these filters</p>
          <span className="sh-empty-note">
            {searchQuery.trim() ? `No client matches “${searchQuery.trim()}”. ` : ""}
            Try widening the search or clearing the filters.
          </span>
          <button type="button" className="sh-empty-btn" onClick={clearFilters}>
            Clear filters
          </button>
        </>
      ) : (
        <>
          <p className="sh-empty-title">No sourcing clients yet</p>
          <span className="sh-empty-note">
            Add the agents, associates and clients you source through. Job orders
            raised against them will then roll up here as live demand.
          </span>
          <button type="button" className="sh-empty-btn primary" onClick={openCreateModal}>
            <Plus size={15} />
            Add your first client
          </button>
        </>
      )}
    </div>
  );

  const renderTableHead = () => (
    <thead>
      <tr>
        <th>Partner</th>
        <th>Contact</th>
        <th>Office</th>
        <th>Hiring demand</th>
        <th>Reference / added</th>
        <th>Status</th>
        <th className="is-actions">Actions</th>
      </tr>
    </thead>
  );

  const renderSkeleton = () => (
    <div className="ds-table-wrap is-ruled sh-table-wrap" aria-label="Loading sourcing partners">
      <table className="ds-table is-ruled sh-table">
        {renderTableHead()}
        <tbody>
          {[0, 1, 2].map((index) => (
            <tr key={index}>
              <td><span className="sh-sk-block sh-sk-line lg" /></td>
              <td><span className="sh-sk-block sh-sk-line" /></td>
              <td><span className="sh-sk-block sh-sk-line md" /></td>
              <td><span className="sh-sk-block sh-sk-bar" /></td>
              <td><span className="sh-sk-block sh-sk-line sm" /></td>
              <td><span className="sh-sk-block sh-sk-line sm" /></td>
              <td><span className="sh-sk-block sh-sk-mono" /></td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );

  // ---- render ------------------------------------------------------------ //

  return (
    <div className="sh-root">
      <div className="ds-stats sh-summary" aria-label="Sourcing summary">
        <section className="ds-stat is-static">
          <span className="ds-stat-top">
            <span className="ds-stat-label">Sourcing partners</span>
            <span className="ds-stat-icon" aria-hidden="true"><Building2 size={16} /></span>
          </span>
          <span className="ds-stat-value">{formatInt(records.length)}</span>
          <span className="ds-stat-foot">Agents, associates and clients</span>
        </section>
        <section className="ds-stat is-static">
          <span className="ds-stat-top">
            <span className="ds-stat-label">Hiring now</span>
            <span className="ds-stat-icon" aria-hidden="true"><Zap size={16} /></span>
          </span>
          <span className="ds-stat-value">{formatInt(sourcingSummary.hiring)}</span>
          <span className="ds-stat-foot">Partners with active demand</span>
        </section>
        <section className="ds-stat is-static">
          <span className="ds-stat-top">
            <span className="ds-stat-label">Live job orders</span>
            <span className="ds-stat-icon" aria-hidden="true"><Briefcase size={16} /></span>
          </span>
          <span className="ds-stat-value">{formatInt(sourcingSummary.liveOrders)}</span>
          <span className="ds-stat-foot">Open or in-progress orders</span>
        </section>
        <section className="ds-stat is-static">
          <span className="ds-stat-top">
            <span className="ds-stat-label">Open seats</span>
            <span className="ds-stat-icon" aria-hidden="true"><Target size={16} /></span>
          </span>
          <span className="ds-stat-value">{formatInt(sourcingSummary.openSeats)}</span>
          <span className="ds-stat-foot">Positions still to be filled</span>
        </section>
      </div>

      <section className="ds-panel sh-directory" aria-labelledby="sh-directory-title">
        <div className="ds-panel-head is-split sh-directory-head">
          <div>
            <h2 id="sh-directory-title">Sourcing partners</h2>
            <p>Search contacts, review active demand, and manage every sourcing relationship.</p>
          </div>
          <div className="sh-head-actions">
            <button
              type="button"
              className="sh-assign-btn"
              onClick={() => setIsAssignOpen(true)}
              title="Choose the staff member who handles each agent"
            >
              <UserCog size={16} />
              <span>Assign staff</span>
              {unassignedAgents > 0 && (
                <span className="sh-assign-badge" aria-label={`${unassignedAgents} agents without staff`}>
                  {formatInt(unassignedAgents)}
                </span>
              )}
            </button>
            <button type="button" className="sh-new-btn" onClick={openCreateModal}>
              <Plus size={16} />
              <span>New client</span>
            </button>
          </div>
        </div>

        {/* Controls */}
        <div className="sh-toolbar">
          <div className="sh-segment" role="tablist" aria-label="Client type">
            {TYPE_TABS.map((tab) => {
              const Icon = tab.icon;
              const active = typeFilter === tab.key;
              return (
                <button
                  type="button"
                  key={tab.key}
                  role="tab"
                  aria-selected={active}
                  className={`sh-segment-btn ${active ? "active" : ""}`}
                  onClick={() => setTypeFilter(tab.key)}
                >
                  <Icon size={15} />
                  <span>{tab.label}</span>
                  <span className="sh-segment-count">{formatInt(countFor(tab.key))}</span>
                </button>
              );
            })}
          </div>

        <div className="sh-toolbar-right">
          <div className="sh-search">
            <Search size={16} className="sh-search-icon" />
            <input
              type="text"
              className="sh-search-input"
              placeholder="Search name, contact, email, sector…"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              aria-label="Search clients"
            />
            {searchQuery && (
              <button
                type="button"
                className="sourcing-search-clear"
                onClick={() => setSearchQuery("")}
                title="Clear search"
                aria-label="Clear search"
              >
                <X size={14} />
              </button>
            )}
          </div>

          <button
            type="button"
            className={`sh-toggle ${liveOnly ? "active" : ""}`}
            onClick={() => setLiveOnly((prev) => !prev)}
            aria-pressed={liveOnly}
            title="Show only clients with an open or in-progress job order"
          >
            <Zap size={14} />
            <span>Hiring now</span>
          </button>

          <Select
            className="sh-country-filter"
            size="sm"
            value={countryFilter}
            options={[
              { value: "all", label: "All countries" },
              ...recordCountries.map((country) => ({ value: country, label: country })),
            ]}
            onChange={setCountryFilter}
            ariaLabel="Filter sourcing partners by country"
          />

          <Select
            className="sh-sort-select"
            size="sm"
            value={sortKey}
            options={(Object.keys(SORT_LABELS) as SortKey[]).map((key) => ({
              value: key,
              label: SORT_LABELS[key],
            }))}
            onChange={(value) => setSortKey(value as SortKey)}
            ariaLabel="Sort clients"
          />

          </div>
        </div>

      <div className="sh-resultbar">
        <span className="sh-result-count">
          {loading
            ? "Loading clients…"
            : `${formatInt(visibleRecords.length)} of ${formatInt(records.length)} client${records.length === 1 ? "" : "s"}`}
        </span>
        {isFiltered && !loading && (
          <button type="button" className="sh-clear-link" onClick={clearFilters}>
            <X size={13} />
            Clear filters
          </button>
        )}
      </div>

      {loading ? renderSkeleton() : visibleRecords.length === 0 ? renderEmpty() : (
        <div className="ds-table-wrap is-ruled sh-table-wrap">
          <table className="ds-table is-ruled sh-table">
            {renderTableHead()}
            <tbody>{visibleRecords.map(renderRow)}</tbody>
          </table>
        </div>
      )}
      </section>

      {/* Create / edit client */}
      {isModalOpen && (
        <div className="cm-overlay active" onClick={closeModal}>
          <div
            ref={dialogRef}
            className="cm-dialog sh-modal"
            onClick={(e) => e.stopPropagation()}
            role="dialog"
            aria-modal="true"
            aria-label={editingId ? "Edit client" : "Create new client"}
            tabIndex={-1}
          >
            <div className="sh-modal-head">
              <div>
                <h2 className="sh-modal-title">{editingId ? "Edit client" : "New sourcing client"}</h2>
                <p className="sh-modal-sub">
                  {editingId
                    ? "Job orders match clients by name — renaming this one detaches the orders raised under the old name."
                    : "Register an agent, associate or client you source candidates through."}
                </p>
              </div>
              <button className="sh-modal-close" onClick={closeModal} aria-label="Close">
                <X size={18} />
              </button>
            </div>

            <form onSubmit={handleSubmitClient}>
              <div className="modal-body sh-modal-body">
                <div className="sh-field">
                  <label className="modal-label" htmlFor="sh-type">
                    Type
                  </label>
                  <Select
                    id="sh-type"
                    value={newType}
                    options={TYPE_OPTIONS}
                    onChange={(value) => setNewType(value as SourcingType)}
                    ariaLabel="Sourcing partner type"
                  />
                </div>

                <div className="modal-row-2">
                  <div className="sh-field">
                    <label className="modal-label" htmlFor="sh-name">
                      {nameLabel}
                    </label>
                    <input
                      id="sh-name"
                      type="text"
                      className="modal-input"
                      placeholder={namePlaceholder}
                      required
                      value={newName}
                      onChange={(e) => setNewName(e.target.value)}
                    />
                  </div>

                  <div className="sh-field">
                    <label className="modal-label" htmlFor="sh-industry">
                      {sectorLabel}
                    </label>
                    <Select
                      id="sh-industry"
                      placeholder={sectorPlaceholder}
                      value={newIndustryOrCategory}
                      options={sectorOptions}
                      onChange={setNewIndustryOrCategory}
                      ariaLabel={sectorLabel}
                    />
                  </div>
                </div>

                <div className="modal-row-2">
                  <div className="sh-field">
                    <label className="modal-label" htmlFor="sh-country">
                      Country
                    </label>
                    <Combobox
                      id="sh-country"
                      placeholder="e.g. United Arab Emirates"
                      value={newCountry}
                      onChange={setNewCountry}
                      options={selectableCountries}
                      ariaLabel="Country"
                    />
                  </div>

                  <div className="sh-field">
                    <label className="modal-label" htmlFor="sh-reg">
                      {isCompany ? "Company registration no." : "Registration no."}
                    </label>
                    <input
                      id="sh-reg"
                      type="text"
                      className="modal-input"
                      placeholder={isCompany ? "e.g. CRN-12345" : "e.g. REG-9921"}
                      value={newRegNo}
                      onChange={(e) => setNewRegNo(e.target.value)}
                    />
                  </div>
                </div>

                {newType === "agent" && (
                  <div className="sh-field">
                    <label className="modal-label" htmlFor="sh-destinations">
                      Job destination countries
                    </label>
                    <MultiSelect
                      id="sh-destinations"
                      values={newDestinationCountries}
                      options={destinationOptions}
                      onChange={setNewDestinationCountries}
                      placeholder="Select Singapore, Malaysia, Mauritius, GCC countries or Europe"
                      ariaLabel="Job destination countries"
                    />
                    <small className={`sh-field-hint${newDestinationCountries.length ? "" : " is-warn"}`}>
                      {newDestinationCountries.length
                        ? "Only new job orders for these destinations are sent to this agent on WhatsApp. GCC countries covers all six Gulf states; Europe covers every European country."
                        : "No destinations chosen: this agent will not be sent any job orders."}
                    </small>
                    {foldedDestinations.length > 0 && (
                      <small className="sh-field-hint">
                        {`Saved as single countries (${foldedDestinations.join(", ")}) \u2014 now shown as their group. Saving sends this agent job orders for every country in it.`}
                      </small>
                    )}
                  </div>
                )}

                {newType === "agent" && (
                  <HandlingStaffField
                    id="sh-handling-staff"
                    value={newHandlingStaff}
                    onChange={setNewHandlingStaff}
                    required={!editingId}
                  />
                )}

                <section className="sh-contacts" aria-labelledby="sh-contacts-title">
                  <div className="sh-contacts-head">
                    <div>
                      <span className="modal-label" id="sh-contacts-title">
                        {isCompany ? "HR contact people *" : "Contact people *"}
                      </span>
                      <small>The first person is the primary contact.</small>
                    </div>
                    <button type="button" className="sh-add-contact" onClick={addContact}>
                      <Plus size={14} /> Add contact
                    </button>
                  </div>

                  <div className="sh-contact-list">
                    {newContacts.map((contact, index) => (
                      <div className="sh-contact-card" key={index}>
                        <div className="sh-contact-card-head">
                          <strong>Contact {index + 1}{index === 0 ? " · Primary" : ""}</strong>
                          {index > 0 && (
                            <button
                              type="button"
                              className="sh-remove-contact"
                              onClick={() => removeContact(index)}
                              aria-label={`Remove contact ${index + 1}`}
                            >
                              <Trash2 size={13} /> Remove
                            </button>
                          )}
                        </div>
                        <div className="sh-contact-fields">
                          <div className="sh-field">
                            <label className="modal-label" htmlFor={`sh-contact-${index}`}>
                              Name *
                            </label>
                            <input
                              id={`sh-contact-${index}`}
                              type="text"
                              className="modal-input"
                              placeholder="e.g. Jane Doe"
                              required
                              value={contact.name}
                              onChange={(e) => updateContact(index, "name", e.target.value)}
                            />
                          </div>
                          <div className="sh-field">
                            <label className="modal-label" htmlFor={`sh-phone-${index}`}>
                              Phone number
                            </label>
                            <input
                              id={`sh-phone-${index}`}
                              type="tel"
                              className="modal-input"
                              placeholder="e.g. +91 90976 45780"
                              value={contact.phone}
                              onChange={(e) => updateContact(index, "phone", e.target.value)}
                            />
                          </div>
                          <div className="sh-field">
                            <label className="modal-label" htmlFor={`sh-email-${index}`}>
                              Email address
                            </label>
                            <input
                              id={`sh-email-${index}`}
                              type="email"
                              className="modal-input"
                              placeholder="e.g. jane@company.com"
                              value={contact.email}
                              onChange={(e) => updateContact(index, "email", e.target.value)}
                            />
                          </div>
                        </div>
                      </div>
                    ))}
                  </div>
                </section>

                <div className="sh-field">
                  <label className="modal-label" htmlFor="sh-address">
                    {isCompany ? "Head office address" : "Registered address"}
                  </label>
                  <textarea
                    id="sh-address"
                    className="modal-textarea"
                    placeholder={isCompany ? "123 Corporate Blvd…" : "456 Registered Ave…"}
                    value={newAddress}
                    onChange={(e) => setNewAddress(e.target.value)}
                  />
                </div>

                {formError && (
                  <p className="sh-form-error" role="alert">
                    <AlertTriangle size={14} />
                    {formError}
                  </p>
                )}
              </div>

              <div className="modal-footer">
                <button type="button" className="modal-cancel-btn" onClick={closeModal}>
                  Cancel
                </button>
                <button type="submit" className="modal-submit-btn">
                  {editingId ? "Save changes" : "Create client"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {isAssignOpen && (
        <AssignAgentsModal
          agents={agents}
          onClose={() => setIsAssignOpen(false)}
          onSaved={handleAgentsAssigned}
        />
      )}
    </div>
  );
}
