"use client";

/**
 * Where the reader is, and how they get back.
 *
 * The whole workspace is one mounted client page, so nothing but this module
 * decides what the browser's Back button does. It keeps three promises:
 *
 * 1. **Everything that is opened has an address.** A candidate, a job order, a
 *    tab: each is a query parameter on the page it was opened *from*
 *    (`/tasks?candidate=…`), never a jump to some other page. Back therefore
 *    returns to the page the reader was on, and a reload or a shared link opens
 *    the same thing.
 * 2. **Back returns to the page as it was left.** Filters, sorting, the page
 *    number and the scroll position are kept per history entry
 *    (`useRouteState`), not in components that forget them on unmounting.
 * 3. **Closing something is going back.** The on-screen Back button and a
 *    dialog's close button step back in history where they can (`goBack`,
 *    `returnTo`) instead of adding the previous page a second time, which is
 *    what makes a later Back appear to do nothing or to go somewhere else.
 *
 * Built on the native history API, which Next.js supports for exactly this. The
 * location is read from here rather than from `usePathname`, because Next
 * updates that in a transition: the path, the open record and the filters would
 * otherwise change a frame apart and show one page with another's contents.
 */

import { useCallback, useState, useSyncExternalStore, type Dispatch, type SetStateAction } from "react";

/** What each history entry carries about itself, beside Next's own state. */
interface EntryMark {
  id: string;
  /** The address this entry was opened from; null when nothing of ours is behind it. */
  from: string | null;
}

interface EntryRecord {
  /** Filters, sorting, page numbers: whatever the screens asked to keep. */
  view: Record<string, unknown>;
  scroll: number;
}

export interface RouteLocation {
  pathname: string;
  params: URLSearchParams;
  /** Path and query together, as `navigate` takes it. */
  href: string;
  from: string | null;
}

export interface NavigateOptions {
  /** Take the current entry's place rather than adding one after it. */
  replace?: boolean;
  /** Leave the page scrolled where it is: for tabs, and dialogs over the page. */
  keepScroll?: boolean;
}

const MARK = "crmEntry";
const STORAGE_KEY = "crm-route-entries";
/** Entries remembered across a reload. Older ones open with their defaults. */
const MAX_ENTRIES = 60;
/** How long a page may take to fill in before its scroll position is given up on. */
const SCROLL_RESTORE_MS = 5000;
/** How long the position is held once reached, while late content settles. */
const SCROLL_SETTLE_MS = 800;

const records = new Map<string, EntryRecord>();
const listeners = new Set<() => void>();
let started = false;
let mark: EntryMark = { id: "", from: null };
let current: RouteLocation = { pathname: "/", params: new URLSearchParams(), href: "/", from: null };
/** Next's part of the last entry's state, for an entry the browser made without any. */
let lastState: Record<string, unknown> = {};
/** Set from `history.back()` until the browser has actually gone back. */
let returning: number | null = null;
let afterReturn: (() => void) | null = null;
let stopRestoring: (() => void) | null = null;
let persistTimer: number | null = null;

const newId = () => `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 8)}`;

function hrefOf(pathname: string, params: URLSearchParams): string {
  const query = params.toString();
  return query ? `${pathname}?${query}` : pathname;
}

function recordOf(id: string): EntryRecord {
  let record = records.get(id);
  if (!record) {
    record = { view: {}, scroll: 0 };
    records.set(id, record);
  }
  return record;
}

// ---- surviving a reload --------------------------------------------------- //

function persist() {
  if (persistTimer !== null) window.clearTimeout(persistTimer);
  persistTimer = null;
  try {
    window.sessionStorage.setItem(STORAGE_KEY, JSON.stringify([...records].slice(-MAX_ENTRIES)));
  } catch {
    // Storage is off or full: positions last until the page is reloaded.
  }
}

function persistSoon() {
  if (persistTimer === null) persistTimer = window.setTimeout(persist, 300);
}

function loadPersisted() {
  try {
    const saved: unknown = JSON.parse(window.sessionStorage.getItem(STORAGE_KEY) ?? "[]");
    if (!Array.isArray(saved)) return;
    for (const row of saved as [string, EntryRecord][]) {
      if (typeof row?.[0] === "string" && row[1] && typeof row[1].view === "object") {
        records.set(row[0], { view: row[1].view ?? {}, scroll: Number(row[1].scroll) || 0 });
      }
    }
  } catch {
    // Nothing usable was saved.
  }
}

// ---- scrolling ------------------------------------------------------------ //

