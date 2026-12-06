import type { ComponentPropsWithRef } from "react";
import styles from "./StatusPill.module.css";

export type StatusTone = "ok" | "warn" | "bad" | "muted";

interface StatusPillProps extends ComponentPropsWithRef<"span"> {
  tone: StatusTone;
}

/** A dot and a text. The tone colours the dot only, so the text keeps its contrast; the text carries the meaning. */
export function StatusPill({ tone, className, children, ...rest }: StatusPillProps) {
  return (
    <span
      {...rest}
      data-tone={tone}
      className={className === undefined ? styles["pill"] : `${styles["pill"] ?? ""} ${className}`}
    >
      <span aria-hidden="true" className={styles["dot"]} />
      {children}
    </span>
  );
}
