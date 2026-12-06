import { overlaps } from "./geometry";
import { DEFAULT_LAYOUT_ID, PRESETS } from "./presets";
import { COLUMNS, LAYOUT_ID, MAX_ITEMS, toWireLayout, type Layout, type LayoutItem } from "./schema";

/** The two things a layout operation reads and changes: the layouts (presets first, then yours) and the active id. */
export interface LayoutsState {
  layouts: readonly Layout[];
  activeId: string;
}

export type OpResult<Extra = object> =
  ({ ok: true; state: LayoutsState } & Extra) | { ok: false; error: string };

/** What the backend accepts (`core/layouts.py`): at most 30 layouts in the document, a name of 1 to 60 characters. */
export const MAX_LAYOUTS = 30;
export const MAX_NAME = 60;
export const NEW_LAYOUT_HINT = "Your layout";

const isPreset = (layout: Layout): boolean => layout.builtin !== undefined;

const presetOf = (id: string): Layout | undefined => PRESETS.find((preset) => preset.id === id);

/** Structural equality for JSON data (key order does not matter, as the backend may reorder keys). */
export function sameData(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (typeof a !== "object" || typeof b !== "object" || a === null || b === null) return false;
  if (Array.isArray(a) !== Array.isArray(b)) return false;
  const left = a as Record<string, unknown>;
  const right = b as Record<string, unknown>;
  const keys = Object.keys(left).filter((key) => left[key] !== undefined);
  const others = Object.keys(right).filter((key) => right[key] !== undefined);
  return keys.length === others.length && keys.every((key) => sameData(left[key], right[key]));
}

/** A preset whose saved copy differs from the built-in (the "edited" dot, and the one Reset acts on). */
export function isEdited(layout: Layout): boolean {
  const preset = layout.builtin === undefined ? undefined : presetOf(layout.id);
  return preset !== undefined && !sameData(toWireLayout(layout), toWireLayout(preset));
}

/** What the backend stores: your layouts and the presets that differ from their built-in. A pristine preset is not saved. */
export function savableLayouts(layouts: readonly Layout[]): Layout[] {
  return layouts.filter((layout) => !isPreset(layout) || isEdited(layout));
}

export const userLayouts = (layouts: readonly Layout[]): Layout[] =>
  layouts.filter((layout) => !isPreset(layout));

/** Presets in their fixed order, then yours in the given order. */
function arranged(layouts: readonly Layout[]): Layout[] {
  const presets = PRESETS.map((preset) => layouts.find((layout) => layout.id === preset.id) ?? preset);
  return [...presets, ...userLayouts(layouts)];
}

/** A name for the UI: trimmed and collapsed spaces are the user's own business, only the ends are trimmed. */
export function checkName(name: string, layouts: readonly Layout[], ignoreId?: string): string | null {
  const trimmed = name.trim();
  if (trimmed === "") return "Enter a name.";
  if (trimmed.length > MAX_NAME) return `Use ${String(MAX_NAME)} characters or fewer.`;
  const taken = layouts.some(
    (layout) => layout.id !== ignoreId && layout.name.trim().toLowerCase() === trimmed.toLowerCase(),
  );
  return taken ? "A layout with this name already exists." : null;
}

