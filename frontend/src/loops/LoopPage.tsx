import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useRef, useState } from "react";
import { launchProblem } from "@/agents/LaunchDialog";
import { Button } from "@/ui";
import type { PrivacyLevel } from "@/widgets/privacy";
import { afterLoopChange, stopLoop, useLoop, type FeedLine, type LoopDetail } from "./api";
import { feedKind, foldFeed } from "./feedFold";
import { LoopChart } from "./LoopChart";
import { LoopHistory } from "./LoopHistory";
import styles from "./loops.module.css";
import { AdviceList, CeilingLines } from "./OuterLoop";
import { PromotionCard } from "./PromotionCard";
import { doingWithGlance, needsWithGlance, trustGlance } from "./trust";
import { TrustSection } from "./TrustParts";
import {
  agoText,
  bestOfLines,
  DETAIL_WORDS,
  headroomText,
  judgedText,
  moneyText,
  rejectReason,
  scoreText,
  repeatsText,
  setupKind,
  setupLine,
  storyLines,
  streakText,
  tryLine,
} from "./words";

/*
 * Plan §8.1: the loop page (Agents page → Loops → a loop). The four-line story card, the chart, the promotion card (and
 * the superseded ones), best of N in words, RG's smallest visible gain (in the story), headroom warning and runs per
 * candidate, the activity feed in sentences (newest first; ids, hashes and gate codes only
 * in each line's details fold), the Stop button (a signed window request, confirmed in one line) and the notice when the
 * loop repo's ref disagrees with the dashboard's own state.
 */

/** C9 E-6: a failed refresh keeps the loop as last read, with this small notice (the Loops list says the same). */
export const LOOP_STALE_TEXT = "Could not refresh: showing the loop as last read.";

/** D9 P-5: the fold under the story card's short "Smallest visible gain". */
export const GAIN_FOLD_TEXT = "How this is worked out";

export const MIRROR_TEXT =
  "The loop's own copy of which version is active does not match the dashboard. The dashboard's record is the one in use.";

/** A feed line's kind (moved to feedFold.ts in 5.2 LX2; still exported here for its callers). */
export { feedKind } from "./feedFold";

export function LoopPage({
  runId,
  privacy,
  onBack,
  now = () => Date.now() / 1000,
  onStartFrom,
}: {
  runId: string;
  privacy: PrivacyLevel;
  onBack: () => void;
  /** the clock in seconds (the feed's times are the runner's seconds) */
  now?: () => number;
  /** 5.2 U1: opens guided setup on this repo with the live version as the start */
  onStartFrom?: (repo: string) => void;
}) {
  const query = useLoop(runId, privacy);
  const title = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    title.current?.focus();
  }, [runId]);
  const detail = query.data;
  return (
    <div className={styles["stack"]} data-loop-page="">
      <Button className={styles["back"] ?? ""} onClick={onBack}>
        ← All loops
      </Button>
      <h3 ref={title} tabIndex={-1} className={styles["pageTitle"]}>
        {/* C9 U-15: titled by the goal; by the name when the goal is not served (planned at privacy semi and full) */}
        {detail === undefined ? "Loop" : (detail.loop.goal ?? `Loop: ${detail.loop.name}`)}
      </h3>
      {detail !== undefined && query.isError && (
        <p role="status" className={styles["muted"]} data-loop-stale="">
          {LOOP_STALE_TEXT}
        </p>
      )}
      {detail === undefined ? (
        query.isError ? (
          <p role="alert" className={styles["problem"]}>
            {launchProblem(query.error, "This loop could not be loaded.")}
          </p>
        ) : (
          <p className={styles["muted"]}>Loading the loop…</p>
        )
      ) : (
        <LoopBody detail={detail} privacy={privacy} now={now()} onStartFrom={onStartFrom} />
      )}
    </div>
  );
}

