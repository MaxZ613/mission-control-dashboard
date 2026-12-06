import * as ToggleGroup from "@radix-ui/react-toggle-group";
import type { CSSProperties } from "react";
import { arrowChoice } from "./arrowSelect";
import styles from "./Swatch.module.css";

export interface SwatchOption<T extends string> {
  value: T;
  /** The accessible name, such as "Violet". */
  label: string;
  /** The colour to show, from tokens.ts (the swatch must show its own accent, not the current one). */
  color: string;
}

interface SwatchGroupProps<T extends string> {
  label: string;
  options: readonly SwatchOption<T>[];
  value: T;
  onValueChange: (value: T) => void;
}

/**
 * A colour choice. Decision: a Radix ToggleGroup (single) with `role="radiogroup"` on the root; Radix gives each item
 * `role="radio"` and `aria-checked`; the arrow keys move the focus and choose in one step, as a radio group does.
 */
export function SwatchGroup<T extends string>({ label, options, value, onValueChange }: SwatchGroupProps<T>) {
  return (
    <ToggleGroup.Root
      type="single"
      role="radiogroup"
      aria-label={label}
      value={value}
      className={styles["group"]}
      onValueChange={(next) => {
        const chosen = options.find((option) => option.value === next);
        if (chosen) onValueChange(chosen.value);
      }}
    >
      {options.map((option, index) => (
        <ToggleGroup.Item
          key={option.value}
          value={option.value}
          aria-label={option.label}
          onKeyDown={(event) => {
            const chosen = arrowChoice(event, index, options);
            if (chosen !== undefined) onValueChange(chosen.value);
          }}
          className={styles["sw"]}
          style={{ "--swatch-color": option.color } as CSSProperties}
        />
      ))}
    </ToggleGroup.Root>
  );
}
