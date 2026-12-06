import { memo, useId, type CSSProperties } from "react";
import { ringTone } from "@/lib/tone";
import { useGlideEnabled, useTweenedNumber } from "./AnimatedNumber";
import { clamp, gradientId, r2 } from "./num";
import styles from "./charts.module.css";

const RADIUS = 42;
const CIRCUMFERENCE = 2 * Math.PI * RADIUS;

interface RingProps {
  /** 0-100; clamped (NaN is 0). */
  value: number;
  /** Centre text; defaults to the rounded percentage. */
  label?: string;
  size?: number;
  /** Names the chart for assistive tech. Without it the ring is decorative (`aria-hidden`). */
  "aria-label"?: string;
  animate?: boolean;
  /** Glide length of the centre number in ms (default 500). */
  glideMs?: number;
}

/** A percentage ring: starts at 12 o'clock, round caps, gradient from the tone rule (red / amber / accent). */
export const Ring = memo(function Ring({
  value,
  label,
  size = 104,
  animate = true,
  glideMs,
  ...rest
}: RingProps) {
  const id = gradientId(useId(), "ring");
  const pct = clamp(value, 0, 100);
  const [from, to] = ringTone(pct);
  // The centre number glides to the new percentage; the aria-label (the caller's) always has the final one.
  const glide = useTweenedNumber(pct, useGlideEnabled(), glideMs);
  const ariaLabel = rest["aria-label"];
  const labelled = ariaLabel !== undefined;
  return (
    <svg
      viewBox="0 0 104 104"
      width={size}
      height={size}
      role={labelled ? "img" : undefined}
      aria-label={ariaLabel}
      aria-hidden={labelled ? undefined : true}
      data-animate={animate ? "true" : "false"}
      className={styles["chart"]}
      style={glideMs === undefined ? undefined : ({ "--sweep-ms": `${String(glideMs)}ms` } as CSSProperties)}
    >
      <defs>
        <linearGradient id={id} x1="0" y1="0" x2="1" y2="1">
          <stop offset="0%" style={{ stopColor: `var(${from})` }} />
          <stop offset="100%" style={{ stopColor: `var(${to})` }} />
        </linearGradient>
      </defs>
      <circle cx="52" cy="52" r={RADIUS} fill="none" strokeWidth="9" style={{ stroke: "var(--track)" }} />
      {pct > 0 && (
        <circle
          className={styles["sweep"]}
          cx="52"
          cy="52"
          r={RADIUS}
          fill="none"
          strokeWidth="9"
          strokeLinecap="round"
          stroke={`url(#${id})`}
          strokeDasharray={`${String(r2((CIRCUMFERENCE * pct) / 100))} ${String(r2(CIRCUMFERENCE))}`}
          transform="rotate(-90 52 52)"
        />
      )}
      <text
        x="52"
        y="52"
        textAnchor="middle"
        dominantBaseline="central"
        className={`${styles["ring-text"] ?? ""} mono`}
      >
        {label ?? `${String(Math.round(glide))}%`}
      </text>
    </svg>
  );
});
