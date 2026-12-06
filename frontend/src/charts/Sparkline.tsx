import {
  memo,
  useEffect,
  useRef,
  useState,
  type KeyboardEvent,
  type PointerEvent,
  type ReactNode,
} from "react";
import { VisuallyHidden } from "@radix-ui/react-visually-hidden";
import { r2 } from "./num";
import styles from "./charts.module.css";

export type SparkColor = "green" | "red" | "accent";

/** One point of an interactive sparkline: its index in the finite series, value and (when known) epoch-second time. */
export interface SparkPoint {
  index: number;
  value: number;
  /** Epoch seconds; null when the series has no usable `times`. */
  time: number | null;
  /** The first value of the series, to measure a change from. */
  first: number;
}

/** What the tooltip card shows for a point (`content`) and what a screen reader hears for it (`text`). */
export interface SparkTip {
  content: ReactNode;
  text: string;
}

export interface SparkInteractive {
  /** Epoch seconds of each of `points`, same length; ignored (no time shown) when the lengths differ. */
  times?: readonly number[] | undefined;
  tip: (point: SparkPoint) => SparkTip;
}

interface SparklineProps {
  points: readonly number[];
  width?: number;
  height?: number;
  /** Fill under the line (the colour at 12% opacity). */
  area?: boolean;
  color?: SparkColor;
  "aria-label"?: string;
  /** Hover, touch and keyboard inspection: a guide line, a dot and a tooltip card. Needs an `aria-label`. */
  interactive?: SparkInteractive;
}

const PAD = 2;
/** The wait before a keyboard move is announced, so holding an arrow key does not read every point. */
export const ANNOUNCE_DELAY_MS = 250;
/** The gap between the pointed-at point and the tooltip card. */
const TIP_GAP = 10;

/** The x of point `index` of `count` across `width` (a single point sits in the middle). */
export function pointX(index: number, count: number, width: number): number {
  return count <= 1 ? width / 2 : (index / (count - 1)) * width;
}

/** The index of the point nearest to `x` (0 to `width`), clamped to the series; -1 for an empty one. */
export function nearestIndex(x: number, width: number, count: number): number {
  if (count <= 0) return -1;
  if (count === 1 || !(width > 0) || Number.isNaN(x)) return 0;
  return Math.min(count - 1, Math.max(0, Math.round((x / width) * (count - 1))));
}

interface Geometry {
  values: number[];
  times: (number | null)[];
  coords: [number, number][];
}

/** The finite points (with their times, kept in step), and where each is drawn. */
function geometry(
  points: readonly number[],
  times: readonly number[] | undefined,
  width: number,
  height: number,
): Geometry {
  const aligned = times !== undefined && times.length === points.length;
  const values: number[] = [];
  const kept: (number | null)[] = [];
  points.forEach((value, i) => {
    if (!Number.isFinite(value)) return;
    values.push(value);
    const time = aligned ? (times[i] ?? null) : null;
    kept.push(time !== null && Number.isFinite(time) ? time : null);
  });
  if (values.length === 0) return { values, times: kept, coords: [] };
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min;
  const usable = height - PAD * 2;
  const y = (v: number) => (span === 0 ? height / 2 : PAD + usable - ((v - min) / span) * usable);
  // One point has no x spread: draw it as a flat line across the width.
  const coords: [number, number][] =
    values.length === 1
      ? [
          [0, y(values[0] ?? 0)],
          [width, y(values[0] ?? 0)],
        ]
      : values.map((v, i) => [pointX(i, values.length, width), y(v)]);
  return { values, times: kept, coords };
}

/**
 * Line (and optional area) scaled min to max. Non-finite points are dropped. A flat series, or a single point, draws a
 * line across the middle; an empty series draws nothing. With `interactive` the chart can be inspected by pointer,
 * touch and keyboard (arrows, Home, End, Esc); without it the chart is a plain image, as before.
 */
export const Sparkline = memo(function Sparkline({
  points,
  width = 120,
  height = 40,
  area = false,
  color = "green",
  interactive,
  ...rest
}: SparklineProps) {
  const ariaLabel = rest["aria-label"];
  const geo = geometry(points, interactive?.times, width, height);
  const stroke = `var(--${color})`;
  let line = "";
  let fill = "";
  if (geo.coords.length > 0) {
    line = geo.coords
      .map(([px, py], i) => `${i === 0 ? "M" : "L"}${String(r2(px))} ${String(r2(py))}`)
      .join(" ");
    fill = `${line} L${String(width)} ${String(height)} L0 ${String(height)} Z`;
  }
  const drawn = (
    <>
      {line !== "" && area && <path d={fill} style={{ fill: stroke }} fillOpacity="0.12" stroke="none" />}
      {line !== "" && (
        <path
          d={line}
          fill="none"
          strokeWidth="2"
          strokeLinecap="round"
          strokeLinejoin="round"
          style={{ stroke }}
        />
      )}
    </>
  );
  if (interactive !== undefined && ariaLabel !== undefined && geo.values.length > 0) {
    return (
      <InteractiveChart
        geo={geo}
        width={width}
        height={height}
        stroke={stroke}
        label={ariaLabel}
        tip={interactive.tip}
      >
        {drawn}
      </InteractiveChart>
    );
  }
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
      {drawn}
    </svg>
  );
});

