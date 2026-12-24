import { useId, type ReactNode } from "react";
import { cn } from "@/lib/cn";

interface SwitchProps {
  checked: boolean;
  onChange: (checked: boolean) => void;
  label: ReactNode;
  disabled?: boolean;
  className?: string;
}

/** An on and off switch (shadcn pattern, role="switch"), drawn from tokens: an accent track
 * with the on-accent thumb when on; off, a strong-border outline around a header-tinted
 * track with a secondary-text thumb, so it shows on dark cards. The label names it
 * and toggles it too. */
export function Switch({ checked, onChange, label, disabled = false, className }: SwitchProps) {
  const id = useId();
  return (
    <span className={cn("inline-flex items-center gap-2", className)}>
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        aria-labelledby={id}
        disabled={disabled}
        onClick={() => onChange(!checked)}
        className={cn(
          "inline-flex h-5 w-9 shrink-0 items-center rounded-full border p-0.5 transition-colors",
          "focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent",
          "disabled:cursor-not-allowed disabled:opacity-60",
          checked ? "border-accent bg-accent" : "border-border-strong bg-surface-head",
        )}
      >
        <span
          aria-hidden="true"
          className={cn(
            "h-3.5 w-3.5 rounded-full transition-transform",
            checked ? "translate-x-4 bg-on-accent" : "translate-x-0 bg-text-secondary",
          )}
        />
      </button>
      <span
        id={id}
        onClick={() => !disabled && onChange(!checked)}
        className={cn("select-none", disabled ? "cursor-not-allowed" : "cursor-pointer")}
      >
        {label}
      </span>
    </span>
  );
}
