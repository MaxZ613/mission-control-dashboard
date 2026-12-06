import { AxisBottom, AxisLeft } from "@visx/axis";
import { Group } from "@visx/group";
import { scaleLinear } from "@visx/scale";
import { Bar, LinePath } from "@visx/shape";
import { useId, useState, type KeyboardEvent } from "react";
import { useWidth } from "@/charts/useWidth";
import type { ChartPoint, LoopView, Segment } from "./api";
import styles from "./loops.module.css";
import {
  DATASET_REASON_WORDS,
  moneyText,
  passed,
  pointText,
  rejectReason,
  scoreText,
  shownLabel,
  unseenValue,
} from "./words";

/*
 * Plan §8.1's chart (visx, no new dependency): the score per version on practice and on unseen items, the baseline as a
 * flat line, a shaded noise band around the active version, and the cost of each try as small bars below.
 *
 * Honesty rules (C6 review H1, M1, M2):
 * - one scale for everything compared with the noise: the unseen points, the baseline and the band are all the AVERAGE
 *   item score (`unseen_mean`, the scale the bar is measured on), so a point inside the band really is within the noise;
 *   the main score (which may be pooled differently) is in the tooltip and the table;
 * - the y axis is zoomed to the data plus the band (planner review M-c: on a 0..1 axis a real step was invisible), with
 *   labelled ticks and a visible "axis starts at ..." note whenever it does not start at 0, so the zoom is never hidden;
 *   for rates (every value in 0..1) the band is clipped to 0..1 (L-b);
 * - lines join only the versions the chosen one was built from (its parent chain), never versions tried side by side
 *   or turned down: those are loose points, so no line suggests a path that never happened;
 * - the cost bars are per TRY (setup first) and are labelled so, on their own axis, not lined up with the versions.
 * Each point is focusable, its tooltip says better / worse / within the noise (Escape hides it), its shape repeats the
 * verdict for viewers who can't tell the colours apart, and the same facts are in a table.
 */

const HEIGHT = 220;
const COST_HEIGHT = 74;
const MARGIN = { top: 12, right: 16, bottom: 26, left: 44 };

/** True when every value is a rate (lies in 0..1): the axis and the band then stay inside 0..1. */
export function areRates(values: readonly number[]): boolean {
  return values.every((v) => v >= 0 && v <= 1);
}

/**
 * The y domain: the values (data plus band) padded by 15 % of their spread (at least 0.02, or 10 % of the size for a
 * flat set), kept inside 0..1 for rates. Empty: 0..1.
 */
export function scoreDomain(values: readonly number[]): [number, number] {
  if (values.length === 0) return [0, 1];
  const lo = Math.min(...values);
  const hi = Math.max(...values);
  const pad = Math.max((hi - lo) * 0.15, hi === lo ? Math.abs(hi) * 0.1 || 0.1 : 0.02);
  const domain: [number, number] = [lo - pad, hi + pad];
  return areRates(values) ? [Math.max(0, domain[0]), Math.min(1, domain[1])] : domain;
}

/** The band's drawn edges: center ± half width, clipped to 0..1 for rates (L-b). */
export function bandEdges(band: { center: number; half_width: number }, rates: boolean): [number, number] {
  const lo = band.center - band.half_width;
  const hi = band.center + band.half_width;
  return rates ? [Math.max(0, lo), Math.min(1, hi)] : [lo, hi];
}

/** Tick labels with enough decimals for the axis' spread (0.62, 0.64, ... on a zoomed axis). */
export function tickDecimals(domain: readonly [number, number]): number {
  const span = Math.abs(domain[1] - domain[0]);
  return span >= 2 ? 0 : span >= 0.5 ? 1 : span >= 0.05 ? 2 : 3;
}

/** The versions `version` was built from, itself first (the path the loop actually took to it). */
export function chainOf(points: readonly ChartPoint[], version: number): Set<number> {
  const byVersion = new Map(points.map((p) => [p.version, p]));
  const chain = new Set<number>();
  for (let v: number | null = version; v !== null && !chain.has(v); v = byVersion.get(v)?.parent ?? null)
    chain.add(v);
  return chain;
}

interface Hover {
  index: number;
  x: number;
  y: number;
}

/**
 * A point's mark: a circle, or a triangle pointing up (better) / down (worse), so the verdict is not colour alone. C9
 * U-1: a version that did not pass (rejected by the rules, crashed, turned down by you) gets a neutral square, never a
 * triangle, whatever its numbers.
 */
