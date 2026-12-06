import { money, signedPercent } from "@/lib/format";
import { Private } from "../privacy";
import type { WidgetProps } from "../types";

/**
 * The example widget's body: a row per ticker (a name and a price, so both privacy kinds show). It reads only through
 * `source` (the Panel did the loading, unavailable and stale states) and masks only through `<Private>`.
 */
export function ExampleBody({ source }: WidgetProps<"finance">) {
  const tickers = Object.values(source.data.tickers);
  return (
    <ul style={{ listStyle: "none", margin: 0, padding: 0, display: "grid", gap: 8 }}>
      {tickers.map((ticker) => (
        <li key={ticker.symbol} style={{ display: "flex", justifyContent: "space-between", gap: 12 }}>
          <span>
            <Private level="names">{ticker.symbol}</Private>
          </span>
          <span className="mono">
            <Private level="amounts">{money(ticker.price)}</Private> {signedPercent(ticker.change_pct)}
          </span>
        </li>
      ))}
    </ul>
  );
}
