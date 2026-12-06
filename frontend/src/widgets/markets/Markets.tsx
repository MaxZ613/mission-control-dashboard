import { marketsSettingsSchema, type Finance } from "@/api/schemas";
import { AnimatedNumber, Sparkline, useWidth, type SparkPoint, type SparkTip } from "@/charts";
import { MINUS, clockTime, money, signedPercent } from "@/lib/format";
import { changeTone } from "@/lib/tone";
import { Chip, StatusPill, Tooltip } from "@/ui";
import { useCardSettings } from "../card";
import { isMasked, Private, usePrivacy } from "../privacy";
import { asStringList } from "../settings/values";
import type { WidgetProps } from "../types";
import styles from "./Markets.module.css";

type Ticker = Finance["tickers"][string];

/** "Today", or "2 days" when a ticker's history spans two days (the market is closed: backend plan §5). */
export function marketsMeta(data: Finance): string {
  return Object.values(data.tickers).some((t) => t.history_period === "2d") ? "2 days" : "Today";
}

/** `+$1.23` / `−$0.40`: the dollar change, signed like the percent. Zero is unsigned. */
export function signedMoney(n: number): string {
  if (!Number.isFinite(n)) return money(n);
  const text = money(Math.abs(n));
  if (text === "$0.00") return text;
  return `${n < 0 ? MINUS : "+"}${text}`;
}

/**
 * What the market line's tooltip shows for a point: the price and the change from the first point (signed money and
 * percent, in the row's tones) and the local time (with the weekday over two days). At the `amounts` privacy level
 * there is no price and no dollar change, only the percent, as the row's own chip.
 */
export function pointTip(
  point: SparkPoint,
  period: Ticker["history_period"],
  hideAmounts: boolean,
): SparkTip {
  const change = point.value - point.first;
  const pct = point.first === 0 ? 0 : (change / point.first) * 100;
  const tone = changeTone(change);
  const when = point.time === null ? null : clockTime(point.time, period === "2d");
  const percent = signedPercent(pct);
  const text = [
    hideAmounts ? null : money(point.value),
    hideAmounts ? percent : `${signedMoney(change)}, ${percent}`,
    when,
  ]
    .filter((part) => part !== null)
    .join(", ");
  const content = (
    <>
      {!hideAmounts && <span className={`${styles["tipPrice"] ?? ""} mono`}>{money(point.value)}</span>}
      <span className={styles["tipChange"]}>
        {!hideAmounts && <span className="mono">{signedMoney(change)}</span>}
        <Chip className="mono" tone={tone}>
          {percent}
        </Chip>
      </span>
      {when !== null && <span className={styles["tipTime"]}>{when}</span>}
    </>
  );
  return { content, text };
}

function TickerRow({ ticker, index }: { ticker: Ticker; index: number }) {
  const tone = changeTone(ticker.change);
  const up = tone === "green";
  const privacy = usePrivacy();
  const masked = isMasked("names", privacy);
  const hideAmounts = isMasked("amounts", privacy);
  const [lineRef, lineWidth] = useWidth<HTMLDivElement>(88); // the line widens with the card
  return (
    <li className={styles["row"]}>
      <div className={styles["id"]}>
        <Tooltip content={<Private level="names">{ticker.name}</Private>}>
          <button
            type="button"
            className={styles["symbol"]}
            {...(masked ? { "aria-label": `Ticker ${String(index + 1)} details` } : {})}
          >
            <Private level="names">{ticker.symbol}</Private>
          </button>
        </Tooltip>
        {ticker.stale && <StatusPill tone="warn">Stale</StatusPill>}
      </div>
      <div ref={lineRef} className={styles["line"]}>
        <Sparkline
          points={ticker.history}
          width={lineWidth}
          height={32}
          area
          color={tone}
          aria-label={`Price history, ${String(ticker.history.length)} points, ${up ? "up" : "down"}`}
          interactive={{
            times: ticker.history_times,
            tip: (point) => pointTip(point, ticker.history_period, hideAmounts),
          }}
        />
      </div>
      <div className={styles["values"]}>
        <span className={`${styles["price"] ?? ""} mono`}>
          <AnimatedNumber value={ticker.price} format={money} mask="amounts" />
        </span>
        <span className={styles["change"]}>
          <span className="mono">
            <AnimatedNumber value={ticker.change} format={signedMoney} mask="amounts" />
          </span>
          <Chip className="mono" tone={tone}>
            {signedPercent(ticker.change_pct)}
          </Chip>
        </span>
      </div>
    </li>
  );
}

/** The symbols a card follows, in its order, as rows or notes: what the payload has, what it could not get, what the backend does not track. */
export function splitSymbols(data: Finance, wanted: readonly string[] | null) {
  if (wanted === null) {
    return {
      rows: Object.values(data.tickers),
      missing: Object.entries(data.unavailable),
      capped: [],
      pending: [],
    };
  }
  const rows: Ticker[] = [];
  const missing: [string, string][] = [];
  const capped: string[] = [];
  const pending: string[] = [];
  for (const symbol of wanted) {
    const ticker = data.tickers[symbol];
    const reason = data.unavailable[symbol];
    if (ticker !== undefined) rows.push(ticker);
    else if (reason !== undefined) missing.push([symbol, reason]);
    else if (data.capped?.includes(symbol) === true) capped.push(symbol);
    else pending.push(symbol);
  }
  return { rows, missing, capped, pending };
}

export function MarketsBody({ source }: WidgetProps<"finance">) {
  const card = useCardSettings("markets", marketsSettingsSchema);
  if (card.status === "loading") return <div className={styles["body"]} aria-busy="true" />;
  // No card (the widget on its own) or settings that cannot be read: everything the payload holds, as in stage 1.
  const wanted = card.status === "ok" ? asStringList(card.value["symbols"]) : null;
  const { rows, missing, capped, pending } = splitSymbols(source.data, wanted);
  if (rows.length === 0 && missing.length === 0 && capped.length === 0 && pending.length === 0)
    return <p className={styles["empty"]}>No symbols tracked</p>;
  return (
    <div className={styles["body"]}>
      {rows.length > 0 && (
        <ul className={styles["list"]} aria-label="Tickers">
          {rows.map((ticker, index) => (
            <TickerRow key={ticker.symbol} ticker={ticker} index={index} />
          ))}
        </ul>
      )}
      {missing.length > 0 && (
        <ul className={styles["missing"]} aria-label="Unavailable symbols">
          {missing.map(([symbol, reason]) => (
            <li key={symbol}>
              <Private level="names">{symbol}</Private>: <Private level="names">{reason}</Private>
            </li>
          ))}
        </ul>
      )}
      {capped.length > 0 && (
        <p className={styles["note"]} role="note">
          Not tracked: too many symbols (<Private level="names">{capped.join(", ")}</Private>)
        </p>
      )}
      {pending.length > 0 && (
        <p className={styles["note"]}>
          Waiting for data on {String(pending.length)} {pending.length === 1 ? "symbol" : "symbols"}…
        </p>
      )}
    </div>
  );
}
