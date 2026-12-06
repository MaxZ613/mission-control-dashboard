import {
  correctBounds,
  moveElement,
  verticalCompactor,
  type LayoutItem as RglItem,
} from "react-grid-layout/core";
import { getWidget } from "@/widgets/registry";
import { sameValue } from "@/widgets/settings/values";
import { overlaps } from "../geometry";
import { COLUMNS, MAX_ROWS, type LayoutItem } from "../schema";

/** The block of cells a card covers. */
export interface Box {
  x: number;
  y: number;
  w: number;
  h: number;
}

/** What a widget may shrink to (its registry `minSize`); a widget the registry does not know may go down to one cell. */
export type MinOf = (widget: string) => { w: number; h: number };

export const widgetMin: MinOf = (widget) => getWidget(widget)?.minSize ?? { w: 1, h: 1 };

/** The title a card shows (an unknown widget shows its id). */
export const titleOf = (widget: string): string => getWidget(widget)?.title ?? widget;

type Items = readonly LayoutItem[];

const boxOf = ({ x, y, w, h }: Box): Box => ({ x, y, w, h });
const sameBox = (a: Box, b: Box): boolean => a.x === b.x && a.y === b.y && a.w === b.w && a.h === b.h;

/** True when both lists hold the same cards (by id) in the same cells with the same per-card settings; the order of the list does not matter. */
export function sameItems(a: Items, b: Items): boolean {
  if (a.length !== b.length) return false;
  const other = new Map(b.map((item) => [item.id, item]));
  return a.every((item) => {
    const match = other.get(item.id);
    return (
      match !== undefined &&
      match.widget === item.widget &&
      sameBox(item, match) &&
      sameValue(item.settings, match.settings)
    );
  });
}

function toRgl(items: Items, minOf: MinOf): RglItem[] {
  return items.map((item) => {
    const min = minOf(item.widget);
    return { i: item.id, x: item.x, y: item.y, w: item.w, h: item.h, minW: min.w, minH: min.h };
  });
}

/** Writes the grid's cells back into the cards (everything else a card holds stays; the list keeps its order). */
function fromRgl(items: Items, placed: readonly RglItem[]): LayoutItem[] {
  const byId = new Map(placed.map((p) => [p.i, p]));
  return items.map((item) => {
    const p = byId.get(item.id);
    return p === undefined ? item : { ...item, x: p.x, y: p.y, w: p.w, h: p.h };
  });
}

/** The rows a layout covers. */
export function bottomOf(items: Items): number {
  return items.reduce((max, item) => Math.max(max, item.y + item.h), 0);
}

/**
 * Compacts a layout the way the grid does after a drag (vertical compaction: every card floats up until it meets
 * another). The grid's own compactor is used, so this and the mouse agree.
 */
export function settle(items: Items, minOf: MinOf = widgetMin): LayoutItem[] {
  const placed = verticalCompactor.compact(correctBounds(toRgl(items, minOf), { cols: COLUMNS }), COLUMNS);
  return fromRgl(items, placed);
}

/**
 * Where everything lands when the card `id` takes the cells `box`: the same calls `react-grid-layout` makes for the
 * mouse (a resize sets the size and corrects bounds; a move goes through `moveElement`, which pushes cards it lands on;
 * then the compactor floats everything up). A card that does not exist leaves the layout as it is.
 */
export function layoutFor(items: Items, id: string, box: Box, minOf: MinOf = widgetMin): LayoutItem[] {
  let placed = toRgl(items, minOf);
  const start = placed.find((p) => p.i === id);
  if (start === undefined) return [...items];
  if (box.w !== start.w || box.h !== start.h) {
    start.w = box.w;
    start.h = box.h;
    placed = correctBounds(placed, { cols: COLUMNS });
  }
  const target = placed.find((p) => p.i === id);
  if (target !== undefined && (box.x !== target.x || box.y !== target.y))
    placed = moveElement(placed, target, box.x, box.y, true, false, "vertical", COLUMNS, false);
  return fromRgl(items, verticalCompactor.compact(placed, COLUMNS));
}

/** A card that is picked up: the layout as it was, and where the card is meant to be (before the grid pushes and compacts). */
export interface Carry {
  id: string;
  before: LayoutItem[];
  pos: Box;
}

export const carryOf = (items: Items, id: string): Carry | null => {
  const item = items.find((i) => i.id === id);
  return item === undefined ? null : { id, before: [...items], pos: boxOf(item) };
};

export type Direction = "left" | "right" | "up" | "down";
const STEP: Record<Direction, { dx: number; dy: number }> = {
  left: { dx: -1, dy: 0 },
  right: { dx: 1, dy: 0 },
  up: { dx: 0, dy: -1 },
  down: { dx: 0, dy: 1 },
};
/** The most cells one key press may travel to find a position that changes the layout (a card is absorbed by compaction until it clears a neighbour). */
const SEEK = 40;

