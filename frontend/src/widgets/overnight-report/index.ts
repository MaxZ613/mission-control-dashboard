import { agentsReason } from "../agents-status/common";
import { defineWidget } from "../types";
import { HOUR_OPTIONS, overnightSettingsSchema } from "./night";
import { OvernightBody } from "./Overnight";

export default defineWidget({
  id: "overnight-report",
  title: "Overnight report",
  category: "agents",
  description: "What ran since the hour you pick, what failed and what waits on you",
  sources: ["agents-attention", "test-health"],
  defaultSize: { w: 5, h: 4 },
  minSize: { w: 3, h: 3 },
  // counts and fixed words only; "names" keeps raw source errors generic from semi up
  privacy: "names",
  Component: OvernightBody,
  reason: agentsReason,
  settings: {
    schema: overnightSettingsSchema,
    cardOnly: true,
    fields: [{ kind: "select", key: "since_hour", label: "Start the report at", options: HOUR_OPTIONS }],
  },
});