/** `"My layout!"` becomes `my-layout`; names with no letters or digits become `layout`. At most 40 characters (the backend's pattern). */
export function slugify(name: string): string {
  const slug = name
    .normalize("NFKD")
    .replace(/\p{M}/gu, "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 40)
    .replace(/-+$/g, "");
  return slug === "" ? "layout" : slug;
}

/** A slug nobody uses: `my-layout`, then `my-layout-2`, `my-layout-3`, … (the suffix is kept inside 40 characters). */
export function uniqueId(name: string, layouts: readonly Layout[]): string {
  const used = new Set(layouts.map((layout) => layout.id));
  const base = slugify(name);
  if (!used.has(base)) return base;
  for (let n = 2; ; n += 1) {
    const suffix = `-${String(n)}`;
    const id = `${base.slice(0, 40 - suffix.length).replace(/-+$/g, "")}${suffix}`;
    if (!used.has(id) && LAYOUT_ID.test(id)) return id;
  }
}

/** `name` made unique by adding `suffix`, `suffix 2`, … and cut to 60 characters. */
function uniqueName(name: string, suffix: string, layouts: readonly Layout[]): string {
  for (let n = 1; ; n += 1) {
    const tail = n === 1 ? suffix : `${suffix} ${String(n)}`;
    const candidate = `${name.slice(0, MAX_NAME - tail.length).trimEnd()}${tail}`;
    if (checkName(candidate, layouts) === null) return candidate;
  }
}

/** A random six-character tail for an instance id. */
export function randomTail(): string {
  return Math.random().toString(36).slice(2, 8).padEnd(6, "0");
}

/** The items of a layout with fresh instance ids (`<widget>-<random>`), so a copy never shares an id with its source. */
export function freshItems(items: readonly LayoutItem[], tail: () => string = randomTail): LayoutItem[] {
  const used = new Set<string>();
  return items.map((item) => {
    let id = `${item.widget.slice(0, 40)}-${tail()}`;
    while (used.has(id)) id = `${item.widget.slice(0, 40)}-${tail()}`;
    used.add(id);
    return { ...item, id };
  });
}

const overLimit = (layouts: readonly Layout[]): boolean => savableLayouts(layouts).length >= MAX_LAYOUTS;
const LIMIT_MESSAGE = `You can keep up to ${String(MAX_LAYOUTS)} layouts. Delete one to make room.`;

/**
 * A new layout: blank, or a copy of layout `from`'s cards. It goes at the end of "Your layouts" and becomes the active
 * one. Refuses a name that is empty, too long or taken, and the 31st layout.
 */
export function createLayout(
  state: LayoutsState,
  name: string,
  from?: string,
  tail: () => string = randomTail,
): OpResult<{ id: string }> {
  const problem = checkName(name, state.layouts);
  if (problem !== null) return { ok: false, error: problem };
  if (overLimit(state.layouts)) return { ok: false, error: LIMIT_MESSAGE };
  const source = from === undefined ? undefined : state.layouts.find((layout) => layout.id === from);
  if (from !== undefined && source === undefined)
    return { ok: false, error: "That layout no longer exists." };
  const layout: Layout = {
    id: uniqueId(name.trim(), state.layouts),
    name: name.trim(),
    hint: source?.hint ?? NEW_LAYOUT_HINT,
    version: 2,
    items: source === undefined ? [] : freshItems(source.items, tail),
  };
  return { ok: true, id: layout.id, state: { layouts: [...state.layouts, layout], activeId: layout.id } };
}

/** Renames one of your layouts (a preset keeps its name). The id stays, so nothing that points at it breaks. */
export function renameLayout(state: LayoutsState, id: string, name: string): OpResult {
  const layout = state.layouts.find((candidate) => candidate.id === id);
  if (layout === undefined) return { ok: false, error: "That layout no longer exists." };
  if (isPreset(layout))
    return { ok: false, error: "A preset can't be renamed. Duplicate it to get your own copy." };
  const problem = checkName(name, state.layouts, id);
  if (problem !== null) return { ok: false, error: problem };
  const next = { ...layout, name: name.trim() };
  return { ok: true, state: { ...state, layouts: state.layouts.map((l) => (l.id === id ? next : l)) } };
}

/** A copy named "<name> copy" (then "copy 2", …) at the end of "Your layouts", with fresh instance ids; it becomes active. */
export function duplicateLayout(
  state: LayoutsState,
  id: string,
  tail: () => string = randomTail,
): OpResult<{ id: string }> {
  const source = state.layouts.find((layout) => layout.id === id);
  if (source === undefined) return { ok: false, error: "That layout no longer exists." };
  if (overLimit(state.layouts)) return { ok: false, error: LIMIT_MESSAGE };
  const name = uniqueName(source.name, " copy", state.layouts);
  const layout: Layout = {
    id: uniqueId(name, state.layouts),
    name,
    hint: source.hint,
    version: 2,
    items: freshItems(source.items, tail),
  };
  return { ok: true, id: layout.id, state: { layouts: [...state.layouts, layout], activeId: layout.id } };
}

/** What `deleteLayout` hands back so `restoreLayout` can put everything exactly as it was. */
export interface Removed {
  layout: Layout;
  /** Its position among your layouts. */
  index: number;
  wasActive: boolean;
}

/** Deletes one of your layouts. A preset can't be deleted (it can be reset). Deleting the active layout switches to Overview. */
export function deleteLayout(state: LayoutsState, id: string): OpResult<{ removed: Removed }> {
  const layout = state.layouts.find((candidate) => candidate.id === id);
  if (layout === undefined) return { ok: false, error: "That layout no longer exists." };
  if (isPreset(layout)) return { ok: false, error: "A preset can't be deleted. You can reset it instead." };
  const index = userLayouts(state.layouts).findIndex((candidate) => candidate.id === id);
  const wasActive = state.activeId === id;
  return {
    ok: true,
    removed: { layout, index, wasActive },
    state: {
      layouts: state.layouts.filter((candidate) => candidate.id !== id),
      activeId: wasActive ? DEFAULT_LAYOUT_ID : state.activeId,
    },
  };
}

/**
 * Undo of `deleteLayout`: the layout goes back to its place (and becomes active again if it was). If its id or name has
 * been taken meanwhile it gets a new one rather than overwriting anything.
 */
export function restoreLayout(state: LayoutsState, removed: Removed): OpResult<{ id: string }> {
  // Still there (the delete was rolled back): nothing to restore.
  if (state.layouts.some((other) => other.id === removed.layout.id))
    return { ok: true, id: removed.layout.id, state };
  if (overLimit(state.layouts)) return { ok: false, error: LIMIT_MESSAGE };
  let layout = removed.layout;
  if (checkName(layout.name, state.layouts) !== null)
    layout = { ...layout, name: uniqueName(layout.name, " (restored)", state.layouts) };
  const presets = state.layouts.filter(isPreset);
  const users = userLayouts(state.layouts);
  users.splice(Math.min(removed.index, users.length), 0, layout);
  return {
    ok: true,
    id: layout.id,
    state: { layouts: [...presets, ...users], activeId: removed.wasActive ? layout.id : state.activeId },
  };
}

/** Puts your layouts in the given order. `ids` must be exactly your layouts' ids; the presets keep their place. */
export function reorderLayouts(state: LayoutsState, ids: readonly string[]): OpResult {
  const users = userLayouts(state.layouts);
  const known = new Set(users.map((layout) => layout.id));
  if (ids.length !== users.length || new Set(ids).size !== ids.length || !ids.every((id) => known.has(id)))
    return { ok: false, error: "The layouts changed. Try again." };
  const byId = new Map(users.map((layout) => [layout.id, layout]));
  const ordered = ids.map((id) => byId.get(id) as Layout);
  return { ok: true, state: { ...state, layouts: [...state.layouts.filter(isPreset), ...ordered] } };
}

/** Moves one of your layouts one place up (`-1`) or down (`1`); the first can't go up and the last can't go down. */
export function moveLayout(state: LayoutsState, id: string, step: -1 | 1): OpResult {
  const ids = userLayouts(state.layouts).map((layout) => layout.id);
  const from = ids.indexOf(id);
  const to = from + step;
  if (from < 0) return { ok: false, error: "That layout no longer exists." };
  if (to < 0 || to >= ids.length) return { ok: true, state };
  const swap = [...ids];
  [swap[from], swap[to]] = [swap[to] as string, swap[from] as string];
  return reorderLayouts(state, swap);
}

/** Resets a preset to its built-in: removes the override. A preset that was not edited is left alone (the same state comes back). */
export function resetPreset(state: LayoutsState, id: string): OpResult {
  const preset = presetOf(id);
  if (preset === undefined) return { ok: false, error: "Only a preset can be reset." };
  const current = state.layouts.find((layout) => layout.id === id);
  if (current === undefined || !isEdited(current)) return { ok: true, state };
  return {
    ok: true,
    state: { ...state, layouts: arranged(state.layouts.map((l) => (l.id === id ? preset : l))) },
  };
}

/**
 * SS: the built-in's cards that a preset's saved copy lacks and that are new to it: on the built-in, on no card of the
 * copy, and not in `known` (the built-in's version the copy was made from, `presetVersion`; a card that was already in
 * that version and is not on the copy is one you removed, so it is not offered back). `known` undefined: the copy was
 * saved before versions were recorded, so every built-in card it lacks is offered. Empty for an untouched preset and for
 * a layout of yours.
 */
export function newPresetCards(layout: Layout, known: readonly string[] | undefined): LayoutItem[] {
  const preset = layout.builtin === undefined ? undefined : presetOf(layout.id);
  if (preset === undefined || !isEdited(layout)) return [];
  const shown = new Set(layout.items.map((item) => item.widget));
  const seen = new Set(known ?? []);
  return preset.items.filter((item) => !shown.has(item.widget) && !seen.has(item.widget));
}

/** The first free spot for a `w` by `h` card: rows top down, columns left to right; below the last card when none fits. */
function freeSpot(items: readonly LayoutItem[], w: number, h: number): { x: number; y: number } {
  const bottom = items.reduce((low, item) => Math.max(low, item.y + item.h), 0);
  for (let y = 0; y < bottom; y += 1)
    for (let x = 0; x + w <= COLUMNS; x += 1)
      if (!items.some((item) => overlaps(item, { x, y, w, h }))) return { x, y };
  return { x: 0, y: bottom };
}

/**
 * SS "Add new cards": adds the built-in's new cards (`newPresetCards`) to the preset's saved copy, each at its built-in
 * size in the first free spot. Nothing is removed and no card moves. Stops at the most cards a layout holds.
 */
export function addPresetCards(
  state: LayoutsState,
  id: string,
  known: readonly string[] | undefined,
  tail: () => string = randomTail,
): OpResult<{ added: string[] }> {
  const layout = state.layouts.find((candidate) => candidate.id === id);
  if (layout === undefined) return { ok: false, error: "That layout no longer exists." };
  const fresh = newPresetCards(layout, known);
  if (fresh.length === 0) return { ok: true, added: [], state };
  if (layout.items.length + fresh.length > MAX_ITEMS)
    return { ok: false, error: `A layout holds up to ${String(MAX_ITEMS)} cards. Remove one to make room.` };
  const items = [...layout.items];
  const used = new Set(items.map((item) => item.id));
  for (const card of fresh) {
    let cardId = card.id;
    while (used.has(cardId)) cardId = `${card.widget.slice(0, 40)}-${tail()}`;
    used.add(cardId);
    items.push({ id: cardId, widget: card.widget, ...freeSpot(items, card.w, card.h), w: card.w, h: card.h });
  }
  const next = { ...layout, items };
  return {
    ok: true,
    added: fresh.map((card) => card.widget),
    state: { ...state, layouts: state.layouts.map((l) => (l.id === id ? next : l)) },
  };
}

/** Makes `id` the active layout (an id that does not exist is refused). */
export function setActiveLayout(state: LayoutsState, id: string): OpResult {
  if (!state.layouts.some((layout) => layout.id === id))
    return { ok: false, error: "That layout no longer exists." };
  return { ok: true, state: state.activeId === id ? state : { ...state, activeId: id } };
}

/** Replaces one layout with a changed copy of it (what edit mode's Done saves); the id must exist. */
export function replaceLayout(state: LayoutsState, layout: Layout): OpResult {
  if (!state.layouts.some((candidate) => candidate.id === layout.id))
    return { ok: false, error: "That layout no longer exists." };
  return {
    ok: true,
    state: { ...state, layouts: state.layouts.map((l) => (l.id === layout.id ? layout : l)) },
  };
}
