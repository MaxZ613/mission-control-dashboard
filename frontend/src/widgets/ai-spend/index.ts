import { agentsReason } from "../agents-status/common";
import { defineWidget } from "../types";
import { AiSpendBody } from "./AiSpend";
import { aiSpendSettingsSchema, MAX_LIMIT } from "./spend";

export default defineWidget({
  id: "ai-spend",
  title: "AI spend and limits",
  category: "agents",
  description: "Today's and the last 7 days' AI cost against limits saved with this card",
  sources: ["agents-usage"],
  defaultSize: { w: 4, h: 4 },
  minSize: { w: 3, h: 3 },
  privacy: "names+amounts",
  Component: AiSpendBody,
  meta: () => "today · 7 days",
  reason: agentsReason,
  settings: {
    schema: aiSpendSettingsSchema,
    cardOnly: true,
    fields: [
      {
        kind: "number",
        key: "daily",
        label: "Daily limit in dollars (optional)",
        min: 0.01,
        max: MAX_LIMIT,
        step: 0.01,
      },
      {
        kind: "number",
        key: "weekly",
        label: "Limit for the last 7 days in dollars (optional)",
        min: 0.01,
        max: MAX_LIMIT,
        step: 0.01,
      },
    ],
  },
});
