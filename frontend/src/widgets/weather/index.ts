import { weatherSettingsSchema } from "@/api/schemas";
import { defineWidget } from "../types";
import { WeatherBody, useWeatherCardSource, weatherMeta } from "./Weather";

export default defineWidget({
  id: "weather",
  title: "Weather",
  category: "system",
  description: "Current conditions and the next days for a place",
  sources: ["weather"],
  defaultSize: { w: 3, h: 4 },
  minSize: { w: 2, h: 3 },
  privacy: "names",
  Component: WeatherBody,
  meta: weatherMeta,
  cardSource: useWeatherCardSource,
  settings: {
    schema: weatherSettingsSchema,
    fields: [{ kind: "location", key: "location", label: "Location" }],
  },
});
