import { useId, useState, type ReactNode } from "react";
import type { PrivacyLevel } from "@/widgets/privacy";
import { useLineage, type LoopDetail } from "./api";
import { GoLivePanel } from "./GoLivePanel";
import { HygieneFold } from "./Hygiene";
import styles from "./loops.module.css";
import { ABPanel, SLICE_WORDS, SliceLines, TradeoffTable } from "./SlicesAB";
import { TradeoffChart } from "./TradeoffChart";
import {
  abLine,
  goLiveLine,
  liveSpot,
  looksLine,
  looksName,
  slicesLine,
  tradeoffLine,
  TRUST_WORDS,
  type PartLine,
} from "./trust";

/*
 * 5.2 UV (U2): the loop page's trust parts as one tidy set (summary level): going live (shadow, go-live, put back), the
 * looks at the unseen items, the weak spots (declared slices), A/B and the cost against score. Each is one fold: its
 * name and one summary line, always shown; its detail (the D3/D5/D6 panels as they were, the trade-off chart and its
 * table) opens on purpose. A part that asks the user something now (an approved version waiting to go live, a leftover
 * shadow test or A/B to end) opens by itself, and is never closed under the user's hands while they work in it. The
 * glance words for the same states are on the story card (trust.ts trustGlance). A part with nothing served is left
 * out; with none at all, the section is too.
 */

export type TrustPartId = "golive" | "looks" | "slices" | "ab" | "tradeoff";

function TrustFold({
  id,
  name,
  line,
  children,
}: {
  id: TrustPartId;
  name: string;
  line: PartLine;
  children: (nameId: string) => ReactNode;
}) {
  const nameId = useId();
  const [open, setOpen] = useState(line.needsUser);
  // a question arriving opens the fold; one going away never closes it (the user may be in the middle of it). React's
  // "adjust state when a prop changes", as agents/Fold.tsx does it (no effect, no extra render pass)
  const [asked, setAsked] = useState(line.needsUser);
  if (line.needsUser !== asked) {
    setAsked(line.needsUser);
    if (line.needsUser) setOpen(true);
  }
  return (
    <li className={styles["trustPart"]} data-trust-part={id}>
      <details
        className={styles["tryFold"]}
        open={open}
        onToggle={(e) => {
          setOpen(e.currentTarget.open);
        }}
      >
        <summary className={styles["trustSummary"]}>
          <span className={styles["trustName"]} id={nameId}>
            {name}
          </span>
          <span
            className={styles["trustLine"]}
            data-trust-line=""
            data-needs-user={line.needsUser || undefined}
          >
            {line.text}
          </span>
        </summary>
        <div className={styles["trustBody"]}>{children(nameId)}</div>
      </details>
    </li>
  );
}

export function TrustSection({ detail, privacy }: { detail: LoopDetail; privacy: PrivacyLevel }) {
  const headId = useId();
  const repo = detail.promotion?.repo ?? null;
  // the same query (and answer) as the history section: the record says which version is live
  const lineage = useLineage(repo, privacy, detail.status !== "stopped").data;
  const live = liveSpot(lineage, detail.run_id);
  const { promotion, ab, hygiene, tradeoff } = detail;
  const slices = slicesLine(detail, detail.labels);
  const costs = tradeoffLine(tradeoff);
  if (promotion === null && ab === null && hygiene === null && slices === null && costs === null) return null;
  return (
    <section aria-labelledby={headId} data-trust="">
      <h4 id={headId} className={styles["subhead"]}>
        {TRUST_WORDS.heading}
      </h4>
      <ul className={styles["trustList"]}>
        {promotion !== null && (
          <TrustFold id="golive" name={TRUST_WORDS.names.golive} line={goLiveLine(promotion)}>
            {(nameId) => (
              <GoLivePanel
                promotion={promotion}
                runId={detail.run_id}
                privacy={privacy}
                labelledBy={nameId}
                nounPlural={detail.loop.noun_plural}
              />
            )}
          </TrustFold>
        )}
        {hygiene !== null && (
          <TrustFold
            id="looks"
            name={looksName(detail.labels.unseen)}
            line={looksLine(hygiene, detail.labels.unseen)}
          >
            {() => (
              <>
                <p className={styles["muted"]}>
                  {`Every score on the ${detail.labels.unseen} is a look; too many looks and the loop starts to fit them, so a fresh set is asked for.`}
                </p>
                {/* the segments' fold, or (one data version so far) the warning points it holds */}
                {hygiene.segments.length > 0 ? (
                  <HygieneFold detail={detail} />
                ) : (
                  <p className={styles["muted"]}>
                    {`Warns at ${String(hygiene.warn_at)} looks and asks for a fresh set at ${String(hygiene.fresh_at)}${hygiene.overridden ? " (set in the loop's settings)" : ` (sized to the ${String(hygiene.unseen)} ${detail.labels.unseen})`}.`}
                  </p>
                )}
              </>
            )}
          </TrustFold>
        )}
        {slices !== null && (
          <TrustFold id="slices" name={TRUST_WORDS.names.slices} line={slices}>
            {() => <SliceLines detail={detail} />}
          </TrustFold>
        )}
        {ab !== null && promotion !== null && (
          <TrustFold id="ab" name={TRUST_WORDS.names.ab} line={abLine(ab, detail.labels)}>
            {(nameId) => (
              <ABPanel
                ab={ab}
                repo={promotion.repo}
                runId={detail.run_id}
                privacy={privacy}
                labelledBy={nameId}
                labels={detail.labels}
              />
            )}
          </TrustFold>
        )}
        {costs !== null && tradeoff !== null && (
          <TrustFold id="tradeoff" name={TRUST_WORDS.names.tradeoff} line={costs}>
            {() => (
              <>
                <p className={styles["muted"]}>{SLICE_WORDS.share(tradeoff.share)}</p>
                <TradeoffChart detail={detail} tradeoff={tradeoff} live={live} />
                <TradeoffTable detail={detail} />
              </>
            )}
          </TrustFold>
        )}
      </ul>
    </section>
  );
}
