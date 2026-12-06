import { memo, useId } from "react";
import type { Tone } from "@/lib/tone";
import { useGlideEnabled, useTweenedNumber } from "./AnimatedNumber";
import { clamp, gradientId } from "./num";
import styles from "./charts.module.css";

interface ArcGaugeProps {
  value: number;
  /** The scale's full value. Zero, negative or non-finite draws an empty gauge (the value is not divided by it). */
  max: number;
  /** Centre text, such as "412K". */
  label: string;
  /** With it the centre text is `format(value)` and glides between values; `label` is then only the final text. */
  format?: (n: number) => string;
  /** The line under it, such as "TPM". */
  sub?: string;
  "aria-label"?: string;
  animate?: boolean;
  /** A solid colour for the filled arc (a token name from `lib/tone`); without it the arc keeps its accent-to-red gradient. */
  tone?: Tone;
  /** Glide length of the centre text in ms (default 500). */
  glideMs?: number;
}

/** A semicircle gauge, 220 x 128: the gradient runs accent to accent2 (at 60%) to red along the whole arc. */
export const ArcGauge = memo(function ArcGauge({
  value,
  max,
  label,
  sub,
  animate = true,
  tone,
  format,
  glideMs,
  ...rest
}: ArcGaugeProps) {
  const id = gradientId(useId(), "arc");
  const fraction = Number.isFinite(max) && max > 0 ? clamp(value / max, 0, 1) : 0;
  const glide = useTweenedNumber(value, useGlideEnabled() && format !== undefined, glideMs); // only a formatted centre glides
  const ariaLabel = rest["aria-label"];
  const labelled = ariaLabel !== undefined;
  const arc = "M20 112 A90 90 0 0 1 200 112";
  return (
    <svg
      viewBox="0 0 220 128"
      role={labelled ? "img" : undefined}
      aria-label={ariaLabel}
      aria-hidden={labelled ? undefined : true}
      data-animate={animate ? "true" : "false"}
      className={styles["chart"]}
    >
      <defs>
        <linearGradient id={id} gradientUnits="userSpaceOnUse" x1="20" y1="0" x2="200" y2="0">
          <stop offset="0%" style={{ stopColor: "var(--accent)" }} />
          <stop offset="60%" style={{ stopColor: "var(--accent2)" }} />
          <stop offset="100%" style={{ stopColor: "var(--red)" }} />
        </linearGradient>
      </defs>
      <path d={arc} fill="none" strokeWidth="14" strokeLinecap="round" style={{ stroke: "var(--track)" }} />
      {fraction > 0 && (
        <path
          className={styles["sweep"]}
          d={arc}
          fill="none"
          strokeWidth="14"
          strokeLinecap="round"
          stroke={tone === undefined ? `url(#${id})` : `var(--${tone})`}
          pathLength="100"
          strokeDasharray={`${String(Math.round(fraction * 10000) / 100)} 100`}
        />
      )}
      <text x="110" y="92" textAnchor="middle" className={`${styles["gauge-text"] ?? ""} mono`}>
        {format === undefined ? label : format(glide)}
      </text>
      {sub !== undefined && (
        <text x="110" y="114" textAnchor="middle" className={styles["gauge-sub"]}>
          {sub}
        </text>
      )}
    </svg>
  );
});
