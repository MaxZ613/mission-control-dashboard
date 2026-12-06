import type { QueryClient } from "@tanstack/react-query";
import { WIDGET_SETTINGS_KEY, type WidgetSettingsBody } from "@/api/widgetSettings";
import { getWidget } from "@/widgets/registry";
import { savableLayouts, type LayoutsState } from "./manage";
import type { Layout, LayoutItem } from "./schema";

/** What the migration needs of a widget definition: its settings schema (the registry's `getWidget`, injectable for a test). */
export type SettingsLookup = (widget: string) =>
  | {
      settings?: { schema: { safeParse: (value: unknown) => { success: boolean; data?: unknown } } };
    }
  | undefined;

/** The type-level settings by widget id, as the cache holds them (`GET /api/widget-settings`); undefined until they loaded. */
export function typeLevelSettings(client: QueryClient): Record<string, unknown> | undefined {
  return client.getQueryData<WidgetSettingsBody>(WIDGET_SETTINGS_KEY)?.settings;
}

/**
 * The stage 1 → stage 2 migration for one card: a card that holds no `settings` takes the type-level settings of its widget
 * (when the widget has settings and the value passes its schema). Pure; the same item comes back when there is nothing to do.
 */
export function materializeItem(
  item: LayoutItem,
  typeLevel: Record<string, unknown>,
  lookup: SettingsLookup = getWidget,
): LayoutItem {
  if (item.settings !== undefined) return item;
  const spec = lookup(item.widget)?.settings;
  if (spec === undefined) return item;
  const parsed = spec.schema.safeParse(typeLevel[item.widget]);
  return parsed.success ? { ...item, settings: parsed.data as Record<string, unknown> } : item;
}

export function materializeLayout(
  layout: Layout,
  typeLevel: Record<string, unknown> | undefined,
  lookup: SettingsLookup = getWidget,
): Layout {
  if (typeLevel === undefined) return layout;
  const items = layout.items.map((item) => materializeItem(item, typeLevel, lookup));
  return items.every((item, index) => item === layout.items[index]) ? layout : { ...layout, items };
}

/**
 * Applied whenever a layout operation is saved: every layout that is going to the backend (yours, and presets that were
 * edited) gets its cards' settings written in, so what the backend stores, what its union fetches and what the cards
 * show are the same thing, whatever the type-level default becomes later. Layouts that are not saved (a pristine preset)
 * are left alone, and nothing is ever written at startup: this only runs on a save. The same state object comes back
 * when nothing changed.
 */
export function materializeState(
  state: LayoutsState,
  typeLevel: Record<string, unknown> | undefined,
  lookup: SettingsLookup = getWidget,
): LayoutsState {
  if (typeLevel === undefined) return state;
  const saved = new Set(savableLayouts(state.layouts).map((layout) => layout.id));
  const layouts = state.layouts.map((layout) =>
    saved.has(layout.id) ? materializeLayout(layout, typeLevel, lookup) : layout,
  );
  return layouts.every((layout, index) => layout === state.layouts[index]) ? state : { ...state, layouts };
}
