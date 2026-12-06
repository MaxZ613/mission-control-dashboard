import type { ComponentPropsWithRef } from "react";
import styles from "./Row.module.css";

/** A settings-style row: content spread across the line, with a divider above it. */
export function Row({ className, ...rest }: ComponentPropsWithRef<"div">) {
  return (
    <div
      {...rest}
      className={className === undefined ? styles["row"] : `${styles["row"] ?? ""} ${className}`}
    />
  );
}