export function markPath(
  point: Pick<ChartPoint, "status" | "label">,
  cx: number,
  cy: number,
  r: number,
): string | null {
  if (!passed(point)) {
    const h = r * 0.9;
    return `M${String(cx - h)},${String(cy - h)} H${String(cx + h)} V${String(cy + h)} H${String(cx - h)} Z`;
  }
  const label = point.label;
  if (label !== "better" && label !== "worse") return null;
  const s = r * 1.35;
  const dir = label === "better" ? -1 : 1;
  return `M${String(cx)},${String(cy + dir * s)} L${String(cx + s)},${String(cy - dir * s * 0.8)} L${String(cx - s)},${String(cy - dir * s * 0.8)} Z`;
}

/**
 * 5.2 D6: where a new dataset version starts on the chart: each change whose version is one of the points (a change seen
 * outside a run, by an A/B, has no version: it is in the details fold only).
 */
export function segmentMarks(
  points: readonly ChartPoint[],
  segments: readonly Segment[],
): { index: number; segment: Segment }[] {
  return segments.flatMap((segment) => {
    if (segment.action !== "changed" || segment.version === null) return [];
    const index = points.findIndex((p) => p.version === segment.version);
    return index < 0 ? [] : [{ index, segment }];
  });
}

export function LoopChart({ view, segments = [] }: { view: LoopView; segments?: readonly Segment[] }) {
  const [ref, width] = useWidth<HTMLDivElement>(560);
  const [hover, setHover] = useState<Hover | null>(null);
  const tipId = useId();
  const { chart, labels } = view;
  const points = chart.points;
  const baseline = chart.baseline;
  const baseValue = unseenValue(baseline);
  // 5.2 D4: before the first unseen look, the early band from the setup's K re-runs ("rough"), around the start version
  const rough = chart.noise_band === null ? chart.rough_band : null;
  const roughCenter = rough?.center ?? null;
  const band =
    chart.noise_band ??
    (rough !== null && roughCenter !== null ? { center: roughCenter, half_width: rough.half_width } : null);
  const isRough = chart.noise_band === null && band !== null;
  const data = [
    ...points.flatMap((p) => [p.practice, unseenValue(p)].filter((v): v is number => v !== null)),
    ...(baseValue === null ? [] : [baseValue]),
  ];
  const rates = areRates(data);
  const edges = band === null ? null : bandEdges(band, rates);
  const values = [...data, ...(edges ?? [])];
  const innerW = Math.max(40, width - MARGIN.left - MARGIN.right);
  const innerH = HEIGHT - MARGIN.top - MARGIN.bottom;
  // one point sits in the middle: the domain -1..1 puts index 0 there, so its tick and its mark share x (L-a)
  const x = scaleLinear({
    domain: points.length === 1 ? [-1, 1] : [0, Math.max(1, points.length - 1)],
    range: [0, innerW],
  });
  const y = scaleLinear({ domain: scoreDomain(values), range: [innerH, 0], nice: true });
  const [yLo, yHi] = y.domain() as [number, number];
  const domain: [number, number] = rates ? [Math.max(0, yLo), Math.min(1, yHi)] : [yLo, yHi];
  y.domain(domain);
  const decimals = tickDecimals(domain);
  const zoomed = domain[0] > 0;
  const xOf = (i: number) => x(i);
  const chosen = view.story.pending?.version ?? view.story.active.version;
  const chain = chainOf(points, chosen);
  const onChain = (pick: (p: ChartPoint) => number | null) =>
    points
      .map((p, i) => ({ i, v: chain.has(p.version) ? pick(p) : null }))
      .filter((d): d is { i: number; v: number } => d.v !== null);
  const practice = onChain((p) => p.practice);
  const unseen = onChain(unseenValue);
  const activeIndex = points.findIndex((p) => p.version === view.story.active.version);
  const hovered = hover === null ? null : points[hover.index];
  const describe = (p: ChartPoint) =>
    pointText(p, labels, baseline.version, view.loop.noun, passed(p) ? null : rejectReason(view, p.version));
  const summary = chartSummary(view);
  const marks = segmentMarks(points, segments);
  const hide = () => {
    setHover(null);
  };
  const onKey = (e: KeyboardEvent) => {
    if (e.key === "Escape" && hover !== null) {
      e.stopPropagation(); // hide the tooltip only, never close a surrounding dialog
      hide();
    }
  };

  return (
    <figure className={styles["chartFigure"]} aria-label="The score per version">
      <div ref={ref} className={styles["chartWrap"]}>
        <svg width={width} height={HEIGHT} role="group" aria-label={summary} onKeyDown={onKey}>
          <Group left={MARGIN.left} top={MARGIN.top}>
            {band !== null && (
              <rect
                data-mark="noise-band"
                data-band={isRough ? "rough" : "full"}
                data-center={band.center}
                x={0}
                width={innerW}
                y={y(edges?.[1] ?? band.center)}
                height={Math.max(1, y(edges?.[0] ?? band.center) - y(edges?.[1] ?? band.center))}
                className={styles["band"]}
              >
                <title>
                  {isRough && rough !== null
                    ? `Rough noise band around version ${String(rough.version)}, from ${String(rough.reruns)} re-runs: average per ${view.loop.noun} ${scoreText(band.center)}, ${scoreText(band.half_width)} either side`
                    : `Noise band around version ${String(view.story.active.version)}: average per ${view.loop.noun} ${scoreText(band.center)}, ${scoreText(band.half_width)} either side (the latest bar, approximate)`}
                </title>
              </rect>
            )}
            <AxisLeft
              scale={y}
              numTicks={5}
              hideAxisLine
              tickStroke="var(--track)"
              tickFormat={(v) => Number(v).toFixed(decimals)}
              tickLabelProps={{ textAnchor: "end", dx: -4, dy: 4, fill: "var(--muted)", fontSize: 11 }}
            />
            <AxisBottom
              scale={x}
              top={innerH}
              tickValues={points.map((_, i) => i)}
              tickClassName="loop-x-tick"
              stroke="var(--track)"
              tickStroke="var(--track)"
              tickFormat={(v) => `v${String(points[Number(v)]?.version ?? "")}`}
              tickLabelProps={{ textAnchor: "middle", fill: "var(--muted)", fontSize: 11 }}
            />
            {baseValue !== null && (
              <line
                data-mark="baseline"
                x1={0}
                x2={innerW}
                y1={y(baseValue)}
                y2={y(baseValue)}
                className={styles["baseline"]}
              >
                <title>{`Baseline: version ${String(baseline.version)}, ${scoreText(baseValue)} on ${labels.unseen}${baseline.unseen_mean !== null ? ` (average per ${view.loop.noun})` : ""}`}</title>
              </line>
            )}
            {marks.map(({ index, segment }) => (
              <line
                key={`segment-${String(segment.segment)}`}
                data-mark="segment"
                data-segment={segment.segment}
                x1={xOf(index)}
                x2={xOf(index)}
                y1={0}
                y2={innerH}
                className={styles["segment"]}
              >
                <title>{`Data version ${String(segment.segment)} starts at version ${String(segment.version)}: ${DATASET_REASON_WORDS[segment.reason ?? "unknown"]}`}</title>
              </line>
            ))}
            {practice.length > 1 && (
              <LinePath
                data={practice}
                x={(d) => xOf(d.i)}
                y={(d) => y(d.v)}
                data-mark="practice-line"
                className={styles["practiceLine"] ?? ""}
              />
            )}
            {unseen.length > 1 && (
              <LinePath
                data={unseen}
                x={(d) => xOf(d.i)}
                y={(d) => y(d.v)}
                data-mark="unseen-line"
                className={styles["unseenLine"] ?? ""}
              />
            )}
            {points.map((p, i) => {
              const drawn = unseenValue(p);
              const value = drawn ?? p.practice;
              if (value === null) return null;
              const cx = xOf(i);
              const cy = y(value);
              const r = i === activeIndex ? 6 : 4.5;
              const show = () => {
                setHover({ index: i, x: cx + MARGIN.left, y: cy + MARGIN.top });
              };
              const shared = {
                "data-mark": drawn !== null ? "unseen-point" : "practice-point",
                "data-label": shownLabel(p) ?? undefined,
                "data-tone": passed(p) ? (p.label ?? "none") : "not_passed",
                "data-chain": chain.has(p.version) ? "yes" : "no",
                "data-cy": cy,
                tabIndex: 0,
                role: "img",
                "aria-label": describe(p),
                className: `${styles["point"] ?? ""} ${drawn === null ? (styles["pointPractice"] ?? "") : ""}`,
                onMouseEnter: show,
                onMouseLeave: hide,
                onFocus: show,
                onBlur: hide,
              } as const;
              const path = markPath(p, cx, cy, r);
              const mark =
                path === null ? <circle cx={cx} cy={cy} r={r} {...shared} /> : <path d={path} {...shared} />;
              // C9: a version scored on unseen items has a practice score too; it gets its own small ring, so the
              // practice dots of later tries have something to compare with (the point's own name already says both)
              const practiceRing =
                drawn !== null && p.practice !== null ? (
                  <circle
                    data-mark="practice-ring"
                    data-version={p.version}
                    cx={cx}
                    cy={y(p.practice)}
                    r={3.5}
                    aria-hidden="true"
                    className={styles["practiceRing"]}
                  />
                ) : null;
              return (
                <g key={p.version}>
                  {practiceRing}
                  {mark}
                </g>
              );
            })}
          </Group>
        </svg>
        {hovered !== null && hovered !== undefined && hover !== null && (
          // shown for the mouse and the keyboard; its text is the focused point's own name, so it is not linked again
          <div
            id={tipId}
            role="tooltip"
            className={styles["tooltip"]}
            style={{
              left: Math.min(Math.max(0, hover.x - 120), Math.max(0, width - 240)),
              top: hover.y + 12,
            }}
          >
            {describe(hovered)}
          </div>
        )}
      </div>
      {zoomed && (
        <p data-axis-note="" className={styles["muted"]}>
          {`The score axis starts at ${domain[0].toFixed(decimals)}, not at 0: it is zoomed to the scores and the band.`}
        </p>
      )}
      <Legend view={view} />
      <CostBars view={view} width={width} />
      <figcaption className={styles["muted"]}>
        {band === null
          ? noBandText(view)
          : isRough && rough !== null
            ? // D9 P-3: the one full "rough" caveat on the page (the legend and the story card say "(rough)" only)
              `The shaded band is a first, rough noise band from ${String(rough.reruns)} re-runs around the starting version: ${scoreText(band.half_width)} either side, on the average per ${view.loop.noun}. It comes from the setup's re-runs only and leaves out the item-to-item spread a real comparison adds, so the full bar, once a try is judged on the ${view.labels.unseen}, is usually wider.`
            : `The shaded band is the noise measured around the active version (${scoreText(band.half_width)} either side, on the average per ${view.loop.noun}; the latest measure, approximate). Each mark is judged against the version it was compared with, not against the band. Lines join only the versions the loop built on; other tries are loose points.`}
      </figcaption>
    </figure>
  );
}

