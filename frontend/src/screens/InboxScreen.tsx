"use client";

/**
 * The shared WhatsApp inbox.
 *
 * Three panes: the chats of every WhatsApp number this account may read, the
 * conversation that is open, and what is known about the person in it. The
 * numbers are staff members' own phones on the WhatsApp Business app (and any
 * API-only line): the owner keeps using the app on their phone, and everything
 * said there shows up here too, marked as sent "from the phone".
 *
 * Which numbers an account sees is the server's decision. An administrator
 * sees them all and manages them from "Numbers"; everyone else sees the ones
 * they own or were given.
 *
 * An account that reads several numbers gets the chat list in sections, one per
 * number. Each section is read and lengthened on its own, so a busy line cannot
 * push a quiet one out of the list, and it folds away under its heading.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowUpRight,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Loader2,
  MessagesSquare,
  PanelRight,
  PhoneCall,
  Search,
  Settings2,
  Smartphone,
  TriangleAlert,
} from "lucide-react";

import CallLink from "@/components/CallLink";
import InboxDetails from "@/components/inbox/InboxDetails";
import InboxNumbersDialog from "@/components/inbox/InboxNumbersDialog";
import InboxThread from "@/components/inbox/InboxThread";
import Select from "@/components/ui/Select";
import { formatDateFull, formatDayShort, initialsOf } from "@/lib/format";
import {
  disconnectReasonText,
  formatWhatsAppNumber,
  isNotLinked,
  getInboxChat,
  getInboxConfig,
  linkInboxCandidate,
  listInboxChats,
  listInboxNumbers,
  markInboxChatRead,
  numberIsUnnamed,
  numberName,
  updateInboxChat,
  type InboxChat,
  type InboxConfig,
  type InboxNumber,
  type InboxView,
} from "@/lib/inbox";
import { subscribeRealtime } from "@/lib/realtime";
import { useRouteParam, useRouteState } from "@/lib/route";
import type { AuthUser, CandidateRecord } from "@/types";

import styles from "./Inbox.module.css";

type Toast = (message: string, type?: "success" | "error" | "info") => void;

interface InboxScreenProps {
  user: AuthUser;
  /** The candidates this account can read, for linking a chat to one. */
  candidates: CandidateRecord[];
  onOpenCandidate?: (candidateId: string) => void;
  onToast: Toast;
}

const ALL_NUMBERS = "__all__";
/** One read of a list that is a single number's, and what "Show more chats" adds to it. */
const PAGE_SIZE = 40;
/** What each number's section opens with when several numbers share the list. */
const SECTION_SIZE = 10;
/** What "Show more chats" adds to a section. */
const SECTION_MORE = 20;
/** The most the server hands over in one read. */
const MAX_PAGE = 100;
/** Where the folded sections are remembered between visits. */
const FOLDED_KEY = "ats_inbox_folded";

/** One number's part of the chat list. */
interface NumberChats {
  items: InboxChat[];
  hasMore: boolean;
  loadingMore: boolean;
  /** Why the last read of this number failed, when it did. */
  error: string;
}

const NO_CHATS: NumberChats = { items: [], hasMore: false, loadingMore: false, error: "" };

function readFolded(): Set<string> {
  try {
    const saved: unknown = JSON.parse(window.localStorage.getItem(FOLDED_KEY) ?? "[]");
    return new Set(Array.isArray(saved) ? saved.filter((id): id is string => typeof id === "string") : []);
  } catch {
    // Unreadable, or storage is switched off: every section starts open.
    return new Set();
  }
}

const VIEWS: { id: InboxView; label: string }[] = [
  { id: "all", label: "All" },
  { id: "mine", label: "Mine" },
  { id: "unassigned", label: "Unassigned" },
  { id: "unread", label: "Unread" },
  { id: "closed", label: "Closed" },
];

const EMPTY_VIEW: Record<InboxView, string> = {
  all: "No chats yet. They appear here as soon as someone writes to a connected number.",
  mine: "No open chat is assigned to you.",
  unassigned: "Every open chat has someone handling it.",
  unread: "Nothing unread.",
  closed: "No closed chats.",
};

interface Filters {
  number: string;
  view: InboxView;
  search: string;
  selectedId: string | null;
  userId: string;
}

function fits(chat: InboxChat, filters: Filters): boolean {
  if (filters.number !== ALL_NUMBERS && chat.number_id !== filters.number) return false;
  if (filters.view === "closed") return chat.status === "closed";
  if (chat.status === "closed") return false;
  if (filters.view === "mine") return chat.assigned_to === filters.userId;
  if (filters.view === "unassigned") return !chat.assigned_to;
  if (filters.view === "unread") return chat.unread_count > 0;
  return true;
}

function byRecent(a: InboxChat, b: InboxChat): number {
  return (b.last_message_at ?? "").localeCompare(a.last_message_at ?? "");
}