/**
 * Bring the window to `top`, waiting for the page to be tall enough.
 *
 * A list that is read from the server is short when it is first shown, so one
 * attempt would stop at whatever height the loading state has. The reader
 * touching the page ends it at once: their own scrolling always wins.
 */
function scrollTo(top: number) {
  stopRestoring?.();
  const root = document.documentElement;
  const inputs = ["wheel", "touchstart", "pointerdown", "keydown"] as const;
  let settle: number | null = null;
  const attempt = () => {
    window.scrollTo({ top, behavior: "instant" });
    if (settle === null && root.scrollHeight - window.innerHeight >= top - 1) {
      settle = window.setTimeout(stop, top === 0 ? 0 : SCROLL_SETTLE_MS);
    }
  };
  const observer = new ResizeObserver(attempt);
  const frame = window.requestAnimationFrame(() => {
    attempt();
    observer.observe(document.body);
  });
  const giveUp = window.setTimeout(stop, SCROLL_RESTORE_MS);
  function stop() {
    window.cancelAnimationFrame(frame);
    window.clearTimeout(giveUp);
    if (settle !== null) window.clearTimeout(settle);
    observer.disconnect();
    for (const name of inputs) window.removeEventListener(name, stop);
    stopRestoring = null;
  }
  for (const name of inputs) window.addEventListener(name, stop, { passive: true });
  stopRestoring = stop;
}

function rememberScroll() {
  // While a position is being restored the page passes through others, and the
  // browser clamps it as content comes and goes. None of those are the reader's.
  if (stopRestoring) return;
  recordOf(mark.id).scroll = window.scrollY;
  persistSoon();
}

// ---- the store ------------------------------------------------------------ //

function publishLocation() {
  const params = new URLSearchParams(window.location.search);
  const { pathname } = window.location;
  current = { pathname, params, href: hrefOf(pathname, params), from: mark.from };
  lastState = { ...(window.history.state as Record<string, unknown> | null) };
  listeners.forEach((listener) => listener());
}

/** Give the entry the browser is on an identity, if it does not have one yet. */
function adoptEntry(from: string | null, view: EntryRecord["view"]) {
  const state = window.history.state as Record<string, unknown> | null;
  const known = state?.[MARK] as EntryMark | undefined;
  if (known?.id) {
    mark = known;
    return;
  }
  mark = { id: newId(), from };
  records.set(mark.id, { view, scroll: window.scrollY });
  // An entry the browser made by itself (a `#` link) has no state at all. Next
  // reloads the page on returning to an entry that has state but not its own,
  // so its part is copied from the entry before.
  window.history.replaceState({ ...(state ?? lastState), [MARK]: mark }, "");
}

function onPopState() {
  const left = current.href;
  adoptEntry(left, recordOf(mark.id).view);
  publishLocation();
  scrollTo(recordOf(mark.id).scroll);
  finishReturn();
}

function finishReturn() {
  if (returning === null) return;
  window.clearTimeout(returning);
  returning = null;
  const next = afterReturn;
  afterReturn = null;
  next?.();
}

function start() {
  if (started || typeof window === "undefined") return;
  started = true;
  loadPersisted();
  adoptEntry(null, {});
  // The browser restores a position once, before a list has loaded. This does.
  window.history.scrollRestoration = "manual";
  window.addEventListener("popstate", onPopState);
  window.addEventListener("scroll", rememberScroll, { passive: true });
  window.addEventListener("pagehide", persist);
  publishLocation();
  if (recordOf(mark.id).scroll > 0) scrollTo(recordOf(mark.id).scroll);
}

