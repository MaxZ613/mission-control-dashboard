import { createContext, useContext } from "react";
import type { z } from "zod";
import { useWidgetSettings } from "@/api/widgetSettings";
import type { LayoutItem } from "@/layout/schema";
import { parseOwnSettings, type Draft } from "./settings/values";

/** The card a widget is drawn in: its layout and its item (instance id and per-card settings). */
export interface CardInfo {
  layoutId: string;
  item: LayoutItem;
}

/** Set around every card by the dashboard; absent for a widget drawn on its own (the gallery, a test). */
export const CardContext = createContext<CardInfo | null>(null);

export const useCard = (): CardInfo | null => useContext(CardContext);

export type CardSettings =
  /** Not on a layout: nothing to filter by (the widget shows everything it is given, as in stage 1). */
  | { status: "none"; value: null; own: false }
  | { status: "loading"; value: null; own: false }
  | { status: "error"; value: null; own: false }
  | { status: "ok"; value: Draft; own: boolean };

/**
 * The settings a card shows: its own (`item.settings`, when they pass the widget's schema), else the type-level settings
 * (the defaults a card without settings uses: `GET /api/widget-settings`, fetched only when a card needs them). `own` says
 * which. `enabled: false` holds back the type-level fetch (a hook that runs before the card has data). A widget that is not on a layout (no context) gets `none`. Never throws: an unreadable value is `error`.
 */
export function useCardSettings(id: string, schema: z.ZodType, enabled = true): CardSettings {
  const card = useCard();
  const own = card?.item.settings === undefined ? null : parseOwnSettings(schema, card.item.settings);
  const typeLevel = useWidgetSettings(id, schema, enabled && card !== null && own?.success !== true);
  if (card === null) return { status: "none", value: null, own: false };
  if (own?.success === true) return { status: "ok", value: own.data, own: true };
  if (typeLevel.status === "ok") return { status: "ok", value: typeLevel.value as Draft, own: false };
  return { status: typeLevel.status, value: null, own: false };
}
