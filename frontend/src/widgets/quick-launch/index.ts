import { agentsReason } from "../agents-status/common";
import { defineWidget } from "../types";
import { QuickLaunchBody } from "./QuickLaunch";
import { quickLaunchFields, quickLaunchSettingsSchema } from "./settings";

export default defineWidget({
  id: "quick-launch",
  title: "Quick launch pad",
  category: "agents",
  description: "Buttons for the saved jobs you pick; each asks for Windows Hello first",
  sources: ["agents-health"],
  defaultSize: { w: 4, h: 3 },
  minSize: { w: 2, h: 2 },
  // job titles and ids are the committed templates' fixed labels; "names" keeps raw source errors generic from semi up
  privacy: "names",
  Component: QuickLaunchBody,
  meta: () => "saved jobs",
  reason: agentsReason,
  settings: { schema: quickLaunchSettingsSchema, fields: quickLaunchFields, cardOnly: true },
});
