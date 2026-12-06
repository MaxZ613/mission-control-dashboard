import { useQuery } from "@tanstack/react-query";
import type { AgentsUsage } from "@/api/agents";
import { launchesQuery } from "@/agents/jobs/api";
import { money } from "@/lib/format";
import { useLoops } from "@/loops/api";
import { useCardSettings } from "../card";
import { Private } from "../privacy";
import type { WidgetProps } from "../types";
import {
  aiSpendSettingsSchema,
  LAUNCHES_CAP,
  launchedSpend,
  limitState,
  limitText,
  loopSpend,
  plural,
  STATE_WORDS,
  WINDOW_NAME,
  WINDOW_PHRASE,
  windowSince,
  windowSpend,
  type AiSpendSettings,
  type Launched,
  type Spend,
  type SpendWindow,
} from "./spend";
import styles from "./AiSpend.module.css";

/*
 * C8: AI spend and limits. Today's and the last 7 days' cost (the collected usage, every agent kind) against the limits
 * saved with this card. When the server hides amounts (privacy full) the card says "amount hidden" and gives no limit
 * state: it has no amount to compare (a served under / close / over answer is a backend request).
 */

export const PARTS_NOTE =
  "Launched runs and loops are part of the totals above, not added to them. A loop's spend since it started can go back before the last 7 days.";
export const NO_LIMIT_HINT =
  "Set a daily or weekly limit in this card's settings (the gear). Limits are saved with this card, not in the app's settings.";
const PARTS_INTERVAL_MS = 30_000;
const CAVEAT = " Some usage has no price, so it may be more.";

const WINDOWS: readonly SpendWindow[] = ["today", "week"];

function limitOf(limits: AiSpendSettings, window: SpendWindow): number | undefined {
  return window === "today" ? limits.daily : limits.weekly;
}

/** The sentence under a shown total: where it stands against its limit. */
function LimitLine({ window, limit, spend }: { window: SpendWindow; limit: number; spend: Spend }) {
  const state = limitState(spend, limit);
  if (state === "unknown")
    return (
      <p className={styles["line"]}>
        No price for this usage yet, so it can't be checked against your{" "}
        <Private level="amounts">{limitText(limit)}</Private> limit.
      </p>
    );
  const caveat = state === "under" && !spend.complete ? CAVEAT : "";
  return (
    <p className={styles["line"]} data-state={state}>
      {spend.complete ? "" : "at least "}
      <span className="mono">
        <Private level="amounts">{money(spend.usd ?? 0)}</Private>
      </span>{" "}
      of{" "}
      <span className="mono">
        <Private level="amounts">{limitText(limit)}</Private>
      </span>{" "}
      {WINDOW_PHRASE[window]}: {STATE_WORDS[state]}.{caveat}
    </p>
  );
}

/** "$1.20 started today (2 runs)", "at least $1.20 started today (3 runs, 1 without a price)". */
function LaunchedPart({ part, phrase }: { part: Launched; phrase: string }) {
  const floor = part.capped || part.priced < part.runs;
  const unpriced = part.runs - part.priced;
  return (
    <>
      {floor ? "at least " : ""}
      <span className="mono">
        <Private level="amounts">{money(part.usd)}</Private>
      </span>{" "}
      {phrase} ({part.capped ? "at least " : ""}
      {plural(part.runs, "run")}
      {unpriced > 0 ? `, ${unpriced.toLocaleString("en-US")} without a price` : ""})
    </>
  );
}

function Parts({ privacy, usage }: { privacy: WidgetProps["privacy"]; usage: AgentsUsage }) {
  const launches = useQuery({ ...launchesQuery(privacy), refetchInterval: PARTS_INTERVAL_MS, retry: false });
  const loops = useLoops(privacy);
  const list = launches.data?.launches ?? [];
  const today = launchedSpend(list, windowSince(usage, "today"));
  const week = launchedSpend(list, windowSince(usage, "week"));
  const live = loopSpend(loops.data?.loops ?? []);
  return (
    <div className={styles["parts"]}>
      <ul className={styles["partList"]} aria-label="Parts of the totals">
        <li>
          {launches.isError ? (
            "Launched agent runs: not available right now."
          ) : launches.isPending ? (
            "Launched agent runs: reading…"
          ) : week.runs === 0 ? (
            week.capped ? (
              `No launched agent runs among the newest ${String(LAUNCHES_CAP)} launches.`
            ) : (
              "No launched agent runs in the last 7 days."
            )
          ) : (
            <>
              Launched agent runs: <LaunchedPart part={today} phrase="started today" />,{" "}
              <LaunchedPart part={week} phrase="started in the last 7 days" />.
              {week.capped ? ` Counted from the newest ${String(LAUNCHES_CAP)} launches only.` : ""}
            </>
          )}
        </li>
        <li>
          {loops.isError ? (
            "Loops: not available right now."
          ) : loops.isPending ? (
            "Loops: reading…"
          ) : live.loops === 0 ? (
            "No loop is running."
          ) : (
            <>
              Running loops:{" "}
              <span className="mono">
                <Private level="amounts">{money(live.usd)}</Private>
              </span>{" "}
              spent since they started ({plural(live.loops, "loop")}).
            </>
          )}
        </li>
      </ul>
      <p className={styles["note"]}>{PARTS_NOTE}</p>
    </div>
  );
}

export function AiSpendBody({ source, privacy }: WidgetProps<"agents-usage">) {
  const settings = useCardSettings("ai-spend", aiSpendSettingsSchema);
  const limits: AiSpendSettings = settings.status === "ok" ? settings.value : {};
  const shown: Record<SpendWindow, Spend> = {
    today: windowSpend(source.data, "today"),
    week: windowSpend(source.data, "week"),
  };
  // the server's own word: it hid the amounts (or answered at full, where an empty window carries no mask flag)
  const hidden = shown.today.masked || shown.week.masked || source.data.privacy === "full";
  const anyLimit = limits.daily !== undefined || limits.weekly !== undefined;

  return (
    <div className={styles["body"]}>
      {WINDOWS.map((window) => {
        const spend = shown[window];
        const limit = limitOf(limits, window);
        return (
          <section key={window} className={styles["window"]} aria-label={WINDOW_NAME[window]}>
            <div className={styles["head"]}>
              <span>{WINDOW_NAME[window]}</span>
              {hidden ? (
                <span className={styles["muted"]}>amount hidden</span>
              ) : spend.usd === null ? (
                <span className={styles["muted"]}>no priced usage</span>
              ) : (
                <span>
                  {!spend.complete && <span className={styles["muted"]}>at least </span>}
                  <span className={`${styles["amount"] ?? ""} mono`}>
                    <Private level="amounts">{money(spend.usd)}</Private>
                  </span>
                </span>
              )}
            </div>
            {limit !== undefined && !hidden && <LimitLine window={window} limit={limit} spend={spend} />}
          </section>
        );
      })}
      {!anyLimit && settings.status !== "loading" && <p className={styles["note"]}>{NO_LIMIT_HINT}</p>}
      <Parts privacy={privacy} usage={source.data} />
    </div>
  );
}
