import { defineWidget } from "../types";
import { agentsReason } from "../agents-status/common";
import { createElement } from "react";
import { AgentsAttentionBody, NeedsCount } from "./AgentsAttention";

export default defineWidget({
  id: "agents-attention",
  title: "Needs attention",
  category: "agents",
  description: "Agents waiting for you, sessions whose turn is yours, and runs that may be stuck",
  sources: ["agents-attention", "agents-health"],
  defaultSize: { w: 5, h: 3 },
  minSize: { w: 3, h: 2 },
  privacy: "names",
  Component: AgentsAttentionBody,
  // A3c: nothing in the header when the list is empty: the body's one line says "All clear" (said once, not twice).
  // B4 defaults: the server's count (needs you plus may be stuck, never "your turn"); b9b F8: plus the open launch
  // requests, as the sidebar badge and the Agents page's Needs you count them
  meta: (data) => createElement(NeedsCount, { count: data.count }),
  reason: agentsReason,
});
