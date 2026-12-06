import { useMutation, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useMemo } from "react";
import type { z } from "zod";
import { ApiError, getJson, putJson } from "@/api/client";
import { widgetSettingsBodySchema } from "@/api/schemas";

/** The one query that holds every widget's settings (`GET /api/widget-settings`). */
export const WIDGET_SETTINGS_KEY = ["widget-settings"] as const;

/** The PUT may wait for the refresh it triggers (up to ~10 s on the backend): more room than a plain call. */
const SAVE_TIMEOUT_MS = 25_000;

/** What `GET /api/widget-settings` answers (the cache holds it): the type-level settings and the factory defaults by widget id. */
export type WidgetSettingsBody = z.infer<typeof widgetSettingsBodySchema>;

export type WidgetSettingsResult<T> =
  | { status: "loading"; value: null; defaults: null; error: null }
  | { status: "error"; value: null; defaults: null; error: string }
  | { status: "ok"; value: T; defaults: T | null; error: null };

/**
 * A widget's saved settings, checked against its schema. Fetched once and kept (they change only through
 * `saveWidgetSettings`, which updates the cache), so opening a dialog is instant after the first time.
 */
export function useWidgetSettings<S extends z.ZodType>(
  id: string,
  schema: S,
  enabled = true,
): WidgetSettingsResult<z.infer<S>> {
  const query = useQuery({
    queryKey: WIDGET_SETTINGS_KEY,
    queryFn: ({ signal }) => getJson("/api/widget-settings", widgetSettingsBodySchema, { signal }),
    staleTime: Infinity,
    enabled,
  });
  const data = query.data;
  return useMemo((): WidgetSettingsResult<z.infer<S>> => {
    if (data === undefined) {
      if (query.error === null) return { status: "loading", value: null, defaults: null, error: null };
      const error = query.error;
      return {
        status: "error",
        value: null,
        defaults: null,
        error: error instanceof ApiError ? error.message : "The backend is unreachable.",
      };
    }
    const value = schema.safeParse(data.settings[id]);
    if (!value.success)
      return { status: "error", value: null, defaults: null, error: "The saved settings are not readable." };
    const defaults = schema.safeParse(data.defaults[id]);
    return {
      status: "ok",
      value: value.data,
      defaults: defaults.success ? defaults.data : null,
      error: null,
    };
  }, [data, query.error, schema, id]);
}

/**
 * `PUT /api/widget-settings/<id>`, then the answer (what the server saved, cleaned) goes into the cache. Rejects with
 * an `ApiError` and leaves the cache alone when the server refuses or cannot be reached.
 */
export async function saveWidgetSettings<S extends z.ZodType>(
  client: QueryClient,
  id: string,
  value: z.infer<S>,
  schema: S,
): Promise<z.infer<S>> {
  let saved: z.infer<S>;
  try {
    saved = await putJson(`/api/widget-settings/${encodeURIComponent(id)}`, schema, {
      body: value,
      timeoutMs: SAVE_TIMEOUT_MS,
    });
  } catch (error: unknown) {
    // A timeout or a lost answer may still have been saved: never keep trusting the cached copy.
    void client.invalidateQueries({ queryKey: WIDGET_SETTINGS_KEY });
    throw error;
  }
  client.setQueryData(WIDGET_SETTINGS_KEY, (old: z.infer<typeof widgetSettingsBodySchema> | undefined) =>
    old === undefined ? old : { ...old, settings: { ...old.settings, [id]: saved } },
  );
  return saved;
}

/** A mutation around `saveWidgetSettings` for a form: `mutate(value)`, with `isPending` and `error`. */
export function useSaveWidgetSettings<S extends z.ZodType>(id: string, schema: S) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (value: z.infer<S>) => saveWidgetSettings(client, id, value, schema),
  });
}