export type MoveResult =
  | { moved: true; carry: Carry; items: LayoutItem[] }
  | { moved: false; carry: Carry; items: LayoutItem[]; reason: string };

const clamp = (value: number, low: number, high: number): number => Math.min(Math.max(value, low), high);

/**
 * One arrow key: the card moves to the next position that changes the layout. A step of one cell is tried first; when
 * the grid would float the card straight back (a card sitting above another one moved down by less than the other's
 * height), the key keeps looking further in that direction, so one press is always one visible move. The layout is
 * always computed from the layout as it was when the card was picked up, so the same position always gives the same
 * result (and an opposite key undoes the move).
 */
export function moveStep(
  carry: Carry,
  current: Items,
  direction: Direction,
  minOf: MinOf = widgetMin,
): MoveResult {
  const { dx, dy } = STEP[direction];
  const maxX = COLUMNS - carry.pos.w;
  const maxY = Math.max(bottomOf(carry.before), carry.pos.y);
  let previous = carry.pos;
  for (let k = 1; k <= SEEK; k += 1) {
    const next = {
      ...carry.pos,
      x: clamp(carry.pos.x + dx * k, 0, maxX),
      y: clamp(carry.pos.y + dy * k, 0, maxY),
    };
    if (sameBox(next, previous)) break;
    previous = next;
    const items = layoutFor(carry.before, carry.id, next, minOf);
    if (!sameItems(items, current)) return { moved: true, carry: { ...carry, pos: next }, items };
  }
  const edge: Record<Direction, string> = {
    left: "the left edge",
    right: "the right edge",
    up: "the top",
    down: "the bottom",
  };
  return {
    moved: false,
    carry,
    items: [...current],
    reason: `Can't move further: this is ${edge[direction]} of what the layout allows`,
  };
}

/** One Shift+arrow: one cell wider or narrower (left, right) or taller or shorter (up, down), within the widget's `minSize` and the grid. */
export function resizeStep(
  carry: Carry,
  current: Items,
  direction: Direction,
  minOf: MinOf = widgetMin,
): MoveResult {
  const { dx, dy } = STEP[direction];
  const item = current.find((i) => i.id === carry.id);
  const min = item === undefined ? { w: 1, h: 1 } : minOf(item.widget);
  const next = {
    ...carry.pos,
    w: clamp(carry.pos.w + dx, min.w, COLUMNS - carry.pos.x),
    h: clamp(carry.pos.h + dy, min.h, MAX_ROWS),
  };
  const limit = (what: string): MoveResult => ({
    moved: false,
    carry,
    items: [...current],
    reason: what,
  });
  if (sameBox(next, carry.pos)) {
    if (dx !== 0)
      return limit(dx < 0 ? `Already at the minimum width, ${String(min.w)}` : "Already at the full width");
    return limit(
      dy < 0 ? `Already at the minimum height, ${String(min.h)}` : "Already at the maximum height",
    );
  }
  const items = layoutFor(carry.before, carry.id, next, minOf);
  return { moved: true, carry: { ...carry, pos: next }, items };
}

/** "Column 2, row 3, 5 wide, 4 tall" (columns and rows are counted from 1). */
export function placeText(box: Box): string {
  return `Column ${String(box.x + 1)}, row ${String(box.y + 1)}, ${String(box.w)} wide, ${String(box.h)} tall`;
}

/**
 * The first free spot for a `w` by `h` card: rows from the top down, columns left to right, where it overlaps nothing.
 * The row below the last card always fits, so a card wider (or taller) than every gap goes at the bottom.
 */
export function firstFreeSpot(items: Items, size: { w: number; h: number }): { x: number; y: number } {
  const w = Math.min(size.w, COLUMNS);
  const bottom = bottomOf(items);
  for (let y = 0; y < bottom; y += 1)
    for (let x = 0; x + w <= COLUMNS; x += 1)
      if (!items.some((item) => overlaps(item, { x, y, w, h: size.h }))) return { x, y };
  return { x: 0, y: bottom };
}

/** How many cards other than `id` ended in different cells than they started in. */
export function othersMoved(before: Items, after: Items, id: string): number {
  const was = new Map(before.map((item) => [item.id, item]));
  return after.filter((item) => {
    const old = was.get(item.id);
    return item.id !== id && old !== undefined && !sameBox(old, item);
  }).length;
}

/** A sentence for the live region after a move or a resize. */
export function movedText(
  title: string,
  kind: "moved" | "resized",
  before: Items,
  after: Items,
  id: string,
): string {
  const item = after.find((i) => i.id === id);
  const others = othersMoved(before, after, id);
  const tail = others === 0 ? "" : `. ${String(others)} other ${others === 1 ? "card" : "cards"} moved`;
  return item === undefined ? `${title} ${kind}` : `${title} ${kind}. ${placeText(item)}${tail}`;
}
