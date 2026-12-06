import { STILL_LOADING_TEXT } from "@/api/steadyLive";
import { defineWidget } from "../types";
import { agentsReason } from "../agents-status/common";
import { AgentsUsageBody } from "./AgentsUsage";

export default defineWidget({
  id: "agents-usage",
  title: "Agent usage",
  category: "agents",
  description: "Tokens today, this week and in the 5-hour window, with cost estimates",
  sources: ["agents-usage"],
  defaultSize: { w: 5, h: 3 },
  minSize: { w: 3, h: 2 },
  privacy: "names+amounts",
  Component: AgentsUsageBody,
  meta: (data) => (data.partial ? STILL_LOADING_TEXT : "today · 5 h · 7 days"),
  reason: agentsReason,
});
