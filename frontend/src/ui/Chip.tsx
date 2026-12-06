import type { ComponentPropsWithRef } from "react";
import styles from "./Chip.module.css";

interface ChipProps extends ComponentPropsWithRef<"span"> {
  /** A colour for gains and losses instead of the accent tint. */
  tone?: "green" | "red";
}

/** The accent chip: a small tinted label (`--chip` fill, `--chip-text` text), or green / red for a gain / loss. */
export function Chip({ className, tone, ...rest }: ChipProps) {
  return (
    <span
      {...rest}
      data-tone={tone}
      className={className === undefined ? styles["chip"] : `${styles["chip"] ?? ""} ${className}`}
    />
  );
}