function subscribe(listener: () => void) {
  start();
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

function readLocation() {
  start();
  return current;
}

// ---- moving --------------------------------------------------------------- //

/** Go to an address inside the CRM. Going to the one already open does nothing. */
export function navigate(href: string, options: NavigateOptions = {}) {
  start();
  if (returning !== null) {
    // The browser has not gone back yet. Adding an entry now would be added to
    // the page being left, and then stepped back over.
    afterReturn = () => navigate(href, options);
    return;
  }
  const url = new URL(href, window.location.href);
  const target = hrefOf(url.pathname, url.searchParams);
  if (target === current.href) return;

  rememberScroll();
  const here = recordOf(mark.id);
  // Opening something on this page keeps the page's filters; another page
  // starts with its own.
  const view = url.pathname === current.pathname ? here.view : {};
  const scroll = options.keepScroll ? window.scrollY : 0;

  if (!options.replace) mark = { id: newId(), from: current.href };
  records.set(mark.id, { view, scroll });
  const state = { [MARK]: mark };
  if (options.replace) window.history.replaceState(state, "", target);
  else window.history.pushState(state, "", target);
  persistSoon();
  publishLocation();
  if (!options.keepScroll) scrollTo(0);
}

function stepBack() {
  if (returning !== null) return;
  // A browser that never answers must not leave the CRM unable to navigate.
  returning = window.setTimeout(finishReturn, 1000);
  window.history.back();
}

/**
 * The on-screen Back button: the page the reader came from, whatever it was.
 * `fallback` is for a page opened directly, with nothing of ours behind it.
 */
export function goBack(fallback: string) {
  start();
  if (current.from !== null) stepBack();
  else navigate(fallback, { replace: true });
}

/**
 * Close what is open and show `parent`. Steps back when that is where the
 * reader came from, so the history does not collect the same page twice.
 */
export function returnTo(parent: string, options: Pick<NavigateOptions, "keepScroll"> = {}) {
  start();
  if (current.from === parent) stepBack();
  else navigate(parent, { ...options, replace: true });
}

/** The current address with some parameters changed; null or "" removes one. */
export function hrefWith(changes: Record<string, string | null>): string {
  start();
  const params = new URLSearchParams(current.params);
  for (const [name, value] of Object.entries(changes)) {
    if (value) params.set(name, value);
    else params.delete(name);
  }
  return hrefOf(current.pathname, params);
}

/** Signing out: what one person searched for is not the next one's to find. */
export function forgetRoutes() {
  start();
  records.clear();
  mark = { id: mark.id, from: null };
  window.history.replaceState({ ...(window.history.state as object | null), [MARK]: mark }, "");
  persist();
  publishLocation();
}

// ---- hooks ---------------------------------------------------------------- //

/** The current address. Null on the server and while the page is hydrating. */
export function useRouteLocation(): RouteLocation | null {
  return useSyncExternalStore(subscribe, readLocation, () => null);
}

/**
 * One query parameter: the open record, or the chosen tab.
 *
 * Setting it adds a history entry, so Back undoes it. Clearing it closes: that
 * steps back when the entry before is this page without it.
 */
export function useRouteParam(name: string): [string, (value: string, options?: NavigateOptions) => void] {
  const value = useSyncExternalStore(
    subscribe,
    () => readLocation().params.get(name) ?? "",
    () => "",
  );
  const setValue = useCallback(
    (next: string, options?: NavigateOptions) => {
      const target = hrefWith({ [name]: next });
      if (next) navigate(target, options);
      else returnTo(target, options);
    },
    [name],
  );
  return [value, setValue];
}

/**
 * A tab of a page. Each one opened is a step Back can retrace, and the first
 * tab needs no parameter, so the page's plain address opens on it.
 */
export function useRouteTab<T extends string>(name: string, first: T): [T, (value: T) => void] {
  const [value] = useRouteParam(name);
  const setValue = useCallback(
    (next: T) => navigate(hrefWith({ [name]: next === first ? null : next }), { keepScroll: true }),
    [first, name],
  );
  return [(value || first) as T, setValue];
}

/**
 * `useState`, remembered by the history entry instead of the component.
 *
 * For what a reader sets up on a page and expects to find on returning to it:
 * filters, search text, sorting, the page number. `key` must be unique to the
 * screen, and the value must survive JSON (no Set, Map or Date).
 *
 * Not for setting while rendering: it is shared state, not the component's own.
 */
export function useRouteState<T>(key: string, initial: T | (() => T)): [T, Dispatch<SetStateAction<T>>] {
  const [first] = useState(initial);
  const read = () => {
    start();
    const { view } = recordOf(mark.id);
    return key in view ? (view[key] as T) : first;
  };
  const value = useSyncExternalStore(subscribe, read, () => first);
  const setValue = useCallback<Dispatch<SetStateAction<T>>>(
    (next) => {
      start();
      const record = recordOf(mark.id);
      const previous = key in record.view ? (record.view[key] as T) : first;
      const value = typeof next === "function" ? (next as (current: T) => T)(previous) : next;
      if (Object.is(previous, value)) return;
      record.view = { ...record.view, [key]: value };
      persistSoon();
      listeners.forEach((listener) => listener());
    },
    [first, key],
  );
  return [value, setValue];
}

/**
 * Run `reset` when `value` changes, before anything is painted.
 *
 * Back can close a record while a dialog of its own is still open over it, and
 * that dialog must not stay behind on the page underneath. `reset` may only set
 * the calling component's own state.
 */
export function useResetOn(value: unknown, reset: () => void) {
  const [seen, setSeen] = useState(value);
  if (seen !== value) {
    setSeen(value);
    reset();
  }
}
