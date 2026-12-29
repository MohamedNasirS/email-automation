"use client";

import Checkbox from "@/components/ui/Checkbox";

/** Raise a job order without the WhatsApp message to agents. The server is what holds it back. */
export default function SkipAgentsField({ checked, onChange }: { checked: boolean; onChange: (next: boolean) => void }) {
  return (
    <Checkbox
      checked={checked}
      onChange={onChange}
      label="Don't send to agents"
      hint="When ticked, agents get no WhatsApp message about this order. Otherwise it goes to the agents for its country as soon as you save."
    />
  );
}