/** One sentence for the chart as a whole (its accessible name). */
export function chartSummary(view: LoopView): string {
  const n = view.chart.points.length;
  const judged = view.chart.points.filter((p) => p.label !== null).length;
  return `Scores of ${String(n)} ${n === 1 ? "version" : "versions"}, ${String(judged)} judged on ${view.labels.unseen}`;
}

/**
 * C9: why there is no band. The band is drawn around the active version once a version has been judged on unseen items
 * (it is that judgement's bar); before that, the setup's re-runs may already have measured the noise, which then sets
 * the smallest visible gain but draws no band.
 */
export function noBandText(view: LoopView): string {
  if (view.gain?.source === "first_estimate")
    return `No noise band: it comes from comparing two versions on ${view.labels.unseen}, and none have been compared. The noise the setup measured sets the smallest visible gain.`;
  if (view.gain?.source === "judged") return "No noise band for the active version.";
  return "No noise band yet: the noise is measured during setup.";
}

function Legend({ view }: { view: LoopView }) {
  const labelsShown = new Set(view.chart.points.map(shownLabel));
  const notPassed = view.chart.points.some((p) => !passed(p) && (unseenValue(p) ?? p.practice) !== null);
  return (
    <ul className={styles["legend"]} aria-label="Chart key">
      <li>
        <span aria-hidden="true" className={styles["keyUnseen"]} />{" "}
        {`Average per ${view.loop.noun} on ${view.labels.unseen}`}
      </li>
      <li>
        <span aria-hidden="true" className={styles["keyPractice"]} /> {`Score on ${view.labels.practice}`}
      </li>
      {view.chart.points.some((p) => unseenValue(p) !== null && p.practice !== null) && (
        <li>
          <span aria-hidden="true" className={styles["keyRing"]} />{" "}
          {`Ring: that version's score on ${view.labels.practice}`}
        </li>
      )}
      {unseenValue(view.chart.baseline) !== null && (
        <li>
          <span aria-hidden="true" className={styles["keyBaseline"]} />{" "}
          {`Baseline (version ${String(view.chart.baseline.version)})`}
        </li>
      )}
      {view.chart.noise_band !== null && (
        <li>
          <span aria-hidden="true" className={styles["keyBand"]} /> Noise band
        </li>
      )}
      {view.chart.noise_band === null &&
        view.chart.rough_band !== null &&
        view.chart.rough_band.center !== null && (
          <li data-key="rough-band">
            <span aria-hidden="true" className={styles["keyBand"]} /> Noise band (rough)
          </li>
        )}
      {labelsShown.has("better") && (
        <li>
          <span aria-hidden="true" className={`${styles["keyMark"] ?? ""} ${styles["keyBetter"] ?? ""}`}>
            ▲
          </span>{" "}
          Better, beyond the noise
        </li>
      )}
      {labelsShown.has("within_noise") && (
        <li>
          <span aria-hidden="true" className={`${styles["keyMark"] ?? ""} ${styles["keyWithin"] ?? ""}`}>
            ●
          </span>{" "}
          Within the noise
        </li>
      )}
      {labelsShown.has("worse") && (
        <li>
          <span aria-hidden="true" className={`${styles["keyMark"] ?? ""} ${styles["keyWorse"] ?? ""}`}>
            ▼
          </span>{" "}
          Worse, beyond the noise
        </li>
      )}
      {notPassed && (
        <li>
          <span aria-hidden="true" className={`${styles["keyMark"] ?? ""} ${styles["keyNotPassed"] ?? ""}`}>
            ■
          </span>{" "}
          Did not pass (rejected by the rules, crashed or turned down by you), whatever its score
        </li>
      )}
    </ul>
  );
}

