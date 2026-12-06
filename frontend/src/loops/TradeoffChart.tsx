import { AxisBottom, AxisLeft } from "@visx/axis";
import { Group } from "@visx/group";
import { scaleLinear } from "@visx/scale";
import { useWidth } from "@/charts/useWidth";
import type { LoopDetail, Tradeoff } from "./api";
import { scoreDomain, tickDecimals } from "./LoopChart";
import styles from "./loops.module.css";
import { costDecimals, runCostText, type LiveSpot } from "./trust";
import { NOT_PASSED, scoreText } from "./words";

/*
 * 5.2 UV (U2, plan §8 "the cost and quality rule"): the trade-off chart. One mark per version this run scored on the
 * check items: across, its cost per run (from $0, never zoomed: a cost axis that starts above 0 would make a small
 * difference look large); up, its check score (zoomed to the scores like the loop chart, with the same "starts at"
 * note). The two axes are exactly the two served trade-off fields (`cost_per_run`, `check`). A version not scored on
 * the check items has no mark (the table says "—"). Versions with the same cost and score share one mark, named by all
 * their numbers. A version that did not pass is a square, the others circles; the live version (from the dashboard's
 * own record) gets a ring and the word "live". Detail level, inline SVG with the page's colour tokens; the table beside
 * it is the accessible detail, so the marks are pictures (one name for the chart), not tab stops.
 */

const HEIGHT = 190;
const MARGIN = { top: 14, right: 18, bottom: 30, left: 44 };

export interface TradeoffMark {
  versions: number[];
  cost: number;
  check: number;
  passed: boolean;
  live: boolean;
}

/** The marks: versions with a check score, merged where cost and score are the same; the live version marked. */
export function tradeoffMarks(t: Tradeoff, live: LiveSpot): TradeoffMark[] {
  const marks = new Map<string, TradeoffMark>();
  for (const p of t.points) {
    if (p.check === null) continue;
    const isLive = live.kind === "here" && live.number === p.version;
    const passed = !(NOT_PASSED as ReadonlySet<string>).has(p.status);
    // (a version that passed and one that did not never share a mark: the shape says which)
    const key = `${String(p.cost_per_run)}:${String(p.check)}:${String(passed)}`;
    const mark = marks.get(key);
    if (mark === undefined)
      marks.set(key, { versions: [p.version], cost: p.cost_per_run, check: p.check, passed, live: isLive });
    else {
      mark.versions.push(p.version);
      mark.live ||= isLive;
    }
  }
  return [...marks.values()];
}

/** a mark's name: "v1, v3: $0.080 a run, 0.600 on check days (live)" */
export function markText(m: TradeoffMark, checkLabel: string, decimals = costDecimals([m.cost])): string {
  return `${m.versions.map((v) => `v${String(v)}`).join(", ")}: ${runCostText(m.cost, decimals)} a run, ${scoreText(m.check)} on ${checkLabel}${m.live ? " (live)" : ""}`;
}

/** The chart's caption about the live version (null when the record does not say where it is). */
export function liveCaption(live: LiveSpot, onChart: boolean): string | null {
  if (live.kind === "here")
    return onChart
      ? `The ringed mark is the live version (version ${String(live.number)}).`
      : `The live version (version ${String(live.number)}) has no check score in this run, so it has no mark.`;
  if (live.kind === "elsewhere")
    return `The live version${live.number === null ? "" : ` (version ${String(live.number)})`} comes from another run, so it is not on this chart.`;
  return null;
}

