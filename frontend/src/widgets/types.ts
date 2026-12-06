import type { ComponentType, ReactNode } from "react";
import type { z } from "zod";
import type { Source, SourceBodies, SourceKey } from "@/api/useSource";
import type { PrivacyLevel } from "./privacy";

export type { PrivacyLevel } from "./privacy";

/** What `useSource(key)` returns (plan §6). */
export type UseSourceResult<K extends SourceKey> = Source<SourceBodies[K]>;

/** A source that has data: the Panel only mounts the widget in this state, so `data` is never null. */
export type ReadySource<K extends SourceKey> = Omit<UseSourceResult<K>, "status" | "data"> & {
  status: "ok";
  data: SourceBodies[K];
};

export interface WidgetSize {
  /** Width in 12-column units (the grid span). */
  w: number;
  /** Height in rows (stage 2's grid uses it; stage 1 lets content decide). */
  h: number;
}

/**
 * What the Panel hands to a widget's body. `source` is the widget's FIRST source key (`sources[0]`), already past the
 * loading / unavailable states. A widget that reads a second key calls `useSource(key)` itself inside its Component
 * (hooks work anywhere inside it) and lists the key in `sources` so the definition says what it reads; the Panel's
 * loading, unavailable, stale and age follow the first key only (decision recorded in AUTHORING.md).
 */
export interface WidgetProps<K extends SourceKey = SourceKey> {
  source: ReadySource<K>;
  /** The current privacy level. Use `<Private>` / `maskName` / `maskAmount`; never branch on it for masking. */
  privacy: PrivacyLevel;
  size: WidgetSize;
}

/** One option of a `select` field. */
export interface SelectOption {
  value: string;
  label: string;
}

/**
 * One editable setting, as the generic settings dialog draws it (plan §5, "Widget settings"). `key` is the property of
 * the settings object the field edits. The union is small on purpose: add a kind only when a widget needs it, with a
 * renderer in `src/widgets/settings/fields` and a test.
 */
export type FieldSpec =
  | {
      kind: "symbolList";
      key: string;
      label: string;
      /** The most symbols the list may hold. */
      max: number;
      /** Checks a symbol before it is added: null when it is fine, else the sentence to show. */
      validate?: (symbol: string, signal: AbortSignal) => Promise<string | null>;
    }
  | { kind: "location"; key: string; label: string }
  | { kind: "text"; key: string; label: string; maxLength?: number; placeholder?: string }
  | { kind: "number"; key: string; label: string; min?: number; max?: number; step?: number }
  | { kind: "select"; key: string; label: string; options: readonly SelectOption[] }
  | { kind: "toggle"; key: string; label: string };

/**
 * What a widget lets the user change. Settings are held by the backend per widget id (`GET` / `PUT
 * /api/widget-settings`), so the widget's `id` is also its settings key. `schema` checks a draft (Save is disabled
 * while it fails) and must mirror the backend's model; `fields` say what the dialog draws, in order.
 */
export interface WidgetSettingsSpec {
  schema: z.ZodType;
  fields: readonly FieldSpec[];
  /**
   * C8: the settings live only on each card (the backend holds no type-level model for this id), so the card dialog
   * offers no "Set as default for new cards".
   */
  cardOnly?: boolean;
}

/** Plan §5.3: what a widget masks. */
export type WidgetPrivacy = "none" | "names" | "names+amounts";

/** wi-j4: the Add widget picker's tabs, in the order they show (after All). */
export const WIDGET_CATEGORIES = ["agents", "projects", "markets-news", "system"] as const;
export type WidgetCategory = (typeof WIDGET_CATEGORIES)[number];
/** The tab label of each category. */
export const CATEGORY_NAMES: Record<WidgetCategory, string> = {
  agents: "Agents",
  projects: "Projects",
  "markets-news": "Markets and news",
  system: "System",
};

export interface WidgetDefinition<K extends SourceKey = SourceKey> {
  /** "system", "weather", ...; stable (saved layouts use it) and equal to the widget's folder name. */
  id: string;
  title: string;
  /** One short sentence (at most 80 characters) the Add widget picker shows under the title, e.g. "CPU, memory, disk and network at a glance". Optional, but every shipped widget has one. */
  description?: string;
  /**
   * wi-j4: the Add widget picker tab it is listed under (it is always in All too). Agents: what agents do and cost;
   * Projects: the user's own work and its health; Markets and news; System: the machine, the place and anything else.
   */
  category: WidgetCategory;
  /** What it reads; the first key drives the Panel's states. */
  sources: readonly [K, ...SourceKey[]];
  defaultSize: WidgetSize;
  minSize: WidgetSize;
  privacy: WidgetPrivacy;
  /** The body only; the Panel draws the frame. */
  Component: ComponentType<WidgetProps<K>>;
  /**
   * Header right-hand content ("top 5"); by default the age of the data ("58 s ago"). The Panel renders it inside the
   * `PrivacyProvider`, so it may return a `<Private>` node (e.g. a private name in the header).
   */
  meta?: (data: SourceBodies[K]) => ReactNode;
  /**
   * Maps the backend's raw error text (an unavailable source's reason, a stale source's error) to a fixed friendly
   * sentence, or `null` for an error it does not know. Only return text that names nothing private: a mapped reason
   * is shown at every privacy level. An unknown error is shown raw at `off` and as a generic text from `semi` up when
   * the widget masks anything.
   */
  reason?: (error: string) => string | null;
  /**
   * What THIS card knows about its data, when the source carries several cards' worth (Weather: one reading per place).
   * Given the source as the Panel sees it, it returns the source the card is drawn from: the Panel's Stale pill follows
   * it, so one place failing does not mark every Weather card stale. It may call hooks (it runs on every render of the
   * card, so it must not be conditional); the name does not start with `use` for that reason: the Panel calls it as a
   * plain property. A definition must be stable for a mounted card (the Panel never swaps it), and it must not throw: it
   * runs outside the widget's crash boundary.
   */
  cardSource?: (source: Source<SourceBodies[K]>) => Source<SourceBodies[K]>;
  /** Makes the Panel show a settings gear that opens the generic settings dialog. Without it there is no gear. */
  settings?: WidgetSettingsSpec;
}

/**
 * Declares a widget. It returns the definition unchanged but typed for the registry: `Component` and `meta` of a widget
 * on one key are narrower than a union-keyed definition accepts, and this is the one place that is widened.
 */
export function defineWidget<K extends SourceKey>(definition: WidgetDefinition<K>): WidgetDefinition {
  return definition as unknown as WidgetDefinition;
}