export const COST_CAPTION =
  "Cost per try (setup first; tries, not versions: a try can make several versions or none)";

/** The cost of each try as small bars (the setup first), on their own scale from $0, each labelled under its bar. */
function CostBars({ view, width }: { view: LoopView; width: number }) {
  const costs = view.chart.cost_per_iteration;
  if (costs.length === 0) return null;
  const innerW = Math.max(40, width - MARGIN.left - MARGIN.right);
  const innerH = COST_HEIGHT - 30;
  const peak = Math.max(...costs.map((c) => c.usd), 0.01);
  const y = scaleLinear({ domain: [0, peak], range: [innerH, 0] });
  const step = innerW / costs.length;
  const barW = Math.max(3, Math.min(28, step * 0.6));
  const labelled = step >= 22; // room for a label under each bar
  return (
    <div className={styles["costWrap"]}>
      <svg
        width={width}
        height={COST_HEIGHT - 14}
        role="group"
        aria-label={`Cost per try, from ${moneyText(0)} to ${moneyText(peak)}`}
        className={styles["costChart"]}
      >
        <Group left={MARGIN.left} top={4}>
          <text x={-6} y={8} textAnchor="end" className={styles["costLabel"]}>
            {moneyText(peak)}
          </text>
          {costs.map((c, i) => (
            <g key={c.iteration}>
              <Bar
                data-mark="cost-bar"
                x={i * step + (step - barW) / 2}
                y={y(c.usd)}
                width={barW}
                height={Math.max(1, innerH - y(c.usd))}
                className={styles["costBar"] ?? ""}
                role="img"
                aria-label={`${c.iteration === 0 ? "Setup" : `Try ${String(c.iteration)}`}: ${moneyText(c.usd)}`}
              />
              {labelled && (
                <text
                  x={i * step + step / 2}
                  y={innerH + 12}
                  textAnchor="middle"
                  className={styles["costLabel"]}
                  aria-hidden="true"
                >
                  {c.iteration === 0 ? "setup" : `try ${String(c.iteration)}`}
                </text>
              )}
            </g>
          ))}
          <line x1={0} x2={innerW} y1={innerH} y2={innerH} stroke="var(--track)" />
        </Group>
      </svg>
      {/* 5.2 UV: an HTML line, so it wraps at phone width (as SVG text it ran past the chart and widened the page) */}
      <p className={styles["costCaption"]} data-cost-caption="">
        {COST_CAPTION}
      </p>
    </div>
  );
}