export function TradeoffChart({
  detail,
  tradeoff,
  live,
}: {
  detail: Pick<LoopDetail, "labels" | "loop">;
  tradeoff: Tradeoff;
  live: LiveSpot;
}) {
  const [ref, width] = useWidth<HTMLDivElement>(320);
  const marks = tradeoffMarks(tradeoff, live);
  if (marks.length === 0)
    return <p className={styles["muted"]}>No version has a check score yet, so there is nothing to draw.</p>;
  const innerW = Math.max(40, width - MARGIN.left - MARGIN.right);
  const innerH = HEIGHT - MARGIN.top - MARGIN.bottom;
  const peak = Math.max(...marks.map((m) => m.cost));
  const costPlaces = costDecimals(tradeoff.points.map((p) => p.cost_per_run));
  const x = scaleLinear({ domain: [0, peak > 0 ? peak * 1.15 : 0.01], range: [0, innerW], nice: true });
  const y = scaleLinear({ domain: scoreDomain(marks.map((m) => m.check)), range: [innerH, 0], nice: true });
  const yDomain = y.domain() as [number, number];
  const decimals = tickDecimals(yDomain);
  const axisPlaces = (x.domain()[1] ?? 1) < 0.5 ? 3 : 2;
  const lower = detail.loop.direction === "min";
  const caption = liveCaption(
    live,
    marks.some((m) => m.live),
  );
  const name = `Cost per run against the score on ${detail.labels.check}: ${marks.map((m) => markText(m, detail.labels.check, costPlaces)).join("; ")}`;
  return (
    <figure className={styles["chartFigure"]} data-tradeoff-chart="">
      <div ref={ref} className={styles["chartWrap"]}>
        <svg width={width} height={HEIGHT} role="img" aria-label={name}>
          <Group left={MARGIN.left} top={MARGIN.top}>
            <AxisLeft
              scale={y}
              numTicks={4}
              hideAxisLine
              tickStroke="var(--track)"
              tickFormat={(v) => Number(v).toFixed(decimals)}
              tickLabelProps={{ textAnchor: "end", dx: -4, dy: 4, fill: "var(--muted)", fontSize: 11 }}
            />
            <AxisBottom
              scale={x}
              top={innerH}
              numTicks={width < 420 ? 3 : 5}
              stroke="var(--track)"
              tickStroke="var(--track)"
              tickFormat={(v) => `$${Number(v).toFixed(axisPlaces)}`}
              tickLabelProps={{ textAnchor: "middle", fill: "var(--muted)", fontSize: 11 }}
            />
            {marks.map((m) => {
              const cx = x(m.cost);
              const cy = y(m.check);
              const label = `${m.versions.map((v) => `v${String(v)}`).join(", ")}${m.live ? " · live" : ""}`;
              // the label sits right of the mark, or left of it near the right edge, so it stays inside the chart
              const left = cx > innerW * 0.7;
              return (
                <g
                  key={m.versions.join(",")}
                  data-mark="tradeoff"
                  data-versions={m.versions.join(",")}
                  data-live={m.live ? "yes" : "no"}
                  data-passed={m.passed ? "yes" : "no"}
                >
                  <title>{markText(m, detail.labels.check, costPlaces)}</title>
                  {m.live && <circle cx={cx} cy={cy} r={9} className={styles["liveRing"]} />}
                  {m.passed ? (
                    <circle cx={cx} cy={cy} r={4.5} className={styles["tradeoffPoint"]} />
                  ) : (
                    <rect
                      x={cx - 4}
                      y={cy - 4}
                      width={8}
                      height={8}
                      className={`${styles["tradeoffPoint"] ?? ""} ${styles["tradeoffNotPassed"] ?? ""}`}
                    />
                  )}
                  <text
                    x={left ? cx - 12 : cx + 12}
                    y={cy + 4}
                    textAnchor={left ? "end" : "start"}
                    className={styles["tradeoffLabel"]}
                    aria-hidden="true"
                  >
                    {label}
                  </text>
                </g>
              );
            })}
          </Group>
        </svg>
      </div>
      <figcaption className={styles["muted"]}>
        {`Across: cost per run, from $0. Up: score on ${detail.labels.check} (${lower ? "lower" : "higher"} is better)${yDomain[0] > 0 ? `, the axis starting at ${yDomain[0].toFixed(decimals)}` : ""}.${marks.some((m) => !m.passed) ? " Squares did not pass (rejected by the rules, crashed or turned down by you)." : ""}`}
        {caption !== null && <span data-live-caption="">{` ${caption}`}</span>}
      </figcaption>
    </figure>
  );
}
