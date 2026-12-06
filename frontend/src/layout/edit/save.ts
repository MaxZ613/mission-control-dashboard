import type { QueryClient } from "@tanstack/react-query";
import { LAYOUTS_KEY } from "../api";
import { validateLayout } from "../geometry";
import { PRESETS } from "../presets";
import { layoutV2Schema, type Layout, type LayoutItem, type LayoutsDocument } from "../schema";

const presetOf = (layout: Layout): Layout | undefined =>
  layout.builtin === undefined ? undefined : PRESETS.find((preset) => preset.id === layout.builtin);

/** The preset's own cards (for Reset to default), or null for a layout that is not a preset. */
export function presetItems(layout: Layout): readonly LayoutItem[] | null {
  return presetOf(layout)?.items ?? null;
}

/**
 * How many saved entries of layout `id` the backend holds that this app cannot read (a preset's broken override, say).
 * The layout queue sends every other unreadable entry back untouched, but saving `id` replaces its entry, so those are
 * the ones Done warns about.
 */
export function unreadableSavedCount(document: LayoutsDocument | undefined, id: string): number {
  if (document === undefined) return 0;
  return document.layouts.filter((candidate) => {
    const entry = candidate as { id?: unknown } | null;
    if (typeof entry !== "object" || entry === null || entry.id !== id) return false;
    const parsed = layoutV2Schema.safeParse(
      typeof candidate === "object" && candidate !== null ? { ...candidate, version: 2 } : candidate,
    );
    return !parsed.success || validateLayout(parsed.data).length > 0;
  }).length;
}

/** What the cache holds for the unreadable-layout check. */
export const cachedDocument = (client: QueryClient): LayoutsDocument | undefined =>
  client.getQueryData<LayoutsDocument>(LAYOUTS_KEY);
