export type ConditionKind = "clear" | "partly" | "cloudy" | "rain" | "snow" | "thunder" | "fog" | "unknown";

/** Open-Meteo's WMO codes (the backend's `WMO_WEATHER_CODES`) mapped to an icon. */
export const WMO_KIND: Readonly<Record<number, ConditionKind>> = {
  0: "clear",
  1: "partly",
  2: "partly",
  3: "cloudy",
  45: "fog",
  48: "fog",
  51: "rain",
  53: "rain",
  55: "rain",
  56: "rain",
  57: "rain",
  61: "rain",
  63: "rain",
  65: "rain",
  66: "rain",
  67: "rain",
  71: "snow",
  73: "snow",
  75: "snow",
  77: "snow",
  80: "rain",
  81: "rain",
  82: "rain",
  85: "snow",
  86: "snow",
  95: "thunder",
  96: "thunder",
  99: "thunder",
};

/** Keyword rules for METAR text, checked in order: the first match wins ("PARTLY CLOUDY" before "CLOUD"). */
export const KEYWORD_RULES: readonly (readonly [keyword: string, kind: ConditionKind])[] = [
  ["THUNDER", "thunder"],
  ["SNOW", "snow"],
  ["SLEET", "snow"],
  ["RAIN", "rain"],
  ["DRIZZLE", "rain"],
  ["SHOWER", "rain"],
  ["FOG", "fog"],
  ["MIST", "fog"],
  ["HAZE", "fog"],
  ["PARTLY", "partly"],
  ["MAINLY CLEAR", "partly"],
  ["OVERCAST", "cloudy"],
  ["CLOUD", "cloudy"],
  ["CLEAR", "clear"],
  ["SUNNY", "clear"],
];

/** The icon for a reading: the WMO code when it is known, else the condition text's keywords, else "unknown". */
export function conditionKind(conditionText: string, weathercode: number | null): ConditionKind {
  if (weathercode !== null) {
    const byCode = WMO_KIND[weathercode];
    if (byCode !== undefined) return byCode;
  }
  const text = conditionText.toUpperCase();
  for (const [keyword, kind] of KEYWORD_RULES) if (text.includes(keyword)) return kind;
  return "unknown";
}

/** The backend's labels start with an emoji ("⛅ PARTLY CLOUDY"); the icon replaces it. */
export function plainCondition(conditionText: string): string {
  return conditionText.replace(/^[^\p{L}\p{N}]+/u, "").trim();
}
