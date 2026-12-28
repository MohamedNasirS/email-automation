"use client";

/** Which accounts a list of people shows. */
export type AccountStatus = "active" | "deactivated" | "all";

const OPTIONS: { value: AccountStatus; label: string }[] = [
  { value: "active", label: "Active" },
  { value: "deactivated", label: "Deactivated" },
  { value: "all", label: "All" },
];

export function hasStatus(account: { active: boolean }, status: AccountStatus): boolean {
  return status === "all" || account.active === (status === "active");
}

/** Switches a list of accounts between the active ones and the deactivated ones. */
export default function AccountStatusSwitch({ value, onChange, accounts }: {
  value: AccountStatus;
  onChange: (status: AccountStatus) => void;
  /** Everyone the list could show, for the count on each button. */
  accounts: readonly { active: boolean }[];
}) {
  return (
    <div className="scope-switch branch-switch" role="group" aria-label="Filter by account status">
      {OPTIONS.map((option) => (
        <button
          key={option.value}
          type="button"
          className={value === option.value ? "is-active" : ""}
          aria-pressed={value === option.value}
          onClick={() => onChange(option.value)}
        >
          {option.label}
          <span className="branch-switch-count">
            {accounts.filter((account) => hasStatus(account, option.value)).length}
          </span>
        </button>
      ))}
    </div>
  );
}