function whenOf(value: string | null, now: number): string {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  const today = new Date(now);
  const startOf = (day: Date) => new Date(day.getFullYear(), day.getMonth(), day.getDate()).getTime();
  const days = Math.round((startOf(today) - startOf(date)) / 86_400_000);
  if (days <= 0) {
    const hours = date.getHours();
    return `${hours % 12 || 12}:${String(date.getMinutes()).padStart(2, "0")} ${hours < 12 ? "am" : "pm"}`;
  }
  if (days === 1) return "Yesterday";
  return date.getFullYear() === today.getFullYear() ? formatDayShort(date) : formatDateFull(date);
}

export default function InboxScreen({ user, candidates, onOpenCandidate, onToast }: InboxScreenProps) {
  const [config, setConfig] = useState<InboxConfig | null>(null);
  const [numbers, setNumbers] = useState<InboxNumber[]>([]);
  const [numbersLoaded, setNumbersLoaded] = useState(false);
  const [numbersKey, setNumbersKey] = useState(0);

  const [numberFilter, setNumberFilter] = useRouteState("inbox.numberFilter", ALL_NUMBERS);
  const [view, setView] = useRouteState<InboxView>("inbox.view", "all");
  const [query, setQuery] = useRouteState("inbox.query", "");
  /** `query`, once the typing has paused. */
  const [search, setSearch] = useState(() => query.trim());

  /** The chats on screen, by the number they are on. */
  const [lists, setLists] = useState<Record<string, NumberChats>>({});
  const [chatsLoading, setChatsLoading] = useState(true);
  const [chatsError, setChatsError] = useState("");
  const [chatsKey, setChatsKey] = useState(0);
  /** The numbers whose sections are folded away. */
  const [folded, setFolded] = useState(readFolded);

  /** Which chat is open, from the address: Back closes it, a reload keeps it. */
  const [chatId, setChatId] = useRouteParam("chat");
  /** That chat as last read. Kept apart from the lists, which a filter can take it out of. */
  const [opened, setOpened] = useState<InboxChat | null>(null);
  const listed =
    chatId && opened?.id !== chatId
      ? Object.values(lists).flatMap((list) => list.items).find((row) => row.id === chatId)
      : undefined;
  if (listed) setOpened(listed);
  const selected = listed ?? (opened && opened.id === chatId ? opened : null);
  const [busy, setBusy] = useState(false);
  const [showDetails, setShowDetails] = useState(
    () => typeof window !== "undefined" && window.matchMedia("(min-width: 1320px)").matches,
  );
  const [showNumbers, setShowNumbers] = useState(false);
  const [now, setNow] = useState(() => Date.now());

  const selectedId = selected?.id ?? null;
  const closeChat = useCallback(() => setChatId("", { keepScroll: true }), [setChatId]);

  /**
   * What a number is called on this screen: its own name, else the staff member
   * whose phone it is. Read among the numbers this account sees, because a name
   * several of them carry (the business's, usually) tells none of them apart.
   */
  const nameOf = useCallback((number: InboxNumber) => numberName(number, numbers), [numbers]);

  /**
   * The numbers in the order this screen lists them, in the menu and in the
   * sections alike: the reader's own phone first, then the rest by the name they
   * are shown under, and, for an administrator, removed numbers last.
   */
  const ordered = useMemo(() => {
    const place = (number: InboxNumber) =>
      number.status === "removed" ? 2 : number.owner_user_id === user.id ? 0 : 1;
    return [...numbers].sort(
      (a, b) =>
        place(a) - place(b) ||
        nameOf(a).localeCompare(nameOf(b), undefined, { sensitivity: "base" }) ||
        a.phone.localeCompare(b.phone),
    );
  }, [nameOf, numbers, user.id]);
  const live = useMemo(() => ordered.filter((number) => number.status !== "removed"), [ordered]);
  /** The number the list is narrowed to, unless that number has gone since it was chosen. */
  const activeNumber = live.some((number) => number.id === numberFilter) ? numberFilter : ALL_NUMBERS;
  /** Several numbers share the list, so each gets a section of its own. */
  const grouped = activeNumber === ALL_NUMBERS && live.length > 1;
  /**
   * The numbers whose chats are read, in the order their sections appear. For
   * an administrator a removed number is among them: its chats stay readable
   * until somebody deletes them.
   */
  const shown = useMemo(
    () => (activeNumber === ALL_NUMBERS ? ordered : ordered.filter((number) => number.id === activeNumber)),
    [activeNumber, ordered],
  );
  /** As text, so that reading the numbers again does not read every chat again. */
  const shownIds = shown.map((number) => number.id).join(",");

  /** What the live handler compares against, without resubscribing on every keystroke. */
  const filters = useRef<Filters>({ number: ALL_NUMBERS, view: "all", search: "", selectedId: null, userId: user.id });
  useEffect(() => {
    filters.current = { number: activeNumber, view, search, selectedId, userId: user.id };
  }, [activeNumber, view, search, selectedId, user.id]);
  /** The lists as they stand, for the code that must not start over each time they change. */
  const held = useRef(lists);
  useEffect(() => {
    held.current = lists;
  }, [lists]);
  /** The question the lists on screen answer. Asking it again keeps their length. */
  const answered = useRef("");

  // ---- what this deployment can do, and the numbers ---------------------- //
  useEffect(() => {
    let cancelled = false;
    getInboxConfig()
      .then((response) => {
        if (cancelled) return;
        // The same answer keeps the same object, so nothing that hangs off it starts over.
        setConfig((current) => (current && JSON.stringify(current) === JSON.stringify(response) ? current : response));
      })
      .catch(() => {
        // The screen works without it; only the "Numbers" button depends on it.
      });
    return () => {
      cancelled = true;
    };
    // Read again when the numbers dialog opens or closes: whether messages can
    // reach the server is what that dialog reports, and it changes without a reload.
  }, [showNumbers]);

  useEffect(() => {
    let cancelled = false;
    listInboxNumbers()
      .then((response) => {
        if (!cancelled) setNumbers(response.items);
      })
      .catch((reason: unknown) => {
        if (!cancelled) setChatsError(reason instanceof Error ? reason.message : "Could not load the WhatsApp numbers.");
      })
      .finally(() => {
        if (!cancelled) setNumbersLoaded(true);
      });
    return () => {
      cancelled = true;
    };
  }, [numbersKey]);

  // ---- the chat list ----------------------------------------------------- //
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setSearch((current) => {
        const next = query.trim();
        if (next !== current) setChatsLoading(true);
        return next;
      });
    }, 300);
    return () => window.clearTimeout(timer);
  }, [query]);

  // Each number is read on its own, so that every one of them has its newest
  // chats on screen however busy the others are.
  useEffect(() => {
    if (!shownIds) return;
    let cancelled = false;
    const question = `${shownIds}|${grouped}|${view}|${search}`;
    const again = answered.current === question;
    const size = grouped ? SECTION_SIZE : PAGE_SIZE;
    Promise.all(
      shownIds.split(",").map((id) =>
        listInboxChats({
          number: id,
          view,
          q: search,
          // The same question asked again brings back as many as were showing,
          // so that a refresh does not undo "Show more chats".
          limit: Math.min(MAX_PAGE, Math.max(size, again ? (held.current[id]?.items.length ?? 0) : 0)),
        }).then(
          (page) => ({ id, page, error: "" }),
          (reason: unknown) => ({
            id,
            page: null,
            error: reason instanceof Error ? reason.message : "Could not load the chats.",
          }),
        ),
      ),
    )
      .then((results) => {
        if (cancelled) return;
        answered.current = question;
        setLists((current) => {
          const next: Record<string, NumberChats> = {};
          for (const { id, page, error } of results) {
            next[id] = page
              ? { items: page.items, hasMore: page.has_more, loadingMore: false, error: "" }
              : // What was showing stays, and says that it is not fresh.
                { ...((again && current[id]) || NO_CHATS), loadingMore: false, error };
          }
          return next;
        });
        const failed = results.filter((row) => !row.page);
        setChatsError(failed.length === results.length ? failed[0].error : "");
        // The open chat may have changed while this screen was not listening.
        const fresh = results.flatMap((row) => row.page?.items ?? []);
        setOpened((current) => fresh.find((row) => row.id === current?.id) ?? current);
      })
      .finally(() => {
        if (!cancelled) setChatsLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [grouped, search, shownIds, view, chatsKey]);

  const loadMore = useCallback(
    (numberId: string) => {
      const list = held.current[numberId];
      const last = list?.items[list.items.length - 1];
      if (!list || list.loadingMore || !last?.last_message_at) return;
      const busy = (on: boolean) =>
        setLists((all) => (all[numberId] ? { ...all, [numberId]: { ...all[numberId], loadingMore: on } } : all));
      busy(true);
      listInboxChats({
        number: numberId,
        view,
        q: search,
        before: last.last_message_at,
        limit: grouped ? SECTION_MORE : PAGE_SIZE,
      })
        .then((page) => {
          // The list has been asked something else since: these would be the wrong chats.
          if (filters.current.view !== view || filters.current.search !== search) return;
          setLists((all) => {
            const now = all[numberId];
            if (!now) return all;
            const have = new Set(now.items.map((row) => row.id));
            return {
              ...all,
              [numberId]: {
                ...now,
                items: [...now.items, ...page.items.filter((row) => !have.has(row.id))],
                hasMore: page.has_more,
                loadingMore: false,
              },
            };
          });
        })
        .catch((reason: unknown) => {
          onToast(reason instanceof Error ? reason.message : "Could not load more chats.", "error");
          busy(false);
        });
    },
    [grouped, onToast, search, view],
  );

  /** Fold one chat's new state into its number's list and the open conversation. */
  const applyChat = useCallback((chat: InboxChat | null, chatId: string) => {
    const current = filters.current;
    if (!chat) {
      setLists((all) => {
        const home = Object.keys(all).find((id) => all[id].items.some((row) => row.id === chatId));
        if (!home) return all;
        return { ...all, [home]: { ...all[home], items: all[home].items.filter((row) => row.id !== chatId) } };
      });
      setOpened((open) => (open?.id === chatId ? null : open));
      if (current.selectedId === chatId) closeChat();
      return;
    }
    setOpened((open) => (open?.id === chat.id ? chat : open));
    setLists((all) => {
      const list = all[chat.number_id];
      // A number this list is not showing, or has not read yet: its own read brings the chat.
      if (!list) return all;
      const listed = list.items.some((row) => row.id === chat.id);
      // The open chat stays listed even when it stops fitting the tab (reading
      // it in "Unread", say), so it does not vanish from under the reader.
      const wanted = fits(chat, current) || chat.id === current.selectedId;
      if (!wanted && !listed) return all;
      // Search results only change when the search does.
      if (wanted && !listed && current.search) return all;
      const items = !wanted
        ? list.items.filter((row) => row.id !== chat.id)
        : (listed ? list.items.map((row) => (row.id === chat.id ? chat : row)) : [chat, ...list.items]).sort(byRecent);
      return { ...all, [chat.number_id]: { ...list, items } };
    });
  }, [closeChat]);

  // ---- marking read ------------------------------------------------------ //
  const readTimer = useRef<number | null>(null);
  const markRead = useCallback(
    (chatId: string) => {
      if (readTimer.current) window.clearTimeout(readTimer.current);
      readTimer.current = window.setTimeout(() => {
        readTimer.current = null;
        if (document.visibilityState !== "visible") return;
        markInboxChatRead(chatId)
          .then((chat) => applyChat(chat, chat.id))
          .catch(() => {
            // Not worth a toast: the count corrects itself on the next event.
          });
      }, 500);
    },
    [applyChat],
  );
  useEffect(
    () => () => {
      if (readTimer.current) window.clearTimeout(readTimer.current);
    },
    [],
  );

  // The address names a chat that is in none of the lists: a reload, a link, or
  // Back to a chat the filters have since left out. It is read by itself.
  const missing = chatId && !selected ? chatId : null;
  useEffect(() => {
    if (!missing) return;
    let cancelled = false;
    getInboxChat(missing)
      .then((chat) => {
        if (!cancelled) setOpened(chat);
      })
      .catch(() => {
        // Deleted since, or on a number this account no longer sees.
        if (!cancelled) closeChat();
      });
    return () => {
      cancelled = true;
    };
  }, [closeChat, missing]);

  // A chat left open in a background tab is read when the tab is looked at again.
  const unreadOpen = selected && selected.unread_count > 0 ? selected.id : null;
  useEffect(() => {
    if (!unreadOpen) return;
    const onVisible = () => {
      if (document.visibilityState === "visible") markRead(unreadOpen);
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, [markRead, unreadOpen]);

  // Opening a chat reads it, however it was opened: a click, Back, or a link.
  // Once per opening: what arrives afterwards is the live handler's to mark.
  const readOnOpen = useRef<string | null>(null);
  useEffect(() => {
    if (readOnOpen.current === selectedId) return;
    readOnOpen.current = selectedId;
    if (unreadOpen) markRead(unreadOpen);
  }, [markRead, selectedId, unreadOpen]);

  // ---- live updates ------------------------------------------------------ //
  const numbersTimer = useRef<number | null>(null);
  const refreshNumbersSoon = useCallback(() => {
    if (numbersTimer.current) return;
    numbersTimer.current = window.setTimeout(() => {
      numbersTimer.current = null;
      setNumbersKey((key) => key + 1);
    }, 1500);
  }, []);
  useEffect(
    () => () => {
      if (numbersTimer.current) window.clearTimeout(numbersTimer.current);
    },
    [],
  );
  // A phone's earlier chats arrive as a run of deliveries, each of them a
  // reason to read the lists again. One read for the run is enough.
  const chatsTimer = useRef<number | null>(null);
  const refreshChatsSoon = useCallback(() => {
    if (chatsTimer.current) return;
    chatsTimer.current = window.setTimeout(() => {
      chatsTimer.current = null;
      setChatsKey((key) => key + 1);
    }, 1500);
  }, []);
  useEffect(
    () => () => {
      if (chatsTimer.current) window.clearTimeout(chatsTimer.current);
    },
    [],
  );

  useEffect(
    () =>
      subscribeRealtime((event) => {
        switch (event.type) {
          case "connected":
            // The socket was down and cannot say what it missed.
            setNumbersKey((key) => key + 1);
            setChatsKey((key) => key + 1);
            break;
          case "inbox_message":
            applyChat(event.chat, event.chat_id);
            if (event.live && event.message.direction === "in" && event.chat_id === filters.current.selectedId) {
              markRead(event.chat_id);
            }
            refreshNumbersSoon();
            break;
          case "inbox_chat":
            applyChat(event.chat, event.chat_id);
            refreshNumbersSoon();
            break;
          case "inbox_number":
            setNumbers((list) => list.map((row) => (row.id === event.number.id ? { ...row, ...event.number } : row)));
            // Whether a reply can be sent depends on the number: read the chats again.
            setNumbersKey((key) => key + 1);
            setChatsKey((key) => key + 1);
            break;
          case "inbox_history":
            setNumbers((list) => list.map((row) => (row.id === event.number.id ? { ...row, ...event.number } : row)));
            if (event.chats) refreshChatsSoon();
            break;
          default:
            break;
        }
      }),
    [applyChat, markRead, refreshChatsSoon, refreshNumbersSoon],
  );

  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 60_000);
    return () => window.clearInterval(timer);
  }, []);

  // ---- acting on the open chat ------------------------------------------- //
  const open = useCallback(
    (chat: InboxChat) => {
      setOpened(chat);
      // The first chat is a step Back returns from. Moving between chats is not:
      // Back from the tenth one read is the page before the inbox's chats, not
      // the ninth.
      setChatId(chat.id, { keepScroll: true, replace: Boolean(chatId) });
      if (chat.unread_count > 0) markRead(chat.id);
    },
    [chatId, markRead, setChatId],
  );

  const change = useCallback(
    (work: Promise<InboxChat>, failed: string) => {
      setBusy(true);
      work
        .then((chat) => applyChat(chat, chat.id))
        .catch((reason: unknown) => onToast(reason instanceof Error ? reason.message : failed, "error"))
        .finally(() => setBusy(false));
    },
    [applyChat, onToast],
  );

  const refreshSelected = useCallback(() => {
    if (!selectedId) return;
    getInboxChat(selectedId)
      .then((chat) => applyChat(chat, chat.id))
      .catch(() => applyChat(null, selectedId));
  }, [applyChat, selectedId]);

  const chooseView = (next: InboxView) => {
    if (next === view) return;
    setChatsLoading(true);
    setView(next);
  };
  const chooseNumber = (next: string) => {
    if (next === activeNumber) return;
    setChatsLoading(true);
    setNumberFilter(next);
  };
  const readAgain = () => {
    setChatsLoading(true);
    setChatsKey((key) => key + 1);
  };
  const toggleFold = (numberId: string) => {
    const next = new Set(folded);
    if (!next.delete(numberId)) next.add(numberId);
    setFolded(next);
    try {
      window.localStorage.setItem(FOLDED_KEY, JSON.stringify([...next]));
    } catch {
      // Storage is switched off: the choice lasts for this visit.
    }
  };

  const numberOf = useCallback((id: string) => numbers.find((number) => number.id === id), [numbers]);
  const selectedNumber = selected ? numberOf(selected.number_id) : undefined;
  const canManage = Boolean(config?.can_manage);

  const numberOptions = useMemo(
    () => [
      { value: ALL_NUMBERS, label: "All numbers" },
      ...live.map((number) => ({
        value: number.id,
        label: nameOf(number),
        hint: [
          formatWhatsAppNumber(number.phone),
          number.unread ? `${number.unread} unread` : "",
          number.status === "disconnected" ? "disconnected" : isNotLinked(number) ? "not linked yet" : "",
        ]
          .filter(Boolean)
          .join(" · "),
      })),
    ],
    [live, nameOf],
  );

  const disconnected = live.filter((number) => number.status === "disconnected");
  /** Numbers shown only as their phone number: nobody said whose phone they are, and no staff record has them. */
  const unnamed = live.filter((number) => numberIsUnnamed(number, numbers));
  /** Saved here, but WhatsApp has not linked them to its API: nothing arrives. */
  const notLinked = live.filter(isNotLinked);
  /** No WhatsApp message can reach the server at all, whatever each number says. */
  const cannotReceive = config !== null && !config.webhook_ready;

  // ---- the list, number by number ---------------------------------------- //
  const total = shown.reduce((sum, number) => sum + (lists[number.id]?.items.length ?? 0), 0);
  const failure = chatsError || shown.map((number) => lists[number.id]?.error).find(Boolean) || "";
  /** Looking at everything: a number nobody has written to yet still gets its heading. */
  const browsing = view === "all" && !search;
  const sections = shown.filter((number) => {
    const list = lists[number.id];
    if (!list) return false;
    return list.items.length > 0 || Boolean(list.error) || (grouped && browsing && number.status !== "removed");
  });
  /** A heading tells one number's chats from another's; a list of one number needs none. */
  const headed = grouped || sections.length > 1;

  const chatRow = (chat: InboxChat, number: InboxNumber) => {
    const last = chat.last_message;
    // Who has the chat, where that is news: somebody other than the reader, and
    // other than the person whose phone this is, who has every chat on it unless
    // it was given to a colleague.
    const handler =
      chat.assigned_to && chat.assigned_to !== user.id && chat.assigned_to !== number.owner_user_id
        ? chat.assigned_name
        : "";
    const unassigned = !chat.assigned_to && chat.status !== "closed";
    return (
      <li key={chat.id}>
        <button
          type="button"
          className={`${styles.chat} ${chat.id === selectedId ? styles.chatOn : ""} ${chat.unread_count ? styles.chatUnread : ""}`}
          aria-current={chat.id === selectedId ? "true" : undefined}
          onClick={() => open(chat)}
        >
          <span className={styles.avatar} aria-hidden="true">{initialsOf(chat.name, "#")}</span>
          <span className={styles.chatBody}>
            <span className={styles.chatTop}>
              <span className={styles.chatName}>{chat.name}</span>
              <time className={styles.chatWhen} dateTime={chat.last_message_at ?? undefined}>
                {whenOf(chat.last_message_at, now)}
              </time>
            </span>
            <span className={styles.chatMid}>
              <span className={styles.preview}>
                {last?.direction === "out" && <ArrowUpRight size={13} aria-label="Sent" />}
                {last?.text || "No messages yet"}
              </span>
              {chat.unread_count > 0 && (
                <span className={styles.unread} aria-label={`${chat.unread_count} unread`}>
                  {chat.unread_count > 99 ? "99+" : chat.unread_count}
                </span>
              )}
            </span>
            {(handler || unassigned) && (
              <span className={styles.chatTags}>
                {handler && <span className={styles.tag}>{handler}</span>}
                {unassigned && <span className={`${styles.tag} ${styles.tagOpen}`}>Unassigned</span>}
              </span>
            )}
          </span>
        </button>
      </li>
    );
  };

  // ---- nothing connected ------------------------------------------------- //
  if (numbersLoaded && live.length === 0) {
    return (
      <div className={styles.root}>
        <div className={styles.vacant}>
          <span className={styles.vacantIcon}><Smartphone size={26} aria-hidden="true" /></span>
          <h1>No WhatsApp number is connected yet</h1>
          {canManage ? (
            <>
              <p>
                Connect a staff member&apos;s WhatsApp Business app and their chats appear here. They keep using
                WhatsApp on their phone exactly as before.
              </p>
              <button type="button" className="ds-primary-btn" onClick={() => setShowNumbers(true)}>
                <Settings2 size={15} aria-hidden="true" /> Connect a number
              </button>
            </>
          ) : (
            <p>
              An administrator connects WhatsApp numbers and chooses who can read each one. Once one is shared with
              you, its chats appear here.
            </p>
          )}
          {chatsError && <p className={styles.vacantError}>{chatsError}</p>}
        </div>
        {showNumbers && config && (
          <InboxNumbersDialog
            config={config}
            numbers={ordered}
            onClose={() => setShowNumbers(false)}
            onChanged={() => {
              setNumbersKey((key) => key + 1);
              setChatsKey((key) => key + 1);
            }}
            onToast={onToast}
          />
        )}
      </div>
    );
  }

  return (
    <div className={`${styles.root} ${selected ? styles.hasChat : ""} ${selected && showDetails ? styles.hasDetails : ""}`}>
      {/* ── Chats ─────────────────────────────────────────────────────────── */}
      <section className={styles.listPane} aria-label="Chats">
        <header className={styles.listHead}>
          <div className={styles.titleRow}>
            <h1 className={styles.title}>Inbox</h1>
            {canManage && (
              <button type="button" className="ds-ghost-btn is-sm" onClick={() => setShowNumbers(true)}>
                <Settings2 size={14} aria-hidden="true" /> Numbers
              </button>
            )}
          </div>
          {live.length > 1 && (
            <Select size="sm" ariaLabel="WhatsApp number" value={activeNumber} options={numberOptions} onChange={chooseNumber} />
          )}
          <label className={styles.search}>
            <Search size={14} aria-hidden="true" />
            <input
              type="search"
              value={query}
              placeholder="Search by name or number"
              aria-label="Search chats"
              onChange={(event) => setQuery(event.target.value)}
            />
          </label>
          <div className={styles.views} role="group" aria-label="Which chats to show">
            {VIEWS.map((entry) => (
              <button
                key={entry.id}
                type="button"
                className={`${styles.view} ${view === entry.id ? styles.viewOn : ""}`}
                aria-pressed={view === entry.id}
                onClick={() => chooseView(entry.id)}
              >
                {entry.label}
              </button>
            ))}
          </div>
        </header>

        {cannotReceive && (
          <p className={styles.listWarn} role="status">
            <TriangleAlert size={14} aria-hidden="true" />
            <span>
              WhatsApp messages are not reaching the CRM at the moment, so new chats will not appear here.{" "}
              {canManage ? "Open Numbers to see what is missing." : "An administrator has to finish the setup."}
            </span>
          </p>
        )}
        {disconnected.length > 0 && (
          <p className={styles.listWarn} role="status">
            <TriangleAlert size={14} aria-hidden="true" />
            <span>
              {disconnected.map(nameOf).join(", ")}{" "}
              {disconnected.length === 1 ? "is" : "are"} disconnected. New messages on {disconnected.length === 1 ? "it" : "them"} are not arriving.
            </span>
          </p>
        )}
        {notLinked.length > 0 && (
          <p className={styles.listWarn} role="status">
            <TriangleAlert size={14} aria-hidden="true" />
            <span>
              {notLinked.map(nameOf).join(", ")}{" "}
              {notLinked.length === 1 ? "is" : "are"} not linked to WhatsApp yet, so {notLinked.length === 1 ? "its" : "their"} chats
              are not arriving. {canManage ? "Open Numbers to see what to do." : "An administrator can fix this under Numbers."}
            </span>
          </p>
        )}
        {canManage && unnamed.length > 0 && (
          <p className={styles.listWarn} role="status">
            <Smartphone size={14} aria-hidden="true" />
            <span>
              {unnamed.length === 1
                ? `${formatWhatsAppNumber(unnamed[0].phone)} has no name: the CRM doesn't know whose phone it is.`
                : `${unnamed.length} numbers have no name: the CRM doesn't know whose phones they are.`}{" "}
              Open <button type="button" className={styles.noteLink} onClick={() => setShowNumbers(true)}>Numbers</button>,
              press Edit and choose the staff member under &ldquo;Whose phone is it?&rdquo;, or, for a shared line,
              type its name under &ldquo;Name shown in the inbox&rdquo;.
            </span>
          </p>
        )}

        <div className={`${styles.chats} ${chatsLoading && total ? styles.stale : ""}`}>
          {chatsLoading && !total ? (
            <p className={styles.listNote}><Loader2 size={15} className="icon-spin" aria-hidden="true" /> Loading chats…</p>
          ) : failure && !total ? (
            <div className={styles.listNote}>
              <span>{failure}</span>
              <button type="button" className="ds-ghost-btn is-sm" onClick={readAgain}>
                Try again
              </button>
            </div>
          ) : !total ? (
            <p className={styles.listNote}>{search ? `Nothing matches “${search}”.` : EMPTY_VIEW[view]}</p>
          ) : (
            sections.map((number) => {
              const list = lists[number.id] ?? NO_CHATS;
              const name = nameOf(number);
              const phone = formatWhatsAppNumber(number.phone);
              const state =
                number.status === "removed"
                  ? "Removed"
                  : number.status === "disconnected"
                    ? "Disconnected"
                    : isNotLinked(number)
                      ? "Not linked"
                      : "";
              const unread = number.unread ?? 0;
              // A search shows what it found: a folded section would hide the very rows that were asked for.
              const canFold = headed && !search;
              const shut = canFold && folded.has(number.id);
              const bodyId = `inbox-chats-${number.id}`;
              const heading = (
                <>
                  <span className={styles.sectionName}>{name}</span>
                  {name !== phone && <span className={styles.sectionPhone}>{phone}</span>}
                  <span className={styles.sectionEnd}>
                    {state && <span className={styles.sectionState}>{state}</span>}
                    {unread > 0 && (
                      <span className={styles.unread} aria-label={`${unread} unread`}>
                        {unread > 99 ? "99+" : unread}
                      </span>
                    )}
                  </span>
                </>
              );
              return (
                <section key={number.id} aria-label={headed ? `Chats on ${name}` : undefined}>
                  {headed && (
                    <h2 className={styles.sectionHead}>
                      {canFold ? (
                        <button
                          type="button"
                          className={styles.sectionBar}
                          aria-expanded={!shut}
                          aria-controls={bodyId}
                          onClick={() => toggleFold(number.id)}
                        >
                          {shut ? <ChevronRight size={15} aria-hidden="true" /> : <ChevronDown size={15} aria-hidden="true" />}
                          {heading}
                        </button>
                      ) : (
                        <span className={styles.sectionBar}>{heading}</span>
                      )}
                    </h2>
                  )}
                  <div id={bodyId} hidden={shut}>
                    {!shut && (
                      <>
                        {list.error && (
                          <p className={styles.sectionNote} role="status">
                            <span>{list.items.length ? "These chats could not be read again just now." : list.error}</span>
                            <button type="button" className="ds-ghost-btn is-sm" onClick={readAgain}>
                              Try again
                            </button>
                          </p>
                        )}
                        {list.items.length > 0 ? (
                          <ul className={styles.chatList}>{list.items.map((chat) => chatRow(chat, number))}</ul>
                        ) : (
                          !list.error && <p className={styles.sectionNote}>No chats yet.</p>
                        )}
                        {list.hasMore && (
                          <button
                            type="button"
                            className={styles.more}
                            disabled={list.loadingMore}
                            onClick={() => loadMore(number.id)}
                          >
                            {list.loadingMore && <Loader2 size={13} className="icon-spin" aria-hidden="true" />}
                            {list.loadingMore ? "Loading…" : "Show more chats"}
                          </button>
                        )}
                      </>
                    )}
                  </div>
                </section>
              );
            })
          )}
        </div>
      </section>

      {/* ── Conversation ──────────────────────────────────────────────────── */}
      <section className={styles.threadPane} aria-label="Conversation">
        {selected ? (
          <>
            <header className={styles.threadHead}>
              <button type="button" className={`${styles.iconBtn} ${styles.back}`} aria-label="Back to chats" onClick={closeChat}>
                <ChevronLeft size={18} />
              </button>
              <span className={styles.avatar} aria-hidden="true">{initialsOf(selected.name, "#")}</span>
              <span className={styles.who}>
                <strong>{selected.name}</strong>
                <span>
                  {[
                    selected.phone && formatWhatsAppNumber(selected.phone),
                    `on ${(selectedNumber && nameOf(selectedNumber)) || selected.number_label || "WhatsApp"}`,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </span>
              </span>
              {selected.candidate && onOpenCandidate && (
                <button type="button" className="ds-ghost-btn is-sm" onClick={() => onOpenCandidate(selected.candidate!.id)}>
                  Open profile
                </button>
              )}
              {selected.phone && (
                // An ordinary phone call: dialled on a phone, handed to one from a
                // computer (CallLink). A WhatsApp call cannot be placed from here: WhatsApp's
                // calling API takes only numbers that are not on the Business app.
                <CallLink
                  className={styles.iconBtn}
                  phone={formatWhatsAppNumber(selected.phone)}
                  name={selected.name}
                  title={`Call ${selected.name}`}
                  aria-label={`Call ${selected.name}`}
                >
                  <PhoneCall size={17} />
                </CallLink>
              )}
              <button
                type="button"
                className={`${styles.iconBtn} ${showDetails ? styles.iconBtnOn : ""}`}
                aria-label={showDetails ? "Hide details" : "Show details"}
                aria-pressed={showDetails}
                onClick={() => setShowDetails((shown) => !shown)}
              >
                <PanelRight size={17} />
              </button>
            </header>
            {selectedNumber?.status === "disconnected" && (
              <p className={styles.threadWarn} role="status">
                <TriangleAlert size={14} aria-hidden="true" />
                <span>
                  This number is disconnected
                  {selectedNumber.disconnect_reason ? `: ${disconnectReasonText(selectedNumber.disconnect_reason)}` : ""}.
                  What is here is what arrived before that.
                </span>
              </p>
            )}
            <InboxThread key={selected.id} chat={selected} onToast={onToast} onChatStale={refreshSelected} />
          </>
        ) : (
          <div className={styles.idle}>
            <MessagesSquare size={30} aria-hidden="true" />
            <p>Choose a chat to read it.</p>
          </div>
        )}
      </section>

      {/* ── Who it is ─────────────────────────────────────────────────────── */}
      {selected && showDetails && (
        <InboxDetails
          key={selected.id}
          chat={selected}
          number={selectedNumber}
          numberLabel={selectedNumber ? nameOf(selectedNumber) : ""}
          candidates={candidates}
          busy={busy}
          onAssign={(userId) => change(updateInboxChat(selected.id, { assigned_to: userId }), "Could not assign the chat.")}
          onStatus={(status) => change(updateInboxChat(selected.id, { status }), "Could not update the chat.")}
          onLink={(candidateId) => change(linkInboxCandidate(selected.id, candidateId), "Could not link the candidate.")}
          onOpenCandidate={onOpenCandidate}
          onClose={() => setShowDetails(false)}
        />
      )}

      {showNumbers && config && (
        <InboxNumbersDialog
          config={config}
          numbers={ordered}
          onClose={() => setShowNumbers(false)}
          onChanged={() => {
            setNumbersKey((key) => key + 1);
            setChatsKey((key) => key + 1);
          }}
          onToast={onToast}
        />
      )}
    </div>
  );
}
