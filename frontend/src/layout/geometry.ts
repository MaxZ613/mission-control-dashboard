import { COLUMNS, type LayoutItemV2, type LayoutV2 } from "./schema";

/** The block of cells an item covers, as RGL and the layout use it. */
export interface Box {
  x: number;
  y: number;
  w: number;
  h: number;
}

/** True when the two blocks share at least one cell (touching edges do not count). */
export function overlaps(a: Box, b: Box): boolean {
  return a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h;
}

/**
 * What is wrong with a layout's geometry, as short sentences with no data in them (empty: it is fine): an item outside
 * the 12 columns or with a size below 1, two cards sharing a cell, and a repeated instance id.
 */
export function validateLayout(layout: Pick<LayoutV2, "items">): string[] {
  const problems: string[] = [];
  const { items } = layout;
  const ids = new Set<string>();
  items.forEach((item, index) => {
    const label = `item ${String(index + 1)}`;
    if (
      !Number.isInteger(item.x) ||
      !Number.isInteger(item.y) ||
      !Number.isInteger(item.w) ||
      !Number.isInteger(item.h)
    )
      problems.push(`${label} has a position or size that is not a whole number`);
    if (item.x < 0 || item.y < 0 || item.w < 1 || item.h < 1)
      problems.push(`${label} has a negative position or an empty size`);
    if (item.x + item.w > COLUMNS) problems.push(`${label} is outside the ${String(COLUMNS)} columns`);
    if (ids.has(item.id)) problems.push(`${label} repeats an id`);
    ids.add(item.id);
  });
  for (let i = 0; i < items.length; i += 1)
    for (let j = i + 1; j < items.length; j += 1) {
      const a = items[i];
      const b = items[j];
      if (a !== undefined && b !== undefined && overlaps(a, b))
        problems.push(`items ${String(i + 1)} and ${String(j + 1)} overlap`);
    }
  return problems;
}

/** The items in reading order (by `y`, then `x`; the layout's own order breaks a tie): the order a narrow window stacks them. */
export function stackForNarrow<T extends Pick<LayoutItemV2, "x" | "y">>(items: readonly T[]): T[] {
  return items
    .map((item, index) => ({ item, index }))
    .sort((a, b) => a.item.y - b.item.y || a.item.x - b.item.x || a.index - b.index)
    .map(({ item }) => item);
}

/** The window's column mode (plan D5): the 12-column layout from 1100 px, two columns from 720, one below. */
export type ColumnMode = 12 | 2 | 1;

/** One placed card for the grid. */
export interface Placed extends Box {
  i: string;
}

/**
 * Where each item goes in a narrow window. One column: every card full width, in reading order. Two columns: a card with
 * `w` of 6 or less takes one column, a wider one takes both; cards are placed in reading order, each in the column that is
 * free soonest (the left one on a tie). A full-width card starts below the taller column, so it can leave a gap above it
 * when the two columns are uneven. Heights are kept.
 */
export function stackedPlacement(
  items: readonly Pick<LayoutItemV2, "id" | "w" | "h" | "x" | "y">[],
  columns: 1 | 2,
): Placed[] {
  const heights = new Array<number>(columns).fill(0);
  return stackForNarrow(items).map((item) => {
    const span = columns === 1 || item.w > COLUMNS / 2 ? columns : 1;
    if (span === columns) {
      const y = Math.max(...heights);
      heights.fill(y + item.h);
      return { i: item.id, x: 0, y, w: columns, h: item.h };
    }
    const column = (heights[0] ?? 0) <= (heights[1] ?? 0) ? 0 : 1;
    const y = heights[column] ?? 0;
    heights[column] = y + item.h;
    return { i: item.id, x: column, y, w: 1, h: item.h };
  });
}
