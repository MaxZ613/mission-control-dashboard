import { defaultReport, reportOnce, type Reporter } from "@/api/client";
import { STREAM_KEYS } from "@/api/schemas";
import { AGENTS_KEYS } from "@/api/agents";
import { POLLED } from "@/api/useSource";
import { WIDGET_CATEGORIES, type WidgetDefinition, type WidgetPrivacy } from "./types";

const SOURCE_KEYS: readonly string[] = [...STREAM_KEYS, ...Object.keys(POLLED), ...AGENTS_KEYS];
const PRIVACY_KINDS: readonly string[] = ["none", "names", "names+amounts"] satisfies WidgetPrivacy[];
const CATEGORY_KINDS: readonly string[] = WIDGET_CATEGORIES;
const FIELD_KINDS: readonly string[] = ["symbolList", "location", "text", "number", "select", "toggle"];
const MAX_COLUMNS = 12;
/** The longest `description` the picker has room for. */
export const MAX_DESCRIPTION = 80;

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null;
const isPositiveInt = (value: unknown): value is number => Number.isInteger(value) && (value as number) >= 1;

function readSize(value: unknown, name: string): { w: number; h: number } | string {
  if (!isRecord(value) || !isPositiveInt(value["w"]) || !isPositiveInt(value["h"]))
    return `${name} must be { w, h } with positive integers`;
  return { w: value["w"], h: value["h"] };
}

/** A `settings` spec: a zod-like schema and a non-empty list of fields with known kinds, labels and unique keys. */
function settingsProblem(settings: unknown): string | null {
  if (!isRecord(settings)) return "settings must be { schema, fields }";
  const schema = settings["schema"];
  if (!isRecord(schema) || typeof schema["safeParse"] !== "function")
    return "settings.schema must be a zod schema";
  const fields = settings["fields"];
  if (!Array.isArray(fields) || fields.length === 0) return "settings.fields must be a non-empty list";
  const keys = new Set<string>();
  for (const field of fields as unknown[]) {
    if (!isRecord(field) || typeof field["kind"] !== "string" || !FIELD_KINDS.includes(field["kind"]))
      return `settings.fields kinds must be one of ${FIELD_KINDS.join(", ")}`;
    const { key, label } = field;
    if (typeof key !== "string" || key === "" || typeof label !== "string" || label.trim() === "")
      return "every settings field needs a key and a label";
    if (keys.has(key)) return `settings field key "${key}" is used twice`;
    keys.add(key);
    const options = field["options"];
    if (field["kind"] === "select" && (!Array.isArray(options) || options.length === 0))
      return `select field "${key}" needs options`;
    if (field["kind"] === "symbolList" && !isPositiveInt(field["max"]))
      return `symbolList field "${key}" needs a positive integer max`;
  }
  return null;
}

/**
 * Checks one module's default export against the plan §5 rules and the folder it came from. Returns the definition or the
 * reason it was refused. The folder name must equal the id (saved layouts name widgets by id, and the id is how two
 * folders could collide), `defaultSize.w` is 1 to 12, `minSize` is at most `defaultSize`, and the sources are real keys.
 */
export function validateDefinition(candidate: unknown, folder: string): WidgetDefinition | string {
  if (!isRecord(candidate)) return "the default export is not a widget definition (use defineWidget)";
  const { id, title, sources, privacy, Component, meta } = candidate;
  if (id !== folder)
    return `id "${typeof id === "string" ? id : typeof id}" must equal the folder name "${folder}"`;
  if (typeof title !== "string" || title.trim() === "") return "title must be a non-empty string";
  if (
    !Array.isArray(sources) ||
    sources.length === 0 ||
    !sources.every((key) => typeof key === "string" && SOURCE_KEYS.includes(key))
  )
    return `sources must be a non-empty list of source keys (${SOURCE_KEYS.join(", ")})`;
  if (typeof privacy !== "string" || !PRIVACY_KINDS.includes(privacy))
    return `privacy must be one of ${PRIVACY_KINDS.join(", ")}`;
  if (typeof Component !== "function" && !isRecord(Component)) return "Component must be a React component";
  if (meta !== undefined && typeof meta !== "function") return "meta must be a function";
  const category = candidate["category"];
  if (typeof category !== "string" || !CATEGORY_KINDS.includes(category))
    return `category must be one of ${CATEGORY_KINDS.join(", ")}`;
  const description = candidate["description"];
  if (
    description !== undefined &&
    (typeof description !== "string" || description.trim() === "" || description.length > MAX_DESCRIPTION)
  )
    return `description must be a sentence of 1 to ${String(MAX_DESCRIPTION)} characters`;
  if (candidate["settings"] !== undefined) {
    const problem = settingsProblem(candidate["settings"]);
    if (problem !== null) return problem;
  }
  const defaultSize = readSize(candidate["defaultSize"], "defaultSize");
  if (typeof defaultSize === "string") return defaultSize;
  const minSize = readSize(candidate["minSize"], "minSize");
  if (typeof minSize === "string") return minSize;
  if (defaultSize.w > MAX_COLUMNS) return `defaultSize.w must be between 1 and ${String(MAX_COLUMNS)}`;
  if (minSize.w > defaultSize.w || minSize.h > defaultSize.h) return "minSize must not exceed defaultSize";
  return candidate as unknown as WidgetDefinition;
}

/** "./system/index.ts" → "system". */
function folderOf(path: string): string {
  return path.split("/")[1] ?? path;
}

/**
 * Builds the id → definition map from a `import.meta.glob` result. An invalid definition is left out and reported once
 * through `report` (a widget session's typo must never take the app down); two modules cannot share an id because the
 * id equals the folder.
 */
export function collectWidgets(
  modules: Record<string, unknown>,
  report: Reporter = defaultReport,
): Map<string, WidgetDefinition> {
  const found = new Map<string, WidgetDefinition>();
  for (const [path, module] of Object.entries(modules).sort(([a], [b]) => a.localeCompare(b))) {
    const folder = folderOf(path);
    const result = validateDefinition(isRecord(module) ? module["default"] : undefined, folder);
    if (typeof result === "string") reportOnce(`widget ${folder}`, result, report);
    else found.set(result.id, result);
  }
  return found;
}

/**
 * Every `src/widgets/<id>/index.ts` is a widget; `__*__` folders (the test-only example) are not. Adding a widget means
 * adding a folder: nothing in this file or in the layouts changes.
 */
const found = collectWidgets(
  import.meta.glob(["./*/index.{ts,tsx}", "!./__*__/index.{ts,tsx}"], { eager: true }),
);

export function getWidget(id: string): WidgetDefinition | undefined {
  return found.get(id);
}

export function allWidgets(): WidgetDefinition[] {
  return [...found.values()];
}
