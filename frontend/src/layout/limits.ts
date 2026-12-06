import { locationKey } from "@/lib/locationKey";
import { marketsSettingsSchema, weatherSettingsSchema } from "@/api/schemas";
import { parseOwnSettings } from "@/widgets/settings/values";
import { savableLayouts } from "./manage";
import type { Layout, LayoutItem } from "./schema";

/** The caps the backend enforces on what it fetches (`core/union.py`); the dialog refuses a change that would pass them. */
export const MAX_FINANCE_SYMBOLS = 16;
export const MAX_WEATHER_LOCATIONS = 4;

/** What a card of each limited widget follows when it holds nothing of its own. */
export interface TypeLevel {
  markets: readonly string[];
  weather: { latitude: number; longitude: number } | null;
}

/** The symbols one Markets card follows: its own settings when valid, else the type-level default. */
export function cardSymbols(item: LayoutItem, typeLevel: TypeLevel): readonly string[] {
  const own = item.settings === undefined ? null : parseOwnSettings(marketsSettingsSchema, item.settings);
  return own?.success === true ? marketsSettingsSchema.parse(item.settings).symbols : typeLevel.markets;
}

/** The key of the place one Weather card shows (its own, else the default's), or null when neither is known. */
export function cardPlaceKey(item: LayoutItem, typeLevel: TypeLevel): string | null {
  const own = item.settings === undefined ? null : parseOwnSettings(weatherSettingsSchema, item.settings);
  if (own?.success === true) {
    const { location } = weatherSettingsSchema.parse(item.settings);
    return locationKey(location.latitude, location.longitude);
  }
  const fallback = typeLevel.weather;
  return fallback === null ? null : locationKey(fallback.latitude, fallback.longitude);
}

/**
 * The layouts the backend will hold after a save: the ones that are saved (yours and edited presets), plus `extra` (the
 * layout a card is changed in, which becomes saved by the change).
 */
function backendLayouts(layouts: readonly Layout[], extra: Layout): Layout[] {
  const held = savableLayouts(layouts).filter((layout) => layout.id !== extra.id);
  return [...held, extra];
}

/**
 * The sentence to show instead of saving when giving card `itemId` of `layoutId` the settings `next` would take the
 * dashboard past a cap (16 symbols across all Markets cards, 4 places across all Weather cards), or null when it fits.
 * Mirrors the backend's union (all saved layouts; a card without settings follows the default), so what passes here is
 * what the backend fetches in full.
 */
export function limitMessage(
  layouts: readonly Layout[],
  layoutId: string,
  itemId: string,
  widget: string,
  next: unknown,
  typeLevel: TypeLevel,
): string | null {
  const layout = layouts.find((candidate) => candidate.id === layoutId);
  if (layout === undefined) return null;
  const changed: Layout = {
    ...layout,
    items: layout.items.map((item) =>
      item.id === itemId ? { ...item, settings: next as Record<string, unknown> } : item,
    ),
  };
  const cardsOf = (list: readonly Layout[]) =>
    list.flatMap((candidate) => candidate.items.filter((item) => item.widget === widget));
  const cards = cardsOf(backendLayouts(layouts, changed));
  const before = cardsOf(backendLayouts(layouts, layout));
  // A change that does not add anything is always allowed (a dashboard already over a cap can be brought down card by card).
  if (widget === "markets") {
    const symbols = new Set(cards.flatMap((item) => cardSymbols(item, typeLevel)));
    const was = new Set(before.flatMap((item) => cardSymbols(item, typeLevel)));
    return symbols.size > MAX_FINANCE_SYMBOLS && symbols.size > was.size
      ? `Too many symbols: the dashboard follows at most ${String(MAX_FINANCE_SYMBOLS)} different symbols across all your Markets cards (this would make ${String(symbols.size)}). Remove some symbols here or on another card.`
      : null;
  }
  if (widget === "weather") {
    const places = new Set(cards.map((item) => cardPlaceKey(item, typeLevel)).filter((key) => key !== null));
    const was = new Set(before.map((item) => cardPlaceKey(item, typeLevel)).filter((key) => key !== null));
    return places.size > MAX_WEATHER_LOCATIONS && places.size > was.size
      ? `Too many places: the dashboard follows at most ${String(MAX_WEATHER_LOCATIONS)} different places across all your Weather cards (this would make ${String(places.size)}). Use a place another card already shows, or change one of those.`
      : null;
  }
  return null;
}

/** The type-level settings (`GET /api/widget-settings`, by widget id) as the limits need them; an unreadable one is left out. */
export function toTypeLevel(settings: Record<string, unknown> | undefined): TypeLevel {
  const markets = marketsSettingsSchema.safeParse(settings?.["markets"]);
  const weather = weatherSettingsSchema.safeParse(settings?.["weather"]);
  return {
    markets: markets.success ? markets.data.symbols : [],
    weather: weather.success ? weather.data.location : null,
  };
}
