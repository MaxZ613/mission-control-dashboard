import { z } from "zod";

/** Stage 1's placement: only `w` (the column span) is required; the rest is what `migrateV1toV2` fills in. */
export const layoutItemSchema = z.object({
  widget: z.string().min(1),
  w: z.number().int().min(1).max(12),
  h: z.number().int().min(1).optional(),
  x: z.number().int().min(0).optional(),
  y: z.number().int().min(0).optional(),
});

/** Stage 1's layout, kept to read old data (`mc.layouts.v1` in localStorage). */
export const layoutSchema = z.object({
  id: z.string().min(1),
  name: z.string().min(1),
  hint: z.string(),
  version: z.literal(1),
  items: z.array(layoutItemSchema),
});

export type LayoutItemV1 = z.infer<typeof layoutItemSchema>;
export type LayoutV1 = z.infer<typeof layoutSchema>;

/** What `mc.layouts.v1` holds: layouts saved by an early build's editor (none exist in practice). */
export const savedLayoutsSchema = z.object({ version: z.literal(1), layouts: z.array(z.unknown()) });

export const COLUMNS = 12;
export const MAX_ROWS = 24;
export const MAX_Y = 500;
/** The most cards one layout holds (the backend refuses more). */
export const MAX_ITEMS = 40;
export const PRESET_IDS = ["overview", "focus", "markets", "agents"] as const;
export type PresetId = (typeof PRESET_IDS)[number];

/** The same patterns as the backend (`core/layouts.py`). */
export const LAYOUT_ID = /^[a-z0-9-]{1,40}$/;
export const WIDGET_ID = /^[a-z0-9_-]{1,40}$/;
export const ITEM_ID = /^[a-z0-9_-]{1,48}$/;

/** One card: a stable instance `id` (two cards may show the same widget), a block of cells, optional per-card settings. */
export const layoutItemV2Schema = z
  .object({
    id: z.string().regex(ITEM_ID),
    widget: z.string().regex(WIDGET_ID),
    x: z.number().int().min(0),
    y: z.number().int().min(0).max(MAX_Y),
    w: z.number().int().min(1).max(COLUMNS),
    h: z.number().int().min(1).max(MAX_ROWS),
    settings: z.record(z.string(), z.unknown()).optional(),
  })
  .refine((item) => item.x + item.w <= COLUMNS, { message: "outside the 12 columns", path: ["w"] });

export const layoutV2Schema = z
  .object({
    id: z.string().regex(LAYOUT_ID),
    name: z.string().min(1).max(60),
    hint: z.string().max(120),
    version: z.literal(2),
    builtin: z.enum(PRESET_IDS).optional(),
    items: z.array(layoutItemV2Schema).max(MAX_ITEMS),
  })
  .refine((layout) => layout.builtin === undefined || layout.builtin === layout.id, {
    message: "builtin must equal the id",
    path: ["builtin"],
  });

export type LayoutItemV2 = z.infer<typeof layoutItemV2Schema>;
export type LayoutV2 = z.infer<typeof layoutV2Schema>;

/** The layout the app renders. */
export type Layout = LayoutV2;
export type LayoutItem = LayoutItemV2;

/**
 * `GET` / `PUT /api/layouts`. The layouts are left unchecked here so that one bad layout does not hide the others: the
 * store checks each (`layoutV2Schema` + `validateLayout`) and falls back to the preset.
 */
export const layoutsDocumentSchema = z.object({
  version: z.literal(2),
  active: z.string().nullable(),
  layouts: z.array(z.unknown()),
});
export type LayoutsDocument = z.infer<typeof layoutsDocumentSchema>;

/** A layout as the backend stores it: the document carries the version, so the layout does not. */
export function toWireLayout(layout: LayoutV2): Omit<LayoutV2, "version"> {
  return {
    id: layout.id,
    name: layout.name,
    hint: layout.hint,
    ...(layout.builtin === undefined ? {} : { builtin: layout.builtin }),
    items: layout.items,
  };
}
