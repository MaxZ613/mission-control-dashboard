import type { LoopDetail } from "./api";
import styles from "./loops.module.css";
import { segmentText } from "./words";

/*
 * 5.2 D6 (plan §9): unseen-set hygiene on the loop page. Summary level (5.2 UV): the look-warning line is the trust
 * section's "Looks at the unseen items" summary (trust.ts looksLine; TrustParts.tsx). Detail level: the dataset's segments in a
 * fold, each with its looks at the unseen items and, after a re-export, the former unseen items that moved and the looks
 * they carried (or "not reported"). Counts and fixed labels only, the same at every privacy level. "Fresh set needed"
 * blocks nothing: the advice list and the go-live card say it.
 */

export function HygieneFold({ detail }: { detail: LoopDetail }) {
  const hygiene = detail.hygiene;
  if (hygiene === null || hygiene.segments.length === 0) return null;
  return (
    <details className={styles["details"]} data-fold="hygiene-segments">
      <summary>Looks per data version</summary>
      <p className={styles["muted"]}>
        {`Warns at ${String(hygiene.warn_at)} looks and asks for a fresh set at ${String(hygiene.fresh_at)}${hygiene.overridden ? " (set in the loop's settings)" : ` (sized to the ${String(hygiene.unseen)} ${detail.labels.unseen})`}.`}
      </p>
      <ul className={styles["list"]}>
        {hygiene.segments.map((seg) => (
          <li key={seg.segment} data-segment={seg.segment}>
            {segmentText(seg, detail.loop.noun, detail.loop.noun_plural, detail.labels)}
          </li>
        ))}
      </ul>
    </details>
  );
}
