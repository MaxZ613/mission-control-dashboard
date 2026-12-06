import { ApiError } from "@/api/client";
import { useLoop, useLoops, type LoopRow } from "./api";
import { useLoopNav } from "./LoopsSection";
import styles from "./loops.module.css";
import { PromotionCard } from "./PromotionCard";
import { cardLoopText } from "./tasks";
import type { PrivacyLevel } from "@/widgets/privacy";

/*
 * Plan §8.2: the promotion cards in Needs you (the attention list's hook-in). The loops with a card waiting, each card
 * read from its loop's view model so the numbers are the loop page's own; "Open loop" opens it on the Agents page (shown
 * only there: from the Grid it would need a shell hook to switch pages, a request in the report).
 * C5b also lists pending cards in the attention answer "as their own kind"; until that kind's shape is settled this reads
 * the loop routes (see the report: the planner picks one source so a card never shows twice).
 */

export const LOOP_CARDS_HEADING = "Loops waiting for your OK";
/** Said instead of "all clear" when the loops could not be read (planner review L-d): a card may be waiting. */
export const LOOPS_UNCHECKED_TEXT = "The loops could not be checked, so a loop may be waiting for your OK.";

export interface WaitingLoops {
  rows: LoopRow[];
  /** the loops list failed (a 404 is a server without loop routes yet: no loops, not a failure) */
  failed: boolean;
}

/** The loops with a promotion card waiting (the list route's own field), and whether the list could be read. */
export function useWaitingLoops(privacy: PrivacyLevel): WaitingLoops {
  const loops = useLoops(privacy);
  const absent = loops.error instanceof ApiError && loops.error.status === 404;
  return {
    rows: (loops.data?.loops ?? []).filter((r) => r.pending_version !== null),
    failed: loops.isError && loops.data === undefined && !absent,
  };
}

export function NeedsYouLoops({ waiting, privacy }: { waiting: WaitingLoops; privacy: PrivacyLevel }) {
  if (waiting.rows.length === 0)
    return waiting.failed ? (
      <p role="status" className={styles["muted"]} data-loops-unchecked="">
        {LOOPS_UNCHECKED_TEXT}
      </p>
    ) : null;
  return (
    <div data-loop-cards="">
      <h3 className={styles["subhead"]}>{LOOP_CARDS_HEADING}</h3>
      <div className={styles["stack"]}>
        {waiting.rows.map((row) => (
          <WaitingCard key={row.run_id} row={row} privacy={privacy} />
        ))}
      </div>
    </div>
  );
}

function WaitingCard({ row, privacy }: { row: LoopRow; privacy: PrivacyLevel }) {
  const detail = useLoop(row.run_id, privacy, 15_000).data;
  const show = useLoopNav((s) => s.show);
  const canOpen = useLoopNav((s) => s.mounted > 0); // a Loops card on screen (the Agents page), else no Open loop
  if (detail?.card === undefined || detail.card === null) return null;
  return (
    <PromotionCard
      key={detail.card.id} // a replaced card is a new card: its dialog and status never carry over
      detail={detail}
      card={detail.card}
      privacy={privacy}
      headingLevel={4}
      loopLine={cardLoopText(detail)}
      onOpenLoop={
        canOpen
          ? () => {
              show(row.run_id);
            }
          : undefined
      }
    />
  );
}
