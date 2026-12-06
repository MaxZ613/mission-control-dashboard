import { memo } from "react";
import type { Tone } from "@/lib/tone";
import { clamp } from "./num";
import styles from "./charts.module.css";

interface ProgressBarProps {
  /** 0-100; clamped (NaN is 0). */
  value: number;
  /** The bar's accessible name, such as "Disk". */
  "aria-label": string;
  height?: number;
  /** The accent to accent2 gradient by default; a tone gives a solid fill (V1's bar colours). */
  tone?: Tone | "gradient";
  animate?: boolean;
  /** Fill transition length in ms (default 400); a number that updates every second passes a shorter one. */
  sweepMs?: number;
}

/** A horizontal progress bar with `role="progressbar"`. */
export const ProgressBar = memo(function ProgressBar({
  value,
  height = 8,
  tone = "gradient",
  animate = true,
  sweepMs,
  ...rest
}: ProgressBarProps) {
  const pct = clamp(value, 0, 100);
  return (
    <div
      role="progressbar"
      aria-label={rest["aria-label"]}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={Math.round(pct)}
      data-animate={animate ? "true" : "false"}
      data-tone={tone}
      className={styles["bar"]}
      style={{ height, ...(sweepMs === undefined ? {} : { ["--sweep-ms"]: `${String(sweepMs)}ms` }) }}
    >
      <div className={styles["bar-fill"]} style={{ width: `${String(pct)}%` }} />
    </div>
  );
});
