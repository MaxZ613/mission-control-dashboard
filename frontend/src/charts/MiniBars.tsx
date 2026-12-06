import { memo, useId } from "react";
import { gradientId, r2 } from "./num";
import styles from "./charts.module.css";

interface MiniBarsProps {
  /** Bar values, scaled to the largest. Negative and non-finite values count as 0. */
  values: readonly number[];
  width?: number;
  height?: number;
  gap?: number;
  "aria-label"?: string;
}

/** Bars scaled to the largest value, with the accent2 to accent gradient at 85% opacity. All zeros draws empty bars. */
export const MiniBars = memo(function MiniBars({
  values,
  width = 120,
  height = 34,
  gap = 3,
  ...rest
}: MiniBarsProps) {
  const id = gradientId(useId(), "bars");
  const safe = values.map((v) => (Number.isFinite(v) && v > 0 ? v : 0));
  const largest = Math.max(0, ...safe);
  const count = safe.length;
  const barWidth = count > 0 ? Math.max(0, (width - gap * (count - 1)) / count) : 0;
  const ariaLabel = rest["aria-label"];
  const labelled = ariaLabel !== undefined;
  return (
    <svg
      viewBox={`0 0 ${String(width)} ${String(height)}`}
      width={width}
      height={height}
      role={labelled ? "img" : undefined}
      aria-label={ariaLabel}
      aria-hidden={labelled ? undefined : true}
      className={styles["chart"]}
    >
      <defs>
        <linearGradient id={id} x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" style={{ stopColor: "var(--accent2)" }} />
          <stop offset="100%" style={{ stopColor: "var(--accent)" }} />
        </linearGradient>
      </defs>
      {safe.map((v, i) => {
        const h = largest === 0 ? 0 : (v / largest) * height;
        return (
          // The bars are positional: the index is their identity.
          <rect
            key={i}
            x={r2(i * (barWidth + gap))}
            y={r2(height - h)}
            width={r2(barWidth)}
            height={r2(h)}
            rx="3"
            fill={`url(#${id})`}
            opacity="0.85"
          />
        );
      })}
    </svg>
  );
});
