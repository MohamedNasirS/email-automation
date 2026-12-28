"use client";

import { useCallback, useEffect, useState } from "react";

import { fetchWhatsAppLines, type WhatsAppLine } from "@/lib/api";
import { formatWhatsAppNumber } from "@/lib/inbox";
import type { CandidateRecord } from "@/types";

/** Asked once and shared: every row of the candidates list needs the same few lines. */
let known: Promise<WhatsAppLine[]> | null = null;

function lines(): Promise<WhatsAppLine[]> {
  known ??= fetchWhatsAppLines()
    .then((result) => result.items)
    .catch(() => {
      known = null; // Ask again the next time a screen opens.
      return [];
    });
  return known;
}

/** The line a candidate wrote to, as "+91 63817 27653 (Attendance Bot)". */
export function useReceivingBot(): (candidate: CandidateRecord) => string {
  const [items, setItems] = useState<WhatsAppLine[]>([]);
  useEffect(() => {
    let alive = true;
    void lines().then((found) => { if (alive) setItems(found); });
    return () => { alive = false; };
  }, []);

  return useCallback((candidate: CandidateRecord) => {
    const line = items.find((item) => item.id === candidate.source_bot_id);
    const phone = line?.phone || candidate.source_bot_number || "";
    const name = line?.name || "WhatsApp bot";
    return phone ? `${formatWhatsAppNumber(phone)} (${name})` : name;
  }, [items]);
}
