import { ApiError, getJson } from "@/api/client";
import { marketsSettingsSchema, MAX_SYMBOLS, tickerSchema } from "@/api/schemas";
import { defineWidget } from "../types";
import { MarketsBody, marketsMeta } from "./Markets";

/** Looks a symbol up on the backend (`GET /api/finance/<symbol>` fetches any valid symbol live). */
export async function checkSymbol(symbol: string, signal: AbortSignal): Promise<string | null> {
  try {
    await getJson(`/api/finance/${encodeURIComponent(symbol)}`, tickerSchema, { signal });
    return null;
  } catch (error: unknown) {
    if (error instanceof ApiError && error.status === 404) return "Couldn't find that symbol";
    throw error;
  }
}

export default defineWidget({
  id: "markets",
  title: "Markets",
  category: "markets-news",
  description: "Prices and daily change for the symbols you follow",
  sources: ["finance"],
  defaultSize: { w: 4, h: 4 },
  minSize: { w: 3, h: 3 },
  privacy: "names+amounts",
  Component: MarketsBody,
  meta: marketsMeta,
  settings: {
    schema: marketsSettingsSchema,
    fields: [
      { kind: "symbolList", key: "symbols", label: "Symbols", max: MAX_SYMBOLS, validate: checkSymbol },
    ],
  },
});
