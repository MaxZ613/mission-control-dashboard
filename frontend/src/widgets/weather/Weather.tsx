import { weatherSettingsSchema, type Location, type Weather, type WeatherReading } from "@/api/schemas";
import { AnimatedNumber } from "@/charts";
import type { Source } from "@/api/useSource";
import { MINUS, timeAgo } from "@/lib/format";
import { locationKey } from "@/lib/locationKey";
import { useCardSettings } from "../card";
import { useNow } from "../clock";
import { Private } from "../privacy";
import { asLocation } from "../settings/values";
import type { WidgetProps } from "../types";
import { ConditionIcon } from "./ConditionIcon";
import { conditionKind, plainCondition } from "./conditions";
import styles from "./Weather.module.css";

/** "OPEN_METEO" → "Open-Meteo"; "<ICAO>_METAR" (any station the location setting found) → the station code. */
export function sourceLabel(source: string): string {
  if (source === "OPEN_METEO") return "Open-Meteo";
  return /^[A-Z0-9]{4}_METAR$/.test(source) ? source.slice(0, 4) : source;
}

/**
 * A leaf of its own, so the 1 s tick re-renders this text and not the widget body (as the Panel's own age does). The
 * header shows the place alone (the age would wrap it onto two lines in a narrow card; the age rides in the tooltip and
 * in the Stale pill when it matters); a card with no place shows the age.
 */
function PlaceAndAge({ place, fetchedAt }: { place: string | undefined; fetchedAt: string }) {
  const age = timeAgo(fetchedAt, useNow());
  if (place === undefined) return <>{age}</>;
  return (
    <span title={`Updated ${age}`}>
      <Private level="names">{place}</Private>
    </span>
  );
}

/** What a card shows of the weather payload: its place's reading, or why there is none. */
export type WeatherPick =
  | { kind: "reading"; reading: WeatherReading }
  | { kind: "capped" }
  | { kind: "pending"; reason: string | null };

/**
 * The reading for one card. The payload carries one reading per fetched place (`locations`, keyed by `locationKey`) and, at
 * its top level, the default place's (the stage 1 shape). A card with no place of its own, or a payload from before the map
 * existed, shows the top level; otherwise the card looks its place up: found, or over the backend's cap ("Not tracked"), or
 * not fetched yet (with the reason if it failed).
 */
export function pickReading(data: Weather, location: Location | null): WeatherPick {
  if (data.locations === undefined || location === null) return { kind: "reading", reading: data };
  const key = locationKey(location.latitude, location.longitude);
  const reading = data.locations[key];
  if (reading !== undefined) return { kind: "reading", reading };
  if (data.capped?.includes(key) === true) return { kind: "capped" };
  return { kind: "pending", reason: data.errors?.[key] ?? null };
}

/** The place a card was configured with (its own settings, else the type-level default), or null when there is none to use. */
function useCardLocation(enabled = true): Location | null {
  const card = useCardSettings("weather", weatherSettingsSchema, enabled);
  return card.status === "ok" ? asLocation(card.value["location"]) : null;
}

/**
 * The source as one Weather card sees it. The payload's top-level `stale` and `error` are the first problem of any place,
 * so drawn as they are, one failing place would mark every Weather card stale. A card with a place of its own takes that
 * place's freshness; what is not about a place (the stream being down) still shows. A place with no reading yet, or over the
 * cap, has the note in its body instead of a pill.
 */
export function useWeatherCardSource(source: Source<Weather>): Source<Weather> {
  const location = useCardLocation(source.status === "ok"); // no fetch of the default place while the card has no data
  const data = source.data;
  if (source.status !== "ok" || data === null || data.locations === undefined || location === null)
    return source;
  const picked = pickReading(data, location);
  // The payload's top-level problem belongs to a place only when some place carries it (a stale reading with the same error,
  // or an entry in `errors`). A fetch that failed as a whole (timeout, settings changed) marks no reading, and is every card's.
  const placeCarriesIt =
    data.error !== null &&
    (Object.values(data.locations).some((r) => r.stale && r.error === data.error) ||
      Object.values(data.errors ?? {}).includes(data.error));
  const topLevelIsAPlaces = data.stale && placeCarriesIt && source.error === data.error;
  // What the whole source says beyond that: the stream is down, or the whole fetch failed.
  const beyondPayload = source.down === true || (source.stale && !topLevelIsAPlaces);
  if (picked.kind !== "reading")
    return { ...source, stale: beyondPayload, error: beyondPayload ? source.error : null };
  const own = picked.reading.stale;
  return {
    ...source,
    stale: own || beyondPayload,
    error: own ? (picked.reading.error ?? source.error) : beyondPayload ? source.error : null,
    fetchedAt: picked.reading.fetched_at,
  };
}

function WeatherMeta({ data }: { data: Weather }) {
  const location = useCardLocation();
  const picked = pickReading(data, location);
  const reading = picked.kind === "reading" ? picked.reading : null;
  const place = location?.name ?? reading?.location_name;
  return <PlaceAndAge place={place} fetchedAt={reading?.fetched_at ?? data.fetched_at} />;
}

/**
 * The header text: the place the reading is for (the card's own, masked from privacy `semi` up: a location is personal),
 * then the age of the data, which the Panel would otherwise have shown by itself.
 */
export function weatherMeta(data: Weather) {
  return <WeatherMeta data={data} />;
}

const signed = (n: number): string => (n < 0 ? `${MINUS}${String(-n)}` : String(n));

/** Weather: icon, big temperature, condition text, wind and the data source. No "feels like" (the backend has none). */
export function WeatherBody({ source }: WidgetProps<"weather">) {
  const card = useCardSettings("weather", weatherSettingsSchema);
  const location = card.status === "ok" ? asLocation(card.value["location"]) : null;
  if (card.status === "loading") return <div className={styles["root"]} aria-busy="true" />;
  const picked = pickReading(source.data, location);
  if (picked.kind === "capped") return <p className={styles["note"]}>Not tracked: too many places</p>;
  if (picked.kind === "pending")
    return (
      <p className={styles["note"]}>
        Waiting for data
        {picked.reason === null ? (
          "…"
        ) : (
          <>
            {" ("}
            <Private level="names">{picked.reason}</Private>
            {")"}
          </>
        )}
      </p>
    );
  return <Reading d={picked.reading} />;
}

function Reading({ d }: { d: WeatherReading }) {
  const kind = conditionKind(d.condition_text, d.weathercode);
  const condition = plainCondition(d.condition_text);
  return (
    <div className={styles["root"]}>
      <div className={styles["main"]}>
        <ConditionIcon kind={kind} />
        <div>
          <div className={styles["temp"]}>
            <span className={`${styles["temp-value"] ?? ""} mono`}>
              <AnimatedNumber value={d.temperature} format={(n) => signed(Math.round(n))} />
            </span>
            <span className={styles["temp-unit"]}>°</span>
          </div>
          <p className={styles["condition"]}>{condition === "" ? "Unknown conditions" : condition}</p>
        </div>
      </div>
      <div className={styles["foot"]}>
        <span>
          Wind <span className="mono">{String(Math.round(d.windspeed))}</span> mph
        </span>
        <span className={styles["source"]}>
          {/* A station code names the nearest airport, so it is as personal as the place's name. */}
          {d.source === "OPEN_METEO" ? (
            sourceLabel(d.source)
          ) : (
            <Private level="names">{sourceLabel(d.source)}</Private>
          )}
        </span>
      </div>
    </div>
  );
}