export function LoopBody({
  detail,
  privacy,
  now,
  onStartFrom,
}: {
  detail: LoopDetail;
  privacy: PrivacyLevel;
  now: number;
  /** 5.2 U1: the history's "Start a new run from version N" (absent: no start button) */
  onStartFrom?: ((repo: string) => void) | undefined;
}) {
  const story = storyLines(detail);
  const best = bestOfLines(detail);
  const headroom = headroomText(detail);
  const chartId = useId();
  // 5.2 UV: the trust parts' glance words, on the story's own lines (nothing new on the glance level otherwise)
  const glance = trustGlance(detail);
  return (
    <>
      <dl className={styles["story"]} aria-label="The loop's story">
        <dt>Improving</dt>
        <dd data-story="improving">{story.improving}</dd>
        <dt>{story.bestTitle}</dt>
        <dd data-story="best">{story.best}</dd>
        <dt>Doing now</dt>
        <dd data-story="now">{doingWithGlance(story.now, glance.doing)}</dd>
        <dt>Needs you</dt>
        <dd data-story="needs">{needsWithGlance(story.needs, glance.needs)}</dd>
        <dt>Smallest visible gain</dt>
        <dd data-story="gain">
          {/* D9 P-5: the short line at a glance (one line at 360 px); how it is worked out folds under it */}
          {story.gainShort === null ? (
            story.gain
          ) : (
            <>
              <span data-gain-short="">{story.gainShort}</span>
              <details className={styles["gainFold"]} data-fold="gain">
                <summary>{GAIN_FOLD_TEXT}</summary>
                <p className={styles["muted"]} data-gain-text="">
                  {story.gain}
                </p>
              </details>
            </>
          )}
        </dd>
      </dl>
      {headroom !== null && (
        <p data-headroom="" className={styles["notice"]}>
          {headroom}
        </p>
      )}
      <AdviceList detail={detail} />
      <p data-repeats="" className={styles["muted"]}>
        {repeatsText(detail.repeats, detail.labels)}
      </p>
      {detail.ref_mirror === "differs" && (
        <p role="status" className={styles["notice"]}>
          {MIRROR_TEXT}
        </p>
      )}
      {detail.card !== null && (
        <PromotionCard key={detail.card.id} detail={detail} card={detail.card} privacy={privacy} />
      )}
      <TrustSection detail={detail} privacy={privacy} />
      <StopControl detail={detail} />
      <section aria-labelledby={chartId}>
        <h4 id={chartId} className={styles["subhead"]}>
          Scores
        </h4>
        <LoopChart view={detail} segments={detail.hygiene?.segments ?? []} />
        <CeilingLines detail={detail} />
        <ChartTable detail={detail} />
      </section>
      <LoopHistory detail={detail} privacy={privacy} onStartFrom={onStartFrom} />
      <p className={styles["muted"]}>{streakText(detail)}</p>
      {best.length > 0 && (
        <section aria-label="Best of N">
          <h4 className={styles["subhead"]}>{`Best of ${String(detail.story.now.best_of)}`}</h4>
          <ul className={styles["list"]}>
            {best.map((line) => (
              <li key={line}>{line}</li>
            ))}
          </ul>
        </section>
      )}
      {detail.superseded.length > 0 && (
        <section aria-label="Earlier cards">
          <h4 className={styles["subhead"]}>Earlier cards</h4>
          <div className={styles["stack"]}>
            {detail.superseded.map((card) => (
              <PromotionCard key={card.id} detail={detail} card={card} privacy={privacy} headingLevel={4} />
            ))}
          </div>
        </section>
      )}
      <Feed detail={detail} now={now} />
    </>
  );
}

