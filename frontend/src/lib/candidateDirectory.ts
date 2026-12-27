import type { CandidateRecord } from "@/types";

/** One page of a list, newest first. The first page says where to resume from. */
export interface DirectoryPage {
  total: number | null;
  items: CandidateRecord[];
  cursor?: string | null;
}

/** What moved since a cursor. `reset` means the list has to be read again. */
export type DirectoryChanges =
  | { reset: true }
  | { reset: false; cursor: string; items: CandidateRecord[]; removed: string[]; total: number };

export interface DirectorySource {
  page: (limit: number, skip: number, withTotal: boolean, signal: AbortSignal) => Promise<DirectoryPage>;
  changes: (since: string) => Promise<DirectoryChanges>;
  /** Whose list this is. A different account never sees the last one's rows. */
  session: () => string | null;
}

export interface DirectorySnapshot {
  items: CandidateRecord[];
  total: number;
}

/** Called with the newest rows while the rest are still on their way. */
export type PartialListener = (snapshot: DirectorySnapshot) => void;

/** Small enough to be on screen in about a second. */
const FIRST_PAGE = 200;
/** The rest: few requests, because each one costs a trip or two of its own. */
const PAGE = 1000;
const CONCURRENCY = 3;

/** `rows` followed by whatever in `more` is not there already. */
export function appendUnseen(rows: CandidateRecord[], more: CandidateRecord[]): CandidateRecord[] {
  const seen = new Set(rows.map((row) => row.id));
  const extra = more.filter((row) => !seen.has(row.id) && seen.add(row.id));
  return extra.length > 0 ? [...rows, ...extra] : rows;
}

/** `rows` with the changes applied, and the very same array if there were none. */
export function applyChanges(
  rows: CandidateRecord[],
  items: CandidateRecord[],
  removed: string[],
): CandidateRecord[] {
  if (items.length === 0 && removed.length === 0) return rows;
  const fresh = new Map(items.map((row) => [row.id, row]));
  const gone = new Set(removed);
  const next: CandidateRecord[] = [];
  for (const row of rows) {
    if (gone.has(row.id)) continue;
    next.push(fresh.get(row.id) ?? row);
    fresh.delete(row.id);
  }
  // What is left was not in the list: put each where its date belongs.
  const addedAt = (row: CandidateRecord) => (row.created_at ? new Date(row.created_at).getTime() : 0);
  for (const row of fresh.values()) {
    const at = next.findIndex((held) => addedAt(held) <= addedAt(row));
    next.splice(at === -1 ? next.length : at, 0, row);
  }
  return next;
}

/**
 * A whole candidate list, held in the browser and kept current cheaply.
 *
 * The CRM's filters, counts and pagination all describe the whole pool, so
 * every row has to be here. The first load reads it all, newest first; every
 * later one asks only what changed. The array returned is the same object when
 * nothing did, so a quiet refresh re-renders nothing.
 */
export function createDirectory(source: DirectorySource) {
  let held: { session: string | null; cursor: string; items: CandidateRecord[] } | null = null;
  /** Whose load is running, and how to stop it when somebody else signs in. */
  let run: { session: string | null; abort: AbortController } | null = null;
  let running: Promise<DirectorySnapshot> | null = null;
  let queued: Promise<DirectorySnapshot> | null = null;
  const listeners = new Set<PartialListener>();

  async function readAll(signal: AbortSignal): Promise<DirectorySnapshot> {
    const session = source.session();
    const first = await source.page(FIRST_PAGE, 0, true, signal);
    let items = first.items ?? [];
    const total = first.total ?? items.length;

    if (total > items.length && !signal.aborted) {
      for (const listener of listeners) listener({ items, total });
      const skips: number[] = [];
      for (let skip = FIRST_PAGE; skip < total; skip += PAGE) skips.push(skip);
      const pages: CandidateRecord[][] = new Array(skips.length);
      let next = 0;
      const worker = async () => {
        while (next < skips.length) {
          const index = next++;
          pages[index] = (await source.page(PAGE, skips[index], false, signal)).items ?? [];
        }
      };
      await Promise.all(Array.from({ length: Math.min(CONCURRENCY, skips.length) }, worker));
      // A candidate added meanwhile shifts later pages down a row, so the same
      // one can arrive twice. The first sighting is kept.
      items = appendUnseen(items, pages.flat());
    }

    if (!signal.aborted) {
      held = first.cursor && source.session() === session
        ? { session, cursor: first.cursor, items }
        : null;
    }
    return { items, total: items.length };
  }

  async function read(signal: AbortSignal): Promise<DirectorySnapshot> {
    if (held && held.session !== source.session()) held = null;
    if (!held) return readAll(signal);
    const from = held;
    const changes = await source.changes(from.cursor);
    // Another account signed in meanwhile: `load` drops this and asks again.
    if (signal.aborted) return { items: from.items, total: from.items.length };
    if (changes.reset) {
      held = null;
      return readAll(signal);
    }
    const items = applyChanges(from.items, changes.items, changes.removed);
    // The server knows how many there are. Disagreeing means a row was missed
    // somewhere, and reading the list again is the only honest way back.
    if (items.length !== changes.total) {
      held = null;
      return readAll(signal);
    }
    if (source.session() === from.session) held = { ...from, cursor: changes.cursor, items };
    return { items, total: items.length };
  }

  /**
   * Load or refresh, sharing work between callers.
   *
   * An assignment, an ingestion, a first view and the background timer can all
   * ask within the same second. A request made while one is running waits for
   * exactly one more, shared by everyone who asked, so nothing that changed
   * during the first is missed and the server is never asked more than twice.
   *
   * The exception is a load left over from another session. Its answer is no use
   * to whoever has signed in since, so it is stopped rather than waited for.
   */
  function load(onPartial?: PartialListener): Promise<DirectorySnapshot> {
    const session = source.session();
    if (run && run.session !== session) {
      run.abort.abort();
      run = null;
      running = null;
      queued = null;
      listeners.clear();
    }
    if (onPartial) listeners.add(onPartial);
    const done = (result: Promise<DirectorySnapshot>) =>
      result.finally(() => {
        if (onPartial) listeners.delete(onPartial);
      });

    if (!running) {
      const mine = { session, abort: new AbortController() };
      const { signal } = mine.abort;
      run = mine;
      const work = read(signal)
        .finally(() => {
          if (run !== mine) return;
          run = null;
          running = null;
        })
        // Whoever was waiting on a stopped load gets the new session's answer.
        .then(
          (snapshot) => (signal.aborted ? load() : snapshot),
          (error) => {
            if (signal.aborted) return load();
            throw error;
          },
        );
      running = work;
      return done(work);
    }
    if (!queued) {
      const next: Promise<DirectorySnapshot> = running
        .catch(() => undefined)
        .then(() => {
          if (queued === next) queued = null;
          return load();
        });
      queued = next;
    }
    return done(queued);
  }

  return { load };
}
