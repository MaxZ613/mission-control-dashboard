import { COLUMNS, type LayoutItemV2, type LayoutV1, type LayoutV2 } from "./schema";

/** The height of an unknown widget's card, in rows. */
export const UNKNOWN_WIDGET_ROWS = 4;

/** What the migration needs from the widget registry: a widget's default height, or nothing for an unknown id. */
export type HeightLookup = (widgetId: string) => { defaultSize: { h: number } } | undefined;

/**
 * Stage 1's layout as a version 2 layout that looks the same: items in order, left to right, wrapping at 12 columns, each
 * row as tall as its tallest card (a card's own `h`, else the widget's `defaultSize.h`, else 4). Instance ids are
 * `<widget>-<n>` (n counts that widget's cards from 1), so running it twice gives the same ids. Pure: no clock, no random.
 */
export function migrateV1toV2(layout: LayoutV1, registry: HeightLookup): LayoutV2 {
  const seen = new Map<string, number>();
  let x = 0;
  let rowY = 0;
  let rowHeight = 0;
  const items: LayoutItemV2[] = layout.items.map((item) => {
    if (x + item.w > COLUMNS) {
      rowY += rowHeight;
      x = 0;
      rowHeight = 0;
    }
    const h = item.h ?? registry(item.widget)?.defaultSize.h ?? UNKNOWN_WIDGET_ROWS;
    const count = (seen.get(item.widget) ?? 0) + 1;
    seen.set(item.widget, count);
    const placed: LayoutItemV2 = {
      id: `${item.widget}-${String(count)}`,
      widget: item.widget,
      x,
      y: rowY,
      w: item.w,
      h,
    };
    x += item.w;
    rowHeight = Math.max(rowHeight, h);
    return placed;
  });
  return { id: layout.id, name: layout.name, hint: layout.hint, version: 2, items };
}