interface InteractiveProps {
  geo: Geometry;
  width: number;
  height: number;
  stroke: string;
  label: string;
  tip: (point: SparkPoint) => SparkTip;
  children: ReactNode;
}

function InteractiveChart({ geo, width, height, stroke, label, tip, children }: InteractiveProps) {
  const count = geo.values.length;
  const [index, setIndex] = useState<number | null>(null);
  const [announced, setAnnounced] = useState("");
  const boxRef = useRef<HTMLDivElement>(null);
  const timer = useRef<number | undefined>(undefined);
  useEffect(
    () => () => {
      window.clearTimeout(timer.current);
    },
    [],
  );
  // The series shrank under an open tooltip (a refresh): keep the index inside it.
  const shown = index === null ? null : Math.min(index, count - 1);

  const pointAt = (i: number): SparkPoint => ({
    index: i,
    value: geo.values[i] ?? Number.NaN,
    time: geo.times[i] ?? null,
    first: geo.values[0] ?? Number.NaN,
  });

  const fromPointer = (event: PointerEvent<HTMLDivElement>) => {
    const box = boxRef.current?.getBoundingClientRect();
    if (box === undefined || !(box.width > 0)) return;
    // The box can be scaled by CSS: map the pixel back to the chart's own width.
    setIndex(nearestIndex(((event.clientX - box.left) / box.width) * width, width, count));
  };
  const hide = () => {
    window.clearTimeout(timer.current);
    setIndex(null);
    setAnnounced("");
  };
  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const last = count - 1;
    let next: number;
    switch (event.key) {
      case "ArrowLeft":
        next = shown === null ? last : Math.max(0, shown - 1);
        break;
      case "ArrowRight":
        next = shown === null ? last : Math.min(last, shown + 1);
        break;
      case "Home":
        next = 0;
        break;
      case "End":
        next = last;
        break;
      case "Escape":
        if (shown === null) return; // nothing to dismiss: an enclosing dialog or menu may have the key
        event.stopPropagation();
        hide();
        return;
      default:
        return;
    }
    event.preventDefault();
    setIndex(next);
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => {
      setAnnounced(tip(pointAt(next)).text);
    }, ANNOUNCE_DELAY_MS);
  };

  const point = shown === null ? null : pointAt(shown);
  const x = shown === null ? 0 : pointX(shown, count, width);
  const spot = shown === null ? undefined : geo.coords[count === 1 ? 0 : shown];
  const card = point === null ? null : tip(point).content;
  const flip = x > width / 2; // near the right edge the card opens to the left of the point
  return (
    <div className={styles["spark"]} style={{ width, height }}>
      {/* A scrub target for keys as well as pointers (WCAG 2.1.1): arrows, Home, End and Esc. */}
      {/* eslint-disable-next-line jsx-a11y/no-noninteractive-element-interactions */}
      <div
        ref={boxRef}
        role="group"
        aria-label={label}
        // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex
        tabIndex={0}
        className={styles["scrub"]}
        onPointerMove={fromPointer}
        onPointerDown={fromPointer}
        onPointerLeave={(event) => {
          // A finger lifting also "leaves": a touch tooltip stays until a tap elsewhere (blur).
          if (event.pointerType !== "touch") hide();
        }}
        onBlur={hide}
        onKeyDown={onKeyDown}
      >
        <svg
          viewBox={`0 0 ${String(width)} ${String(height)}`}
          width={width}
          height={height}
          aria-hidden="true"
          className={styles["chart"]}
        >
          {children}
          {point !== null && spot !== undefined && (
            <>
              <line
                x1={r2(x)}
                x2={r2(x)}
                y1={0}
                y2={height}
                className={styles["guide"]}
                data-testid="spark-guide"
              />
              <circle
                cx={r2(x)}
                cy={r2(spot[1])}
                r={3.5}
                className={styles["dot"]}
                style={{ fill: stroke }}
              />
            </>
          )}
        </svg>
      </div>
      {card !== null && (
        <div
          className={styles["tip"]}
          style={flip ? { right: width - x + TIP_GAP } : { left: x + TIP_GAP }}
          aria-hidden="true"
          data-testid="spark-tip"
        >
          {card}
        </div>
      )}
      <VisuallyHidden>
        <span aria-live="polite" data-testid="spark-live">
          {announced}
        </span>
      </VisuallyHidden>
    </div>
  );
}