/** The chart's facts as a table (screen readers and the keyboard read it; the chart repeats it visually). */
function ChartTable({ detail }: { detail: LoopDetail }) {
  const { labels } = detail;
  const noun = detail.loop.noun;
  // the chart draws the average item score; a column for it only when it is not the main score (a pooled metric)
  const meanColumn = detail.chart.points.some(
    (p) => p.unseen_mean !== null && (p.unseen === null || scoreText(p.unseen) !== scoreText(p.unseen_mean)),
  );
  return (
    <details className={styles["details"]}>
      <summary>The scores as a table</summary>
      <table className={styles["table"]} aria-label="Scores per version">
        <thead>
          <tr>
            <th scope="col">Version</th>
            <th scope="col">{`On ${labels.practice}`}</th>
            <th scope="col">{`On ${labels.unseen}`}</th>
            {meanColumn && <th scope="col">{`Average per ${noun} on ${labels.unseen} (drawn)`}</th>}
            <th scope="col">Against the version it was judged with</th>
          </tr>
        </thead>
        <tbody>
          {detail.chart.points.map((p) => (
            <tr key={p.version}>
              <th scope="row">{String(p.version)}</th>
              <td className="mono">{p.practice === null ? "—" : scoreText(p.practice)}</td>
              <td className="mono">{p.unseen === null ? "—" : scoreText(p.unseen)}</td>
              {meanColumn && (
                <td className="mono">{p.unseen_mean === null ? "—" : scoreText(p.unseen_mean)}</td>
              )}
              <td data-judged={p.version}>{judgedText(p, rejectReason(detail, p.version))}</td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className={styles["muted"]}>
        {`Cost per try: ${detail.chart.cost_per_iteration.map((c) => `${c.iteration === 0 ? "setup" : `try ${String(c.iteration)}`} ${moneyText(c.usd)}`).join(", ")}`}
      </p>
    </details>
  );
}

/**
 * Stop: a signed window request (no Hello: stopping is safe), confirmed in one line. Exported for the Loops list's task
 * cards (s5-loops-list), which pass a list row: it needs only the run id and the status.
 */
export function StopControl({
  detail,
  describedBy,
}: {
  detail: Pick<LoopDetail, "run_id" | "status">;
  /** the ids describing the Stop… button (a task card has one per run; the loop page needs none) */
  describedBy?: string;
}) {
  const client = useQueryClient();
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [asked, setAsked] = useState(false);
  const textId = useId();
  if (detail.status === "stopped") return null;
  const stop = async () => {
    setBusy(true);
    setProblem(null);
    try {
      await stopLoop(detail.run_id);
      setAsked(true);
      setConfirming(false);
      await client.invalidateQueries({ predicate: afterLoopChange(detail.run_id) });
    } catch (error: unknown) {
      setProblem(launchProblem(error, "The loop could not be stopped. Try again."));
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className={styles["confirm"]}>
      {asked ? (
        <p role="status" className={styles["muted"]}>
          Stopping: the running step ends and nothing more starts.
        </p>
      ) : confirming ? (
        <>
          <span id={textId}>Stop this loop? The running step ends; what it found so far is kept.</span>
          <Button variant="primary" disabled={busy} aria-describedby={textId} onClick={() => void stop()}>
            {busy ? "Stopping…" : "Stop the loop"}
          </Button>
          <Button
            disabled={busy}
            onClick={() => {
              setConfirming(false);
            }}
          >
            Keep it running
          </Button>
        </>
      ) : (
        <Button
          aria-describedby={describedBy}
          onClick={() => {
            setConfirming(true);
          }}
        >
          Stop…
        </Button>
      )}
      {problem !== null && (
        <p role="alert" className={styles["problem"]}>
          {problem}
        </p>
      )}
    </div>
  );
}

/**
 * 5.2 LX2: the activity feed, folded by try (feedFold). Each try is one line (summary level: its number, version, check
 * score and outcome) that opens to the lines it is made of (detail level, newest first like the whole feed); run-level
 * lines and lines that join no try stay on their own, exactly as before.
 * 5.2 LX3: a run's setup (its start line and what came before its first try) folds the same way, one line per run.
 */
function Feed({ detail, now }: { detail: LoopDetail; now: number }) {
  const blocks = foldFeed(detail.feed);
  // a line's key (loose or in a try, review 2): its time and words (stable across polls, so an opened fold stays with its line), plus a count
  // for the rare same-second repeat
  const seen = new Map<string, number>();
  const keyOf = (line: FeedLine) => {
    const base = `l:${String(line.at)}:${line.text}`;
    const n = seen.get(base) ?? 0;
    seen.set(base, n + 1);
    return `${base}:${String(n)}`;
  };
  // fix round: the newest block's run is the latest run; only its tries take the view model's records and scores, and a
  // try's key names its run (two runs both have a try 1)
  const latestRun = blocks[0]?.run ?? 0;
  const tryKey = (run: number, iteration: number) =>
    keyOf({ at: run, text: `try ${String(iteration)}`, details: {} });
  return (
    <section aria-label="Activity">
      <h4 className={styles["subhead"]}>Activity, newest first</h4>
      {detail.feed.length === 0 ? (
        <p className={styles["muted"]}>Nothing has happened yet.</p>
      ) : (
        <ol className={styles["feed"]} aria-label="Activity, newest first">
          {blocks.map((block) =>
            block.kind === "line" ? (
              <FeedItem key={keyOf(block.line)} line={block.line} now={now} />
            ) : block.kind === "setup" ? (
              // LX3: a run's setup, one line that opens to its lines (the start at the bottom, as before)
              <li
                key={`setup:${String(block.run)}`}
                className={styles["feedLine"]}
                data-setup=""
                data-run={block.run}
              >
                <details className={styles["tryFold"]} data-fold="setup">
                  <summary className={styles["trySummary"]}>
                    <span
                      className={styles["feedText"]}
                      data-setup-text=""
                      data-kind={setupKind(block.lines)}
                    >
                      {setupLine(detail, block.lines, block.run === latestRun)}
                    </span>
                    <span className={styles["feedAt"]}>
                      {agoText(Math.max(0, now - (block.lines[0]?.at ?? now)))}
                    </span>
                  </summary>
                  <ol
                    className={styles["tryLines"]}
                    aria-label={
                      block.run === latestRun
                        ? "Run setup, newest first"
                        : "Run setup (earlier run), newest first"
                    }
                  >
                    {block.lines.map((line) => (
                      <FeedItem key={keyOf(line)} line={line} now={now} />
                    ))}
                  </ol>
                </details>
              </li>
            ) : (
              <li
                key={`t:${tryKey(block.run, block.iteration)}`}
                className={styles["feedLine"]}
                data-try={block.iteration}
                data-run={block.run}
              >
                <details className={styles["tryFold"]} data-fold="try">
                  <summary className={styles["trySummary"]}>
                    {(() => {
                      const summary = tryLine(detail, block.iteration, block.lines, block.run === latestRun);
                      return (
                        <span className={styles["feedText"]} data-try-text="" data-kind={summary.kind}>
                          {summary.text}
                        </span>
                      );
                    })()}
                    <span className={styles["feedAt"]}>
                      {agoText(Math.max(0, now - (block.lines[0]?.at ?? now)))}
                    </span>
                  </summary>
                  <ol
                    className={styles["tryLines"]}
                    aria-label={`Try ${String(block.iteration)}, newest first`}
                  >
                    {block.lines.map((line) => (
                      <FeedItem key={keyOf(line)} line={line} now={now} />
                    ))}
                  </ol>
                </details>
              </li>
            ),
          )}
        </ol>
      )}
    </section>
  );
}

/** One feed line as the runner wrote it, with its ids and codes in a details fold. */
function FeedItem({ line, now }: { line: FeedLine; now: number }) {
  const details = Object.entries(line.details);
  return (
    <li className={styles["feedLine"]}>
      <div className={styles["feedHead"]}>
        <span className={styles["feedText"]} data-kind={feedKind(line)}>
          {line.text}
        </span>
        <span className={styles["feedAt"]}>{agoText(Math.max(0, now - line.at))}</span>
      </div>
      {details.length > 0 && (
        <details className={styles["details"]} data-fold="feed-details">
          <summary>Details</summary>
          <dl className={styles["kv"]}>
            {details.map(([key, value]) => (
              <div key={key} style={{ display: "contents" }}>
                <dt>{DETAIL_WORDS[key] ?? key}</dt>
                <dd className="mono">{value === null ? "—" : String(value)}</dd>
              </div>
            ))}
          </dl>
        </details>
      )}
    </li>
  );
}
